"""Source mode retains the working-directory convention; frozen mode is per-user."""
import json
import os
import re
import sys
from pathlib import Path

APP_NAME = 'GIMI Random Skin Manager'
RESOURCE_ROOT = Path(__file__).resolve().parent
TIMER_SCOPES = {'current': '온필드', 'party': '파티', 'all': '전체'}
HUD_CHANGE_DELAY_MIN_MS = 10
HUD_CHANGE_DELAY_MAX_MS = 250
HUD_CHANGE_DELAY_STEP_MS = 10
DEFAULT_CONFIG = {'mods_path': '', 'game_executables': ['GenshinImpact.exe', 'YuanShen.exe'],
                  'require_game_foreground': True, 'overlay_display_mode': 'hide',
                  'overlay_theme': 'dark', 'overlay_alpha': .94, 'overlay_fade_seconds': 5, 'overlay_motion_fps': 0,
                  'overlay_window_animation': True, 'overlay_hide_status_hotkeys': False,
                  'hud_change_delay_ms': 100,
                  'traveler_variant': 'Lumine', 'traveler_hud_name': '',
                  'global_random_enabled': False, 'global_random_seconds': 600,
                  'global_random_scope': 'party', 'global_random_quiet': False, 'package_only': False}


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


def timer_minimum(config):
    return 1 if config.get('package_only') is True else 5


def timer_seconds(config):
    default=DEFAULT_CONFIG['global_random_seconds']
    try:
        seconds=int(config['global_random_seconds']) if 'global_random_seconds' in config else (
            int(config['global_random_minutes'])*60 if 'global_random_minutes' in config else default)
    except (ValueError,TypeError,OverflowError):seconds=default
    return max(timer_minimum(config),min(600,seconds))


def valid_hud_delay(ms):
    return (type(ms) is int and HUD_CHANGE_DELAY_MIN_MS<=ms<=HUD_CHANGE_DELAY_MAX_MS
            and ms%HUD_CHANGE_DELAY_STEP_MS==0)


def hud_change_delay_ms(config):
    default=DEFAULT_CONFIG['hud_change_delay_ms']
    value=config.get('hud_change_delay_ms',default)
    return value if valid_hud_delay(value) else default


def parse_hud_change_delay(value):
    match=re.fullmatch(r'0?[.,](\d{1,2})',value.strip(),flags=re.ASCII)
    if match:
        ms=int(match[1].ljust(2,'0'))*10
        if valid_hud_delay(ms):return ms
    low,high=(bound/1000 for bound in (HUD_CHANGE_DELAY_MIN_MS,HUD_CHANGE_DELAY_MAX_MS))
    raise ValueError(f'{low:.2f}~{high:.2f}초 사이에서 0.01초 단위로 입력하세요.')


def load_config(path):
    path = Path(path)
    if not path.exists():
        return dict(DEFAULT_CONFIG, game_executables=list(DEFAULT_CONFIG['game_executables']))
    data = json.loads(path.read_text(encoding='utf-8-sig'))
    if not isinstance(data, dict):
        raise ValueError(f'설정 JSON 객체가 아닙니다: {path}')
    cfg = dict(DEFAULT_CONFIG, **data)
    cfg['package_only']=cfg['package_only'] is True
    cfg['overlay_hide_status_hotkeys']=cfg['overlay_hide_status_hotkeys'] is True
    cfg['global_random_seconds']=timer_seconds(data)
    cfg['hud_change_delay_ms']=hud_change_delay_ms(data)
    cfg.pop('global_random_minutes',None)
    cfg.pop('party_apply_mode', None)
    if not isinstance(cfg['game_executables'], list) or not cfg['game_executables'] or not all(isinstance(x,str) and x for x in cfg['game_executables']):
        raise ValueError(f'game_executables 설정 오류: {path}')
    # Preserve unknown user settings; reject malformed settings rather than silently overwrite.
    return cfg


def layout_dir():
    custom = user_file("ocr_layout")
    return custom if custom.is_dir() else RESOURCE_ROOT / "ocr_layout"
