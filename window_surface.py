"""Present fully drawn Tk scenes without exposing native widget paint events."""
import ctypes
import struct
from ctypes import wintypes as win

from PIL import Image, ImageChops, ImageColor


class Blend(ctypes.Structure):
    _fields_ = [('operation', ctypes.c_ubyte), ('flags', ctypes.c_ubyte),
                ('opacity', ctypes.c_ubyte), ('alpha_format', ctypes.c_ubyte)]


def bind(dll, name, result, *arguments):
    function = getattr(dll, name)
    function.restype = result
    function.argtypes = arguments
    return function


class LiveStageSwap:
    """Move already laid out live windows in a single native position transaction."""
    @classmethod
    def attach(cls, window):
        try:
            import win32gui
            return cls(win32gui, window)
        except (AttributeError, ImportError, OSError):
            return None

    def __init__(self, gui, window):
        self.gui = gui
        self.outgoing = window
        self.cover = None
        user = ctypes.WinDLL('user32', use_last_error=True)
        metrics = bind(user, 'GetSystemMetrics', ctypes.c_int, ctypes.c_int)
        self.staging = (metrics(76) + metrics(78) + 32, metrics(77))
        self.begin = bind(user, 'BeginDeferWindowPos', win.HANDLE, ctypes.c_int)
        self.defer = bind(user, 'DeferWindowPos', win.HANDLE, win.HANDLE, win.HWND,
                          win.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, win.UINT)
        self.end = bind(user, 'EndDeferWindowPos', win.BOOL, win.HANDLE)

    def hwnd(self, window):
        child = window.winfo_id()
        return self.gui.GetParent(child) or child

    def present(self, incoming, target, *, covered=False):
        # Preserve both fully painted backings. Neither move resizes or activates a window.
        flags = 0x021d
        windows = ((self.hwnd(incoming), target[2:]), (self.hwnd(self.outgoing), self.staging))
        batch = self.begin(2)
        for hwnd, position in reversed(windows) if covered else windows:
            if not batch:return False
            batch = self.defer(batch, hwnd, None, *position, 0, 0, flags)
        return bool(batch and self.end(batch))


class Bitmap:
    def __init__(self, gdi, width, height):
        self.bits = ctypes.c_void_p()
        self.dc = self.bitmap = self.previous = None
        self.gdi = gdi
        info = struct.pack('<IiiHHIIiiII', 40, width, -height, 1, 32, 0, 0, 0, 0, 0, 0)
        try:
            self.dc = gdi.CreateCompatibleDC(None)
            if self.dc:
                self.bitmap = gdi.CreateDIBSection(self.dc, info, 0, ctypes.byref(self.bits), None, 0)
                if self.bitmap:
                    self.previous = gdi.SelectObject(self.dc, self.bitmap)
            if not self.previous or self.previous == ctypes.c_void_p(-1).value:
                self.previous = None
                raise OSError('Could not allocate the popup bitmap')
        except BaseException:
            self.close()
            raise

    def close(self):
        previous,bitmap,dc=self.previous,self.bitmap,self.dc
        self.previous = self.bitmap = self.dc = None
        try:
            if previous:self.gdi.SelectObject(dc,previous)
        finally:
            try:
                if bitmap:self.gdi.DeleteObject(bitmap)
            finally:
                if dc:self.gdi.DeleteDC(dc)


