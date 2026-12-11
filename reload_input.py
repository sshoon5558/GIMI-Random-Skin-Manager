"""Windows F10 input, with checked SendInput results and a held key."""
import ctypes as C
import time

VK_F10 = 0x79
FIRST_SWITCH_KEY = 13
LAST_SWITCH_KEY = 24
KEYEVENTF_SCANCODE = 0x0008
KEYEVENTF_KEYUP = 0x0002
INPUT_KEYBOARD = 1
RELOAD_SETTLE_SECONDS = 0.15
HOTKEY_RELOAD_SETTLE_SECONDS = 0.05
RELOAD_HOLD_SECONDS = 0.15
MODIFIER_RELEASE_SECONDS = 10.
PACKAGE_MODIFIERS = frozenset(('Ctrl','Shift','Alt'))
ULONG_PTR = C.c_size_t
DWORD = C.c_uint32
LONG = C.c_int32
WORD = C.c_uint16


class KEYBDINPUT(C.Structure):
    _fields_ = [('wVk', WORD), ('wScan', WORD), ('dwFlags', DWORD),
                ('time', DWORD), ('dwExtraInfo', ULONG_PTR)]


class MOUSEINPUT(C.Structure):
    _fields_ = [('dx', LONG), ('dy', LONG), ('mouseData', DWORD),
                ('dwFlags', DWORD), ('time', DWORD), ('dwExtraInfo', ULONG_PTR)]


class HARDWAREINPUT(C.Structure):
    _fields_ = [('uMsg', DWORD), ('wParamL', WORD), ('wParamH', WORD)]


class INPUTUNION(C.Union):
    _fields_ = [('ki', KEYBDINPUT), ('mi', MOUSEINPUT), ('hi', HARDWAREINPUT)]


class INPUT(C.Structure):
    _anonymous_ = ('value',)
    _fields_ = [('type', DWORD), ('value', INPUTUNION)]


class ReloadDeliveryUncertain(RuntimeError):
    """Key down was submitted; the game may already have reloaded."""


class WindowsKeyboard:
    def __init__(self, vk=VK_F10):
        self.vk = vk
        self.label = 'F'+str(vk-0x6f)
        self.user32 = C.WinDLL('user32', use_last_error=True)
        self.user32.SendInput.argtypes = [C.c_uint32, C.POINTER(INPUT), C.c_int]
        self.user32.SendInput.restype = C.c_uint32
        self.user32.MapVirtualKeyW.argtypes = [C.c_uint32, C.c_uint32]
        self.user32.MapVirtualKeyW.restype = C.c_uint32
        self.user32.GetAsyncKeyState.argtypes = [C.c_int]
        self.user32.GetAsyncKeyState.restype = C.c_int16
        self.scan = self.user32.MapVirtualKeyW(vk, 0) if vk==VK_F10 else 0
        if vk==VK_F10 and not 0 < self.scan <= 0xff:
            raise RuntimeError(f'{self.label} 스캔 코드 조회 실패')

    def blocked_keys(self):
        # Do not synthesize a chord, or release a user's already-held F10.
        keys = ((0x10, 'Shift'), (0x11, 'Ctrl'), (0x12, 'Alt'),
                (0x5b, 'LWin'), (0x5c, 'RWin'), (VK_F10, 'F10'))
        if self.vk != VK_F10:
            keys += ((self.vk, self.label),)
        return [name for vk, name in keys if self.user32.GetAsyncKeyState(vk) & 0x8000]

    def send(self, *, up):
        flags = (KEYEVENTF_SCANCODE if self.scan else 0) | (KEYEVENTF_KEYUP if up else 0)
        event = INPUT(type=INPUT_KEYBOARD)
        event.ki = KEYBDINPUT(0 if self.scan else self.vk, self.scan, flags, 0, 0)
        C.set_last_error(0)
        accepted = self.user32.SendInput(1, C.byref(event), C.sizeof(INPUT))
        if accepted != 1:
            raise RuntimeError(f'{self.label} {"UP" if up else "DOWN"} SendInput 실패 '
                               f'(WinError={C.get_last_error()}; 입력 권한/포커스 확인)')


def send_f10(*, keyboard=None, sleep=time.sleep, hold_seconds=RELOAD_HOLD_SECONDS, on_down=None):
    """Submit one key press. Never resend DOWN; retry UP only on failure."""
    if not 0.05 <= hold_seconds <= 0.5:
        raise ValueError('F10 유지 시간 범위 오류')
    if keyboard is None:
        keyboard = WindowsKeyboard()
    press_key(keyboard, 'F10', sleep, hold_seconds, on_down)


