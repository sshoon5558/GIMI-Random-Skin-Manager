"""Sobel gradients for translucent portrait comparisons."""
import cv2
import numpy as np


def gradients(gray):
    g=cv2.GaussianBlur(gray.astype(np.float32),(3,3),.65)
    return np.stack([cv2.Sobel(g,cv2.CV_32F,1,0,ksize=3),
                     cv2.Sobel(g,cv2.CV_32F,0,1,ksize=3)],axis=-1)*.5
