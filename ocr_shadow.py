"""Portrait and name-mask measurements for current HUD slots."""
import cv2
import numpy as np


def slot_crops(image, slot, active):
    # Active portraits shift slightly left relative to the calibrated number.
    x,y,_,_=slot['number']
    left = x - (160 if active else 150)
    top = y - 24
    portrait = image[top:top+68,left:left+80]
    x,y,w,h = slot['name_active' if active else 'name']
    name = image[y:y+h,x:x+w]
    if min(left,top,x,y)<0 or portrait.shape != (68,80,3) or name.shape != (h,w,3):
        return None
    return portrait, name


def scores(a,b):
    if a is None or b is None or a[0].shape != b[0].shape or a[1].shape != b[1].shape:
        return None
    p = float(cv2.matchTemplate(a[0], b[0], cv2.TM_CCOEFF_NORMED)[0,0])
    union = np.count_nonzero(a[1] | b[1])
    if not union or not np.isfinite(p):
        return None
    return {'portrait': max(-1.,min(1.,p)), 'mask_iou': float(np.count_nonzero(a[1] & b[1])/union)}