def send_switch_key(slot,*,on_down=None,allow_modifiers=False):
    if isinstance(slot, tuple):
        keyboard = SwitchChord(slot,allow_modifiers=allow_modifiers)
        press_key(keyboard, keyboard.label, time.sleep, RELOAD_HOLD_SECONDS,on_down)
        return
    if not FIRST_SWITCH_KEY <= slot <= LAST_SWITCH_KEY:
        raise ValueError('빠른 전환 키 범위 오류')
    press_key(WindowsKeyboard(0x6f+slot), f'F{slot}', time.sleep, RELOAD_HOLD_SECONDS,on_down)


class SwitchChord(WindowsKeyboard):
    def __init__(self, slots,*,allow_modifiers=False):
        if (not slots or slots[-1] != LAST_SWITCH_KEY
                or tuple(sorted(set(slots))) != slots or slots[0] < FIRST_SWITCH_KEY):
            raise ValueError('패키지 전환 키 범위 오류')
        super().__init__(0x6f + LAST_SWITCH_KEY)
        self.slots = slots
        self.label = '스킨 패키지 전환'
        self.allow_modifiers=allow_modifiers

    def blocked_keys(self):
        modifiers = super().blocked_keys()
        if self.allow_modifiers:modifiers=[key for key in modifiers if key not in PACKAGE_MODIFIERS]
        # A physically held function key can change the address.
        return modifiers + [f'F{slot}' for slot in range(FIRST_SWITCH_KEY, LAST_SWITCH_KEY)
                            if self.user32.GetAsyncKeyState(0x6f + slot) & 0x8000]

    def send_keys(self, slots, *, up):
        events = (INPUT * len(slots))()
        for event, slot in zip(events, slots):
            event.type = INPUT_KEYBOARD
            event.ki = KEYBDINPUT(0x6f + slot, 0, KEYEVENTF_KEYUP if up else 0, 0, 0)
        C.set_last_error(0)
        return self.user32.SendInput(len(events), events, C.sizeof(INPUT))

    def send(self, *, up):
        slots = self.slots[::-1] if up else self.slots
        accepted = self.send_keys(slots, up=up)
        if accepted == len(slots):
            return
        error = C.get_last_error()
        if not up and accepted:
            self.send_keys(slots[:accepted][::-1], up=True)
        raise RuntimeError(f'{self.label} {"UP" if up else "DOWN"} SendInput 실패 (WinError={error})')


def press_key(keyboard, label, sleep, hold_seconds, on_down=None):
    blocked = keyboard.blocked_keys()
    if blocked:
        raise ModifierBlocked(blocked, key=label)
    keyboard.send(up=False)
    # Any problem after successful DOWN is an uncertain delivery, not a
    # definite failed reload. Release even if the foreground window changes.
    try:
        try:
            if on_down is not None:on_down()
            sleep(hold_seconds)
        finally:
            try:
                keyboard.send(up=True)
            except Exception:
                keyboard.send(up=True)
    except Exception as exc:
        raise ReloadDeliveryUncertain(label+' DOWN 전송 후 상태 확인 실패: ' + str(exc)) from exc


class ModifierBlocked(RuntimeError):
    def __init__(self,keys,reason='입력 유지',*,key='F10'):
        self.keys=list(keys)
        self.reason=reason
        super().__init__('스킨 변경 취소: '+', '.join(self.keys)+' 키가 눌려 있음 ('+reason+') · '+key+' 미전송')


def alt_deferrable(keys):
    held = set(keys or ())
    return 'Alt' in held and held <= {'Alt', 'Shift'}


class ModifierGate:
    """Wait for a real release; share one cumulative grace period per request."""
    def __init__(self,keyboard,*,clock=time.monotonic,sleep=time.sleep,limit=MODIFIER_RELEASE_SECONDS):
        self.keyboard=keyboard
        self.clock=clock
        self.sleep=sleep
        self.limit=limit
        self.spent=0.

    def wait(self,check_window,on_wait):
        start=self.clock()
        waited=False
        try:
            while True:
                if not check_window():
                    raise RuntimeError('게임 창 변경 · 준비한 스킨 변경 보류')
                keys=self.keyboard.blocked_keys()
                if not keys:return waited
                waited=True
                on_wait(keys)
                if self.spent+self.clock()-start>=self.limit:
                    raise ModifierBlocked(keys,'키 해제 대기 시간 초과')
                self.sleep(.025)
        finally:
            if waited:self.spent+=self.clock()-start
