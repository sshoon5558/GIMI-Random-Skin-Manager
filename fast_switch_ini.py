"""Parse the declarative GIMI/XXMI exporter subset used by quick-switch packs."""
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath
import re

from safe_fs import checked_path, mod_files
from skin_database import original_name
from fast_switch_profile import (FLOW, FLOW_NAMES, RUNTIME_VAR, FrozenOptions, SavedOptions, UnsupportedSkin,
                                 freeze_lines, option_key, option_number, source_namespace)
from fast_switch_shader import ShaderAssets, STAGES, STATE_KEYS
from fast_switch_layout import RESIZE_KEYS


MAX_INI_BYTES = 1024 * 1024
ASSETS = {'.buf', '.vb', '.ib', '.bin', '.dds', '.png', '.jpg', '.jpeg', '.tga', '.bmp', '.tif', '.tiff'}
SECTION = re.compile(r'\[([a-zA-Z0-9_.-]+)\]')
KEY_SECTION = re.compile(r'\[(key[^\[\]\r\n]{1,120})\]',re.I)
COMMENT = re.compile(r'("[^"\r\n]*")|;.*$')
HASH = re.compile(r'[0-9a-f]{8}')
SHADER_HASH = re.compile(r'[0-9a-f]{16}')
MATCH = {'hash','match_first_index','match_index_count','match_first_vertex',
         'match_vertex_count','match_first_instance','match_instance_count'}
STATIC = {'match_priority','filter_index'} | RESIZE_KEYS
SHADER_STATIC = {'filter_index','allow_duplicate_hash'}
SHADER_DUPLICATES = {'true':'true','on':'true','yes':'true','1':'true',
                     'false':'false','off':'false','no':'false','0':'false',
                     '2':'overrule','overrule':'overrule'}
REGISTER = re.compile(r'(?:vb\d{1,2}|ib|(?:vs|hs|ds|gs|ps|cs)-t\d{1,3}|cs-u[0-7]|this)')
DRAWS = re.compile(r'(?:auto|from_caller|-?\d+(?:,\s*-?\d+){0,4})')
DISPATCH = re.compile(r'[1-9][0-9]{0,4}(?:,\s*[1-9][0-9]{0,4}){2}')
GIMI_TEXTURE = re.compile(r'resource\\gimi\\(?:normalmap|diffuse|lightmap)')
GIMI_COMMAND_LISTS = {
    r'commandlist\gimi\settextures',
    r'commandlist\global\orfix\orfix',
    r'commandlist\global\orfix\nnfix',
    r'commandlist\texfx\supresshullhack',
}
TEXFX_TRANSPARENCY = {fr'commandlist\texfx\{name}{version}'
                      for name in ('transparency','t','tn') for version in ('','.0','.1')}
TEXFX_COMPONENT = {fr'commandlist\texfx\{name}{version}'
                   for name in ('component','c') for version in ('','.0','.1')}
TEXFX_DRAW_WITH_DEFAULTS = r'commandlist\texfx\c'
TEXFX_DRAW_ARGUMENTS = {fr'$\texfx\_{index}' for index in (1,2,3)}
CREDIT_SECTIONS = {'constants', 'present', 'commandlistcreditinfo', 'resourcecreditinfo'}
NOTIFICATION = r'resource\shaderfixes\help.ini\notification'
NOTIFICATION_FORMAT = r'customshader\shaderfixes\help.ini\formattext'
NOTIFICATION_TIMEOUT = r'$\shaderfixes\help.ini\notification_timeout'
INERT_LINE = re.compile(r'//\s*[a-z_][a-z0-9_ -]*\s*=', re.I)


@dataclass
class Override:
    commands: list
    properties: dict
    legacy_resize: bool
    section_name: str

    def execution_order(self):
        return int(self.properties.get('match_priority', 0)), self.section_name

@dataclass
class Variant:
    name: str
    resources: dict
    overrides: dict
    credit: tuple[str, str] | None
    fixed_saved: int = 0
    fixed_defaults: int = 0
    shaders: dict = field(default_factory=dict)
    shader_files: dict = field(default_factory=dict)
    frame_commands: list = field(default_factory=list)
    runtime_globals: dict = field(default_factory=dict)
    command_lists: dict = field(default_factory=dict)
    notification_text: dict = field(default_factory=dict)

