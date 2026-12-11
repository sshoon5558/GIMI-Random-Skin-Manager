"""UI state and transactions; no OCR, Tk or input injection in this module."""
import copy
import json
import random
from pathlib import Path
from game_detector import game_identity
from skin_database import DISABLED, original_name, is_disabled
from transaction_manager import TransactionManager
from safe_fs import atomic_json
from preview_files import find_preview
from fast_switch import is_pack_name, known_pack

class OverlayModel:
    def __init__(self):
        self.debug_skins={}; self.party=[]; self.active=None; self.selected=None; self.meta=None
        self.tracked_active=None; self.last_confirmed_active=None; self.slots=[]; self.manual=False; self.party_manual=False; self.previous={}; self.pending=set(); self.stamp=None; self.party_stamp=None; self.complete=False
    def track(self, event):
        from datetime import datetime
        active=event['on_field']; party=event.get('party');stamp=datetime.now().strftime('%H:%M:%S')
        preserve_manual=not party and self.party_manual and active in self.party
        keep_party=event.get('keep_party',False) and not party and bool(self.party)
        same_game=game_identity(self.meta)==game_identity(event.get('meta'))
        if not party and not keep_party and not preserve_manual and self.manual and same_game and len(getattr(self,'slots',[]))==event.get('party_count') and 1<= (event.get('active_slot') or 0)<=len(self.slots) and self.slots[event['active_slot']-1]==active:
            party=list(self.slots)
        if party:
            self.party=list(party)
            self.complete=True; self.party_stamp=stamp; self.party_manual=False
            self.slots=list(party)
        elif keep_party:
            pass
        elif preserve_manual:
            # A current-only OCR result confirms only this character. Keep the user's UI composition, not as OCR evidence.
            self.slots=[]
        elif (self.manual or self.party_manual or not self.complete or len(getattr(self,'slots',[]))!=event.get('party_count') or
              not 1<= (event.get('active_slot') or 0)<=len(self.slots) or
              self.slots[event['active_slot']-1]!=active or not same_game):
            self.party=[active]; self.complete=False; self.party_stamp=None; self.slots=[];self.party_manual=False
        self.tracked_active=active
        if active is not None and active!=self.last_confirmed_active:
            self.last_confirmed_active=active
            self.stamp=stamp
        if not keep_party or active in self.party:
            self.manual=False
        if active is not None and (not keep_party or active in self.party):
            self.active=self.selected=active
        elif self.active not in self.party:
            self.active=None
            self.selected=self.party[0] if self.party else None
        self.meta=event.get('meta')
    def record(self, before, after, *, pending=True):
        if before!=after:
            self.previous[after[0]]=before[1]
            if pending:self.pending.add(after[0])
    def live_event(self,event):
        if event.get('verified'): self.track(event)
        if event.get('committed'):
            changed_folders=event.get('outcome')!='selection_saved'
            if changed_folders:
                self.pending.update(event['selected'])
                self.pending.update(event.get('scope_changes',()))
            for cid,skin in event['selected'].items():
                if cid in event['before']:self.record((cid,event['before'][cid]),(cid,skin),pending=changed_folders)
        if event.get('reload_sent'): self.pending.clear()
    def move(self,cid,target):
        if cid in self.party and target in self.party and cid!=target:
            index=self.party.index(target); self.party.remove(cid); self.party.insert(index,cid)


def current_skin(manager,cid,*,folders=None,physical=False):
    info=manager.db.data['characters'][cid]
    scope=getattr(manager,'scope',None)
    enabled=scope.saved(cid) if scope is not None and not physical else None
    if enabled is None:
        if folders is None:folders=manager.get_folders(cid)
        enabled=[original_name(p) for p in folders if not is_disabled(p)]
    if len(enabled)>1:
        last=info.get('overlay_last_applied')
        if last in enabled:return last
        return max(sorted(enabled,key=str.casefold),key=lambda n:info.get('overlay_skins',{}).get(n,{}).get('applied',0))
    return enabled[0] if enabled else None


def read_reloaded_skins(manager,*,pack_digests=None):
    """Read enabled folders after F10, independently of saved selections."""
    scope=getattr(manager,'scope',None)
    applied={}
    for cid in manager.db.data['characters']:
        if scope is not None and not scope.applies(cid):
            applied[cid]=None
            continue
        try:
            applied[cid]=current_skin(manager,cid,physical=True)
            if pack_digests is not None and is_pack_name(applied[cid]):
                pack=known_pack(manager,cid,applied[cid],active=True)
                pack_digests[cid]=pack.digest if pack is not None else None
        except (OSError,ValueError,RuntimeError):
            # A folder read failure cannot establish a new applied value.
            continue
    return applied


