"""Explicit reload from the manager's own UI: normal Windows focus activation only."""
import os
import time
from reload_input import send_f10, RELOAD_SETTLE_SECONDS


def centered_pointer(point, rect):
    x,y=point
    left,top,right,bottom=rect
    return abs(2*x-left-right)<=20 and abs(2*y-top-bottom)<=20


def game_pointer_blocked(game):
    """Ignore the game's hidden or recentered cursor for passive overlay input."""
    if not game:return False
    try:
        import win32gui
        if win32gui.GetForegroundWindow()!=game['hwnd']:return False
        flags,_,point=win32gui.GetCursorInfo()
        return not (flags&1) or centered_pointer(point,game['client_rect_screen'])
    except Exception:
        return False


def set_pointer_passthrough(window, blocked):
    """Keep the layered overlay visible while letting gameplay clicks pass."""
    try:
        import win32gui as gui
        hwnd=gui.GetParent(window.winfo_id()) or window.winfo_id()
        style=gui.GetWindowLong(hwnd,-20)
        mask=0x20|0x08000000  # WS_EX_TRANSPARENT | WS_EX_NOACTIVATE
        owned=getattr(window,'_rsm_pointer_bits',0) if getattr(window,'_rsm_pointer_hwnd',None)==hwnd else 0
        if blocked:
            window._rsm_pointer_hwnd=hwnd
            window._rsm_pointer_bits=owned|(mask&~style)
            requested=style|mask
        else:
            requested=style&~owned
            window._rsm_pointer_bits=0
        if requested!=style:
            gui.SetWindowLong(hwnd,-20,requested)
            gui.SetWindowPos(hwnd,0,0,0,0,0,0x37)
    except Exception:
        pass


def paint_overlay(window):
    """Flush the native controls after Tk lays out a resize frame."""
    try:
        import win32gui
        hwnd=win32gui.GetParent(window.winfo_id()) or window.winfo_id()
        # RDW_INVALIDATE | RDW_ALLCHILDREN | RDW_UPDATENOW
        win32gui.RedrawWindow(hwnd,None,None,0x181)
    except Exception:
        pass

def foreground_game(executables):
    try:
        import win32gui,win32process,psutil
        hwnd=win32gui.GetForegroundWindow();_,pid=win32process.GetWindowThreadProcessId(hwnd)
        exe=psutil.Process(pid).name().casefold()
        if exe not in {x.casefold() for x in executables} or win32gui.IsIconic(hwnd) or not win32gui.IsWindowVisible(hwnd):return None
        l,t,r,b=win32gui.GetClientRect(hwnd)
        rect=list(win32gui.ClientToScreen(hwnd,(l,t))+win32gui.ClientToScreen(hwnd,(r,b)))
        return {'hwnd':hwnd,'pid':pid,'exe':exe,'client_rect_screen':rect}
    except Exception:return None

def own_foreground():
    try:
        import win32gui,win32process
        return win32process.GetWindowThreadProcessId(win32gui.GetForegroundWindow())[1]==os.getpid()
    except Exception:return False

def popup_has_focus(window):
    """Check the native foreground window before transferring a popup's focus."""
    try:
        import win32gui as gui
    except ImportError:
        focused=window.focus_displayof()
        return focused is not None and focused.winfo_toplevel() is window
    child=window.winfo_id()
    return gui.GetForegroundWindow()==(gui.GetParent(child) or child)


def remember_popup_focus(window):
    """Remember focus owned by the popup before its native window is staged."""
    try:
        import win32api as api
        import win32gui as gui
    except ImportError:
        return None
    child=window.winfo_id()
    hwnd=gui.GetParent(child) or child
    return (hwnd,api.GetLastInputInfo(),api.GetCursorPos()) if gui.GetForegroundWindow()==hwnd else None


