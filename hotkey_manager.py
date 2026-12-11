
import ctypes
import threading
from collections import deque

from ctypes import wintypes


WM_HOTKEY = 0x0312
WM_QUIT = 0x0012
WM_MOUSEWHEEL = 0x020a
WM_INPUT = 0x00ff
WH_KEYBOARD_LL = 13
WH_MOUSE_LL = 14

VK_F10 = 0x79
VK_F9 = 0x78
VK_F11 = 0x7A
ALT_NAVIGATION_KEYS = {'back': 0x51, 'next': 0x45}
OVERLAY_HOTKEYS = {5:(ALT_NAVIGATION_KEYS['back'],'back'),6:(ALT_NAVIGATION_KEYS['next'],'next'),
                   7:(0xc0,'focus'),8:(0x52,'reload')}
MODIFIED_SKIN_HOTKEYS = {
    10+2*mods+index:(0x4000|mods,vk,scope)
    for mods in range(1,8)
    for index,(vk,scope) in enumerate(((VK_F11,'party'),(VK_F9,'current')))
}

HOTKEY_PARTY = 1
HOTKEY_CURRENT = 2


class KeyboardHookData(ctypes.Structure):
    _fields_=[('vk',wintypes.DWORD),('scan',wintypes.DWORD),('flags',wintypes.DWORD),
              ('time',wintypes.DWORD),('extra',ctypes.c_size_t)]


class MouseHookData(ctypes.Structure):
    _fields_ = [('point',wintypes.POINT),('data',wintypes.DWORD),('flags',wintypes.DWORD),
                ('time',wintypes.DWORD),('extra',ctypes.c_size_t)]


class RawMouseDevice(ctypes.Structure):
    _fields_=[('usage_page',wintypes.USHORT),('usage',wintypes.USHORT),
              ('flags',wintypes.DWORD),('target',wintypes.HWND)]


class RawInputHeader(ctypes.Structure):
    _fields_=[('kind',wintypes.DWORD),('size',wintypes.DWORD),
              ('device',wintypes.HANDLE),('parameter',wintypes.WPARAM)]


class RawMouse(ctypes.Structure):
    _fields_=[('flags',wintypes.USHORT),('buttons',wintypes.ULONG),
              ('raw_buttons',wintypes.ULONG),('dx',wintypes.LONG),('dy',wintypes.LONG),
              ('extra',wintypes.ULONG)]


class RawMouseInput(ctypes.Structure):
    _fields_=[('header',RawInputHeader),('mouse',RawMouse)]


def wheel_routes_to_overlay(route,foreground,x,y):
    if route is None or not foreground:return False
    popup,cards,game=route
    if foreground==game:return True
    return foreground==popup and not any(left<=x<right and top<=y<bottom for left,top,right,bottom in cards)


