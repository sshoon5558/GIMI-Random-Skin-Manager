# -*- mode: python ; coding: utf-8 -*-
from pathlib import Path
import sys
from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs, collect_submodules, copy_metadata
root = Path(SPECPATH)
sys.path.insert(0, str(root))
from build_path_policy import APP_NAME, check_collect_paths
datas = [(str(root/'ocr_layout'),'ocr_layout'), (str(root/'character_names.json'),'.'), (str(root/'RSM.ico'),'.'),
         (str(root/'build_models'),'ocr_models'), (str(root/'rsm_pack_preview.png'),'.')]
datas += collect_data_files('rapidocr', excludes=['models/**','**/*.onnx']) + copy_metadata('rapidocr')
datas += copy_metadata('onnxruntime')
# Only CPU ONNX Runtime is required. Keep Python code for the installed RapidOCR
# version; avoid explicitly collecting unrelated inference backends.
hidden = collect_submodules('rapidocr', filter=lambda n: not any(n.startswith('rapidocr.inference_engine.'+x) for x in ('torch','pytorch','paddle','openvino','tensorrt','mnn','tflite')))
hidden += ['onnxruntime','onnxruntime.capi._pybind_state','win32gui','win32process','win32api','pywintypes','mss.windows','PIL.ImageTk']
a = Analysis([str(root/'release_entry.py')], pathex=[str(root)], binaries=collect_dynamic_libs('onnxruntime'), datas=datas, hiddenimports=hidden, hookspath=[], runtime_hooks=[], excludes=['IPython', 'jedi'], noarchive=False)
# Check actual TOC destinations before COLLECT tries to create/copy them.
print('Longest COLLECT destination:', check_collect_paths(Path(DISTPATH).resolve(), list(a.binaries) + list(a.datas)), 'UTF-16 units', flush=True)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name=APP_NAME,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    uac_admin=True,
    version=str(root / 'windows_version_info.txt'),
    icon=str(root / 'RSM.ico'),
)
coll = COLLECT(exe,a.binaries,a.datas,strip=False,upx=False,name=APP_NAME)
