"""Production stop policy: no new identity acceptance rules."""
import time

class RecognitionTimeout(RuntimeError):
    pass


def check_deadline(deadline):
    if deadline is not None and time.monotonic() >= deadline:
        raise RecognitionTimeout('인식 시간 제한 초과: 스킨 변경 취소')