def read_sections(path):
    with path.open('rb') as file:
        raw = file.read(MAX_INI_BYTES + 1)
    if len(raw) > MAX_INI_BYTES:
        raise UnsupportedSkin('INI가 너무 큽니다.')
    encoding = 'utf-16' if raw.startswith((b'\xff\xfe', b'\xfe\xff')) else 'utf-8-sig'
    sections = {}
    lines = None
    section_names = {}
    duplicate_resources=[]
    namespace = None
    for raw_line in raw.decode(encoding).splitlines():
        line = COMMENT.sub(lambda match: match[1] or '', raw_line).strip()
        if not line:
            continue
        header = SECTION.fullmatch(line) or KEY_SECTION.fullmatch(line)
        if header:
            name = header[1].casefold()
            if name in sections:
                if name in ('constants','present'):
                    lines=sections[name]
                    continue
                if name.startswith('resource'):
                    lines=[]
                    duplicate_resources.append((name,lines))
                    continue
                raise UnsupportedSkin(f'[{header[1]}] 섹션이 중복됩니다.')
            if (not name.startswith(('textureoverride','shaderoverride','resource','commandlist','key','customshader'))
                    and name not in CREDIT_SECTIONS):
                raise UnsupportedSkin(f'[{header[1]}] 섹션은 일반 전환으로 적용해야 합니다.')
            section_names[name] = header[1]
            lines = sections[name] = []
        elif lines is not None:
            # Slash-prefixed keys are unknown commands to GIMI, including //run.
            if not INERT_LINE.match(line):
                lines.append(line)
        elif namespace is None and re.fullmatch(r'namespace\s*=\s*[\w.\\-]+', line, re.I):
            namespace = line.split('=', 1)[1].strip()
        else:
            raise UnsupportedSkin('INI 헤더 앞에 지원하지 않는 설정이 있습니다.')
    for name,lines in duplicate_resources:
        if lines!=sections[name]:
            raise UnsupportedSkin(f'[{section_names[name]}] 섹션이 서로 다른 값으로 중복됩니다.')
    return sections, section_names, namespace


def properties(lines, *, repeat_commands=False):
    entries = []
    seen = set()
    for line in lines:
        key, eq, value = line.partition('=')
        key = key.strip().casefold()
        value = value.strip()
        repeatable = repeat_commands and key in ('draw', 'drawindexed', 'run')
        if not eq or not key or not value or (key in seen and not repeatable):
            raise UnsupportedSkin('지원하지 않는 조건문 또는 중복 속성이 있습니다.')
        seen.add(key)
        entries.append((key, value))
    return entries


def read_credit(sections):
    present = sections.keys() & CREDIT_SECTIONS
    if not present:
        return None
    if present != CREDIT_SECTIONS:
        raise UnsupportedSkin('제작자 알림 설정이 표준 내보내기 형식과 다릅니다.')
    def compact(line):
        return re.sub(r'\s+', '', line).casefold()

    constants = {compact(line) for line in sections['constants']}
    if 'global$active' in constants:
        constants.remove('global$active')
        constants.add('global$active=0')
    frame = {compact(line) for line in sections['present']}
    command = [compact(line) for line in sections['commandlistcreditinfo']]
    if (constants != {'global$active=0', 'global$creditinfo=0'}
            or frame != {'post$active=0', 'run=commandlistcreditinfo'}
            or len(command) != 6 or command[0] not in ('if$creditinfo==0&&$active>0', 'if$creditinfo==0&&$active==1',
                                                       'if$creditinfo==0&&$active>=1')
            or command[1] not in (r'preresource\shaderfixes\help.ini\notification=resourcecreditinfo',
                                  r'preresource\shaderfixes\help.ini\notification=refresourcecreditinfo')
            or command[2] != r'prerun=customshader\shaderfixes\help.ini\formattext'
            or not re.fullmatch(r'pre\$\\shaderfixes\\help\.ini\\notification_timeout=time\+\d+(?:\.\d+)?',command[3])
            or command[4] not in ('$creditinfo=1', '$creditinfo=2') or command[5] != 'endif'):
        raise UnsupportedSkin('제작자 알림 설정이 표준 내보내기 형식과 다릅니다.')
    resource = dict(properties(sections['resourcecreditinfo']))
    text = resource.get('data', '')
    if (resource.keys() != {'type', 'data'} or resource['type'].casefold() != 'buffer'
            or not re.fullmatch(r'"[^"\r\n]+"', text)):
        raise UnsupportedSkin('제작자 표기 리소스를 읽을 수 없습니다.')
    return text, command[3].rsplit('+', 1)[1]


