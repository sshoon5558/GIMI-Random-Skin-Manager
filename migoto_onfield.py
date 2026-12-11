"""Optional F9 evidence from 3DMigoto's one-frame text analysis."""
import argparse
from datetime import datetime
import json
from pathlib import Path
import re
import time

from safe_fs import is_link


PROFILE_NAME = 'rsm_migoto_onfield.json'
MAX_LOG_BYTES = 4 * 1024 * 1024
MAX_PROFILE_BYTES = 32 * 1024
MAX_LOG_AGE = 3.
PAIR = re.compile(r'[0-9a-f]{16}:[0-9a-f]{8}')
HASH = re.compile(rb'\b(hash|orig_hash)=([0-9a-f]+)\b')
DRAW = (b'DrawIndexed(', b'DrawIndexedInstanced(')


def frame_pairs(raw, *, deadline=None):
    if (not raw.startswith(b'analyse_options: ') or not raw.endswith(b'\n')
            or b'Frame analysis aborted' in raw):
        return set()
    found = set()
    shader = index = None
    for i, line in enumerate(raw.splitlines()):
        if deadline is not None and i % 256 == 0 and time.monotonic() >= deadline:
            return set()
        if len(line) < 8 or line[6:7] != b' ' or not line[:6].isdigit():
            # Single-frame logs have no frame-number prefix.
            continue
        call = line[7:]
        if call.startswith(b'VSSetShader('):
            values = dict(HASH.findall(call))
            shader = values.get(b'hash')
        elif call.startswith(b'IASetIndexBuffer('):
            values = dict(HASH.findall(call))
            index = values.get(b'orig_hash', values.get(b'hash'))
        elif call.startswith((b'ClearState(', b'ExecuteCommandList(')):
            shader = index = None
        elif call.startswith(DRAW) and shader and len(shader) == 16 and index and len(index) == 8:
            found.add(f'{shader.decode()}:{index.decode()}')
    return found


def bounded_read(path, limit):
    if is_link(path) or not path.is_file() or path.stat().st_size > limit:
        return b''
    with path.open('rb') as stream:
        raw = stream.read(limit + 1)
    return raw if len(raw) <= limit else b''


def recent_onfield(profile_file, *, deadline=None):
    """Read only a fresh single-frame log and return one unambiguous profile match."""
    try:
        settings = json.loads(bounded_read(profile_file, MAX_PROFILE_BYTES).decode('utf-8-sig'))
        directory = Path(settings['directory'])
        characters = settings['characters']
        if not directory.is_absolute() or is_link(directory) or not isinstance(characters, dict):
            return None
        profiles = {}
        for cid, pairs in characters.items():
            if (not cid.strip() or not isinstance(pairs, list) or len(pairs) < 2
                    or not all(isinstance(pair, str) and PAIR.fullmatch(pair) for pair in pairs)
                    or len(set(pairs)) != len(pairs)):
                return None
            profiles[cid] = set(pairs)
        now = time.time()
        # The upstream loader creates a directory named with local time to the second.
        for second in range(int(MAX_LOG_AGE) + 1):
            if deadline is not None and time.monotonic() >= deadline:
                return None
            stamp = datetime.fromtimestamp(int(now) - second).strftime('%Y-%m-%d-%H%M%S')
            capture = directory / f'FrameAnalysis-{stamp}'
            log = capture / 'log.txt'
            if is_link(capture) or not log.is_file() or is_link(log):
                continue
            before = log.stat()
            if not 0 <= time.time() - before.st_mtime <= MAX_LOG_AGE:
                continue
            pairs = frame_pairs(bounded_read(log, MAX_LOG_BYTES), deadline=deadline)
            after = log.stat()
            if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                return None
            hits = [cid for cid, required in profiles.items() if required <= pairs]
            return hits[0] if len(hits) == 1 else None
    except (OSError, TypeError, ValueError, KeyError):
        # The HUD route remains usable with missing or incompatible log/config files.
        pass
    return None


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='3DMigoto 단일 프레임 로그의 공통 VS:IB 쌍을 찾습니다.')
    parser.add_argument('samples', type=Path, nargs='+', help='같은 온필드를 서로 다른 장면에서 찍은 log.txt')
    parser.add_argument('--exclude', type=Path, nargs='+', default=[], help='다른 온필드나 메뉴의 log.txt')
    args = parser.parse_args()
    if len(args.samples) < 2 or not args.exclude:
        parser.error('같은 온필드 로그 2개 이상과 다른 장면 로그(--exclude)가 필요합니다.')
    logs = [frame_pairs(bounded_read(path, MAX_LOG_BYTES)) for path in (*args.samples, *args.exclude)]
    if not all(logs):
        parser.error('읽을 수 있는 단일 프레임 렌더링 로그가 필요합니다.')
    shared = set.intersection(*logs[:len(args.samples)]) - set.union(*logs[len(args.samples):])
    print(json.dumps(sorted(shared), indent=2))
