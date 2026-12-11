"""Persistent catalog metadata and safe rename helpers for RC5."""
import copy
import json
import math
import re
import time
from functools import lru_cache
from skin_database import DISABLED, original_name, is_disabled
from transaction_manager import TransactionManager, transaction_lock
from fast_switch import (LEGACY_PACK_NAME, PACK_NAME, address_blocks, is_pack_name, known_pack,
                         pack_member_names, pack_names)
from safe_fs import checked_path, recycle_folder
from traveler_identity import (
    GENERIC_TRAVELER, TRAVELER_ASSET_IDS, TRAVELER_NAMES, folder_traveler_variants, traveler_key,
)


def ko_name(db,cid):
    return next((k for k,v in getattr(db,'names',{}).items() if v==cid),TRAVELER_NAMES.get(cid,cid))


def footer_character_name(db, cid, *, full=False):
    """Use the familiar character name in the space-limited footer."""
    key = traveler_key(cid)
    if key in GENERIC_TRAVELER or key in TRAVELER_ASSET_IDS:
        return '여행자'
    name = ko_name(db, cid)
    if full:return name
    if cid == 'Raiden Shogun' or name == '라이덴 쇼군':
        return '라이덴'
    words = name.split()
    return words[-1] if words else cid


def metadata(info,skin):
    return info.get('overlay_skins',{}).get(skin,{}) if skin is not None else {}


def skin_title(info, skin, *, alternate=False):
    """Presentation only: never use aliases as folder identifiers."""
    if skin is None:return '기본 스킨'
    alias=metadata(info,skin).get('alias','')
    alias=alias.strip() if isinstance(alias,str) else ''
    title=PACK_NAME if skin==LEGACY_PACK_NAME else skin
    if alternate:return title if alias else '별칭 없음'
    return alias or title


def display_skin(db,cid,skin):
    return skin_title(db.data['characters'].get(cid,{}),skin)


def sort_characters(db,ids,mode):
    records=getattr(db,'data',{}).get('characters',{})
    def key(cid):
        if mode.startswith('edit'):
            info=records.get(cid,{})
            return max((v.get('edited',0) for v in info.get('overlay_skins',{}).values()),default=0)
        return (ko_name(db,cid) if mode.startswith('ko') else cid).casefold()
    return sorted(sorted(ids,key=lambda c:(ko_name(db,c).casefold(),c.casefold())),key=key,reverse=mode.endswith('desc'))


def touch(db,cid,skin,**fields):
    if skin is None:return
    info=db.data['characters'][cid];old=copy.deepcopy(info)
    try:
        info.setdefault('overlay_skins',{}).setdefault(skin,{}).update(fields)
        db.save()
    except Exception:
        info.clear();info.update(old);raise


def reloaded_skin(info):
    skin=info.get('overlay_reloaded_skin')
    return skin if isinstance(skin,str) and skin in info['known_skins'] else None


def record_applied(db,selected,*,reloaded=None,pack_variants=None,pack_digests=None):
    entries=db.data['characters']
    pack_digests=pack_digests or {}
    changed={cid:skin for cid,skin in (reloaded or {}).items()
             if cid in entries and (entries[cid].get('overlay_reloaded_skin')!=skin
                                    or entries[cid].get('overlay_loaded_pack_digest')!=pack_digests.get(cid)
                                    or entries[cid].get('overlay_reserved_pack_blocks'))}
    pack_variants=pack_variants or {}
    targets=(selected.keys() | changed.keys() | pack_variants.keys()) & entries.keys()
    if not targets:return
    old={cid:copy.deepcopy(entries[cid]) for cid in targets}
    now=time.time_ns()
    try:
        for cid in selected.keys() & entries.keys():
            skin=selected[cid]
            info=entries[cid]
            if skin is not None and skin in info['known_skins']:
                info.setdefault('overlay_skins',{}).setdefault(skin,{})['applied']=now
            info['overlay_last_applied']=skin
        for cid,skin in changed.items():
            entries[cid].pop('overlay_reserved_pack_blocks',None)
            if skin is None:entries[cid].pop('overlay_reloaded_skin',None)
            else:entries[cid]['overlay_reloaded_skin']=skin
            if pack_digests.get(cid):entries[cid]['overlay_loaded_pack_digest']=pack_digests[cid]
            else:entries[cid].pop('overlay_loaded_pack_digest',None)
        for cid in pack_variants.keys() & entries.keys():
            entries[cid]['overlay_pack_variant']=pack_variants[cid]
        db.save()
    except Exception:
        entries.update(old);raise


