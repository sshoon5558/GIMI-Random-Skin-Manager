"""Persistent skin choices and the subset of folders enabled for GIMI."""
from dataclasses import dataclass

from skin_database import DISABLED, is_disabled, original_name
from transaction_manager import TransactionManager, read_scope, valid_scope
from traveler_identity import TRAVELER_NAMES


SCOPE_LABELS = {'current': '온 필드 스킨 적용', 'party': '필드 파티 스킨 적용', 'all': '모두 적용'}


def enabled_skins(folders):
    return sorted((original_name(folder) for folder in folders if not is_disabled(folder)), key=str.casefold)


@dataclass
class ScopePlan:
    before: dict
    after: dict
    operations: list
    changed: set
    folders: dict

    @property
    def pending(self):
        return bool(self.operations or self.before != self.after)


class SkinScope:
    def __init__(self, manager):
        self.manager = manager
        self.state = read_scope(manager.mods_path)

    @property
    def mode(self):
        return self.state['mode']

    @property
    def members(self):
        return tuple(self.state['members'])

    @property
    def restricted(self):
        return self.mode != 'all'

    @property
    def keep_traveler(self):
        return self.state.get('keep_traveler', False)

    def applies(self, cid):
        return (not self.restricted or cid in self.members
                or (self.keep_traveler and cid in TRAVELER_NAMES))

    def saved(self, cid):
        skins = self.state['selections'].get(cid)
        return tuple(skins) if skins is not None else None

    def prepare(self, mode=None, members=None, *, choices=None, preserve_excluded=False,
                refresh=False, keep_traveler=None):
        mode = self.mode if mode is None else mode
        members = () if mode == 'all' else self.members if members is None else members
        keep_traveler = self.keep_traveler if keep_traveler is None else keep_traveler
        selections = dict(self.state['selections'])
        after = {'mode': mode, 'members': list(members),
                 'selections': selections if mode != 'all' else {}}
        if keep_traveler:
            after['keep_traveler'] = keep_traveler
        valid_scope(after)
        catalog = self.manager.db.data['characters']
        choices = choices or {}
        old_applied, new_applied = set(self.members), set(members)
        if self.mode != 'all' and self.keep_traveler:
            old_applied.update(TRAVELER_NAMES)
        if mode != 'all' and keep_traveler:
            new_applied.update(TRAVELER_NAMES)
        full_scan = refresh or (mode != self.mode and 'all' in (self.mode, mode))
        affected = set(catalog) if full_scan else (old_applied ^ new_applied) & catalog.keys()
        affected |= choices.keys()
        operations, changed, checked_folders = [], set(), {}
        for cid in sorted(affected):
            info = catalog[cid]
            known = set(info['known_skins'])
            if cid in choices and choices[cid] is not None and choices[cid] not in known:
                raise ValueError(f'{cid}: 저장할 스킨이 없습니다.')
            physical = full_scan or mode == 'all' or cid in old_applied or cid in new_applied or cid not in selections
            folders = self.manager.get_folders(cid) if physical else ()
            desired = list(selections[cid]) if cid in selections else enabled_skins(folders)
            if cid in choices:
                skin = choices[cid]
                retained = set(info['excluded_skins']) & set(desired) if preserve_excluded and skin is not None else set()
                desired = sorted((retained | {skin}) - {None}, key=str.casefold)
            desired = [skin for skin in desired if skin in known]
            if mode != 'all':
                selections[cid] = desired
            if physical:
                checked_folders[cid] = set(folders)
                active = set(desired) if mode == 'all' or cid in new_applied else set()
                for folder in folders:
                    name = original_name(folder)
                    target = name if name in active else DISABLED + name
                    if folder.name != target:
                        operations.append((folder, target))
                        changed.add(cid)
        return ScopePlan(self.state, after, operations, changed, checked_folders)

    def rename(self, cid, old, new, source, target):
        selections = dict(self.state['selections'])
        if cid in selections:
            selections[cid] = [new if name == old else name for name in selections[cid]]
        return ScopePlan(self.state, dict(self.state, selections=selections),
                         [(source, target.name)], {cid}, {})

    def forget_skin(self,cid,skin):
        saved=self.saved(cid)
        if saved is not None and skin in saved:
            selections=dict(self.state['selections'])
            selections[cid]=[name for name in saved if name!=skin]
            self.execute(ScopePlan(self.state,dict(self.state,selections=selections),[],set(),{}))

    def execute(self, plan):
        if plan.pending:
            self._commit(plan.operations, plan.before, plan.after)

    def undo(self, plan):
        if plan.pending:
            reverse = [(source.with_name(target), source.name) for source, target in plan.operations]
            self._commit(reverse, plan.after, plan.before)

    def _commit(self, operations, before, after):
        root = self.manager.mods_path
        try:
            TransactionManager.execute(operations, root=root, scope=(before, after))
        except Exception:
            # A committed journal can outlive a failed write to the separate scope file.
            TransactionManager.recover(root)
            self.state = read_scope(root)
            if self.state == after and after != before:
                return
            raise
        self.state = after