def read_resource(folder, ini, name, lines):
    values = dict(properties(lines))
    if not values:
        return None, {}
    filename = values.pop('filename', None)
    if (filename is None or values.keys() - {'type', 'format', 'stride'}
            or any(not re.fullmatch(r'[A-Za-z0-9_]+', value) for value in values.values())):
        raise UnsupportedSkin(f'[{name}]에 파일 기반 형식과 다른 리소스가 있습니다.')
    relative = PureWindowsPath(filename.strip('"'))
    if relative.drive or relative.root or not relative.parts or relative.is_reserved():
        raise UnsupportedSkin(f'[{name}]이 외부 리소스를 참조합니다.')
    try:
        asset = checked_path(folder, ini.parent.joinpath(*relative.parts))
    except ValueError as exc:
        raise UnsupportedSkin(f'[{name}]의 파일이 스킨 폴더 밖에 있거나 연결된 경로입니다.') from exc
    if asset.suffix.casefold() not in ASSETS:
        raise UnsupportedSkin(f'[{name}]의 파일 형식을 지원하지 않습니다 · {filename}')
    if not asset.is_file():
        raise UnsupportedSkin(f'[{name}]에서 참조하는 파일이 없습니다 · {filename}')
    return asset, values


def frozen_entries(lines, profile):
    for line in freeze_lines(lines,profile):
        flow=FLOW.fullmatch(line)
        if flow:
            kind,predicate,delimiter=flow.groups()
            yield (kind or delimiter),predicate or ''
            continue
        key,eq,value=line.partition('=')
        key,value=key.strip().casefold(),value.strip()
        if not eq or not key or not value:
            raise UnsupportedSkin(f'지원하지 않는 그리기 명령 · {line[:120]}')
        yield key,value


@dataclass
class IniUnit:
    path: Path
    sections: dict
    names: dict
    namespace: str
    profile: FrozenOptions
    credit: tuple | None

    def symbol(self,name):
        return option_key(self.namespace),name

    def reference(self,operand):
        if '\\' not in operand:
            return self.symbol(operand)
        prefix,_,target=operand.partition('\\')
        namespace,_,name=target.rpartition('\\')
        return option_key(namespace),prefix+name


def load_units(folder,files,saved):
    units=[]
    profiles={}
    declared_keys=[]
    for path in files:
        try:
            sections,names,namespace=read_sections(path)
            qualified=source_namespace(folder,path,namespace,saved.root)
            credit=None
            if sections.keys() & {'commandlistcreditinfo','resourcecreditinfo'}:
                try:
                    credit=read_credit(sections)
                except UnsupportedSkin:
                    # Preserve other exporter variants through the regular command compiler.
                    pass
            declarations=() if credit else sections.get('constants',())
            profile=FrozenOptions(folder,path,namespace,declarations,saved,require_values=False)
            existing=profiles.get(profile.namespace)
            if existing is not None:
                if (existing.values.keys() | existing.volatile.keys()) & (profile.values.keys() | profile.volatile.keys()):
                    raise UnsupportedSkin('여러 INI에서 같은 옵션을 중복 선언합니다.')
                existing.values.update(profile.values)
                existing.saved.update(profile.saved)
                existing.volatile.update(profile.volatile)
                profile=existing
            profiles[profile.namespace]=profile
            units.append(IniUnit(path,sections,names,qualified,profile,credit))
            declared_keys.extend((path,names[name]) for name in sections if name.startswith('key'))
        except (OSError,ValueError) as exc:
            raise UnsupportedSkin(f'{path.name} · {exc}') from exc

    if declared_keys and not any(profile.values for profile in profiles.values()):
        path,section=declared_keys[0]
        raise UnsupportedSkin(f'{path.name} · [{section}]의 자체 토글에서 고정할 수 있는 옵션이 없습니다.')
    for unit in units:
        unit.profile.profiles=profiles
        if {'keyguimenu','commandlistguimenu'}<=unit.sections.keys():
            unit.profile.suppressed.add('gui_menu')
    return units,profiles