def validate_name(name):
    if not name or name!=name.strip() or name.endswith('.') or len(name)>240 or re.search(r'[<>:"/\\|?*\x00-\x1f]',name) or name.upper().startswith((DISABLED,'__GIMI_')) or name.split('.')[0].upper() in {'CON','PRN','AUX','NUL',*(f'COM{i}' for i in range(1,10)),*(f'LPT{i}' for i in range(1,10))}:
        raise ValueError('사용할 수 없는 폴더 이름')


def remap_package_member(manager,cid,old,new):
    if is_pack_name(old):return
    info=manager.db.data['characters'][cid]
    for name in pack_names(info):
        pack=known_pack(manager,cid,name)
        if pack is None:continue
        current=pack_member_names(manager,cid,pack)
        if old not in current:continue
        updated=[new if member==old else None if member==new else member for member in current]
        info.setdefault('overlay_pack_member_names',{})[pack.digest]={
            original:member for original,member in zip(pack.skins,updated) if original!=member}
    variant=info.get('overlay_pack_variant')
    if isinstance(variant,dict) and variant.get('skin')==old:
        if new is None:info.pop('overlay_pack_variant')
        else:variant['skin']=new


def rename_skin(manager,model,store,cid,old,new,alias,*,package_migration=False):
    validate_name(new)
    if (is_pack_name(old) or is_pack_name(new)) and old!=new and not (
            package_migration and old==LEGACY_PACK_NAME and new==PACK_NAME):
        raise ValueError('자동 생성된 스킨 패키지에는 고정 이름을 사용합니다.')
    info=manager.db.data['characters'][cid];snapshot=copy.deepcopy(info)
    if old not in info['known_skins']:raise ValueError('삭제된 스킨')
    if any(n!=old and n.casefold()==new.casefold() for n in info['known_skins']):raise ValueError('중복 폴더명')
    matches=[p for p in manager.get_folders(cid) if original_name(p)==old]
    if len(matches)!=1:raise ValueError('폴더 상태가 모호합니다')
    src=matches[0];target=src.with_name((DISABLED if is_disabled(src) else '')+new)
    if package_migration and (not is_disabled(src) or info.get('overlay_reloaded_skin')==old):
        raise ValueError('게임에서 사용 중인 스킨 패키지입니다.')
    shared_traveler=(cid in TRAVELER_NAMES and src.parent.parent==manager.mods_path
                     and traveler_key(src.parent.name) in GENERIC_TRAVELER)
    if shared_traveler and old!=new:
        variants=folder_traveler_variants(new)
        if variants and variants!={cid}:raise ValueError('다른 여행자와 충돌하는 폴더명입니다.')
    if any(p!=src and original_name(p).casefold()==new.casefold() for p in src.parent.iterdir()):raise ValueError('이미 존재하는 폴더명')
    prev_store=copy.deepcopy(store.data);moved=False;db_saved=False;store_saved=False
    scope=getattr(manager,'scope',None)
    scoped=None
    try:
        if old!=new:
            if scope is not None and scope.restricted:
                scoped=scope.rename(cid,old,new,src,target)
                scope.execute(scoped)
            else:TransactionManager.execute([(src,target.name)],root=manager.mods_path)
            moved=True
            if 'skin_parents' in info:info['skin_parents'][new]=info['skin_parents'].pop(old)
            info['known_skins']=sorted([new if n==old else n for n in info['known_skins']],key=str.casefold)
            info['excluded_skins']=[new if n==old else n for n in info['excluded_skins']]
            for key in ('preferred_skin','overlay_last_applied','overlay_reloaded_skin','overlay_pack_previous'):
                if info.get(key)==old:info[key]=new
            meta=info.setdefault('overlay_skins',{})
            if old in meta:meta[new]=meta.pop(old)
            store.rename(cid,old,new);store_saved=True
            remap_package_member(manager,cid,old,new)
        if not package_migration or shared_traveler:
            details=info.setdefault('overlay_skins',{}).setdefault(new,{})
            if not package_migration:details.update(alias=alias.strip(),edited=time.time_ns())
            if shared_traveler and moved:details['traveler_identity']=cid
        manager.db.save();db_saved=True
    except Exception as exc:
        info.clear();info.update(snapshot);errors=[]
        if store_saved:
            try:store.replace(prev_store)
            except Exception as e:errors.append(str(e))
        if moved:
            try:
                if scoped is not None:scope.undo(scoped)
                else:TransactionManager.execute([(target,src.name)],root=manager.mods_path)
            except Exception as e:errors.append(str(e))
        if db_saved:
            try:manager.db.save()
            except Exception as e:errors.append(str(e))
        if errors:raise RuntimeError(f'{exc}; 복구 실패: {errors}') from exc
        raise
    if model.previous.get(cid)==old:model.previous[cid]=new
    if moved:
        for key,value in tuple(manager.fast_switch_selected.items()):
            if key[0]==cid and value==old:manager.fast_switch_selected[key]=new
    if moved and not package_migration and (scope is None or scope.applies(cid)):model.pending.add(cid)
    return new


