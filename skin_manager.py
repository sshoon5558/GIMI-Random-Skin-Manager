import os
import random

from safe_fs import checked_path, is_link, is_plain_directory
from skin_database import DISABLED, original_name, is_disabled, skin_parent
from skin_scope import SkinScope, enabled_skins
from transaction_manager import TransactionManager
from fast_switch import is_pack_name


class NoRandomCandidate(RuntimeError):
    """The character has no different eligible skin."""


class SkinManager:

    def __init__(self, database):
        self.db = database
        self.mods_path = database.mods_path
        self.scope = SkinScope(self)
        self.fast_switch_selected = {}
        self.fast_switch_packs = {}

    def get_folders(self, character):
        info = self.db.data["characters"][character]

        folders = []
        expected = set(info["known_skins"])
        parents = {skin_parent(info,skin) for skin in expected} or {info['folder_name']}
        for parent in sorted(parents,key=str.casefold):
            character_path=checked_path(self.mods_path,self.mods_path/parent)
            with os.scandir(character_path) as entries:
                for entry in entries:
                    if entry.name.startswith(("__GIMI_TEMP_", "__GIMI_ROLLBACK_")):
                        raise RuntimeError(f"{character}: 중단된 폴더 작업을 먼저 확인하세요.")
                    name=original_name(entry)
                    if name in expected and skin_parent(info,name)==parent and is_plain_directory(entry):
                        folders.append((name,character_path/entry.name))

        found = {name for name,_ in folders}
        if len({name.casefold() for name,_ in folders}) != len(folders):
            raise RuntimeError(f"{character}: 중복 스킨 폴더")

        if found != expected:
            raise RuntimeError(
                f"{character}: 폴더 목록이 변경되었습니다. "
                "먼저 새로고침하세요."
            )

        return [folder for _,folder in folders]

    def preview_folder(self,character,skin):
        info=self.db.data["characters"][character]
        if skin not in info['known_skins']:return None
        if not skin or '/' in skin or '\\' in skin or skin in ('.','..'):return None
        parent=checked_path(self.mods_path,self.mods_path/skin_parent(info,skin))
        matches=[path for path in (parent/skin,parent/(DISABLED+skin))
                 if not is_link(path) and path.is_dir()]
        return matches[0] if len(matches)==1 else None

    def plan_random(self, character, *, folders=None, allow_default=False, avoid=None):
        info = self.db.data["characters"][character]

        if folders is None:
            folders = self.get_folders(character)

        excluded = set(info["excluded_skins"])

        eligible = [
            folder for folder in folders
            if original_name(folder) not in excluded
        ]

        enabled = [
            folder for folder in eligible
            if not is_disabled(folder)
        ]

        if len(enabled) > 1 and not allow_default:
            raise RuntimeError(
                f"{character}: 활성화된 비제외 스킨이 "
                f"{len(enabled)}개입니다."
            )

        current = {original_name(folder) for folder in enabled}
        candidates = [folder for folder in eligible if original_name(folder) not in current
                      and original_name(folder)!=avoid and not is_pack_name(original_name(folder))]
        if not candidates and len(enabled) > 1:
            # The timer can still change a multi-enabled set by keeping one skin.
            candidates = [folder for folder in enabled if not is_pack_name(original_name(folder))]

        if not candidates:
            if allow_default and enabled and all(is_disabled(folder) or folder in eligible for folder in folders):
                folder = enabled[0]
                return [(folder, DISABLED + original_name(folder))], None
            raise NoRandomCandidate(
                f"{character}: 랜덤 후보가 없습니다."
            )

        selected = random.choice(candidates)
        selected_name = original_name(selected)

        operations = []

        for folder in eligible:
            name = original_name(folder)

            target = (
                name if name == selected_name
                else DISABLED + name
            )

            if folder.name != target:
                operations.append((folder, target))

        return operations, selected_name

    def plan_default(self, character):
        folders = self.get_folders(character)

        return [
            (folder, DISABLED + original_name(folder))
            for folder in folders
            if not is_disabled(folder)
        ]

    def scoped_random(self, character, *, allow_default=False, avoid=None):
        info = self.db.data['characters'][character]
        enabled = self.scope.saved(character)
        if enabled is None:
            enabled = enabled_skins(self.get_folders(character))
        eligible = [name for name in info['known_skins'] if name not in info['excluded_skins']]
        current = set(enabled).intersection(eligible)
        if len(current) > 1 and not allow_default:
            raise RuntimeError(f'{character}: 활성화된 비제외 스킨이 {len(current)}개입니다.')
        candidates = [name for name in eligible if name not in current and name!=avoid and not is_pack_name(name)]
        if not candidates and len(current) > 1:
            candidates = [name for name in eligible if name in current and not is_pack_name(name)]
        if candidates:
            return random.choice(candidates)
        if allow_default and current and set(enabled) == current:
            return None
        raise NoRandomCandidate(f'{character}: 랜덤 후보가 없습니다.')

    def plan_preferred(self, character):
        info = self.db.data["characters"][character]
        preferred = info["preferred_skin"]

        if not preferred:
            raise RuntimeError(
                f"{character}: 최우선 스킨이 지정되지 않았습니다."
            )

        if preferred in info["excluded_skins"]:
            raise RuntimeError(
                f"{character}: 최우선/제외 설정이 충돌합니다."
            )

        folders = self.get_folders(character)
        excluded = set(info["excluded_skins"])

        operations = []

        for folder in folders:
            name = original_name(folder)

            # Excluded folders are deliberately untouched.
            if name in excluded:
                continue

            target = (
                name if name == preferred
                else DISABLED + name
            )

            if folder.name != target:
                operations.append((folder, target))

        return operations

    def random_many(self, characters):
        if not characters:
            raise ValueError("대상 캐릭터가 없습니다.")

        if self.scope.restricted:
            results = {cid: self.scoped_random(cid) for cid in characters}
            self.scope.execute(self.scope.prepare(choices=results, preserve_excluded=True))
            return results

        # Build every plan before touching any folder.
        all_operations = []
        results = {}

        for character in characters:
            operations, selected = self.plan_random(character)
            all_operations.extend(operations)
            results[character] = selected

        TransactionManager.execute(all_operations,root=self.mods_path)
        return results

    def default_many(self, characters):
        if self.scope.restricted:
            self.scope.execute(self.scope.prepare(choices=dict.fromkeys(characters)))
            return
        operations = []

        for character in characters:
            operations.extend(
                self.plan_default(character)
            )

        TransactionManager.execute(operations,root=self.mods_path)

    def preferred_many(self, characters):
        if self.scope.restricted:
            choices = {}
            for cid in characters:
                info = self.db.data['characters'][cid]
                skin = info['preferred_skin']
                if not skin or skin in info['excluded_skins']:
                    raise ValueError(f'{cid}: 적용할 최우선 스킨이 없습니다.')
                choices[cid] = skin
            self.scope.execute(self.scope.prepare(choices=choices, preserve_excluded=True))
            return
        operations = []

        for character in characters:
            operations.extend(
                self.plan_preferred(character)
            )

        TransactionManager.execute(operations,root=self.mods_path)
