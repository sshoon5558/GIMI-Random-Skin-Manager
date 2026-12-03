"""Clip a stable Windows popup surface without resizing its widget tree per frame."""
import ctypes
import math
from ctypes import wintypes


def eased_geometry(start,target,fraction):
    t=max(0.,min(1.,fraction))
    ease=t*t*t*(10+t*(-15+6*t))
    return tuple(round(a+(b-a)*ease) for a,b in zip(start,target))


def next_frame_delay(now,started,interval_ms):
    step=interval_ms/1000
    due=started+(math.floor(max(0.,now-started)/step)+1)*step
    return max(1,round((due-now)*1000))


class WindowClip:
    @classmethod
    def attach(cls,window):
        try:
            import win32gui
            child=window.winfo_id()
            return cls(win32gui.GetParent(child) or child)
        except (ImportError,AttributeError,OSError):
            return None

    def __init__(self,hwnd):
        self.hwnd=hwnd
        user32=ctypes.WinDLL('user32',use_last_error=True)
        gdi32=ctypes.WinDLL('gdi32',use_last_error=True)
        self.set_region=user32.SetWindowRgn
        self.set_region.argtypes=(wintypes.HWND,wintypes.HANDLE,wintypes.BOOL)
        self.set_region.restype=ctypes.c_int
        self.position=user32.SetWindowPos
        self.position.argtypes=(wintypes.HWND,wintypes.HWND,*([ctypes.c_int]*4),wintypes.UINT)
        self.position.restype=wintypes.BOOL
        self.new_region=gdi32.CreateRectRgn
        self.new_region.argtypes=(ctypes.c_int,)*4
        self.new_region.restype=wintypes.HANDLE
        self.delete_region=gdi32.DeleteObject
        self.delete_region.argtypes=(wintypes.HANDLE,)
        self.delete_region.restype=wintypes.BOOL
        self.dimensions=None
        self.location=None
        self.active=False

    def clip(self,width,height):
        if self.dimensions==(width,height):return True
        region=self.new_region(0,0,width,height)
        if not region:return False
        if not self.set_region(self.hwnd,region,True):
            self.delete_region(region)
            return False
        # Windows owns a region after a successful SetWindowRgn.
        self.dimensions=(width,height)
        self.active=True
        return True

    def frame(self,width,height,x,y):
        if not self.clip(width,height):return False
        if self.location!=(x,y):
            if not self.position(self.hwnd,None,x,y,0,0,0x0215):return False
            self.location=(x,y)
        return True

    def finish(self,geometry):
        if self.active:
            width,height,x,y=geometry
            self.position(self.hwnd,None,x,y,width,height,0x0214)
            self.set_region(self.hwnd,None,True)
            self.active=False