def delete_skin(manager,model,store,cid,skin):
    info=manager.db.data['characters'][cid]
    folder=manager.preview_folder(cid,skin)
    if folder is None:raise ValueError('스킨 폴더가 없거나 경로가 모호합니다.')
    with transaction_lock(manager.mods_path):
        if manager.preview_folder(cid,skin)!=folder:raise ValueError('스킨 폴더 위치가 바뀌었습니다.')
        folder=checked_path(manager.mods_path,folder)
        active=not is_disabled(folder)
        reloaded=info.get('overlay_reloaded_skin')==skin
        pack=known_pack(manager,cid,skin) if reloaded and is_pack_name(skin) else None
        recycle_folder(folder)
        if folder.exists():raise OSError('스킨 폴더가 이동되지 않았습니다.')
    if pack is not None and pack.address is not None:
        info.setdefault('overlay_reserved_pack_blocks',[]).extend(address_blocks(pack.address,pack.skins))
    if reloaded and (not is_pack_name(skin) or (pack is not None and pack.address is not None)):
        info.pop('overlay_reloaded_skin',None)
        info.pop('overlay_loaded_pack_digest',None)
    info['known_skins'].remove(skin)
    remap_package_member(manager,cid,skin,None)
    if skin in info['excluded_skins']:info['excluded_skins'].remove(skin)
    for key in ('skin_parents','overlay_skins'):
        if key in info:info[key].pop(skin,None)
    for key in ('preferred_skin','overlay_last_applied','overlay_pack_previous'):
        if info.get(key)==skin:info[key]=None
    if model.previous.get(cid)==skin:model.previous[cid]=None
    if active:model.pending.add(cid)
    errors=[]
    for save in (lambda:manager.scope.forget_skin(cid,skin),manager.db.save,lambda:store.forget(cid,skin)):
        try:save()
        except (OSError,ValueError,RuntimeError) as exc:errors.append(str(exc))
    return errors


@lru_cache(maxsize=512)
def collection_skin_order(names, pack_members=frozenset()):
    def key(name):
        if not is_pack_name(name):return (1 if name in pack_members else 2),0,False,name.casefold()
        index=1 if name in (PACK_NAME,LEGACY_PACK_NAME) else int(name[len(PACK_NAME):])
        return 0,index,name==LEGACY_PACK_NAME,name.casefold()
    return tuple(sorted(names,key=key))


def carousel_skins(info,current,*,pack_members=frozenset()):
    names=[None]+[n for n in collection_skin_order(tuple(info['known_skins']),pack_members)
                  if n not in info['excluded_skins'] or n==current]
    return names if current in names else names+[current]


def drag_target(index,delta,velocity,pitch,count):
    # Bounded inertial throw. Only final skin is committed, never intermediate folders.
    distance=delta+max(-pitch*8,min(pitch*8,velocity*.17))
    return max(0,min(count-1,index-round(distance/pitch)))


def window_geometry(rect,stage,count=4):
    l,t,r,b=rect;gw=max(1,r-l);gh=max(1,b-t)
    scale=max(.45,min(2.5,gw/1920,gh/1080))
    w,h=[(370,100),(max(350,150*max(1,count)+14),405),(940,650)][max(0,stage)]
    w=min(gw,round(w*scale));h=min(gh,round(h*scale))
    return w,h,l+(gw-w)//2,t+round(22*scale),scale


def party_arc_angle(offset):
    """Outward tilt in screen coordinates (positive = clockwise)."""
    return (1 if offset >= 0 else -1) * (0, 6, 12, 18)[abs(offset)]


