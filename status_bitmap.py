"""One opaque bitmap per status popup frame on Windows."""
import ctypes
from functools import lru_cache

from PIL import Image, ImageDraw, ImageFont

from window_surface import Bitmap, Blend, bind, win


TOAST_TITLE_FONT = ('Segoe UI', 10, 'bold')
TOAST_BODY_FONT = ('Segoe UI', 11)
TOAST_PADDING_X = 9
TOAST_TITLE_PADDING_Y = 5
TOAST_BODY_PADDING_Y = 8
TOAST_WRAP = 228


@lru_cache(maxsize=24)
def status_font(size, bold=False):
    names = ('malgunbd.ttf', 'malgun.ttf', 'gulim.ttc', 'segoeuib.ttf', 'DejaVuSans-Bold.ttf') if bold else (
        'malgun.ttf', 'gulim.ttc', 'segoeui.ttf', 'DejaVuSans.ttf')
    for name in names:
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default(size=size)


def status_image(px, colors, message, hint, *, controls=False, active=False, limit, toast_linespaces=None):
    toast = toast_linespaces is not None
    normal = status_font(max(8,px(TOAST_BODY_FONT[1])) if toast else px(11))
    bold = status_font(max(8,px(TOAST_TITLE_FONT[1])) if toast else px(10), True)
    max_width, max_height = limit
    pad = px(TOAST_PADDING_X)
    body_pad = px(TOAST_BODY_PADDING_Y if toast else 6)
    wrap_width = max(1, min(px(TOAST_WRAP if toast else 229), max_width-2*pad))
    lines = []
    for paragraph in hint.split('\n'):
        if not paragraph:
            lines.append('')
            continue
        line = ''
        for word in paragraph.split():
            combined = f'{line} {word}' if line else word
            if normal.getlength(combined) <= wrap_width:
                line = combined
                continue
            if line:
                lines.append(line)
            # Break a long name or path at a glyph boundary if necessary.
            line = ''
            for letter in word:
                if line and normal.getlength(line+letter) > wrap_width:
                    lines.append(line)
                    line = ''
                line += letter
        lines.append(line)
    if toast:
        title_linespace, advance = toast_linespaces
        header = title_linespace+2*px(TOAST_TITLE_PADDING_Y)
    else:
        advance = sum(normal.getmetrics())
        header = 0 if message is None else max(px(22), sum(bold.getmetrics())+px(8))
    button_width = max(px(35), round(normal.getlength('상세'))+px(12)) if controls else 0
    reserved = 2*button_width+px(8) if controls else 0
    title_width = round(bold.getlength(message or ''))+2*pad+reserved if header else 0
    width = min(max_width, max(title_width, round(max(map(normal.getlength, lines)))+2*pad, 1))
    height = min(max_height, header+2*body_pad+advance*len(lines))
    image = Image.new('RGBA', (width, height), colors['panel'])
    draw = ImageDraw.Draw(image)
    buttons = {}
    if header:
        draw.rectangle((0, 0, width-1, header-1), fill=colors['bg'])
        title = message
        while title and bold.getlength(title) > max(0, width-reserved-2*pad):
            title = title[:-1]
        draw.text((pad if toast else px(7), header//2), title, fill=colors['text'], font=bold, anchor='lm')
    if controls:
        for i, (name, label) in enumerate((('cancel', '취소'), ('detail', '상세')), 1):
            right = width-px(3)-(i-1)*(button_width+px(3))
            left = right-button_width
            top, bottom = px(3), header-px(3)
            draw.rectangle((left, top, right-1, bottom-1), fill=colors['tile'])
            draw.text(((left+right)//2, header//2), label, font=normal, anchor='mm',
                      fill=colors['text'] if name=='detail' or active else colors['muted'])
            if name=='detail' or active:
                buttons[name] = (left, top, right, bottom)
    for i, line in enumerate(lines):
        y = header+body_pad+i*advance
        if y>=height:
            break
        draw.text((pad, y), line, fill=colors['text'], font=normal, anchor='lt')
    return image, buttons


class BufferedStatus:
    """Submit exact dimensions and completed BGRA pixels in one Win32 call."""
    @classmethod
    def attach(cls,window,show,hover,cancel):
        try:
            import win32gui
            from pywintypes import error as WinError
            user=ctypes.WinDLL('user32',use_last_error=True)
            metrics=bind(user,'GetSystemMetrics',ctypes.c_int,ctypes.c_int)
        except (ImportError,AttributeError,OSError):
            return None
        staging=metrics(76)+metrics(78)+32,metrics(77)
        window.geometry(f'1x1{staging[0]:+d}{staging[1]:+d}')
        show(window,keep_no_activate=True)
        try:
            return cls(window,win32gui,user,staging,hover,cancel)
        except (OSError, WinError):
            window.withdraw()
            return None

    def __init__(self,window,gui,user,staging,hover,cancel):
        self.window=window
        self.gui=gui
        self.hwnd=gui.GetParent(window.winfo_id()) or window.winfo_id()
        self.style=gui.GetWindowLong(self.hwnd,-20)
        gui.SetWindowLong(self.hwnd,-20,self.style|0x08080000)  # No activation, layered bitmap.
        self.staging=staging
        self.hover=hover
        self.cancel=cancel
        self.image=None
        self.frame=None
        self.buttons={}
        self.pointed=False
        self.pressed=False
        gdi=self.gdi=ctypes.WinDLL('gdi32',use_last_error=True)
        bind(gdi,'CreateCompatibleDC',win.HDC,win.HDC)
        bind(gdi,'CreateDIBSection',win.HBITMAP,win.HDC,ctypes.c_void_p,win.UINT,
             ctypes.POINTER(ctypes.c_void_p),win.HANDLE,win.DWORD)
        bind(gdi,'SelectObject',win.HANDLE,win.HDC,win.HANDLE)
        bind(gdi,'DeleteObject',win.BOOL,win.HANDLE)
        bind(gdi,'DeleteDC',win.BOOL,win.HDC)
        self.update=bind(user,'UpdateLayeredWindow',win.BOOL,win.HWND,win.HDC,
                         ctypes.POINTER(win.POINT),ctypes.POINTER(win.SIZE),win.HDC,
                         ctypes.POINTER(win.POINT),win.DWORD,ctypes.POINTER(Blend),win.DWORD)
        if hover is not None:
            window.bind('<Motion>',lambda event:self.set_hover(self.hit(event,'detail')))
            window.bind('<Leave>',lambda _:self.set_hover(False))
            window.bind('<ButtonPress-1>',self.press)
            window.bind('<ButtonRelease-1>',self.release)

    def hit(self,event,name):
        box=self.buttons.get(name)
        if box is None:
            return False
        left,top,right,bottom=box
        return left<=event.x<right and top<=event.y<bottom

    def set_hover(self,pointed):
        if pointed!=self.pointed:
            self.pointed=pointed
            self.hover(pointed)

    def press(self,event):
        self.pressed=self.hit(event,'cancel')

    def release(self,event):
        pressed=self.pressed
        self.pressed=False
        if pressed and self.hit(event,'cancel'):
            self.cancel()

    def present(self,geometry,show):
        width,height,x,y=geometry
        if not self.window.winfo_viewable():
            sx,sy=self.staging
            self.window.geometry(f'1x1{sx:+d}{sy:+d}')
            show(self.window,keep_no_activate=True)
            self.frame=None
        if self.frame==(self.image,geometry):
            return
        pixels=self.image.crop((0,0,width,height)).tobytes('raw','BGRA')
        bitmap=Bitmap(self.gdi,width,height)
        try:
            ctypes.memmove(bitmap.bits,pixels,len(pixels))
            position,origin=win.POINT(x,y),win.POINT(0,0)
            size=win.SIZE(width,height)
            mix=Blend(0,0,255,1)
            if not self.update(self.hwnd,None,ctypes.byref(position),ctypes.byref(size),bitmap.dc,
                               ctypes.byref(origin),0,ctypes.byref(mix),2):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            bitmap.close()
        self.window._rsm_geometry=geometry
        self.frame=(self.image,geometry)

    def detach(self):
        self.window.withdraw()
        self.gui.SetWindowLong(self.hwnd,-20,self.style)
        for sequence in ('<Motion>','<Leave>','<ButtonPress-1>','<ButtonRelease-1>'):
            self.window.unbind(sequence)
