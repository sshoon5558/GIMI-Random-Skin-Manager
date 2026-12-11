"""Read saved GIMI options and specialize the render conditions of a skin."""
import ast
from dataclasses import dataclass, field
from hashlib import sha256
import math
import operator
from pathlib import Path, PureWindowsPath
import re
import struct

from safe_fs import checked_path, retry_windows_io
from skin_database import original_name


class UnsupportedSkin(ValueError):
    pass


NUMBER = r'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:e[+-]?[0-9]+)?'
UNSIGNED_NUMBER = NUMBER.removeprefix('[+-]?')
DECLARATION = re.compile(rf'global\s+(?:(persist(?:ent)?)\s+)?\$([a-z_]\w*)(?:\s*=\s*({NUMBER}))?', re.I | re.ASCII)
VARIABLE = r'\$(?:\\[^$\r\n=<>!&|()+*]+\\)?[a-z_][a-z0-9_]*'
FLOW = re.compile(r'(if|else\s+if|elif)\s+(.+)|(else|endif)', re.I)
FLOW_NAMES = {'if', 'else if', 'else', 'endif'}
TOKEN = re.compile(rf'{VARIABLE}|{UNSIGNED_NUMBER}|&&|\|\||==|!=|<=|>=|[+*/<>()-]|vs\b|ps\b|vb[0-9]+\b|ib\b', re.I)
RUNTIME_VAR=re.compile(r'\$rsm_tmp_[0-9a-f]{24}\b')
COMPARISONS = {ast.Eq: operator.eq, ast.NotEq: operator.ne, ast.Lt: operator.lt,
               ast.LtE: operator.le, ast.Gt: operator.gt, ast.GtE: operator.ge}
ARITHMETIC = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
              ast.Div: operator.truediv}
MAX_SETTINGS_BYTES = 1024 * 1024


def option_key(text):
    return text.strip().replace('/', '\\').lstrip('$').strip('\\').casefold()


def option_number(text):
    if not re.fullmatch(NUMBER, text, re.I) or len(text)>48:
        raise UnsupportedSkin('스킨 옵션에 지원하지 않는 숫자가 있습니다.')
    try:
        value=struct.unpack('f', struct.pack('f', float(text)))[0]
    except OverflowError as exc:
        raise UnsupportedSkin('스킨 옵션 숫자가 범위를 벗어났습니다.') from exc
    if not math.isfinite(value):
        raise UnsupportedSkin('스킨 옵션 숫자가 범위를 벗어났습니다.')
    return value


def ini_entries(text, section):
    current=''
    for line in text.splitlines():
        line=line.strip()
        if not line or line.startswith(';'):
            continue
        if line.startswith('['):
            current=line.partition(']')[0][1:].strip().casefold()
        elif current==section:
            key,separator,value=line.partition('=')
            if separator:
                yield key.strip(),value.strip()


def read_ini_snapshot(root, path):
    path=checked_path(root,path)
    for _ in range(2):
        try:
            before=path.stat()
        except FileNotFoundError:
            return None
        def read():
            with path.open('rb') as file:
                return file.read(MAX_SETTINGS_BYTES+1)
        raw=retry_windows_io(read)
        after=path.stat()
        if (before.st_size,before.st_mtime_ns)==(after.st_size,after.st_mtime_ns):
            if len(raw)>MAX_SETTINGS_BYTES:
                raise ValueError('저장 설정 INI 크기 초과')
            encoding='utf-16' if raw.startswith((b'\xff\xfe',b'\xfe\xff')) else 'utf-8-sig'
            return raw.decode(encoding)
    raise OSError('저장 설정이 읽는 도중 변경되었습니다. 다시 시도하세요.')


@dataclass
class SavedOptions:
    root: Path | None = None
    values: dict = field(default_factory=dict)
    issue: str | None = None


def source_namespace(folder,ini,namespace,root):
    if namespace is not None:
        return namespace
    active_path=folder.with_name(original_name(folder))/ini.relative_to(folder)
    return '\\'+str(PureWindowsPath(active_path.relative_to(root) if root is not None else ini.relative_to(folder)))


