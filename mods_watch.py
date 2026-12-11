"""Coalesce external Mods changes without polling the directory tree."""
from pathlib import Path
from threading import Lock
from time import monotonic

from skin_database import original_name
from fast_switch import MANIFEST


ASSET_SUFFIXES = {'.ini', '.png', '.jpg', '.jpeg', '.webp', '.bmp', '.dds'}
QUIET_SECONDS = .25


def catalog_event(root, event):
    if event.event_type not in ('created', 'deleted', 'moved', 'modified'):
        return False
    if event.is_directory and event.event_type == 'modified':
        return False
    paths = []
    for name in (event.src_path, getattr(event, 'dest_path', '')):
        if not name:
            continue
        try:
            path = Path(name).relative_to(root)
        except ValueError:
            continue
        if not path.parts:
            continue
        if any(part!=MANIFEST and part.casefold().startswith(('.rsm-', 'disabled .rsm-', '__gimi_temp_', '__gimi_rollback_'))
               for part in path.parts):
            return False
        paths.append(path)
    if len(paths) == 2:
        source, dest = paths
        if source!=dest and tuple(original_name(Path(part)) for part in source.parts)==tuple(
                original_name(Path(part)) for part in dest.parts):
            return False
    return any(event.is_directory or path.name==MANIFEST or path.suffix.casefold() in ASSET_SUFFIXES for path in paths)


class ModsWatch:
    def __init__(self, root):
        from watchdog.events import FileSystemEventHandler
        from watchdog.observers import Observer

        self.root = root
        self.lock = Lock()
        self.last_change = None
        owner = self

        class Handler(FileSystemEventHandler):
            def on_any_event(self, event):
                if catalog_event(root, event):
                    with owner.lock:
                        owner.last_change = monotonic()

        self.observer = Observer()
        self.observer.schedule(Handler(), str(root), recursive=True)
        self.observer.start()

    def ready(self):
        with self.lock:
            if self.last_change is None or monotonic() - self.last_change < QUIET_SECONDS:
                return False
            self.last_change = None
            return True

    def close(self):
        self.observer.stop()
        self.observer.join()