def split_override(lines,static,*,loader_keys=False):
    header=[]
    commands=[]
    depth=0
    for line in lines:
        flow=FLOW.fullmatch(line)
        if flow is not None:
            depth+=(flow[1] or '').casefold()=='if'
            depth-=(flow[3] or '').casefold()=='endif'
        key=line.partition('=')[0].strip().casefold()
        if (loader_keys or depth==0) and key in static:
            header.append(line)
        else:
            commands.append(line)
    return dict(properties(header)),commands


def match_override(unit,name,lines):
    shader=name.startswith('shaderoverride')
    match_keys={'hash'} if shader else MATCH
    static_keys=SHADER_STATIC if shader else STATIC
    # GIMI reads matcher properties directly from the section before parsing its flow.
    header,commands=split_override(lines,match_keys | static_keys,loader_keys=True)
    match={key:value.casefold() for key,value in header.items() if key in match_keys}
    hash_pattern=SHADER_HASH if shader else HASH
    if not hash_pattern.fullmatch(match.get('hash','')):
        raise UnsupportedSkin(f'[{name}]의 해시를 읽을 수 없습니다.')
    for key in match_keys-{'hash'}:
        if key in match:
            if not re.fullmatch(r'[0-9]{1,10}',match[key]) or int(match[key])>0xffffffff:
                raise UnsupportedSkin(f'[{name}]의 {key} 조건을 읽을 수 없습니다.')
            match[key]=str(int(match[key]))
    static={key:value for key,value in header.items() if key in static_keys}
    if 'filter_index' in static:
        static['filter_index']=format(option_number(static['filter_index']),'.9g')
    if shader:
        match['section']='shader'
        duplicate=static.get('allow_duplicate_hash','false').casefold()
        if duplicate not in SHADER_DUPLICATES:
            raise UnsupportedSkin(f'[{name}]의 셰이더 중복 정책을 읽을 수 없습니다.')
        if SHADER_DUPLICATES[duplicate]!='false':
            static['allow_duplicate_hash']=SHADER_DUPLICATES[duplicate]
        else:
            static.pop('allow_duplicate_hash',None)

    resize=static.keys() & RESIZE_KEYS
    if static.get('override_vertex_count')=='0':
        # XXMI falls back to legacy VertexLimitRaise on a zero vertex count.
        for key in resize:
            static.pop(key)
        resize=set()
    if resize and (not {'override_vertex_count','override_byte_stride'}<=resize
                   or any(not re.fullmatch(r'[1-9][0-9]{0,9}',static[key]) for key in resize)
                   or int(static['override_vertex_count'])*int(static['override_byte_stride'])>0x7fff_ffff):
        raise UnsupportedSkin(f'[{name}]의 버퍼 크기 정보가 잘못되었습니다.')
    priority=static.get('match_priority','0')
    if not re.fullmatch(r'-?[0-9]{1,10}',priority) or not -2**31<=int(priority)<2**31:
        raise UnsupportedSkin(f'[{name}]의 오버라이드 우선순위가 잘못되었습니다.')
    if 'match_priority' in static:
        static['match_priority']=str(int(priority))
    prefix='shaderoverride' if shader else 'textureoverride'
    suffix=unit.names[name][len(prefix):]
    legacy_resize=not shader and 'VertexLimitRaise' in suffix and not resize
    return tuple(sorted(match.items())),static,legacy_resize,f'{unit.namespace}\\{suffix}',commands


