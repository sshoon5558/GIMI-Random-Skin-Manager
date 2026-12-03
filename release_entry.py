"""Windows GUI startup with a per-user instance lock."""
import contextlib
import ctypes
import sys
from app_paths import APP_NAME, data_root
from safe_fs import is_link


@contextlib.contextmanager
def instance_lock(root):
    import msvcrt
    root.mkdir(parents=True,exist_ok=True)
    lock=root/'instance.lock'
    if is_link(lock):raise ValueError('연결된 잠금 파일을 사용할 수 없습니다.')
    with lock.open('a+b') as file:
        if file.seek(0,2)==0:
            file.write(b'0')
            file.flush()
        file.seek(0)
        try:
            msvcrt.locking(file.fileno(),msvcrt.LK_NBLCK,1)
        except OSError as exc:
            raise RuntimeError('RSM이 이미 실행 중입니다. 기존 프로그램을 종료하세요.') from exc
        yield


def entry():
    try:
        with instance_lock(data_root()):
            from main import run_gui
            run_gui()
    except Exception as exc:
        ctypes.windll.user32.MessageBoxW(None,str(exc),APP_NAME,0x10)
        return 1
    return 0


if __name__=='__main__':
    sys.exit(entry())