def party_arc_extent(side, distance):
    angle=math.radians(abs(party_arc_angle(distance)))
    return side/2*(math.cos(angle)+math.sin(angle))


def party_arc_geometry(width, row_height, count, scale=1.0):
    """B-style fan, with a lowered crown and height-aware label clearance."""
    factors=(1.,.92,.84,.76)
    # Fractions of the central tile, not fixed pixels. The crown is lower
    # than the B draft (0/.205/.436/.744), especially relative to its neighbours.
    drops=(0.,.14,.37,.66)
    count=max(1,min(4,count));gap=max(2.,3*scale);margin=6*scale
    unit_width=2*party_arc_extent(1,0)+4*sum(party_arc_extent(f,d) for d,f in enumerate(factors) if d)
    max_center=max(1,(width-2*margin-6*gap-10)/unit_width)
    center=max(1,min(int(max_center*(1-.045*(count-1))),int(row_height*.52)))
    # Reserve room above/below the rotated tiles for the fixed labels.
    budget=max(1,row_height-max(42*scale,30))
    while True:
        sides=[max(1,round(center*f)) for f in factors]
        extents=[party_arc_extent(side,d) for d,side in enumerate(sides)]
        ys=[center*d for d in drops]
        top=min(y-e for y,e in zip(ys,extents));bottom=max(y+e for y,e in zip(ys,extents))
        if bottom-top<=budget or center==1:break
        center-=1
    # Center the actual rotated envelope, rather than the central tile.
    # This prevents the arc's outer edges from pushing into the next row.
    shift=-(top+bottom)/2
    tiles=[];x=0.;prev=0.
    for d,(side,extent,dy) in enumerate(zip(sides,extents,ys)):
        if d:x+=prev+extent+gap
        tiles.append((x,dy+shift,side));prev=extent
    return max(1.,x/3),tiles


def party_arc_pose(arc, offset):
    """Position, size and rotation at a continuous slot offset on the fan."""
    distance=abs(offset)
    index=min(int(distance),len(arc)-2)
    fraction=distance-index
    near,far=arc[index:index+2]
    x=near[0]+(far[0]-near[0])*fraction
    y=near[1]+(far[1]-near[1])*(fraction*fraction if index==0 else fraction)
    side=max(1.,near[2]+(far[2]-near[2])*fraction)
    return math.copysign(x,offset),y,side,6.*offset


def party_arc_steps(arc, displacement):
    """Invert the fan's horizontal projection for pointer input."""
    distance=abs(displacement)
    index=next((i for i in range(len(arc)-1) if distance<=arc[i+1][0]),len(arc)-2)
    near,far=arc[index][0],arc[index+1][0]
    steps=index+(distance-near)/max(1.,far-near)
    return math.copysign(steps,displacement)


def portrait_key(name):
    return ''.join(char for char in name.casefold() if char.isalnum())


def portrait_asset(index, cid, display_name, names):
    """Prefer full names, then unique last or first words."""
    full = dict.fromkeys(portrait_key(name) for name in (cid, display_name))
    for key in full:
        if key in index:
            return index[key]
    words = [name.split() for name in (cid, display_name) if len(name.split()) > 1]
    short_names = dict.fromkeys(portrait_key(parts[end]) for end in (-1, 0) for parts in words)
    for key in short_names:
        if key not in index:
            continue
        owners = {other for korean, other in names.items()
                  if any(key in (portrait_key(parts[0]), portrait_key(parts[-1]))
                         for parts in (korean.split(), other.split()) if parts)}
        if owners == {cid}:
            return index[key]
    return None


def portrait_index(root):
    aliases = {'mizuki': 'Yumemizuki Mizuki',**TRAVELER_ASSET_IDS}
    try:
        extra = json.loads((root / 'aliases.json').read_text(encoding='utf-8-sig'))
        aliases.update({portrait_key(k): v for k, v in extra.items() if isinstance(v, str)})
    except (OSError, ValueError, AttributeError):
        pass
    files = sorted((path for path in root.rglob('*') if path.suffix.lower() == '.dds'),
                   key=lambda path: ('256' not in str(path), str(path)))
    index = {}
    for path in files:
        key = portrait_key(path.stem)
        index.setdefault(portrait_key(aliases.get(key, path.stem)), path)
    return index