def load_saved_options(root):
    root=Path(root)
    try:
        config=read_ini_snapshot(root,root/'d3dx.ini') or ''
        filename=next((value for key,value in ini_entries(config,'include')
                       if key.casefold()=='user_config'),'d3dx_user.ini')
        relative=PureWindowsPath(filename.strip('"'))
        if relative.drive or relative.root or relative.suffix.casefold()!='.ini':
            raise ValueError('GIMI 폴더 안의 user_config INI 경로를 사용해야 합니다.')
        text=read_ini_snapshot(root,root.joinpath(*relative.parts))
        values={option_key(key):value for key,value in ini_entries(text or '','constants')
                if re.fullmatch(VARIABLE,key,re.I)}
        return SavedOptions(root,values)
    except (OSError,ValueError) as exc:
        return SavedOptions(root,issue=str(exc))


class FrozenOptions:
    def __init__(self, folder, ini, namespace, lines, saved, *, require_values=True):
        self.namespace=option_key(source_namespace(folder,ini,namespace,saved.root))
        self.values={}
        self.volatile={}
        self.runtime={}
        self.suppressed=set()
        self.saved=set()
        self.used=set()
        self.profiles={self.namespace:self}
        declarations={}
        for line in lines:
            declaration=DECLARATION.fullmatch(line)
            if declaration is None:
                raise UnsupportedSkin('[Constants]에서 자동 고정할 수 없는 설정이 있습니다.')
            persist,name,initial=declaration.groups()
            name=name.casefold()
            initial_value=option_number(initial or '0')
            signature=(bool(persist),initial_value)
            if name in declarations:
                if declarations[name]!=signature:
                    raise UnsupportedSkin(f'[Constants]에 중복 옵션이 있습니다 · {name}')
                continue
            declarations[name]=signature
            if not persist:
                self.volatile[name]=format(initial_value,'.9g')
                continue
            if saved.issue is not None:
                raise UnsupportedSkin(f'GIMI 저장 조합 읽기 실패 · {saved.issue}')
            key=f'{self.namespace}\\{name}' if self.namespace else name
            recorded=saved.values.get(key)
            if recorded is not None:
                self.saved.add(name)
            self.values[name]=option_number(recorded) if recorded is not None else initial_value
        if require_values and not self.values:
            raise UnsupportedSkin('고정할 수 있는 global persist 옵션이 없습니다.')

    def option_scope(self, reference):
        name=option_key(reference)
        if '\\' not in name:
            return self,name
        namespace,_,variable=name.rpartition('\\')
        return self.profiles.get(namespace),variable

    def runtime_name(self,name):
        digest=sha256(f'{self.namespace}\\{name}'.encode()).hexdigest()[:24]
        label=f'$rsm_tmp_{digest}'
        self.runtime[label]=self.volatile[name]
        return label

    def value_token(self,reference):
        scope,name=self.option_scope(reference)
        if scope is None:return None
        if name in scope.suppressed:return '0'
        if name in scope.values:
            scope.used.add(name)
            return format(scope.values[name],'.9g')
        if name in scope.volatile:return scope.runtime_name(name)
        return None

    def resolve_tokens(self, expression):
        parts=[]
        unknown=[]
        position=0
        for match in TOKEN.finditer(expression):
            if expression[position:match.start()].strip() or len(parts)>=256:
                raise UnsupportedSkin(f'지원하지 않는 그리기 조건 · {expression[:120]}')
            token=match[0].lower()
            position=match.end()
            if token.startswith('$'):
                resolved=self.value_token(token)
                if resolved is None:
                    unknown.append(token)
                    token=f'$rsm_unresolved_{len(unknown)}'
                else:token=resolved
            parts.append(token)
        if expression[position:].strip() or not parts:
            raise UnsupportedSkin(f'지원하지 않는 그리기 조건 · {expression[:120]}')
        return parts,unknown

    def freeze_condition(self, expression):
        parts,unknown=self.resolve_tokens(expression)
        condition=' '.join(parts)
        python=' '.join({'&&':'and','||':'or'}.get(token,token.lstrip('$')) for token in parts)
        try:
            resolved=truth(ast.parse(python,mode='eval').body)
        except (SyntaxError, RecursionError, ValueError, ArithmeticError) as exc:
            raise UnsupportedSkin(f'지원하지 않는 그리기 조건 · {expression[:120]}') from exc
        if resolved is None and unknown:
            raise UnsupportedSkin(f'선언되지 않았거나 스킨 밖에 있는 그리기 변수 · {unknown[0][:120]}')
        return (bool(resolved) if resolved is not None else None),condition

    def render_value(self, expression):
        parts,unknown=self.resolve_tokens(expression)
        if unknown:
            raise UnsupportedSkin(f'외부 또는 선언되지 않은 변수 참조 · {unknown[0][:120]}')
        value=' '.join(parts)
        python=' '.join(token.lstrip('$') for token in parts)
        try:
            tree=ast.parse(python,mode='eval').body
            for node in ast.walk(tree):
                if isinstance(node,ast.Name) and not RUNTIME_VAR.fullmatch('$'+node.id):
                    raise ValueError('unsupported numeric operand')
                if not isinstance(node,(ast.Constant,ast.Name,ast.Load,ast.UnaryOp,ast.BinOp,
                                        ast.UAdd,ast.USub,*ARITHMETIC)):
                    raise ValueError('unsupported numeric expression')
            truth(tree)
        except (SyntaxError,RecursionError,ValueError,ArithmeticError) as exc:
            raise UnsupportedSkin(f'지원하지 않는 변수 계산 · {expression[:120]}') from exc
        return value


