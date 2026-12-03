"""Per-request cancellation and time limits around native OCR calls."""
from ocr_release_policy import check_deadline


class OCRRuntime:
    def __init__(self, engine):
        self.engine=engine
        self.deadline=None
        self.cancel_check=None

    def __call__(self, image, **kwargs):
        if self.cancel_check:self.cancel_check()
        check_deadline(self.deadline)
        result=self.engine(image, **kwargs)
        if self.cancel_check:self.cancel_check()
        check_deadline(self.deadline)
        return result
