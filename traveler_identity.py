"""Explicit Traveler identifiers shared by the catalog and HUD assets."""
import re
from safe_fs import mod_files


TRAVELER_NAMES = {'Aether': '아이테르', 'Lumine': '루미네'}
TRAVELER_LABELS = {'Lumine': '여행자 (루미네)', 'Aether': '남행자 (아이테르)'}
TRAVELER_ALIASES = {
    'Aether': ('aether','아이테르','playerboy','player boy','travelerboy','travellerboy',
               'traveler male','male traveler','traveller male','male traveller','남행자','여행자 남'),
    'Lumine': ('lumine','루미네','playergirl','player girl','travelergirl','travellergirl',
               'traveler female','female traveler','traveller female','female traveller','여행자 여','여행자 여캐'),
}
GENERIC_TRAVELER = {'traveler','traveller','여행자','여행자traveler','traveler여행자',
                    '여행자traveller','traveller여행자'}


def traveler_key(value):
    return ''.join(char for char in value.casefold() if char.isalnum())


def traveler_member(cid,variant):
    if not isinstance(cid,str):return cid
    key=traveler_key(cid)
    return variant if key in GENERIC_TRAVELER or key in TRAVELER_ASSET_IDS else cid


TRAVELER_ASSET_IDS = {traveler_key(alias):cid for cid,aliases in TRAVELER_ALIASES.items()
                     for alias in aliases}

FOLDER_VARIANTS = {
    cid: re.compile(r'(?<![a-z])(?:'+ '|'.join(re.escape(alias) for alias in aliases)+r')(?![a-z])',
                    re.IGNORECASE)
    for cid,aliases in TRAVELER_ALIASES.items()
}
RESOURCE_VARIANTS = {
    cid: tuple(alias for alias,variant in TRAVELER_ASSET_IDS.items() if variant==cid)
    for cid in TRAVELER_NAMES
}


def folder_traveler_variants(name):
    direct=TRAVELER_ASSET_IDS.get(traveler_key(name))
    if direct:return {direct}
    return {cid for cid,pattern in FOLDER_VARIANTS.items() if pattern.search(name)}


def skin_traveler_variants(folder):
    matches=folder_traveler_variants(folder.name)
    for ini in mod_files(folder):
        if ini.suffix.casefold()!='.ini':continue
        try:
            with ini.open('rb') as file:
                data=file.read(256*1024)
            encoding='utf-16' if data.startswith((b'\xff\xfe',b'\xfe\xff')) else 'utf-8-sig'
            text=data.decode(encoding,errors='replace')
        except OSError:
            continue
        for line in text.splitlines():
            setting=line.split(';',1)[0].strip()
            if setting.startswith('[') or setting.partition('=')[0].strip().casefold()=='filename':
                key=traveler_key(setting)
                matches.update(cid for cid,aliases in RESOURCE_VARIANTS.items() if any(alias in key for alias in aliases))
        if len(matches)>1:break
    return matches
