"""Conservative Windows build path checks; no registry/system changes."""
import ntpath

APP_NAME = 'Random Skin Manager'
ROOT_BUDGET = 80  # Headroom for nested third-party resources, not an OS limit.


def windows_length(path):
    return len(str(path).encode('utf-16-le')) // 2


def check_build_root(root):
    if windows_length(root) > ROOT_BUDGET:
        raise RuntimeError(
            f'Build folder too long ({windows_length(root)} UTF-16 units; '
            f'recommended budget {ROOT_BUDGET}). Copy the entire build kit to '
            r'C:\RSMBuild or a short folder under %USERPROFILE%, then retry. '
            'Keep your existing Python environment and Mods folder unchanged.'
        )


def check_collect_paths(distpath, entries):
    base = ntpath.join(str(distpath), APP_NAME, '_internal')
    longest = 0
    for dest, _source, _kind in entries:
        path = ntpath.join(base, str(dest))
        n = windows_length(path)
        longest = max(longest, n)
        # MAX_PATH includes the terminating NUL; reserve room for directory creation too.
        if n >= 260 or windows_length(ntpath.dirname(path)) >= 248:
            raise RuntimeError(f'COLLECT destination exceeds conservative Windows path budget ({n}): {path}. '
                               r'Move the build kit to C:\RSMBuild or another shorter path and retry.')
    return longest
