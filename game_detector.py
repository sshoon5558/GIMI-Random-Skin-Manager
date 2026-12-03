"""Foreground check with pointer-safe pywin32/psutil APIs."""
def game_identity(meta):
    """Compare the foreground and capture metadata using Windows name casing."""
    if not meta:
        return None
    exe = meta.get('exe')
    return meta.get('hwnd'), meta.get('pid'), exe.casefold() if isinstance(exe,str) else exe


class GameDetector:
    def __init__(self, executable_names):
        self.executable_names={name.casefold() for name in executable_names}

    def foreground_executable(self):
        import win32gui, win32process, psutil
        try:
            hwnd=win32gui.GetForegroundWindow()
            if not hwnd or win32gui.IsIconic(hwnd) or not win32gui.IsWindowVisible(hwnd):return None
            _,pid=win32process.GetWindowThreadProcessId(hwnd)
            return psutil.Process(pid).name().casefold()
        except Exception:
            return None

    def is_game_foreground(self):
        return self.foreground_executable() in self.executable_names
