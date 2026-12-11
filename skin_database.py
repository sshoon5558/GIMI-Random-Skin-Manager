
import json
import os
import re
import shutil
from pathlib import Path
from datetime import datetime
from safe_fs import atomic_json, is_link, is_plain_directory, mod_files
from transaction_manager import TransactionManager
from traveler_identity import (
    GENERIC_TRAVELER, TRAVELER_ASSET_IDS, TRAVELER_NAMES, folder_traveler_variants,
    skin_traveler_variants, traveler_key,
)

DISABLED = "DISABLED "


def is_disabled(path):
    return path.name.upper().startswith(DISABLED)


def original_name(path):
    if is_disabled(path):
        return path.name[len(DISABLED):]
    return path.name


def normalize(text):
    return re.sub(r"[\s\W_]+", "", text).casefold()


def skin_parent(info,skin):
    return info.get('skin_parents',{}).get(skin,info['folder_name'])


def find_character_id(folder_name, database):
    """
    Match folders such as:
    나히다 Nahida
    푸리나 Furina
    Nahida
    """
    normalized = normalize(folder_name)
    identities=folder_traveler_variants(folder_name)
    if identities:
        return next(iter(identities)) if len(identities)==1 else None
    if traveler_key(folder_name) in GENERIC_TRAVELER:return None

    # Accept a full compact alias such as Yunjin at a token boundary in bilingual folders.
    tokens={normalize(token) for token in re.findall(r'[a-zA-Z]+',folder_name)}
    for korean, english in database.items():
        if normalize(english) == normalized:
            return english

        # English name as a token in mixed folder name
        pattern = (
            r"(?<![a-zA-Z])"
            + re.escape(english)
            + r"(?![a-zA-Z])"
        )

        if re.search(pattern, folder_name, re.I):
            return english

        if len(english.split())>1 and normalize(english) in tokens:
            return english

        if normalize(korean) == normalized:
            return english

    return None


