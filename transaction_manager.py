"""Recover interrupted folder renames within the selected Mods root."""
import json
import os
import re
import uuid
from contextlib import contextmanager, nullcontext
from pathlib import Path

from safe_fs import atomic_json, checked_path, is_link, retry_windows_io

JOURNAL = '.rsm-transaction.json'
PROGRESS = '.rsm-transaction-progress.json'
LOCK = '.rsm-transaction.lock'
SCOPE_FILE = '.rsm-skin-scope.json'
SCOPE_MODES = ('all', 'current', 'party')
MAX_PLAN_BYTES = 4*1024*1024
MAX_STEPS_BYTES = 4*1024*1024


def valid_scope(state):
    def names(items):
        return (isinstance(items,list) and all(isinstance(name,str) and name for name in items)
                and len(set(items))==len(items))

    if not isinstance(state,dict) or state.get('mode') not in SCOPE_MODES:
        raise ValueError('스킨 적용 범위 기록이 잘못되었습니다.')
    mode,members,selections=state['mode'],state.get('members'),state.get('selections')
    limits={'all':(0,0),'current':(1,1),'party':(1,4)}
    low,high=limits[mode]
    if (type(state.get('keep_traveler',False)) is not bool
            or not names(members) or not low<=len(members)<=high or not isinstance(selections,dict)
            or any(not isinstance(cid,str) or not cid or not names(skins) for cid,skins in selections.items())
            or (mode=='all' and selections)):
        raise ValueError('스킨 적용 범위 기록이 잘못되었습니다.')
    return state


def read_scope(root):
    path=checked_path(root,root/SCOPE_FILE)
    if not path.exists():return {'mode':'all','members':[],'selections':{}}
    if path.stat().st_size>MAX_PLAN_BYTES:raise ValueError('스킨 적용 범위 기록이 너무 큽니다.')
    return valid_scope(json.loads(retry_windows_io(path.read_text,encoding='utf-8')))


@contextmanager
def transaction_lock(root):
    lock = checked_path(root, root/LOCK)
    with lock.open('a+b') as file:
        if os.name == 'nt':
            import msvcrt
            if file.seek(0, 2) == 0:
                file.write(b'0')
                file.flush()
            file.seek(0)
            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # Closing the descriptor releases either OS lock.
        yield


