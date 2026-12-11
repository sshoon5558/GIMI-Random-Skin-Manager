"""Local path and atomic file helpers for user-selected Mods and settings."""
import json
import os
import stat
import tempfile
import time
from pathlib import Path


def is_link(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, 'st_file_attributes', 0) & 0x400)


def is_plain_directory(entry):
    """Check a scandir entry without following symbolic links or junctions."""
    return (entry.is_dir(follow_symlinks=False)
            and (os.name != 'nt' or not entry.stat(follow_symlinks=False).st_file_attributes & 0x400))


def checked_path(root, path):
    """Accept only actual descendants through ordinary directory components."""
    root, path = Path(root), Path(path)
    relative = path.relative_to(root)
    if not relative.parts or '..' in relative.parts or any(':' in part for part in relative.parts):
        raise ValueError(f'Mods 경로 범위 오류: {path}')
    cursor = root
    if is_link(cursor):
        raise ValueError(f'Mods 경로 연결은 사용할 수 없습니다: {cursor}')
    for part in relative.parts:
        cursor /= part
        if is_link(cursor):
            raise ValueError(f'연결된 폴더 또는 파일입니다: {cursor}')
    return cursor


def mod_files(folder):
    """Walk nested skin assets without crossing links or Windows junctions."""
    def unavailable(error):
        raise error
    for directory, subdirs, files in os.walk(folder, followlinks=False, onerror=unavailable):
        parent = Path(directory)
        subdirs[:] = [name for name in subdirs if not is_link(parent/name)]
        for name in files:
            path = parent/name
            if not is_link(path) and path.is_file():
                yield path


def retry_windows_io(action, *args, **kwargs):
    delays=iter((.04,.09,.18))
    while True:
        try:return action(*args,**kwargs)
        except OSError as exc:
            delay=next(delays,None) if getattr(exc,'winerror',None) in (5,32,33) else None
            if delay is None:raise
            time.sleep(delay)


def atomic_json(path, data, *, durable=False):
    path = Path(path)
    fd, temporary = tempfile.mkstemp(prefix='.rsm-', suffix='.tmp', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as file:
            json.dump(data, file, ensure_ascii=False, indent=2)
            if durable:
                file.flush()
                os.fsync(file.fileno())
        retry_windows_io(os.replace,temporary,path)
    finally:
        try:Path(temporary).unlink(missing_ok=True)
        except OSError:pass


def atomic_bytes(path,data):
    path=Path(path)
    fd,temporary=tempfile.mkstemp(prefix='.rsm-',suffix='.tmp',dir=path.parent)
    try:
        with os.fdopen(fd,'wb') as file:
            file.write(data)
        retry_windows_io(os.replace,temporary,path)
    finally:
        try:Path(temporary).unlink(missing_ok=True)
        except OSError:pass


def recycle_folder(path):
    """Request Windows Shell deletion with the Recycle Bin option."""
    if os.name!='nt':raise OSError('Windows에서만 스킨을 휴지통으로 보낼 수 있습니다.')
    import ctypes as c
    from ctypes import wintypes as w

    class FileOperation(c.Structure):
        _fields_=[('hwnd',w.HWND),('function',w.UINT),('source',w.LPCWSTR),('target',w.LPCWSTR),
                  ('flags',w.WORD),('aborted',w.BOOL),('mapping',w.HANDLE),('title',w.LPCWSTR)]

    source=c.create_unicode_buffer(str(path)+'\0')
    flags=0x0040 | 0x0010 | 0x0004 | 0x0400  # ALLOWUNDO, NOCONFIRMATION, SILENT, NOERRORUI
    operation=FileOperation(None,3,c.cast(source,w.LPCWSTR),None,flags,False,None,None)
    remove=c.WinDLL('shell32').SHFileOperationW
    remove.argtypes=[c.POINTER(FileOperation)]
    remove.restype=c.c_int
    result=remove(c.byref(operation))
    if operation.aborted:raise OSError('스킨 삭제가 취소되었습니다.')
    if result:raise OSError(f'스킨 삭제에 실패했습니다. Windows 코드 {result:#x}')