class SkinCompiler:
    def __init__(self,folder,units):
        self.folder=folder
        self.sections={}
        self.resources={}
        self.resource_labels={}
        self.command_cache={}
        self.command_lists={}
        self.notification_text={}
        self.shaders={}
        self.shader_assets=ShaderAssets(folder)
        for unit in units:
            for name,lines in unit.sections.items():
                if ((unit.credit and name in CREDIT_SECTIONS)
                        or not name.startswith(('resource','commandlist','customshader'))):
                    continue
                symbol=unit.symbol(name)
                if symbol in self.sections:
                    raise UnsupportedSkin(f'{unit.path.name} · [{name}]의 이름이 스킨 안에서 중복됩니다.')
                self.sections[symbol]=unit,lines

    def resource(self,unit,operand):
        symbol=unit.reference(operand)
        if symbol not in self.sections or not symbol[1].startswith('resource'):
            raise UnsupportedSkin(f'참조 리소스를 스킨 폴더에서 찾을 수 없습니다 · {operand[:120]}')
        if symbol not in self.resource_labels:
            origin,lines=self.sections[symbol]
            label=f'{len(self.resources)}:{symbol[1]}'
            self.resources[label]=read_resource(self.folder,origin.path,symbol[1],lines)
            self.resource_labels[symbol]=label
        return self.resource_labels[symbol]

    def notification(self,unit,operand):
        symbol=unit.reference(operand.removeprefix('ref '))
        if symbol not in self.sections or not symbol[1].startswith('resourcecreditinfo'):
            raise UnsupportedSkin('로컬 제작자 알림 텍스트를 찾을 수 없습니다.')
        _,lines=self.sections[symbol]
        data=dict(properties(lines))
        message=data.get('data','')
        if (data.keys()!={'type','data'} or data['type'].casefold()!='buffer'
                or not re.fullmatch(r'"[^"\r\n]+"',message)):
            raise UnsupportedSkin('제작자 알림 텍스트 형식을 지원하지 않습니다.')
        label='notification:'+':'.join(symbol)
        self.notification_text[label]=message
        return ('ref ' if operand.startswith('ref ') else '')+label

    def copy_source(self,unit,operand):
        operation,separator,rest=operand.partition(' ')
        flags=''
        if operation in ('ref','reference','copy'):
            target,_,flag=rest.strip().partition(' ')
            if flag not in ('','unless_null') or not target:
                raise UnsupportedSkin('지원하지 않는 리소스 복사 옵션이 있습니다.')
            flags=' '+flag if flag else ''
            prefix=('ref' if operation=='reference' else operation)+' '
        else:
            target=operand
            prefix=''
        if target!='null' and not REGISTER.fullmatch(target):
            target=self.resource(unit,target)
        return prefix+target+flags

    def compile(self,unit,name,lines,stack=()):
        commands=[]
        texfx_args=set()
        for key,value in frozen_entries(lines,unit.profile):
            operand=value.casefold()
            if key in TEXFX_DRAW_ARGUMENTS:
                if not re.fullmatch(r'[0-9]{1,8}(?:\.0{1,6})?',operand) or option_number(operand)>0xffffff:
                    raise UnsupportedSkin(f'[{name}]의 TexFx 그리기 인수가 범위를 벗어났습니다.')
                texfx_args.add(key)
                commands.append((key,operand))
                continue
            if key=='run' and operand in TEXFX_COMPONENT:
                default_call=operand==TEXFX_DRAW_WITH_DEFAULTS and not texfx_args
                if not default_call and not {r'$\texfx\_1',r'$\texfx\_2'}<=texfx_args:
                    raise UnsupportedSkin(f'[{name}]에서 TexFx Component의 인덱스 수와 시작값을 함께 지정해야 합니다.')
                texfx_args.clear()
                commands.append((key,value))
                continue
            if texfx_args and not (REGISTER.fullmatch(key) or GIMI_TEXTURE.fullmatch(key)):
                raise UnsupportedSkin(f'[{name}]의 TexFx 인수는 같은 그리기 분기의 Component 호출에 바로 연결되어야 합니다.')

            phase,sep,bare=key.partition(' ')
            operation=bare.lstrip() if sep and phase in ('pre','post') else key
            if operation!=key:key=f'{phase} {operation}'
            if key in FLOW_NAMES:
                commands.append((key,value))
            elif unit.credit and key=='$active' and operand=='1':
                continue
            elif key==f'pre {NOTIFICATION}':
                commands.append((key,self.notification(unit,value.casefold())))
            elif key=='pre run' and operand==NOTIFICATION_FORMAT:
                commands.append((key,value))
            elif key==f'pre {NOTIFICATION_TIMEOUT}' and re.fullmatch(r'time\s*\+\s*\d{1,3}(?:\.\d{1,4})?',operand):
                commands.append((key,operand))
            elif operation.startswith('$'):
                scope,var=unit.profile.option_scope(operation)
                if scope is None:
                    raise UnsupportedSkin(f'[{name}]의 외부 변수 쓰기 · {operation}')
                if var in scope.values or var in scope.suppressed:
                    # The package owns a fixed snapshot of these options.
                    continue
                if var not in scope.volatile:
                    raise UnsupportedSkin(f'[{name}]의 선언되지 않은 변수 · {operation}')
                value=unit.profile.render_value(operand)
                target=scope.runtime_name(var)
                commands.append(((phase+' ' if operation!=key else '')+target,value))
            elif REGISTER.fullmatch(operation):
                commands.append((key,self.copy_source(unit,operand)))
            elif operation.startswith('resource') and not GIMI_TEXTURE.fullmatch(operation):
                label=self.resource(unit,operation)
                if self.resources[label][0] is not None:
                    raise UnsupportedSkin(f'[{name}]에서 파일 리소스를 덮어씁니다 · {operation}')
                commands.append(((phase+' ' if operation!=key else '')+label,self.copy_source(unit,operand)))
            elif operation=='drawindexed' and re.fullmatch(r'(?:=\s*)?0',operand):
                # Incomplete zero-count commands such as drawindexed == 0 issue no draw.
                continue
            elif (operation=='handling' and operand=='skip') or (operation in ('draw','drawindexed') and DRAWS.fullmatch(operand)):
                commands.append((key,operand))
            elif operation=='dispatch' and DISPATCH.fullmatch(operand) and all(
                    int(group)<=65535 for group in operand.split(',')):
                commands.append((key,operand))
            elif operation=='checktextureoverride' and REGISTER.fullmatch(operand):
                commands.append((key,operand))
            elif GIMI_TEXTURE.fullmatch(operation) and operand.startswith('ref '):
                commands.append((key,'ref '+self.resource(unit,operand[4:].strip())))
            elif operation=='run' and operand in GIMI_COMMAND_LISTS|TEXFX_TRANSPARENCY:
                commands.append((key,value))
            elif operation=='run':
                symbol=unit.reference(operand)
                if symbol not in self.sections or not symbol[1].startswith(('commandlist','customshader')):
                    raise UnsupportedSkin(f'[{name}]에서 지원하지 않는 명령 호출 · run = {value[:180]}')
                if symbol in stack or len(stack)>=16:
                    raise UnsupportedSkin(f'[{name}]의 명령 호출이 순환하거나 너무 깊습니다.')
                if symbol[1].startswith('customshader'):
                    commands.append((key,self.custom_shader(symbol,stack+(symbol,))))
                else:
                    if symbol not in self.command_cache:
                        target,body=self.sections[symbol]
                        self.command_cache[symbol]=self.compile(target,symbol[1],body,stack+(symbol,))
                    body=self.command_cache[symbol]
                    if key=='run' and all(command not in FLOW_NAMES and not command.startswith(('pre ','post '))
                                         for command,_ in body):
                        commands.extend(body)
                    else:
                        label='command:'+':'.join(symbol)
                        self.command_lists[label]=body
                        commands.append((key,label))
            else:
                raise UnsupportedSkin(f'[{name}]의 {key} 명령은 일반 전환으로 적용해야 합니다.')

            if len(commands)>4096:
                raise UnsupportedSkin(f'[{name}]의 그리기 명령이 너무 많습니다.')
        if texfx_args:
            raise UnsupportedSkin(f'[{name}]에 대응하는 TexFx Component가 없습니다.')
        return commands

    def custom_shader(self,symbol,stack):
        label='shader:'+':'.join(symbol)
        if label in self.shaders:
            return label
        unit,lines=self.sections[symbol]
        props,render=split_override(lines,STAGES|STATE_KEYS)
        states={}
        stages={}
        for key,value in props.items():
            if key in STAGES:
                stages[key]=self.shader_assets.source(unit.path.parent,value)
            elif re.fullmatch(r'[A-Za-z0-9_ .,+-]{1,120}',value):
                states[key]=value
            else:
                raise UnsupportedSkin(f'[{symbol[1]}]의 셰이더 설정을 옮길 수 없습니다 · {key}')
        commands=self.compile(unit,symbol[1],render,stack)
        self.shaders[label]=stages,states,commands
        return label


