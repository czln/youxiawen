"""Resolve the read-only standalone resources independently of cwd and PATH."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BUNDLED = ROOT.name == "AI" and ROOT.parent.name == "Resources"
SUPPORT = Path.home() / "Library/Application Support/BlueRowsIME"
LEXICON = ROOT / "lexicon"
if BUNDLED:
    DEFAULT_DICT_PATH = LEXICON / "rime_ice.dict.yaml"
else:
    _methods = Path.home() / "Library/Input Methods"
    DEFAULT_DICT_PATH = _methods / "有下文.app/Contents/Resources/rime_ice.dict.yaml"
    if not DEFAULT_DICT_PATH.exists():
        _previous = _methods / "BlueRows.app/Contents/Resources/rime_ice.dict.yaml"
        if _previous.exists():
            DEFAULT_DICT_PATH = _previous
RIME_USER_DIR = LEXICON if BUNDLED else Path.home() / "Library/Rime"


def verified_engine(model: Path) -> str:
    if not BUNDLED:
        return "llama-server"
    engine = ROOT / "bin/llama-server"
    if not engine.is_file() or engine.is_symlink():
        raise RuntimeError("Bundled inference engine is missing")
    catalog = json.loads((ROOT / "models.json").read_text(encoding="utf-8"))
    entry = next((item for item in catalog if item["file"] == model.name), None)
    if not entry or model.is_symlink() or not model.is_file() or model.stat().st_size != entry["size"]:
        raise RuntimeError("Missing or invalid local model. Reinstall from AI settings.")
    with model.open("rb") as fp:
        digest = hashlib.file_digest(fp, "sha256").hexdigest()
    if digest != entry["sha256"]:
        raise RuntimeError("Model checksum mismatch. Reinstall from AI settings.")
    return str(engine)
