"""Explicit local model paths for the frozen build; source OCR defaults remain unchanged."""
import json
import sys
from hashlib import sha256
from pathlib import Path
from safe_fs import is_link


REQUIRED_STAGES = frozenset(('Det', 'Rec'))
OPTIONAL_STAGES = frozenset(('Cls',))


def sha256_file(path):
    digest = sha256()
    with path.open('rb') as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def validate_stages(stages):
    stages = set(stages)
    if not REQUIRED_STAGES <= stages <= REQUIRED_STAGES | OPTIONAL_STAGES:
        raise ValueError(f'OCR models must contain Det and Rec; Cls is optional: {sorted(stages)}')


def model_params(root):
    root = Path(root)
    manifest = json.loads((root / 'manifest.json').read_text(encoding='utf-8'))
    if not isinstance(manifest, dict):
        raise ValueError('OCR model manifest must be an object')
    validate_stages(manifest)
    params = {}
    for stage, item in manifest.items():
        if not isinstance(item,dict):
            raise ValueError('OCR model must specify a filename and SHA-256 digest')
        name=item.get('name')
        digest=item.get('sha256')
        if (not isinstance(name,str) or Path(name).name != name or not name.endswith('.onnx')
                or any(c in name for c in '/\\:')
                or not isinstance(digest,str) or len(digest)!=64):
            raise ValueError(f'Invalid model filename: {name}')
        p = root / name
        if is_link(p) or not p.is_file() or p.stat().st_size == 0:
            raise FileNotFoundError(f'Local OCR model missing: {p}')
        if sha256_file(p)!=digest:
            raise ValueError(f'OCR 모델 파일 검증 실패: {p.name}')
        params[f'{stage}.model_path'] = str(p)
    return params


def frozen_model_params():
    if not getattr(sys, 'frozen', False):
        return {}
    return model_params(Path(__file__).resolve().parent / 'ocr_models')