def choose_skin(manager,model,cid,action,skin=None):
    info=manager.db.data['characters'][cid]
    scope=getattr(manager,'scope',None)
    restricted=scope is not None and scope.restricted
    folders=None if restricted else manager.get_folders(cid)
    before=current_skin(manager,cid,folders=folders)
    names=[n for n in info['known_skins'] if n not in info['excluded_skins']]
    if action=='random':
        pool=[n for n in names if n!=before and not is_pack_name(n)]
        if not pool: raise ValueError('랜덤 후보 없음')
        skin=random.choice(pool)
    elif action=='preferred':
        skin=info.get('preferred_skin')
        if skin is None: raise ValueError('선호 스킨 미설정')
    elif action=='default': skin=None
    elif action=='previous':
        if cid not in model.previous: raise ValueError('이전 스킨 기록 없음')
        skin=model.previous[cid]
    elif action in ('next','back'):
        if not names: raise ValueError('선택 가능한 스킨 없음')
        if before not in names: skin=names[0 if action=='next' else -1]
        else: skin=names[(names.index(before)+(1 if action=='next' else -1))%len(names)]
    elif action!='select': raise ValueError('알 수 없는 작업')
    if skin is not None and skin not in names: raise ValueError('제외 또는 삭제된 스킨')
    package=is_pack_name(skin)
    if package:known_pack(manager,cid,skin,strict=True)
    if restricted:
        plan=scope.prepare(choices={cid:skin},preserve_excluded=not package)
        scope.execute(plan)
        model.record((cid,before),(cid,skin),pending=bool(plan.changed))
        model.pending.update(plan.changed)
        if package and not is_pack_name(before):info['overlay_pack_previous']=before
        return skin
    # Preserve excluded folders except explicit default, as in the existing manager.
    ops=[]
    for p in folders:
        n=original_name(p)
        if n in info['excluded_skins'] and skin is not None and not package:continue
        target=n if n==skin else DISABLED+n
        if p.name!=target: ops.append((p,target))
    TransactionManager.execute(ops,root=manager.mods_path)
    model.record((cid,before),(cid,skin))
    if ops:model.pending.add(cid)
    if package and not is_pack_name(before):info['overlay_pack_previous']=before
    return skin


def toggle_flag(db,cid,skin,flag):
    info=db.data['characters'][cid]
    if skin not in info['known_skins']: raise ValueError('삭제된 스킨')
    old=copy.deepcopy(info)
    try:
        if flag=='star':
            if info.get('preferred_skin')==skin: info['preferred_skin']=None
            else:
                info['preferred_skin']=skin
                info['excluded_skins']=[n for n in info['excluded_skins'] if n!=skin]
        elif flag=='exclude':
            if skin in info['excluded_skins']: info['excluded_skins'].remove(skin)
            else:
                info['excluded_skins'].append(skin)
                if info.get('preferred_skin')==skin: info['preferred_skin']=None
        else: raise ValueError('unknown flag')
        db.save()
    except Exception:
        info.clear(); info.update(old); raise

class PreviewStore:
    def __init__(self,path):
        self.path=Path(path); self.data={}
        try:
            value=json.loads(self.path.read_text(encoding='utf-8'))
            if isinstance(value,dict): self.data=value
        except (OSError,ValueError): pass
    def get(self,cid,skin,kind): return self.data.get(json.dumps([cid,skin,kind],ensure_ascii=False))
    def set(self,cid,skin,kind,box):
        key=json.dumps([cid,skin,kind],ensure_ascii=False); new=dict(self.data)
        if box is None: new.pop(key,None)
        else: new[key]=list(box)
        self.replace(new)
    def replace(self,new):
        atomic_json(self.path,new)
        self.data=new
    def rename(self,cid,old,new):
        updated=dict(self.data)
        for kind in ('tall','square'):
            k=json.dumps([cid,old,kind],ensure_ascii=False)
            if k in updated:updated[json.dumps([cid,new,kind],ensure_ascii=False)]=updated.pop(k)
        self.replace(updated)
    def forget(self,cid,skin):
        updated=dict(self.data)
        for kind in ('tall','square'):updated.pop(json.dumps([cid,skin,kind],ensure_ascii=False),None)
        if updated!=self.data:self.replace(updated)


def preview_file(manager, cid, skin):
    return find_preview(manager.preview_folder(cid, skin)) if skin is not None else None


def crop_box(width,height,ratio,cx=.5,cy=.5,zoom=1.):
    if min(width,height,ratio)<=0:raise ValueError('invalid dimensions')
    w=min(width,height*ratio)/max(1.,zoom); h=w/ratio
    x=max(0,min(width-w,cx*width-w/2));y=max(0,min(height-h,cy*height-h/2))
    return (x/width,y/height,(x+w)/width,(y+h)/height)
