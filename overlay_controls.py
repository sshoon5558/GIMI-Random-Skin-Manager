"""RC7 UI-only party navigation, search and transactional catalog operations."""
import copy
import random
import time
import unicodedata as ud
from datetime import datetime
from functools import lru_cache
from skin_database import DISABLED, original_name, is_disabled, skin_parent
from overlay_model import current_skin
from transaction_manager import TransactionManager
from fast_switch import PACK_NAME, is_pack_name, known_pack, pack_names

CHO='ㄱㄲㄴㄷㄸㄹㅁㅂㅃㅅㅆㅇㅈㅉㅊㅋㅌㅍㅎ'
JUNG='ㅏㅐㅑㅒㅓㅔㅕㅖㅗㅘㅙㅚㅛㅜㅝㅞㅟㅠㅡㅢㅣ'
JONG=' ㄱㄲㄳㄴㄵㄶㄷㄹㄺㄻㄼㄽㄾㄿㅀㅁㅂㅄㅅㅆㅇㅈㅊㅋㅌㅍㅎ'
JAMO_TRANSLATION={**{0x1100+i:c for i,c in enumerate(CHO)},**{0x1161+i:c for i,c in enumerate(JUNG)},**{0x11a8+i:c for i,c in enumerate(JONG[1:])}}
JAMO=CHO+JUNG+JONG.strip()

@lru_cache(maxsize=1024)
def compact(s):
    return ''.join(c for c in ud.normalize('NFC',s).casefold().translate(JAMO_TRANSLATION) if c.isalnum() or c in JAMO)
