"""Find a still preview without treating a mod's texture resources as thumbnails."""
import json
import os
import posixpath
import re
from pathlib import Path

from safe_fs import is_link


IMAGE_EXTENSIONS = {'.png', '.jpg', '.jpeg', '.webp', '.bmp', '.gif'}
RESOURCE_DIRS = {'dds', 'maps', 'materials', 'material', 'textures', 'texture', 'tex', 'shadercache', 'shaderfixes'}
RESOURCE_WORDS = RESOURCE_DIRS | {
    'albedo', 'alpha', 'ao', 'bump', 'diffuse', 'emission', 'emissive', 'heightmap',
    'light', 'lightmap', 'mask', 'metallic', 'normal', 'normalmap', 'orm', 'roughness', 'specular', 'textureoverride',
}
RESOURCE_SUFFIXES = ('albedo', 'diffuse', 'lightmap', 'normalmap', 'normal', 'materialmap', 'texture', 'mask', 'roughness')
INI_PATH = re.compile(r'^\s*(?:filename|texture|[a-z]{1,2}-t\d+)\s*=\s*(.*?)\s*(?:[;#].*)?$', re.I)
MAX_DEPTH = 3
MAX_METADATA_BYTES = 256 * 1024


def preview_stamp(folder):
    """Notice newly added root files and edits to Nahida's explicit selection."""
    data = folder / 'nhd.json'
    try:
        stat = data.lstat()
        metadata = stat.st_mtime_ns, stat.st_size
    except FileNotFoundError:
        metadata = None
    return folder.stat().st_mtime_ns, metadata


def read_small(path):
    with path.open('rb') as stream:
        data = stream.read(MAX_METADATA_BYTES + 1)
    return data if len(data) <= MAX_METADATA_BYTES else b''


def chosen_preview(folder):
    path = folder / 'nhd.json'
    if is_link(path) or not path.is_file():
        return None
    try:
        content = json.loads(read_small(path).decode('utf-8-sig'))
    except (OSError, UnicodeError, ValueError):
        return None
    preview = content.get('preview') if isinstance(content, dict) else None
    if not isinstance(preview, str):
        return None
    name = preview.replace('\\', '/')
    if name.startswith('/') or ':' in name or '..' in name.split('/'):
        return None
    return posixpath.normpath(name).casefold()


def texture_name(stem):
    expanded = re.sub(r'([a-z])([A-Z])', r'\1 \2', stem)
    words = set(re.findall(r'[^\W\d_]+', expanded.casefold()))
    base = re.sub(r'[\W_\d]+$', '', stem.casefold())
    return (bool(words & RESOURCE_WORDS) or base.endswith(RESOURCE_SUFFIXES)
            or re.fullmatch(r'(?:0x)?[0-9a-f]{8,}', stem.casefold()) is not None)


def ini_images(folder, paths):
    images = set()
    for path in paths:
        try:
            raw = read_small(path)
            text = raw.decode('utf-16' if raw.startswith((b'\xff\xfe', b'\xfe\xff')) else 'utf-8-sig', errors='replace')
        except OSError:
            continue
        parent = path.parent.relative_to(folder).as_posix()
        for line in text.splitlines():
            match = INI_PATH.match(line)
            if match is None:
                continue
            value = match[1].strip().strip('"\'').replace('\\', '/')
            if Path(value).suffix.casefold() in IMAGE_EXTENSIONS:
                images.update(posixpath.normpath(posixpath.join(base, value)).casefold() for base in ('.', parent))
    return images


def find_preview(folder):
    if folder is None:
        return None
    selected = chosen_preview(folder)
    images, ini = [], []
    for directory, subfolders, files in os.walk(folder, followlinks=False):
        parent = Path(directory)
        parts = parent.relative_to(folder).parts
        subfolders[:] = [name for name in subfolders if len(parts) + 1 < MAX_DEPTH
                         and not is_link(parent / name)]
        for name in files:
            path = parent / name
            ext = path.suffix.casefold()
            if ext not in IMAGE_EXTENSIONS and ext != '.ini':
                continue
            if is_link(path) or not path.is_file():
                continue
            if ext == '.ini':
                ini.append(path)
            elif not any(part.casefold() in RESOURCE_DIRS for part in parts) and not texture_name(path.stem):
                images.append(path)
    if not images:
        return None
    textures = ini_images(folder, ini)

    def rank(path):
        relative = path.relative_to(folder)
        name = relative.as_posix()
        stem = path.stem.casefold()
        priority = (0 if name.casefold() == selected else 1 if stem == 'preview' else
                    2 if 'preview' in stem or stem.startswith(('thumbnail', 'screenshot')) else 3)
        return priority, len(relative.parts), name.casefold(), name

    return min((path for path in images if path.relative_to(folder).as_posix().casefold() not in textures),
               key=rank, default=None)