class TransactionManager:
    @classmethod
    def execute(cls, operations, *, root, scope=None, locked=False, cancel=None, before_commit=None):
        operations = [(source, target) for source, target in operations if source.name != target]
        if not operations and scope is None:
            return True
        root = Path(root)
        with (nullcontext() if locked else transaction_lock(root)):
            cls.recover_locked(root)
            if scope is not None:
                before,after=map(valid_scope,scope)
                if read_scope(root)!=before:
                    raise RuntimeError('스킨 적용 범위 기록이 변경되었습니다. 다시 시도하세요.')
                if not operations:
                    if after!=before:atomic_json(checked_path(root,root/SCOPE_FILE),after,durable=True)
                    return True
            steps = cls.steps(operations, root)
            journal = checked_path(root, root/JOURNAL)
            state = {'version':2, 'id':uuid.uuid4().hex, 'phase':'forward', 'cursor':0,
                     'steps':[[p.relative_to(root).as_posix() for p in step] for step in steps]}
            if scope is not None:
                state.update(version=3,skin_scope=after)
            progress=cls.checkpoint_path(root,state['id'])
            atomic_json(journal, state, durable=True)
            if journal.stat().st_size>MAX_PLAN_BYTES:
                journal.unlink()
                raise ValueError('한 번에 변경할 폴더 수 또는 경로 길이가 한도를 넘었습니다.')
            try:
                # Keep one handle open. Updating the cursor doesn't replace a file
                # that a scanner or another reader can have open on Windows.
                with progress.open('xb') as cursor_file:
                    for cursor,(source,target) in enumerate(steps,1):
                        if cancel is not None:cancel()
                        cls.move(source,target,root)
                        cls.save_progress(cursor_file,'forward',cursor)
                    if before_commit is not None:before_commit()
                    cls.save_progress(cursor_file,'committed',len(steps))
            except Exception as original:
                try:
                    cls.recover_locked(root)
                except Exception as error:
                    raise RuntimeError(f'폴더 변경 중단. 복구 기록을 유지합니다. {error}') from original
                raise
            # The committed checkpoint makes a failed or interrupted metadata write replayable.
            if scope is not None and after!=before:
                atomic_json(checked_path(root,root/SCOPE_FILE),after,durable=True)
            cls.clear_journal(journal,progress)
            return True

    @staticmethod
    def checkpoint_path(root,transaction_id):
        if not isinstance(transaction_id,str) or not re.fullmatch('[0-9a-f]{32}',transaction_id):
            raise ValueError('복구 기록 ID가 잘못되었습니다.')
        return checked_path(root,root/f'.rsm-transaction-{transaction_id}.steps')

    @staticmethod
    def save_progress(cursor_file,phase,cursor):
        cursor_file.write(f'{phase} {cursor}\n'.encode('ascii'))
        cursor_file.flush()
        os.fsync(cursor_file.fileno())

    @staticmethod
    def read_progress(cursor_file,state):
        cursor_file.seek(0)
        data=cursor_file.read(MAX_STEPS_BYTES+1)
        if len(data)>MAX_STEPS_BYTES:
            raise ValueError('복구 위치 기록이 너무 큽니다.')
        complete,separator,incomplete=data.rpartition(b'\n')
        if incomplete:
            # Stop between writes can leave a partial final record.
            cursor_file.truncate(len(complete)+len(separator))
        if separator:
            match=re.fullmatch(rb'(forward|rollback|committed) ([0-9]{1,9})',
                               complete.rsplit(b'\n',1)[-1])
            if not match:
                raise ValueError('복구 위치 기록 형식이 잘못되었습니다.')
            phase,cursor=match.groups()
            return phase.decode('ascii'),int(cursor)
        return state.get('phase'),state.get('cursor')

    @staticmethod
    def clear_journal(journal,progress,legacy=None):
        # Keep checkpoints if the corresponding plan is still on disk.
        try:retry_windows_io(journal.unlink)
        except OSError:return
        for path in (progress,legacy):
            if path is not None:
                try:retry_windows_io(path.unlink,missing_ok=True)
                except OSError:pass

    @staticmethod
    def present(path):
        if is_link(path):
            raise ValueError(f'연결된 폴더 또는 파일입니다: {path}')
        return path.exists()

    @classmethod
    def steps(cls, operations, root):
        sources = [source for source, _ in operations]
        targets = []
        for source, name in operations:
            if (not name or name in ('.','..') or any(c in name for c in '/\\:\x00')
                    or Path(name).name != name):
                raise ValueError(f'잘못된 대상 폴더 이름: {name}')
            target = source.with_name(name)
            checked_path(root, source)
            checked_path(root, target)
            if not cls.present(source) or not source.is_dir():
                raise FileNotFoundError(source)
            targets.append(target)
        src = set(sources)
        if len(src) != len(sources) or len(set(targets)) != len(targets):
            raise ValueError('중복된 폴더 작업입니다.')
        for target in targets:
            if cls.present(target) and target not in src:
                raise FileExistsError(target)
        if src.isdisjoint(targets):
            return sorted(zip(sources, targets),
                          key=lambda pair:not pair[1].name.upper().startswith('DISABLED '))
        temporary = [p.with_name('__GIMI_TEMP_'+uuid.uuid4().hex) for p in sources]
        return [*zip(sources, temporary), *zip(temporary, targets)]

    @classmethod
    def move(cls, source, target, root):
        checked_path(root, source)
        checked_path(root, target)
        if not cls.present(source) or not source.is_dir():
            raise FileNotFoundError(source)
        if cls.present(target):
            raise FileExistsError(target)
        source.rename(target)

    @classmethod
    def recover(cls, root):
        root = Path(root)
        if not cls.present(root/JOURNAL):
            return False
        with transaction_lock(root):
            return cls.recover_locked(root)

    @classmethod
    def recover_locked(cls, root):
        journal = checked_path(root, root/JOURNAL)
        if not journal.exists():
            return False
        if journal.stat().st_size > MAX_PLAN_BYTES:
            raise ValueError('복구 기록이 허용 크기를 넘었습니다.')
        state = json.loads(retry_windows_io(journal.read_text,encoding='utf-8'))
        steps = []
        if not isinstance(state,dict) or state.get('version') not in (1,2,3) or not isinstance(state.get('steps'),list):
            raise ValueError('복구 기록 형식이 잘못되었습니다.')
        scope=valid_scope(state.get('skin_scope')) if state['version']==3 else None
        for item in state['steps']:
            if not isinstance(item,list) or len(item)!=2 or not all(isinstance(p,str) for p in item):
                raise ValueError('복구 기록 경로 형식이 잘못되었습니다.')
            source, target = (checked_path(root,root/p) for p in item)
            if source.parent != target.parent or source == target:
                raise ValueError('복구 기록의 폴더 범위가 잘못되었습니다.')
            steps.append((source,target))
        legacy=None
        if state['version']==1 and 'id' not in state:
            state['id']=uuid.uuid4().hex
            atomic_json(journal,state,durable=True)
        progress=cls.checkpoint_path(root,state.get('id'))
        if state['version']==1:
            previous=checked_path(root,root/PROGRESS)
            if previous.exists():
                if previous.stat().st_size>4096:raise ValueError('이전 복구 위치 기록이 너무 큽니다.')
                pointer=json.loads(retry_windows_io(previous.read_text,encoding='utf-8'))
                if not isinstance(pointer,dict):raise ValueError('이전 복구 위치 기록 형식이 잘못되었습니다.')
                if pointer.get('id')==state['id']:
                    legacy=previous
                    state.update(phase=pointer.get('phase'),cursor=pointer.get('cursor'))
        with retry_windows_io(progress.open,'a+b') as cursor_file:
            phase,cursor=cls.read_progress(cursor_file,state)
            if type(cursor) is not int or not 0 <= cursor <= len(steps) or phase not in ('forward','rollback','committed'):
                raise ValueError('복구 기록의 작업 단계가 잘못되었습니다.')
            if phase=='committed':
                if cursor!=len(steps):raise ValueError('복구 기록의 완료 단계가 잘못되었습니다.')
                if scope is not None and read_scope(root)!=scope:
                    atomic_json(checked_path(root,root/SCOPE_FILE),scope,durable=True)
            else:
                cls.rollback(root,steps,cursor_file,phase,cursor)
        cls.clear_journal(journal,progress,legacy)
        return True

    @classmethod
    def rollback(cls,root,steps,cursor_file,phase,cursor):
        index=cursor if phase=='forward' else cursor-1
        if 0 <= index < len(steps):
            source,target=steps[index]
            existing=cls.present(source),cls.present(target)
            if existing==(False,True) and phase=='forward':cursor+=1
            elif existing==(True,False) and phase=='rollback':cursor-=1
            elif existing[0]==existing[1]:
                raise FileExistsError(f'복구 중 폴더 상태를 확인하세요: {source} / {target}')
        cls.save_progress(cursor_file,'rollback',cursor)
        for source,target in reversed(steps[:cursor]):
            cls.move(target,source,root)
            cursor-=1
            cls.save_progress(cursor_file,'rollback',cursor)