@lru_cache(maxsize=512)
def initials(s):
    return ''.join(CHO[(ord(c)-0xac00)//588] if '가'<=c<='힣' else c for c in compact(s))
@lru_cache(maxsize=2048)
def jamo(s):
    out=[]
    for c in compact(s):
        if '가'<=c<='힣':
            n=ord(c)-0xac00;out.extend((CHO[n//588],JUNG[n%588//28],JONG[n%28].strip()))
        else:out.append(c)
    return ''.join(out)
def name_rank(query,*names):
    """Exact > name prefix > word prefix > substring; Hangul partials supported.

    Return None for no match. Lower tuple wins; the configured sort breaks ties.
    """
    q=compact(query)
    if not query.strip():return (0,0,0)
    if not q:return None
    hangul=any(c in CHO+JUNG or '가'<=c<='힣' for c in q)
    partial=jamo(q) if hangul else ''
    ranks=[]
    for name in names:
        n=compact(name)
        if q==n:ranks.append((0,0,0))
        for i in range(len(n)):
            if n.startswith(q,i):ranks.append((1 if i==0 else 3,0,i))
            if hangul:
                tail=n[i:];parts=zip(q,tail)
                mixed=len(q)<=len(tail) and all(a==b or (a in CHO and a==initials(b)) or (k==len(q)-1 and '가'<=a<='힣' and jamo(b).startswith(jamo(a))) for k,(a,b) in enumerate(parts))
                if mixed or jamo(tail).startswith(partial):
                    ranks.append((1 if i==0 else 3,1,i))
        if any(compact(word).startswith(q) for word in name.split()[1:]):ranks.append((2,0,0))
    return min(ranks,default=None)


def name_matches(query,*names):return name_rank(query,*names) is not None


def ranked_names(query,ordered,lookup):
    matches=[(rank,cid) for cid in ordered if (rank:=name_rank(query,*lookup(cid))) is not None]
    return [cid for _,cid in sorted(matches,key=lambda pair:pair[0])]


def select_party(model,cid):
    if cid not in model.party:raise ValueError('파티에 없는 캐릭터')
    model.active=cid;model.selected=cid;model.manual=True

def cycle_party(model,delta,reorder=False):
    if not model.party:return None
    cid=model.active if model.active in model.party else model.party[0]
    i=model.party.index(cid);j=(i+delta)%len(model.party)
    if reorder:model.party[i],model.party[j]=model.party[j],model.party[i]
    else:cid=model.party[j]
    select_party(model,cid);return cid

def assign_party(model,cid,slot=None):
    p=list(model.party);active=model.active;set_active=slot is None
    if slot is None:slot=p.index(active) if active in p else 0
    if not 0<=slot<4:raise ValueError('잘못된 파티 번호')
    if slot>len(p):raise ValueError('앞 파티 칸부터 지정하세요')
    if cid in p:
        old=p.index(cid)
        if slot==len(p):raise ValueError('이미 파티에 포함된 캐릭터')
        p[old],p[slot]=p[slot],p[old]
    elif slot==len(p):p.append(cid)
    else:p[slot]=cid
    if set_active or active not in p:active=cid
    model.party=p;model.active=active;model.complete=True;model.manual=True;model.party_manual=True
    model.party_stamp=datetime.now().strftime('%H:%M:%S')
    return p

def party_snapshot(model):
    return {'party':list(model.party),'active':model.active,'party_stamp':model.party_stamp}


def party_members(data):
    if not isinstance(data,dict):
        return ()
    members=data.get('party')
    if (not isinstance(members,list) or not 1<=len(members)<=4
        or not all(isinstance(cid,str) and cid.strip() for cid in members)
        or len(set(members))!=len(members)):
        return ()
    return tuple(members)


def restore_party(model,data,valid=None):
    members=party_members(data)
    if valid is not None:
        members=tuple(cid for cid in members if cid in valid)
    if not members:
        return False
    model.party=list(members)
    active=data.get('active')
    model.active=active if active in members else members[0]
    model.selected=model.active
    model.party_stamp=data.get('party_stamp')
    model.complete=True
    model.manual=True
    model.party_manual=True
    return True


def plan(manager,cid,skin,folders=None):
    folders=manager.get_folders(cid) if folders is None else folders
    if len({original_name(p).casefold() for p in folders})!=len(folders):raise ValueError(f'{cid}: 중복 스킨 폴더')
    if skin is not None and not any(original_name(p)==skin for p in folders):raise ValueError(f'{cid}: 스킨 없음')
    return [(p,original_name(p) if original_name(p)==skin else DISABLED+original_name(p)) for p in folders if p.name!=(original_name(p) if original_name(p)==skin else DISABLED+original_name(p))]

def commit(manager,model,selected,ops,before,update=None):
    db=manager.db;old=copy.deepcopy(db.data['characters']);now=time.time_ns()
    scope=getattr(manager,'scope',None)
    scoped=scope.prepare(choices=selected) if scope is not None and scope.restricted and selected else None
    if scoped is not None:scope.execute(scoped)
    else:TransactionManager.execute(ops,root=manager.mods_path)
    try:
        if update:update()
        for cid,skin in selected.items():
            info=db.data['characters'][cid];info['overlay_last_applied']=skin
            if skin is not None:info.setdefault('overlay_skins',{}).setdefault(skin,{})['applied']=now
        db.save()
    except Exception as exc:
        db.data['characters'].clear();db.data['characters'].update(old)
        try:
            if scoped is not None:scope.undo(scoped)
            else:TransactionManager.execute([(p.with_name(target),p.name) for p,target in ops],root=manager.mods_path)
        except Exception as rollback:raise RuntimeError(f'저장 실패: {exc}; 폴더 복구 실패: {rollback}') from exc
        raise
    if scoped is not None:
        for cid,skin in selected.items():model.record((cid,before[cid]),(cid,skin),pending=cid in scoped.changed)
        model.pending.update(scoped.changed)
        return
    for cid,skin in selected.items():model.record((cid,before[cid]),(cid,skin))
    changed={(p.parent,original_name(p)) for p,_ in ops}
    for cid in selected:
        info=db.data['characters'][cid]
        if any((manager.mods_path/skin_parent(info,skin),skin) in changed for skin in info['known_skins']):
            model.pending.add(cid)

def exclude_skin(manager,model,cid,skin):
    info=manager.db.data['characters'][cid]
    if skin not in info['known_skins']:raise ValueError('삭제된 스킨')
    scope=getattr(manager,'scope',None)
    saved=scope.saved(cid) if scope is not None else None
    folders=manager.get_folders(cid) if saved is None else None
    active=(skin in saved) if saved is not None else any(original_name(p)==skin and not is_disabled(p) for p in folders)
    adding=skin not in info['excluded_skins']
    before=current_skin(manager,cid,folders=folders);replacement=before;selected={};ops=[]
    if adding and active:
        names=info['known_skins'];allowed=[n for n in names if n!=skin and n not in info['excluded_skins']]
        pref=info.get('preferred_skin');i=names.index(skin)
        replacement=pref if pref in allowed else next((n for n in names[i+1:]+names[:i] if n in allowed),None)
        selected[cid]=replacement
        if scope is None or not scope.restricted:ops=plan(manager,cid,replacement,folders)
    def update():
        if adding:
            info['excluded_skins'].append(skin)
            if info.get('preferred_skin')==skin:info['preferred_skin']=None
        else:info['excluded_skins'].remove(skin)
        info.setdefault('overlay_skins',{}).setdefault(skin,{})['edited']=time.time_ns()
    commit(manager,model,selected,ops,{cid:before},update)
    return adding,active and adding,replacement

def global_change(manager,model,mode,*,ids=None):
    db=manager.db;selected={};before={};ops=[];stars={};skipped=0
    scope=getattr(manager,'scope',None)
    restricted=scope is not None and scope.restricted
    for cid,info in db.data['characters'].items():
        if ids is not None and cid not in ids:continue
        saved=scope.saved(cid) if restricted else None
        folders=manager.get_folders(cid) if saved is None else None
        enabled=saved if saved is not None else [original_name(p) for p in folders if not is_disabled(p)]
        if mode=='mark':
            if len(enabled)==1:stars[cid]=enabled[0]
            else:skipped+=1
            continue
        current=current_skin(manager,cid,folders=folders);allowed=[n for n in info['known_skins'] if n not in info['excluded_skins']]
        if mode=='preferred':
            skin=info.get('preferred_skin')
            if skin not in allowed:skipped+=1;continue
        elif mode=='random':
            allowed=[name for name in allowed if name!=PACK_NAME]
            if not allowed:skipped+=1;continue
            skin=random.choice([n for n in allowed if n!=current] or allowed)
        elif mode=='default':skin=None
        else:raise ValueError('알 수 없는 전역 작업')
        before[cid]=current;selected[cid]=skin
        if not restricted:ops.extend(plan(manager,cid,skin,folders))
    if mode=='mark':
        def update():
            for cid,skin in stars.items():
                info=db.data['characters'][cid];info['preferred_skin']=skin;info['excluded_skins']=[n for n in info['excluded_skins'] if n!=skin];info.setdefault('overlay_skins',{}).setdefault(skin,{})['edited']=time.time_ns()
        commit(manager,model,{},[],{},update);return len(stars),skipped
    commit(manager,model,selected,ops,before);return len(selected),skipped


def party_change(manager, model, ids, action, skin=None):
    """Plan once, commit once. Debug selections are explicit, never OCR candidates."""
    selected={};before={};ops=[];skipped=0;debug=dict(model.debug_skins)
    scope=getattr(manager,'scope',None)
    restricted=scope is not None and scope.restricted
    for cid in dict.fromkeys(ids):
        info=manager.db.data['characters'].get(cid)
        if info is None:skipped+=1;continue
        folders=None if restricted else manager.get_folders(cid)
        existing=set(info['known_skins']) if restricted else {original_name(p) for p in folders}
        names=[n for n in info['known_skins'] if n in existing]
        excluded=[n for n in names if n in info['excluded_skins']]
        allowed=[n for n in names if n not in excluded]
        old=current_skin(manager,cid,folders=folders);target=skin
        if action=='debug_on':
            if not excluded or cid in debug or (restricted and not scope.applies(cid)):skipped+=1;continue
            debug[cid]=old if old in allowed else None;target=old if old in excluded else excluded[0]
        elif action=='debug_off':
            if cid not in debug:skipped+=1;continue
            target=debug.pop(cid);target=target if target in allowed else None
        elif action in ('next','back','random','previous'):
            pool=excluded if cid in debug else allowed
            if action=='random':pool=[name for name in pool if name!=PACK_NAME]
            if not pool:skipped+=1;continue
            if action=='random':target=random.choice([n for n in pool if n!=old] or pool)
            elif action=='previous':
                target=model.previous.get(cid)
                if target not in pool and not (target is None and cid not in debug and cid in model.previous):skipped+=1;continue
            elif old not in pool:target=pool[0 if action=='next' else -1]
            else:target=pool[(pool.index(old)+(1 if action=='next' else -1))%len(pool)]
        elif action=='preferred':
            target=info.get('preferred_skin')
            if target not in allowed:skipped+=1;continue
            debug.pop(cid,None)
        elif action=='default':target=None;debug.pop(cid,None)
        elif action=='select':
            if target is not None and target not in allowed:skipped+=1;continue
            debug.pop(cid,None)
        else:raise ValueError('알 수 없는 파티 작업')
        before[cid]=old;selected[cid]=target
        if not restricted:ops.extend(plan(manager,cid,target,folders))
    if selected:
        def persist_debug():
            for cid in selected:
                info=manager.db.data['characters'][cid]
                if cid in debug:info['overlay_debug_restore']={'path':str(manager.mods_path.resolve()),'skin':debug[cid]}
                else:info.pop('overlay_debug_restore',None)
        commit(manager,model,selected,ops,before,persist_debug);model.debug_skins=debug
    return selected,skipped


def party_pack_change(manager,model,ids,*,enable_only=False):
    """Enable all usable party packages, or restore all when already enabled."""
    entries=manager.db.data['characters']
    candidates={}
    issues=[]
    restricted=manager.scope.restricted
    for cid in dict.fromkeys(ids):
        info=entries.get(cid)
        names=[name for name in pack_names(info or {}) if name not in info['excluded_skins']]
        if not names or cid in model.debug_skins:continue
        try:
            folders=None if restricted else manager.get_folders(cid)
            old=current_skin(manager,cid,folders=folders)
            if old in names and (not enable_only or known_pack(manager,cid,old) is not None):
                target=old
            else:
                for name in names:
                    if known_pack(manager,cid,name) is not None:
                        target=name
                        break
                else:
                    known_pack(manager,cid,names[0],strict=True)
                    continue
            candidates[cid]=old,target,folders
        except (OSError,ValueError,RuntimeError) as exc:
            issues.append(f'{cid} · {exc}')
    enable=enable_only or any(old!=target for old,target,_ in candidates.values())
    selected={};before={};ops=[]
    for cid,(old,target,folders) in candidates.items():
        info=entries[cid]
        if not enable:
            previous=info.get('overlay_pack_previous')
            target=previous if previous in info['known_skins'] and previous not in info['excluded_skins'] else None
        if old==target:
            if enable_only:
                enabled=manager.scope.saved(cid) if restricted else tuple(
                    original_name(folder) for folder in folders if not is_disabled(folder))
                pack=known_pack(manager,cid,target)
                if manager.scope.applies(cid) and pack and (info.get('overlay_reloaded_skin')!=target
                        or info.get('overlay_loaded_pack_digest',pack.digest)!=pack.digest):
                    model.pending.add(cid)
                if enabled in (None,(target,)):continue
            else:continue
        before[cid]=old
        selected[cid]=target
        if not restricted:ops.extend(plan(manager,cid,target,folders))
    if selected:
        def remember():
            if enable:
                for cid,old in before.items():
                    if not is_pack_name(old):entries[cid]['overlay_pack_previous']=old
        commit(manager,model,selected,ops,before,remember)
    return selected,enable,issues
