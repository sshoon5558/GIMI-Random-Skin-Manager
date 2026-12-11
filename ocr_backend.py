"""Game-client capture and local RapidOCR setup."""
import ctypes
from contextlib import contextmanager, nullcontext
from functools import partial


def set_capture_dpi():
    # Call before importing screen/window libraries on Windows.
    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except (AttributeError, OSError):
        pass


@contextmanager
def reuse_party_capture():
    set_capture_dpi()
    import mss
    with mss.mss() as screen:
        yield partial(capture_party,screen=screen)


def capture_party(roi, executables, *, screen=None):
    if screen is None:set_capture_dpi()
    import cv2
    import mss
    import numpy as np
    import psutil
    import win32gui
    import win32process

    def get_window():
        hwnd = win32gui.GetForegroundWindow()
        if not hwnd or win32gui.IsIconic(hwnd) or not win32gui.IsWindowVisible(hwnd):
            raise RuntimeError('활성 게임 창이 없습니다.')
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        exe = psutil.Process(pid).name()
        if exe.casefold() not in {x.casefold() for x in executables}:
            raise RuntimeError(f'현재 활성 창은 원신이 아닙니다: {exe}')
        l, t, r, b = win32gui.GetClientRect(hwnd)
        x1, y1 = win32gui.ClientToScreen(hwnd, (l, t))
        x2, y2 = win32gui.ClientToScreen(hwnd, (r, b))
        if x2 <= x1 or y2 <= y1:
            raise RuntimeError('게임 창 크기가 잘못되었습니다.')
        return hwnd, pid, exe, (x1, y1, x2, y2)

    before = get_window()
    x1, y1, x2, y2 = before[3]
    w, h = x2 - x1, y2 - y1
    if callable(roi):roi=roi((w,h))
    l, t, r, b = roi
    if not (0 <= l < r <= 1 and 0 <= t < b <= 1):
        raise ValueError('캡처 영역은 게임 창 안에 있어야 합니다.')
    a, c = round(w*l), round(w*r)
    d, e = round(h*t), round(h*b)
    region = dict(left=x1+a, top=y1+d, width=c-a, height=e-d)
    if min(region['width'], region['height']) < 2:
        raise RuntimeError('캡처 영역이 너무 작습니다.')
    if region['width']*region['height'] > 24_000_000:
        raise ValueError('게임 캡처의 최대 픽셀 수를 초과했습니다.')
    with (mss.mss() if screen is None else nullcontext(screen)) as sct:
        desktop = sct.monitors[0]
        if (region['left'] < desktop['left'] or region['top'] < desktop['top']
            or region['left']+region['width'] > desktop['left']+desktop['width']
            or region['top']+region['height'] > desktop['top']+desktop['height']):
            raise RuntimeError('캡처 영역이 가상 데스크톱 밖에 있습니다.')
        if get_window() != before:
            raise RuntimeError('캡처 직전 게임 창이 변경되었습니다.')
        pixels = np.asarray(sct.grab(region))
    if get_window() != before:
        raise RuntimeError('캡처 중 게임 창이 변경되었습니다.')
    image = cv2.cvtColor(pixels, cv2.COLOR_BGRA2BGR)
    return image, {'exe': before[2], 'hwnd': int(before[0]), 'pid': int(before[1]),
                   'client_rect_screen': list(before[3]), 'client_size': [w,h],
                   'roi': list(roi), 'roi_origin_client': [a,d],
                   'roi_size': [c-a,e-d]}


def read_image(path):
    import cv2
    import numpy as np
    from PIL import Image
    if path.stat().st_size > 4*1024**2:
        raise ValueError(f'OCR 템플릿 파일이 너무 큽니다: {path.name}')
    with Image.open(path) as image:
        if image.format != 'PNG' or image.width*image.height > 1024**2:
            raise ValueError(f'OCR 템플릿 형식 또는 크기 오류: {path.name}')
        return cv2.cvtColor(np.asarray(image.convert('RGB')), cv2.COLOR_RGB2BGR)


def make_engine():
    from rapidocr import RapidOCR, LangRec, ModelType, OCRVersion, EngineType
    from release_models import frozen_model_params
    return RapidOCR(params={
        'Global.use_cls': False,  # HUD text is upright; all inference calls already disable Cls.
        'Rec.lang_type': LangRec.KOREAN,
        'Rec.ocr_version': OCRVersion.PPOCRV4,
        'Rec.model_type': ModelType.MOBILE,
        'Rec.engine_type': EngineType.ONNXRUNTIME,
        **frozen_model_params(),
    })
