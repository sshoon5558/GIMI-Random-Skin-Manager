"""Read an active Windows IME composition without committing the Entry."""

import ctypes
import sys
from ctypes import wintypes


if sys.platform == 'win32':
    get_focus = ctypes.windll.user32.GetFocus
    get_focus.restype = wintypes.HWND
    imm = ctypes.windll.imm32
    imm.ImmGetContext.argtypes = [wintypes.HWND]
    imm.ImmGetContext.restype = wintypes.HANDLE
    imm.ImmGetCompositionStringW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
    ]
    imm.ImmGetCompositionStringW.restype = wintypes.LONG
    imm.ImmReleaseContext.argtypes = [wintypes.HWND, wintypes.HANDLE]


def composition_text():
    if sys.platform != 'win32':
        return ''
    hwnd = get_focus()
    context = imm.ImmGetContext(hwnd) if hwnd else None
    if not context:
        return ''
    try:
        composition_flag = 0x0008  # GCS_COMPSTR
        size = imm.ImmGetCompositionStringW(context, composition_flag, None, 0)
        if size <= 0:
            return ''
        buffer = ctypes.create_string_buffer(size)
        length = imm.ImmGetCompositionStringW(context, composition_flag, buffer, size)
        return buffer.raw[:length].decode('utf-16-le', errors='ignore') if length > 0 else ''
    finally:
        imm.ImmReleaseContext(hwnd, context)


def composed_query(committed, composition, first, last):
    return committed[:first] + composition + committed[last:] if composition else committed
