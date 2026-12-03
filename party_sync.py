"""State for a user-requested, read-only field party refresh."""
from concurrent.futures import CancelledError, Future
from dataclasses import dataclass, field
from threading import Event


WAIT_SECONDS = 10.
CHECK_INTERVAL = .30
RETRY_INTERVAL = .55


@dataclass
class PartySync:
    started: float
    deadline: float
    next_check: float
    retrying: bool = False
    focus_requested: bool = False
    future: Future | None = None
    attempt: dict = field(default_factory=dict)
    last_result: str = ''
    waiting_for: str = '게임 창과 파티 HUD 확인 대기'
    cancelled: Event = field(default_factory=Event)
    stopped: bool = False
    shown: tuple | None = None

    def check_cancel(self):
        if self.cancelled.is_set():
            raise CancelledError()