def parse_variant(folder,saved=None):
    files=sorted((path for path in mod_files(folder)
                  if path.suffix.casefold()=='.ini' and not any(
                      part.casefold().startswith('disabled') for part in path.relative_to(folder).parts)),
                 key=lambda path:str(path.relative_to(folder)).casefold())
    if not files:
        raise UnsupportedSkin('활성 INI를 찾을 수 없습니다.')
    units,profiles=load_units(folder,files,saved if saved is not None else SavedOptions())
    compiler=SkinCompiler(folder,units)
    overrides={}
    credit=None
    frame_commands=[]
    for unit in units:
        if credit is not None and unit.credit is not None and credit!=unit.credit:
            raise UnsupportedSkin(f'{unit.path.name} · 스킨 내 INI들의 제작자 알림이 서로 다릅니다.')
        credit=credit or unit.credit
        try:
            if unit.credit is None:
                frame_commands.extend(compiler.compile(unit,'Present',unit.sections.get('present',[])))
            for name,lines in unit.sections.items():
                if not name.startswith(('textureoverride','shaderoverride')):
                    continue
                selector,static,resize,section,render=match_override(unit,name,lines)
                commands=compiler.compile(unit,name,render)
                if selector in overrides:
                    previous=overrides[selector]
                    old_static={key:value for key,value in previous.properties.items() if key!='match_priority'}
                    new_static={key:value for key,value in static.items() if key!='match_priority'}
                    if (not commands and not previous.commands and resize==previous.legacy_resize
                            and old_static==new_static and not name.startswith('shaderoverride')):
                        continue
                    if resize or previous.legacy_resize or old_static or new_static or name.startswith('shaderoverride'):
                        raise UnsupportedSkin(f'[{name}]의 같은 해시에서 로더 설정을 하나로 합칠 수 없습니다.')
                    index=1
                    while (*selector,('occurrence',str(index))) in overrides:
                        index+=1
                    selector=(*selector,('occurrence',str(index)))
                overrides[selector]=Override(commands,static,resize,section)
        except (OSError,ValueError) as exc:
            raise UnsupportedSkin(f'{unit.path.name} · {exc}') from exc
    if not (any(source is not None for source,_ in compiler.resources.values()) or compiler.shaders) or not overrides:
        raise UnsupportedSkin('스킨 폴더 전체에서 모델 또는 텍스처에 연결된 리소스가 없습니다.')
    fixed_saved=sum(len(profile.used & profile.saved) for profile in profiles.values())
    fixed_defaults=sum(len(profile.used-profile.saved) for profile in profiles.values())
    command_lists=[frame_commands,*(rule.commands for rule in overrides.values()),
                   *(shader[2] for shader in compiler.shaders.values()),*compiler.command_lists.values()]
    referenced={name for commands in command_lists for command in commands
                for part in command for name in RUNTIME_VAR.findall(part)}
    runtime_globals={key:value for profile in profiles.values() for key,value in profile.runtime.items()
                     if key in referenced}
    overrides=dict(sorted(overrides.items(),key=lambda item:item[1].execution_order()))
    return Variant(original_name(folder),compiler.resources,overrides,credit,fixed_saved,fixed_defaults,
                   compiler.shaders,compiler.shader_assets.files,frame_commands,runtime_globals,
                   compiler.command_lists,compiler.notification_text)
