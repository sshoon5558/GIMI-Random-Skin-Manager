"""Source mode retains the working-directory convention; frozen mode is per-user."""
import json
import os
import sys
from pathlib import Path

APP_NAME = 'GIMI Random Skin Manager'
RESOURCE_ROOT = Path(__file__).resolve().parent
TIMER_SCOPES = {'current': '온필드', 'party': '파티', 'all': '전체'}
DEFAULT_CONFIG = {'mods_path': '', 'game_executables': ['GenshinImpact.exe', 'YuanShen.exe'],
                  'require_game_foreground': True, 'overlay_display_mode': 'hide',
                  'overlay_theme': 'dark', 'overlay_alpha': .94, 'overlay_fade_seconds': 5, 'overlay_motion_fps': 0,
                  'overlay_window_animation': True, 'traveler_variant': 'Lumine', 'traveler_hud_name': '',
                  'global_random_enabled': False, 'global_random_minutes': 15,
                  'global_random_scope': 'party', 'global_random_quiet': False}


def data_root():
    if getattr(sys, 'frozen', False):
        return Path(os.environ.get('LOCALAPPDATA') or Path.home() / 'AppData' / 'Local') / APP_NAME
    return Path.cwd()


def user_file(name):
    return data_root() / name


def names_file():
    custom = user_file('character_names.json')
    return custom if custom.is_file() else RESOURCE_ROOT / 'character_names.json'


def aliases_file():
    # No private aliases in the public bundle. Explicit user aliases are optional.
    return user_file('character_aliases.json')


def load_config(path):
    path = Path(path)
    if not path.exists():
        return dict(DEFAULT_CONFIG, game_executables=list(DEFAULT_CONFIG['game_executables']))
    data = json.loads(path.read_text(encoding='utf-8-sig'))
    if not isinstance(data, dict):
        raise ValueError(f'설정 JSON 객체가 아닙니다: {path}')
    cfg = dict(DEFAULT_CONFIG, **data)
    cfg.pop('party_apply_mode', None)
    if not isinstance(cfg['game_executables'], list) or not cfg['game_executables'] or not all(isinstance(x,str) and x for x in cfg['game_executables']):
        raise ValueError(f'game_executables 설정 오류: {path}')
    # Preserve unknown user settings; reject malformed settings rather than silently overwrite.
    return cfg


def layout_dir():
    custom = user_file("ocr_layout")
    return custom if custom.is_dir() else RESOURCE_ROOT / "ocr_layout"
