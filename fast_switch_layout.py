"""Merge independently guarded rules without changing their load-time properties."""
from graphlib import CycleError, TopologicalSorter

from fast_switch_profile import UnsupportedSkin


RESIZE_KEYS={'override_vertex_count','override_byte_stride','uav_byte_stride'}
LEGACY_MIN_BYTES=8_800_000


def rule_domain(selector):
    match=dict(selector)
    return ('ShaderOverride' if 'section' in match else 'TextureOverride',match['hash'])


def loader_selector(selector):
    return tuple((key,value) for key,value in selector if key not in ('section','occurrence'))


def load_signature(variant):
    """Settings outside command lists apply to every variant in a package."""
    signature={}
    for selector,rule in variant.overrides.items():
        keys={'filter_index','allow_duplicate_hash'}
        scoped=len(selector)>1
        if scoped:keys|=RESIZE_KEYS-{'override_vertex_count'}
        props=tuple(sorted((key,rule.properties[key]) for key in keys & rule.properties.keys()))
        if props or scoped and rule.legacy_resize:
            signature[selector]=(scoped and rule.legacy_resize,props)
    return signature


def buffer_capacity(variants):
    """Hash-wide resize instructions are lower bounds on the game's allocation."""
    modern={}
    legacy=set()
    for variant in variants:
        for selector,rule in variant.overrides.items():
            if len(selector)!=1:
                continue
            hash_value=selector[0][1]
            if rule.legacy_resize:legacy.add(hash_value)
            props=rule.properties
            if 'override_vertex_count' not in props:continue
            stride=int(props['override_byte_stride'])
            effective=int(props.get('uav_byte_stride',stride))
            width=stride*int(props['override_vertex_count'])
            old=modern.get(hash_value)
            if old is not None and old[0]!=effective:
                raise UnsupportedSkin(f'TextureOverride 해시 {hash_value}의 UAV 요소 간격이 다릅니다 · {old[0]} / {effective}바이트')
            if old is None or width>old[1]:
                modern[hash_value]=effective,width,{key:value for key,value in props.items() if key in RESIZE_KEYS}
    return {
        hash_value:(modern[hash_value][2] if hash_value in modern else {},
                    hash_value in legacy and (hash_value not in modern or modern[hash_value][1]<LEGACY_MIN_BYTES))
        for hash_value in sorted(modern.keys() | legacy)
    }


def rules_overlap(left,right):
    left,right=dict(left),dict(right)
    return all(left[key]==right[key] for key in left.keys() & right.keys() if key.startswith('match_'))


def order_domain(variants,domain):
    priorities={}
    order=TopologicalSorter()
    runtime_only=domain[0]=='TextureOverride' and all(
        not rule.legacy_resize and rule.properties.keys()<={'match_priority'}
        for rules in variants.values() for _,rule in rules)
    try:
        for rules in variants.values():
            earlier={}
            for selector,rule in rules:
                priority=int(rule.properties.get('match_priority',0))
                if priorities.setdefault(selector,priority)!=priority:
                    raise UnsupportedSkin(f'{domain[0]} 해시 {domain[1]}의 match_priority 값이 다릅니다.')
                previous=earlier.setdefault(priority,[])
                order.add(selector,*(other for other in previous if rules_overlap(other,selector)))
                previous.append(selector)
        return tuple((selector,None) for selector in order.static_order())
    except (CycleError,UnsupportedSkin) as exc:
        if runtime_only:
            # Competing orders can coexist because only the selected slot runs commands.
            return tuple((selector,slot) for slot,rules in variants.items() for selector,_ in rules)
        if isinstance(exc,UnsupportedSkin):raise
        raise UnsupportedSkin(f'{domain[0]} 해시 {domain[1]}의 공용 설정과 오버라이드 순서를 동시에 유지할 수 없습니다.') from None


def merged_order(variants):
    if not variants:return ()
    buffer_capacity(variants)
    first=load_signature(variants[0])
    domains={}
    for slot,variant in enumerate(variants):
        signature=load_signature(variant)
        if signature!=first:
            for selector in sorted(first.keys() | signature.keys()):
                if first.get(selector)!=signature.get(selector):
                    kind,value=rule_domain(selector)
                    before=first.get(selector,(False,()))
                    after=signature.get(selector,(False,()))
                    first_props,other_props=dict(before[1]),dict(after[1])
                    differences=[key for key in sorted(first_props.keys() | other_props.keys())
                                 if first_props.get(key)!=other_props.get(key)]
                    if before[0]!=after[0]:differences.append('VertexLimitRaise')
                    raise UnsupportedSkin(f'{kind} 해시 {value}의 로더 공용 설정이 다릅니다 · '+', '.join(differences))
        for selector,rule in variant.overrides.items():
            domains.setdefault(rule_domain(selector),{}).setdefault(slot,[]).append((selector,rule))
    return tuple(item for domain,group in domains.items() for item in order_domain(group,domain))


def choose_pack(variants, limit):
    groups={}
    for variant in variants:
        signature=tuple(sorted(load_signature(variant).items()))
        groups.setdefault(signature,[]).append(variant)
    best=[]
    for group in groups.values():
        if len(group)<=len(best):continue
        # Every compatible pair can be found, even if earlier variants conflict.
        # Prefer a larger group and stop when the package is full.
        for index,first in enumerate(group):
            if len(group)-index<=len(best):break
            selection=[first]
            for other in group[index+1:]:
                try:
                    merged_order([*selection,other])
                except UnsupportedSkin:
                    continue
                selection.append(other)
                if len(selection)==limit:return selection
            if len(selection)>len(best):best=selection
    return best


def compatibility_details(variants):
    for first in variants:
        other=next((variant for variant in variants if variant is not first),None)
        if other is None:
            yield first.name,'스킨 자체는 검사에 통과했지만 묶을 두 번째 스킨이 없습니다.'
            continue
        try:
            merged_order([first,other])
        except UnsupportedSkin as exc:
            yield first.name,f'{other.name} 스킨과 묶을 수 없습니다 · {exc}'