def truth(node):
    """Constant values follow the single-precision values used by GIMI."""
    if isinstance(node,ast.Name) and re.fullmatch(r'(?:vs|ps|vb[0-9]+|ib|rsm_tmp_[0-9a-f]{24}|rsm_unresolved_[0-9]+)',node.id):
        return None
    if isinstance(node,ast.Constant) and type(node.value) in (int,float):
        return option_number(str(node.value))
    if isinstance(node,ast.UnaryOp) and isinstance(node.op,(ast.USub,ast.UAdd)):
        result=truth(node.operand)
        return -result if result is not None and isinstance(node.op,ast.USub) else result
    if isinstance(node,ast.BinOp) and type(node.op) in ARITHMETIC:
        left,right=truth(node.left),truth(node.right)
        if left is None or right is None:
            return None
        return option_number(str(ARITHMETIC[type(node.op)](left,right)))
    if isinstance(node,ast.Compare) and len(node.ops)==1 and type(node.ops[0]) in COMPARISONS:
        left,right=truth(node.left),truth(node.comparators[0])
        return COMPARISONS[type(node.ops[0])](left,right) if left is not None and right is not None else None
    if isinstance(node,ast.BoolOp) and isinstance(node.op,(ast.And,ast.Or)):
        values=[truth(value) for value in node.values]
        known=[bool(value) for value in values if value is not None]
        if isinstance(node.op,ast.And):
            return False if False in known else None if None in values else True
        return True if True in known else None if None in values else False
    raise ValueError('unsupported condition')


def freeze_lines(lines, profile):
    """Remove unselected option branches and keep necessary live shader tests."""
    index=0

    def flow():
        if index>=len(lines):
            return '', ''
        match=FLOW.fullmatch(lines[index])
        if match is None:
            return '', ''
        kind,predicate,delimiter=match.groups()
        kind=' '.join((kind or delimiter).casefold().split())
        return ('else if' if kind=='elif' else kind),predicate or ''

    def block(depth,active=True):
        nonlocal index
        body=[]
        while index<len(lines):
            kind,predicate=flow()
            if kind in ('else if','else','endif'):
                return body
            if kind!='if':
                if active:body.append(lines[index])
                index+=1
                continue
            if depth>=32:
                raise UnsupportedSkin('그리기 조건이 너무 깊습니다.')
            branches=[]
            reachable=active
            while kind in ('if','else if'):
                result,condition=profile.freeze_condition(predicate) if reachable else (False,'')
                index+=1
                branches.append((result,condition,block(depth+1,reachable and result is not False)))
                if result is True:reachable=False
                kind,predicate=flow()
            if kind=='else':
                index+=1
                branches.append((reachable,'',block(depth+1,reachable)))
                kind,_=flow()
            if kind!='endif':
                raise UnsupportedSkin('그리기 조건의 endif가 없습니다.')
            index+=1
            kept=[]
            runtime_branch=False
            for result,condition,commands in branches:
                if result is False:
                    continue
                if result is True:
                    if runtime_branch:
                        kept.append('else')
                    kept.extend(commands)
                    break
                kept.append(('else if ' if runtime_branch else 'if ')+condition)
                runtime_branch=True
                kept.extend(commands)
            if runtime_branch:
                kept.append('endif')
            body.extend(kept)
        return body

    flattened=block(0)
    if index!=len(lines):
        raise UnsupportedSkin('그리기 조건의 시작과 끝이 맞지 않습니다.')
    return flattened
