"""Run on the existing working 64-bit Windows Python environment. Never upgrade OCR deps."""
import importlib.metadata as md
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch
from build_path_policy import APP_NAME

ROOT=Path(__file__).resolve().parent
NAME=APP_NAME
PACKAGES=('rapidocr','onnxruntime','opencv-python','numpy','Pillow','mss','psutil',
          'pywin32','rapidfuzz','pyinstaller','watchdog')


def stage_models():
    import onnxruntime as ort
    from release_models import sha256_file, validate_stages
    from app_paths import RESOURCE_ROOT
    from ocr_backend import make_engine
    from party_detector import PartyDetector
    paths=[]
    original=ort.InferenceSession
    class RecordingSession(original):
        def __init__(self,path_or_bytes,*a,**kw):
            if isinstance(path_or_bytes,(str,os.PathLike)):
                paths.append(Path(path_or_bytes).resolve())
            super().__init__(path_or_bytes,*a,**kw)
    # Record exactly the model files used by the current source engine.
    with patch.object(ort,'InferenceSession',RecordingSession):
        engine=make_engine()
        PartyDetector(directory=RESOURCE_ROOT/'ocr_layout',
                      names_path=RESOURCE_ROOT/'character_names.json',engine=engine).warmup(detection=True)
    files={}
    for p in dict.fromkeys(paths):
        hits=[stage for stage in ('Det','Cls','Rec') if re.search(r'(?i)(?:^|[_\-.])'+stage+r'(?:[_\-.]|$)',p.stem)]
        if len(hits)!=1 or hits[0] in files:
            raise RuntimeError(f'Cannot uniquely classify actual OCR model {p}; do not guess models.')
        files[hits[0]]=p
    # RapidOCR >= 3.10 lazily initializes only the stages actually used.
    # Older releases may eagerly initialize Cls despite use_cls=False.
    validate_stages(files)
    if not all(p.is_file() and p.stat().st_size > 0 for p in files.values()):
        raise RuntimeError(f'Missing or empty actual ONNX model: {files}. Send build log.')
    print('Captured OCR stages:', ', '.join(sorted(files)), flush=True)
    if 'Cls' not in files:
        print('Cls not loaded (unused); packaging Det and Rec only.', flush=True)
    target=ROOT/'build_models'
    if target.exists():shutil.rmtree(target)
    target.mkdir()
    manifest={}
    for stage,p in files.items():
        name=p.name
        asset=target/name
        shutil.copy2(p,asset)
        manifest[stage]={'name':name,'sha256':sha256_file(asset)}
    (target/'manifest.json').write_text(json.dumps(manifest,indent=2),encoding='utf8')


def run(*args):
    subprocess.run([str(x) for x in args],cwd=ROOT,check=True)


def installed_versions():
    versions={}
    for package in PACKAGES:
        try:
            versions[package]=md.version(package)
        except md.PackageNotFoundError:
            if package=='watchdog':
                command='python -m pip install "watchdog>=4,<7"'
            else:
                command='python -m pip install -r requirements_ocr_release.txt'
            raise SystemExit(f'빌드에 필요한 Python 모듈이 없습니다 · {package}\n'
                             f'이 명령을 실행한 뒤 build_windows.cmd를 다시 실행하세요.\n{command}\n'
                             f'현재 빌드 Python · {sys.executable}') from None
        print(package,versions[package],flush=True)
    return versions


def collect_notices(dest):
    dest.mkdir(exist_ok=True)
    records=[]
    for dist in md.distributions():
        name=dist.metadata.get('Name','unknown')
        records.append({'name':name,'version':dist.version,'license':dist.metadata.get('License-Expression') or dist.metadata.get('License')})
        for f in dist.files or []:
            if '.dist-info' in str(f) and any(k in f.name.lower() for k in ('license','notice','copying')):
                p=dist.locate_file(f)
                if p.is_file():
                    safe=re.sub(r'[^A-Za-z0-9_.-]','_',name+'_'+str(f).replace('/','_').replace('\\','_'))
                    shutil.copy2(p,dest/safe)
    (dest/'installed_distributions.json').write_text(json.dumps(records,ensure_ascii=False,indent=2),encoding='utf8')


def main():
    if sys.version_info < (3,10):
        raise SystemExit('Build requires Python 3.10 or newer.')
    if sys.platform!='win32' or struct.calcsize('P')!=8:
        raise SystemExit('Build requires 64-bit Windows Python (x64).')
    import platform
    if platform.machine().upper() not in ('AMD64','X86_64'):
        raise SystemExit('This build targets Windows x64, not ARM64.')
    from build_path_policy import check_build_root
    check_build_root(ROOT)
    os.chdir(ROOT)
    archive_path=ROOT/'dist'/'Random Skin Manager v4.23 Fast Apply RC12.44-Field-Test13 Windows x64.zip'
    if archive_path.exists():raise FileExistsError(f'Move the previous build ZIP before rebuilding: {archive_path}')
    # Validate before touching dist. No automatic installs/updates.
    versions=installed_versions()
    run(sys.executable,'-m','pip','check')
    stage_models()
    run(sys.executable,'-m','PyInstaller','--clean','--noconfirm',str(ROOT/'RSM.spec'))
    dist=ROOT/'dist'/NAME
    shutil.copy2(ROOT/'USER_README_KO.txt',dist/'README.txt')
    (dist/'build_versions.json').write_text(json.dumps(versions,indent=2),encoding='utf8')
    collect_notices(dist/'third_party_notices')
    # Publish the ZIP only after archive creation completes successfully.
    with tempfile.TemporaryDirectory(prefix='rsm-archive-',dir=dist.parent) as tmp:
        staged=shutil.make_archive(str(Path(tmp)/'candidate'),'zip',root_dir=dist.parent,base_dir=dist.name)
        Path(staged).replace(archive_path)
    archive=str(archive_path)
    print('Built candidate:',archive,flush=True)
    print('Not a verified public release yet: test on clean Windows and verify asset redistribution rights.',flush=True)

if __name__=='__main__':main()
