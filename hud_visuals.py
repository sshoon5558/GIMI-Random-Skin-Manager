"""Image references for real-time character matching on translucent HUDs."""
from dataclasses import dataclass
from functools import cached_property

import cv2
import numpy as np

from ocr_gradient import gradients
from ocr_shadow import slot_crops


@dataclass(frozen=True)
class SlotVisual:
    portrait: np.ndarray
    mask: np.ndarray

    @property
    def raw(self):
        return self.portrait, self.mask

    @cached_property
    def word_shape(self):
        ys, xs = np.nonzero(self.mask)
        if len(xs) < 18:
            return None
        cropped = self.mask[ys.min():ys.max()+1, xs.min():xs.max()+1]
        height, width = cropped.shape
        if min(width, height) < 3:
            return None
        shape = cv2.resize(cropped.astype(np.uint8), (128, 40),
                           interpolation=cv2.INTER_NEAREST).astype(bool)
        return shape, width/height

    @cached_property
    def edge_tiles(self):
        gray = cv2.cvtColor(self.portrait, cv2.COLOR_BGR2GRAY)
        # Suppress the icon boundary and normalize each interior tile. Local
        # changes in alpha and background then affect fewer tiles at once.
        edges = gradients(gray)[7:61, 7:73].reshape(3, 18, 3, 22, 2)
        tiles = edges.transpose(0, 2, 1, 3, 4).reshape(9, -1)
        norms = np.linalg.norm(tiles, axis=1)
        return tiles/np.maximum(norms[:, None], 1.), norms


def slot_visual(image, slot, active, mask_fn):
    crops = slot_crops(image, slot, active)
    if crops is None:
        return None
    portrait, name = crops
    if float(np.std(cv2.cvtColor(portrait, cv2.COLOR_BGR2GRAY))) < 5.:
        return None
    mask = mask_fn(name) > 0
    if mask.sum() < 18 or float(mask.mean()) > .65:
        return None
    return SlotVisual(portrait.copy(), mask)


def word_overlap(first, second, *, check_aspect=False):
    a, b = first.word_shape, second.word_shape
    if a is None or b is None:
        return 0.
    if check_aspect and not .8 <= a[1]/b[1] <= 1.25:
        return 0.
    union = np.count_nonzero(a[0] | b[0])
    return np.count_nonzero(a[0] & b[0])/union if union else 0.


def translucent_match(first, second):
    # Require corroboration from name shape and portrait edges. Similarity
    # thresholds are initial engineering values, not calibrated probabilities.
    if word_overlap(first, second, check_aspect=True) < .80:
        return False
    reference, norms_a = first.edge_tiles
    current, norms_b = second.edge_tiles
    cosine = np.sum(reference*current, axis=1)
    usable = (norms_a >= 45.) & (norms_b >= 45.)
    return bool(np.count_nonzero(usable & (cosine >= .87)) >= 7
                and np.median(cosine[usable]) >= .91)