def restore_popup_focus(window,snapshot):
    if snapshot is None:return
    import win32api as api
    import win32gui as gui
    import win32process
    from pywintypes import error as WindowsError
    origin,last_input,cursor=snapshot
    child=window.winfo_id()
    hwnd=gui.GetParent(child) or child
    current=gui.GetForegroundWindow()
    if current==hwnd:return
    try:
        if current!=origin:
            # A native move can generate mouse messages over the bare desktop without mouse movement.
            bare_desktop=current==gui.GetDesktopWindow() and api.GetCursorPos()==cursor
            if not bare_desktop:
                if api.GetLastInputInfo()!=last_input:return
                if current and win32process.GetWindowThreadProcessId(current)[1]!=os.getpid():return
        gui.SetForegroundWindow(hwnd)
        window.focus_set()
    except WindowsError:
        pass


def focus_game(meta, executables, *, allow_activate=True):
    import win32gui, win32process, psutil
    if not meta:
        raise RuntimeError('먼저 게임 창을 활성화하세요.')
    hwnd = meta['hwnd']
    try:
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        exe = psutil.Process(pid).name().casefold()
        valid = (pid == meta['pid'] and exe == meta['exe'].casefold()
                 and exe in {name.casefold() for name in executables}
                 and win32gui.IsWindowVisible(hwnd) and not win32gui.IsIconic(hwnd))
    except Exception:
        valid = False
    if not valid:
        raise RuntimeError('게임 창을 다시 활성화하세요.')
    if win32gui.GetForegroundWindow() != hwnd:
        if not allow_activate or not own_foreground():
            raise RuntimeError('게임 창을 활성화하세요.')
        try:
            win32gui.SetForegroundWindow(hwnd)
        except Exception as exc:
            raise RuntimeError('게임 창으로 전환할 수 없습니다.') from exc


def return_focus_from_game(window, game_hwnd):
    """Restore the popup after one intentional key send to the game."""
    if not window.winfo_viewable():
        return
    import win32gui as gui
    from pywintypes import error as WindowsError
    if gui.GetForegroundWindow()!=game_hwnd:
        return
    child=window.winfo_id()
    hwnd=gui.GetParent(child) or child
    try:
        gui.SetForegroundWindow(hwnd)
        window.focus_set()
    except WindowsError:
        pass


def reload_game(meta, executables, *, send=send_f10, sleep=time.sleep, allow_activate=True):
    focus_game(meta, executables, allow_activate=allow_activate)
    sleep(RELOAD_SETTLE_SECONDS)
    current = foreground_game(executables)
    if not current or current['hwnd'] != meta['hwnd'] or current['pid'] != meta['pid']:
        raise RuntimeError('게임 포커스 확인 실패 · 게임에서 F10을 눌러 주세요.')
    send()


def game_window(executables,previous=None):
    """Find a visible game client even when our overlay owns keyboard focus."""
    current=foreground_game(executables)
    if current:return current
    try:
        import win32gui,win32process,psutil
        allowed={x.casefold() for x in executables}
        def inspect(hwnd):
            try:
                if not win32gui.IsWindowVisible(hwnd) or win32gui.IsIconic(hwnd):return None
                _,pid=win32process.GetWindowThreadProcessId(hwnd);exe=psutil.Process(pid).name().casefold()
                if exe not in allowed:return None
                l,t,r,b=win32gui.GetClientRect(hwnd)
                if r-l<300 or b-t<200:return None
                return {'hwnd':hwnd,'pid':pid,'exe':exe,'client_rect_screen':list(win32gui.ClientToScreen(hwnd,(l,t))+win32gui.ClientToScreen(hwnd,(r,b)))}
            except Exception:return None
        if previous:
            found=inspect(previous['hwnd'])
            if found and found['pid']==previous['pid']:return found
        found=[]
        def visit(hwnd,_):
            m=inspect(hwnd)
            if m:found.append(m)
            return True
        win32gui.EnumWindows(visit,None)
        return max(found,key=lambda m:(m['client_rect_screen'][2]-m['client_rect_screen'][0])*(m['client_rect_screen'][3]-m['client_rect_screen'][1]),default=None)
    except Exception:return None