class WindowSurface:
    window_class = None

    @classmethod
    def attach(cls, window, extent):
        try:
            import win32gui
            from pywintypes import error as WinError
        except ImportError:
            return None
        try:
            child = window.winfo_id()
            if cls.window_class is None:
                window_class = win32gui.WNDCLASS()
                window_class.lpszClassName = 'RSMStageSurface'
                window_class.lpfnWndProc = {0x000f: cls.ignore_paint, 0x0014: cls.ignore_erase}
                cls.window_class = win32gui.RegisterClass(window_class)
            return cls(win32gui.GetParent(child) or child, extent)
        except (AttributeError, OSError, WinError):
            return None

    @staticmethod
    def ignore_paint(hwnd, *_):
        import win32gui
        _, paint = win32gui.BeginPaint(hwnd)
        win32gui.EndPaint(hwnd, paint)
        return 0

    @staticmethod
    def ignore_erase(*_):
        return 1

    def __init__(self, owner, extent):
        self.owner = owner
        self.extent = extent
        user = ctypes.WinDLL('user32', use_last_error=True)
        gdi = self.gdi = ctypes.WinDLL('gdi32', use_last_error=True)
        bind(gdi, 'CreateCompatibleDC', win.HDC, win.HDC)
        bind(gdi, 'CreateDIBSection', win.HBITMAP, win.HDC, ctypes.c_void_p,
             win.UINT, ctypes.POINTER(ctypes.c_void_p), win.HANDLE, win.DWORD)
        bind(gdi, 'SelectObject', win.HANDLE, win.HDC, win.HANDLE)
        bind(gdi, 'DeleteObject', win.BOOL, win.HANDLE)
        bind(gdi, 'DeleteDC', win.BOOL, win.HDC)
        self.get_dc = bind(user, 'GetWindowDC', win.HDC, win.HWND)
        self.release_dc = bind(user, 'ReleaseDC', ctypes.c_int, win.HWND, win.HDC)
        self.bounds = bind(user, 'GetWindowRect', win.BOOL, win.HWND, ctypes.POINTER(win.RECT))
        self.blit = bind(gdi, 'BitBlt', win.BOOL, win.HDC, ctypes.c_int, ctypes.c_int,
                         ctypes.c_int, ctypes.c_int, win.HDC, ctypes.c_int, ctypes.c_int, win.DWORD)
        self.flush = bind(gdi, 'GdiFlush', win.BOOL)
        dwm = ctypes.WinDLL('dwmapi')
        self.sync = bind(dwm, 'DwmFlush', ctypes.c_long)
        metrics = bind(user, 'GetSystemMetrics', ctypes.c_int, ctypes.c_int)
        self.staging_position = (metrics(76) + metrics(78) + 32, metrics(77))
        self.update = bind(user, 'UpdateLayeredWindow', win.BOOL, win.HWND, win.HDC,
                           ctypes.POINTER(win.POINT), ctypes.POINTER(win.SIZE), win.HDC,
                           ctypes.POINTER(win.POINT), win.DWORD, ctypes.POINTER(Blend), win.DWORD)
        self.show = bind(user, 'ShowWindow', win.BOOL, win.HWND, ctypes.c_int)
        self.destroy = bind(user, 'DestroyWindow', win.BOOL, win.HWND)
        self.move = bind(user, 'SetWindowPos', win.BOOL, win.HWND, win.HWND,
                         ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, win.UINT)
        create = bind(user, 'CreateWindowExW', win.HWND, win.DWORD, win.LPCWSTR, win.LPCWSTR,
                      win.DWORD, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                      win.HWND, win.HMENU, win.HINSTANCE, ctypes.c_void_p)
        # Layered, topmost and click-through. The presenter never takes keyboard focus.
        self.canvas = Image.new('RGBA', extent[:2])
        self.buffer = Bitmap(self.gdi, *extent[:2])
        self.hwnd = create(0x080800a8, 'RSMStageSurface', 'RSM', 0x80000000,
                           *self.staging_position, *extent[:2], owner, None, None, None)
        if not self.hwnd:
            self.buffer.close()
            raise ctypes.WinError(ctypes.get_last_error())
        self.show(self.hwnd, 4)
        self.previous_frame = None

    def move_owner(self, x, y):
        # The live window is already drawn at its final size. Preserve its backing pixels.
        return bool(self.move(self.owner, None, x, y, 0, 0, 0x021d))

    def keep_above_owner(self):
        self.move(self.hwnd, win.HWND(-1), 0, 0, 0, 0, 0x0213)

    def capture(self, width, height, backdrop, header):
        rect = win.RECT()
        if (not self.bounds(self.owner, ctypes.byref(rect))
                or (rect.right - rect.left, rect.bottom - rect.top) != (width, height)):
            raise OSError('The popup layout is not ready to capture')
        bitmap = Bitmap(self.gdi, width, height)
        source = None
        try:
            source = self.get_dc(self.owner)
            if not source or not self.blit(bitmap.dc, 0, 0, width, height, source, 0, 0, 0x00cc0020):
                raise OSError('Could not capture the popup surface')
            self.flush()
            raw = ctypes.string_at(bitmap.bits, width * height * 4)
            image = Image.frombytes('RGB', (width, height), raw, 'raw', 'BGRX')
        finally:
            try:
                if source:self.release_dc(self.owner,source)
            finally:bitmap.close()
        if header is not None and image.getpixel((0, 0)) != ImageColor.getrgb(header):
            raise OSError('The popup surface did not contain a completed title bar')
        if backdrop is None:
            return image.convert('RGBA')
        difference = ImageChops.difference(image, Image.new('RGB', image.size, backdrop))
        red, green, blue = difference.split()
        mask = ImageChops.lighter(ImageChops.lighter(red, green), blue).point([0] + [255] * 255)
        result = Image.new('RGBA', image.size)
        result.paste(image, mask=mask)
        result.putalpha(mask)
        return result

    def present(self, image, geometry, opacity, *, staging=False):
        width, height, x, y = geometry
        full_width, full_height, left, top = self.extent
        x, y = x-left, y-top
        if not (0<=x<=full_width-width and 0<=y<=full_height-height):
            raise OSError('The stage does not fit in the popup surface')
        if self.previous_frame is not None:
            self.canvas.paste(0,self.previous_frame)
        self.canvas.paste(image,(x,y))
        self.previous_frame = (x,y,x+width,y+height)
        pixels = self.canvas.tobytes('raw','BGRA')
        ctypes.memmove(self.buffer.bits, pixels, len(pixels))
        position = win.POINT(*(self.staging_position if staging else (left,top)))
        size = win.SIZE(full_width, full_height)
        origin = win.POINT(0, 0)
        blend = Blend(0, 0, round(opacity * 255), 1)
        if not self.update(self.hwnd, None, ctypes.byref(position), ctypes.byref(size), self.buffer.dc,
                           ctypes.byref(origin), 0, ctypes.byref(blend), 2):
            raise ctypes.WinError(ctypes.get_last_error())

    def close(self):
        if self.hwnd:
            self.destroy(self.hwnd)
            self.hwnd = None
        if self.buffer is not None:
            self.buffer.close()
            self.buffer = None
        self.canvas.close()