class HotkeyManager:

    def __init__(self, on_party, on_current, on_error=None, on_overlay=None, on_overlay_wheel=None,
                 on_manual_reload=None,on_field_input=None,on_game_wheel=None):
        self.on_party = on_party
        self.on_current = on_current
        self.on_error = on_error
        self.on_overlay = on_overlay
        self.on_overlay_wheel = on_overlay_wheel
        self.on_game_wheel=on_game_wheel
        self.package_wheel_game=None
        self.on_manual_reload = on_manual_reload
        self.on_field_input = on_field_input
        self.overlay_wheel = None
        self.recent_game_wheels=deque(maxlen=16)

        self.thread_id = None
        self.thread = None
        self.running = False
        self.registered = False

        # Windows API
        self.user32 = ctypes.WinDLL(
            "user32", use_last_error=True
        )

        self.kernel32 = ctypes.WinDLL(
            "kernel32", use_last_error=True
        )

        self.user32.RegisterHotKey.argtypes = [
            wintypes.HWND,
            ctypes.c_int,
            wintypes.UINT,
            wintypes.UINT
        ]
        self.user32.RegisterHotKey.restype = wintypes.BOOL

        self.user32.UnregisterHotKey.argtypes = [
            wintypes.HWND,
            ctypes.c_int
        ]
        self.user32.UnregisterHotKey.restype = wintypes.BOOL

        self.user32.GetMessageW.argtypes = [
            ctypes.POINTER(wintypes.MSG),
            wintypes.HWND,
            wintypes.UINT,
            wintypes.UINT
        ]
        self.user32.GetMessageW.restype = ctypes.c_int

        self.kernel32.GetCurrentThreadId.restype = wintypes.DWORD

        self.user32.PostThreadMessageW.argtypes = [
            wintypes.DWORD,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM
        ]
        self.user32.PostThreadMessageW.restype = wintypes.BOOL

    def start(self):
        if self.running:
            return

        self.running = True

        self.thread = threading.Thread(
            target=self._listener,
            daemon=True
        )

        self.thread.start()

    def install_overlay_wheel(self):
        """Route the vertical wheel while Party is visible and the popup or game owns focus."""
        user=self.user32
        result=ctypes.c_ssize_t
        callback_type=ctypes.WINFUNCTYPE(result,ctypes.c_int,wintypes.WPARAM,wintypes.LPARAM)
        user.SetWindowsHookExW.argtypes=[ctypes.c_int,callback_type,wintypes.HINSTANCE,wintypes.DWORD]
        user.SetWindowsHookExW.restype=wintypes.HANDLE
        user.CallNextHookEx.argtypes=[wintypes.HANDLE,ctypes.c_int,wintypes.WPARAM,wintypes.LPARAM]
        user.CallNextHookEx.restype=result
        user.UnhookWindowsHookEx.argtypes=[wintypes.HANDLE]
        user.UnhookWindowsHookEx.restype=wintypes.BOOL
        user.GetForegroundWindow.argtypes=[]
        user.GetForegroundWindow.restype=wintypes.HWND
        @callback_type
        def wheel(code,message,data):
            route=self.overlay_wheel
            game=self.package_wheel_game
            if code==0 and message==WM_MOUSEWHEEL and (route is not None or game is not None):
                event=ctypes.cast(data,ctypes.POINTER(MouseHookData)).contents
                foreground=user.GetForegroundWindow()
                if wheel_routes_to_overlay(route,foreground,event.point.x,event.point.y):
                    delta=ctypes.c_short(event.data>>16).value
                    if delta:
                        if foreground==route[0]:
                            self.on_overlay_wheel(delta,foreground)
                            return 1
                        self.emit_game_wheel(delta,foreground,event.time,'legacy')
                elif game is not None and foreground==game:
                    delta=ctypes.c_short(event.data>>16).value
                    if delta:self.emit_game_wheel(delta,foreground,event.time,'legacy',package_only=True)
            return user.CallNextHookEx(None,code,message,data)

        return user.SetWindowsHookExW(WH_MOUSE_LL,wheel,None,0),wheel

    def observe_f10(self):
        user=self.user32
        result=ctypes.c_ssize_t
        hook_type=ctypes.WINFUNCTYPE(result,ctypes.c_int,wintypes.WPARAM,wintypes.LPARAM)
        user.SetWindowsHookExW.argtypes=[ctypes.c_int,hook_type,wintypes.HINSTANCE,wintypes.DWORD]
        user.SetWindowsHookExW.restype=wintypes.HANDLE
        user.CallNextHookEx.argtypes=[wintypes.HANDLE,ctypes.c_int,wintypes.WPARAM,wintypes.LPARAM]
        user.CallNextHookEx.restype=result
        user.UnhookWindowsHookEx.argtypes=[wintypes.HANDLE]
        user.UnhookWindowsHookEx.restype=wintypes.BOOL
        user.GetForegroundWindow.restype=wintypes.HWND
        user.GetAsyncKeyState.argtypes=[ctypes.c_int]
        user.GetAsyncKeyState.restype=ctypes.c_short
        down=False
        digits=set()

        @hook_type
        def watch(code,message,data):
            nonlocal down
            if code==0:
                event=ctypes.cast(data,ctypes.POINTER(KeyboardHookData)).contents
                if self.on_field_input and 0x31<=event.vk<=0x34 and not event.flags&0x10:
                    if event.flags&0x80:digits.discard(event.vk)
                    elif event.vk not in digits:
                        digits.add(event.vk)
                        self.on_field_input(event.vk-0x30,user.GetForegroundWindow())
                if self.on_manual_reload and event.vk==VK_F10 and not event.flags&0x10:
                    if event.flags&0x80:down=False
                    elif not down:
                        down=True
                        if not any(user.GetAsyncKeyState(key)&0x8000 for key in (0x10,0x11,0x12,0x5b,0x5c)):
                            self.on_manual_reload(user.GetForegroundWindow())
            return user.CallNextHookEx(None,code,message,data)

        return user.SetWindowsHookExW(WH_KEYBOARD_LL,watch,None,0),watch

    def register_raw_wheel(self):
        """Receive hardware wheel messages even when the game processes its own mouse input."""
        import win32gui as gui
        from pywintypes import error as WindowsError
        try:
            window=gui.CreateWindowEx(0,'Static','RSM mouse input',0,0,0,0,0,0,0,0,None)
        except WindowsError:
            return None
        user=self.user32
        user.RegisterRawInputDevices.argtypes=[ctypes.POINTER(RawMouseDevice),wintypes.UINT,wintypes.UINT]
        user.RegisterRawInputDevices.restype=wintypes.BOOL
        user.GetRawInputData.argtypes=[wintypes.HANDLE,wintypes.UINT,ctypes.c_void_p,
                                       ctypes.POINTER(wintypes.UINT),wintypes.UINT]
        user.GetRawInputData.restype=wintypes.UINT
        user.GetForegroundWindow.argtypes=[]
        user.GetForegroundWindow.restype=wintypes.HWND
        device=RawMouseDevice(1,2,0x100,window)  # RIDEV_INPUTSINK
        if not user.RegisterRawInputDevices(ctypes.byref(device),1,ctypes.sizeof(device)):
            gui.DestroyWindow(window)
            return None
        return window

    def emit_game_wheel(self,delta,foreground,ticks,source,*,package_only=False):
        # A physical detent may arrive through both Windows APIs. Match only across sources.
        for index,(value,window,at,origin) in enumerate(self.recent_game_wheels):
            nearby=min((ticks-at)&0xffffffff,(at-ticks)&0xffffffff)<=16
            if origin!=source and window==foreground and value==delta and nearby:
                del self.recent_game_wheels[index]
                return
        self.recent_game_wheels.append((delta,foreground,ticks,source))
        callback=self.on_game_wheel if package_only else self.on_overlay_wheel
        if callback:callback(delta,foreground)

    def receive_raw_wheel(self,handle,ticks):
        route=self.overlay_wheel
        foreground=self.user32.GetForegroundWindow()
        routed=route is not None and foreground==route[2]
        package_only=not routed and foreground and foreground==self.package_wheel_game
        if not (routed or package_only):return
        event=RawMouseInput()
        size=wintypes.UINT(ctypes.sizeof(event))
        read=self.user32.GetRawInputData(handle,0x10000003,ctypes.byref(event),
                                         ctypes.byref(size),ctypes.sizeof(RawInputHeader))  # RID_INPUT
        if read==ctypes.sizeof(event) and event.header.kind==0 and event.mouse.buttons&0x0400:
            delta=ctypes.c_short(event.mouse.buttons>>16).value
            if delta:self.emit_game_wheel(delta,foreground,ticks,'raw',package_only=bool(package_only))

    def unregister_raw_wheel(self,window):
        import win32gui
        device=RawMouseDevice(1,2,1,None)  # RIDEV_REMOVE
        self.user32.RegisterRawInputDevices(ctypes.byref(device),1,ctypes.sizeof(device))
        win32gui.DestroyWindow(window)

    def _listener(self):
        self.thread_id=self.kernel32.GetCurrentThreadId()
        bindings={}
        missing=[]

        def register(ident,flags,vk,callback,label):
            if self.user32.RegisterHotKey(None,ident,flags,vk):bindings[ident]=callback
            else:missing.append(label)

        register(HOTKEY_PARTY,0x4000,VK_F11,self.on_party,'F11')
        register(HOTKEY_CURRENT,0x4000,VK_F9,self.on_current,'F9')
        for ident,(flags,vk,scope) in MODIFIED_SKIN_HOTKEYS.items():
            chord='+'.join(name for mask,name in ((1,'Alt'),(2,'Ctrl'),(4,'Shift')) if flags&mask)
            if scope=='party':register(ident,flags,vk,self.on_party,chord+'+F11')
            else:register(ident,flags,vk,self.on_current,chord+'+F9')
        if self.on_overlay:
            for ident,(vk,action) in OVERLAY_HOTKEYS.items():
                register(ident,0x4001,vk,lambda name=action:self.on_overlay(name),'Alt+'+chr(vk))
        self.registered=bool(bindings)
        raw_window=None
        wheel_hook=None
        reload_hook=None
        try:
            if self.on_overlay_wheel:
                raw_window=self.register_raw_wheel()
                wheel_hook=self.install_overlay_wheel()
                if not raw_window and not wheel_hook[0]:missing.append('RSM 마우스 휠')
            if getattr(self,'on_manual_reload',None) or getattr(self,'on_field_input',None):
                reload_hook=self.observe_f10()
                if not reload_hook[0]:missing.append('숫자키·수동 F10 감지')
            if self.on_error:
                self.on_error('입력 등록 실패 · '+', '.join(missing) if missing else '핫키 및 마우스 입력 준비 완료')
            self.dispatch_messages(bindings,raw_window)
        finally:
            if reload_hook and reload_hook[0]:self.user32.UnhookWindowsHookEx(reload_hook[0])
            if wheel_hook and wheel_hook[0]:self.user32.UnhookWindowsHookEx(wheel_hook[0])
            if raw_window:self.unregister_raw_wheel(raw_window)
            for ident in bindings:self.user32.UnregisterHotKey(None,ident)
            self.registered=False
            self.running=False

    def dispatch_messages(self,bindings,raw_window):
        msg=wintypes.MSG()
        self.user32.DispatchMessageW.argtypes=[ctypes.POINTER(wintypes.MSG)]
        self.user32.DispatchMessageW.restype=ctypes.c_ssize_t
        while self.running and self.user32.GetMessageW(ctypes.byref(msg),None,0,0)>0:
            if msg.message==WM_HOTKEY:
                callback=bindings.get(msg.wParam)
                if callback is not None:callback()
            elif msg.message==WM_INPUT and msg.hWnd==raw_window:
                self.receive_raw_wheel(msg.lParam,msg.time)
                self.user32.DispatchMessageW(ctypes.byref(msg))

    def stop(self):

        self.running = False

        if self.thread_id:
            self.user32.PostThreadMessageW(
                self.thread_id,
                WM_QUIT,
                0,
                0
            )

        if self.thread and self.thread.is_alive():
            self.thread.join(timeout=2)