class SkinDatabase:

    def __init__(
        self,
        mods_path,
        names_file="character_names.json",
        database_file="skin_database.json"
    ):
        self.mods_path = Path(mods_path).resolve()
        self.database_file = Path(database_file)
        if is_link(self.database_file):raise ValueError('연결된 스킨 데이터베이스를 사용할 수 없습니다.')

        with open(names_file, "r", encoding="utf-8") as f:
            self.names = json.load(f)
        for cid,name in TRAVELER_NAMES.items():
            self.names.setdefault(name,cid)
        self.names.setdefault('페이몬','Paimon')

        self.data = {
            "version": 1,
            "settings": {
                "mods_path": str(self.mods_path.resolve())
            },
            "characters": {}
        }

        if self.database_file.exists():
            with open(
                self.database_file, "r", encoding="utf-8"
            ) as f:
                loaded = json.load(f)

            if isinstance(loaded.get("characters"), dict):
                self.data = loaded

        self.data.setdefault("version", 1)
        self.data.setdefault("settings", {})
        self.data.setdefault("characters", {})

    def save(self):
        self.database_file.parent.mkdir(
            parents=True, exist_ok=True
        )

        backup_dir=None
        if self.database_file.exists():
            backup_dir = self.database_file.parent / "backups"
            backup_dir.mkdir(exist_ok=True)
            if is_link(backup_dir):raise ValueError('연결된 백업 폴더를 사용할 수 없습니다.')

            timestamp = datetime.now().strftime(
                "%Y%m%d_%H%M%S"
            )

            backup=backup_dir/f"database_{timestamp}.json"
            if is_link(backup):raise ValueError('연결된 백업 파일을 사용할 수 없습니다.')
            shutil.copy2(self.database_file,backup)

        atomic_json(self.database_file,self.data)
        if backup_dir is not None:
            backups=sorted(backup_dir.glob('database_*.json'),reverse=True)
            old=[p for p in backups if re.fullmatch(r'database_\d{8}_\d{6}\.json',p.name)
                 and p.is_file() and not is_link(p)]
            for path in old[24:]:
                try:path.unlink()
                except OSError:pass

    def has_ini(self, folder):
        return any(p.suffix.lower()=='.ini' for p in mod_files(folder))

    def skin_directories(self,parent):
        with os.scandir(parent) as entries:
            folders=sorted((entry.name for entry in entries if is_plain_directory(entry)),key=str.casefold)
        for name in folders:
            if name.casefold().startswith('disabled .rsm-pack-'):continue
            folder=parent/name
            if name.startswith(("__GIMI_TEMP_", "__GIMI_ROLLBACK_")):
                raise RuntimeError(f"중단된 폴더 작업을 확인하세요: {folder}")
            if self.has_ini(folder):yield folder

    def traveler_sources(self,parent):
        for folder in self.skin_directories(parent):
            name=original_name(folder)
            variant=TRAVELER_ASSET_IDS.get(traveler_key(name))
            if variant and not any(p.is_file() and p.suffix.casefold()=='.ini' for p in folder.iterdir()):
                nested=list(self.skin_directories(folder))
                if nested:
                    yield variant,folder,nested
                    continue
            choices=skin_traveler_variants(folder)
            if not choices:
                choices=self.renamed_traveler_variants(parent,name)
            if len(choices)==1:
                yield next(iter(choices)),parent,(folder,)
            else:
                self.unresolved_traveler_skins+=1

    def renamed_traveler_variants(self,parent,name):
        if self.data['settings'].get('mods_path')!=str(self.mods_path.resolve()):
            return set()
        relative=str(parent.relative_to(self.mods_path))
        records=self.data['characters']
        matches=set()
        for cid in TRAVELER_NAMES:
            info=records.get(cid,{})
            details=info.get('overlay_skins',{}).get(name)
            if (isinstance(details,dict) and details.get('traveler_identity')==cid
                    and info.get('skin_parents',{}).get(name)==relative):
                matches.add(cid)
        return matches

    def add_discovered(self,discovered,cid,parent,skins):
        folder=str(parent.relative_to(self.mods_path))
        if cid not in TRAVELER_NAMES:
            discovered[cid]={'folder_name':folder,'known_skins':sorted(
                {original_name(skin) for skin in skins},key=str.casefold)}
            return
        info=discovered.setdefault(cid,{'folder_name':folder,'known_skins':[],'skin_parents':{}})
        for skin in skins:
            name=original_name(skin)
            recorded=info['skin_parents'].get(name)
            if recorded is not None and recorded!=folder:
                # Same displayed name cannot identify two different roots reliably.
                continue
            info['skin_parents'][name]=folder
        info['known_skins']=sorted(info['skin_parents'],key=str.casefold)

    def scan(self):
        if not self.mods_path.is_dir():
            raise FileNotFoundError(
                f"Mods 폴더가 없습니다: {self.mods_path}"
            )

        self.recovered_transaction=TransactionManager.recover(self.mods_path)
        discovered = {}
        inaccessible = set()
        self.unresolved_traveler_skins=0

        with os.scandir(self.mods_path) as entries:
            roots=sorted((entry.name for entry in entries if is_plain_directory(entry)),key=lambda name:(
                traveler_key(name) in GENERIC_TRAVELER,name.casefold()))
        for name in roots:
            character_folder=self.mods_path/name
            if traveler_key(character_folder.name) in GENERIC_TRAVELER:
                try:
                    for cid,parent,skins in self.traveler_sources(character_folder):
                        self.add_discovered(discovered,cid,parent,skins)
                except OSError:
                    inaccessible.update(TRAVELER_NAMES)
                continue

            character_id = find_character_id(
                character_folder.name,
                self.names
            )

            if not character_id:
                continue

            try:
                self.add_discovered(discovered,character_id,character_folder,list(self.skin_directories(character_folder)))
            except OSError:
                inaccessible.add(character_id)

        old = self.data["characters"]
        same_mods=self.data['settings'].get('mods_path')==str(self.mods_path)
        updated = {}

        for character_id, info in discovered.items():

            previous = old.get(character_id, {})

            # Do not overwrite user preferences.
            preferred = previous.get("preferred_skin")
            excluded = previous.get("excluded_skins", [])

            available = set(info["known_skins"])

            if preferred not in available:
                preferred = None

            excluded = [
                name for name in excluded
                if name in available
            ]

            # A skin cannot be both preferred and excluded.
            if preferred in excluded:
                excluded.remove(preferred)

            updated[character_id] = {
                "folder_name": info["folder_name"],
                "known_skins": info["known_skins"],
                "preferred_skin": preferred,
                "excluded_skins": excluded,
                "overlay_skins": {n:v for n,v in previous.get("overlay_skins",{}).items() if n in available and isinstance(v,dict)},
                "overlay_last_applied": previous.get("overlay_last_applied") if previous.get("overlay_last_applied") in available else None
            }
            applied=previous.get('overlay_reloaded_skin')
            pack_digest=previous.get('overlay_loaded_pack_digest')
            if (same_mods and isinstance(applied,str)
                    and (applied in available or applied in ('RSM 빠른 전환','RSM 스킨 패키지')
                         or ('RSM 스킨 패키지' in applied and isinstance(pack_digest,str)))):
                updated[character_id]['overlay_reloaded_skin']=applied
                if isinstance(pack_digest,str):
                    updated[character_id]['overlay_loaded_pack_digest']=pack_digest
            pack_previous=previous.get('overlay_pack_previous')
            if same_mods and isinstance(pack_previous,str) and pack_previous in available:
                updated[character_id]['overlay_pack_previous']=pack_previous
            pack_variant=previous.get('overlay_pack_variant')
            if (same_mods and isinstance(pack_variant,dict) and isinstance(pack_variant.get('skin'),str)
                    and pack_variant['skin'] in available):
                updated[character_id]['overlay_pack_variant']=pack_variant
            reserved=previous.get('overlay_reserved_pack_blocks')
            if same_mods and isinstance(reserved,list) and reserved:
                updated[character_id]['overlay_reserved_pack_blocks']=reserved
            members=previous.get('overlay_pack_member_names')
            if same_mods and isinstance(members,dict):
                updated[character_id]['overlay_pack_member_names']={digest:names for digest,names in members.items()
                    if isinstance(names,dict)}
            if 'skin_parents' in info:
                updated[character_id]['skin_parents']=info['skin_parents']

            marker=previous.get('overlay_debug_restore')
            if isinstance(marker,dict) and marker.get('path')==str(self.mods_path.resolve()):
                updated[character_id]['overlay_debug_restore']=marker

        # Preserve old data for directories that could not
        # be inspected; do not mistake permission errors for deletion.
        for character_id in inaccessible:
            if character_id in old:
                updated[character_id] = old[character_id].copy()
                if not same_mods:
                    updated[character_id].pop('overlay_reloaded_skin',None)
                    updated[character_id].pop('overlay_loaded_pack_digest',None)
                    updated[character_id].pop('overlay_reserved_pack_blocks',None)

        self.data["characters"] = updated
        self.data["settings"]["mods_path"] = str(
            self.mods_path.resolve()
        )

        if updated != old or not same_mods or not self.database_file.exists():self.save()
        return updated

    def set_preferred(self, character, skin):
        info = self.data["characters"][character]

        if skin not in info["known_skins"]:
            raise ValueError("존재하지 않는 스킨입니다.")

        if skin in info["excluded_skins"]:
            raise ValueError("제외 스킨은 최우선으로 지정할 수 없습니다.")

        info["preferred_skin"] = skin
        self.save()

    def set_excluded(self, character, skins):
        info = self.data["characters"][character]

        if info["preferred_skin"] in skins:
            raise ValueError(
                "최우선 스킨은 제외 목록에 넣을 수 없습니다."
            )

        unknown = set(skins) - set(info["known_skins"])

        if unknown:
            raise ValueError(
                f"존재하지 않는 스킨: {unknown}"
            )

        info["excluded_skins"] = list(skins)
        self.save()