class StageImage:
    def __init__(self, image, header_height, controls_width, navigation_width, footer_height, background,
                 *, controls_left=None, title_width=None, navigation_left=0, scroll_tracks=()):
        self.image = image
        self.header_height = header_height
        self.footer_height = footer_height
        self.background = background
        self.scroll_tracks = scroll_tracks
        width = image.width
        left = max(0, width-controls_width if controls_left is None else controls_left)
        right = min(width, left+controls_width)
        self.controls = image.crop((left, 0, right, header_height))
        nav_end = min(self.controls.width, navigation_left+navigation_width)
        if 0<=navigation_left<nav_end:
            self.controls.paste(background, (navigation_left, 0, nav_end, header_height))
        title_end = left if title_width is None else max(0,min(left,title_width))
        self.title = image.crop((0, 0, title_end, header_height))

    def matches(self, image):
        # Allow small live changes such as a hover label while requiring the body to be painted.
        if image.size != self.image.size:return False
        size = (64, 40)
        target = self.image.resize(size)
        current = image.resize(size)
        red,green,blue,alpha = ImageChops.difference(target,current).split()
        if sum(alpha.histogram()[40:])>8:return False
        rgb = ImageChops.lighter(ImageChops.lighter(red,green),blue)
        if sum(rgb.histogram()[26:])>22:return False
        # A thin scrollbar can disappear without changing enough of the reduced image.
        for track in self.scroll_tracks:
            red,green,blue,alpha=ImageChops.difference(self.image.crop(track),image.crop(track)).split()
            worst=ImageChops.lighter(ImageChops.lighter(red,green),ImageChops.lighter(blue,alpha))
            if sum(worst.histogram()[30:])>2*(track[2]-track[0]):return False
        return True

    def title_bar(self, height):
        image = self.image.crop((0, 0, self.image.width, height))
        return StageImage(image, height, 0, 0, 0, self.background)

    def crop(self, width, height, *, keep_navigation=False):
        width = min(width, self.image.width)
        height = min(height, self.image.height)
        picture = self.image.crop((0, 0, width, height))
        header = min(picture.height, self.header_height)
        if not keep_navigation or width!=self.image.width:
            controls_x = max(0, picture.width - self.controls.width)
            picture.paste(self.background, (0, 0, picture.width, header))
            title_width = min(self.title.width,controls_x)
            if title_width:
                picture.paste(self.title.crop((0,0,title_width,header)),(0,0))
            controls_width = min(picture.width,self.controls.width)
            if controls_width:
                picture.paste(self.controls.crop((self.controls.width-controls_width,0,self.controls.width,header)),
                              (controls_x,0))
        footer_height = min(self.footer_height,height-header)
        if footer_height and picture.height < self.image.height:
            left = max(0, self.image.width - picture.width)
            footer = self.image.crop((left, self.image.height-footer_height,
                                      self.image.width, self.image.height))
            picture.paste(footer, (0,picture.height-footer_height))
        return picture
