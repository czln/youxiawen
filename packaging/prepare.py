#!/usr/bin/env python3
"""Create the allowlisted public profile and isolated AI runtime in a new app."""
import hashlib
import json
from pathlib import Path
import shutil
import sys
import zipfile

ROOT = Path(__file__).resolve().parents[1]
DEPS = ROOT / "build/deps"
TOOLS = ("ai_daemon", "ai_resources", "chinese_words", "decoder", "eval_metrics",
         "identifier_index", "pinyin_dict", "redaction", "retriever")
SCHEMAS = ("rime_ice", "melt_eng", "radical_pinyin")
sys.path.insert(0, str(ROOT / "tools"))
import chinese_words  # noqa: E402


def copy(src, dest):
    if src.is_symlink() or not src.is_file():
        raise ValueError(f"Missing or unsafe build input: {src}")
    dest.parent.mkdir(exist_ok=True, parents=True)
    shutil.copyfile(src, dest)
    dest.chmod(0o755 if dest.name in {"python3.12", "llama-server", "YouxiawenSetup"} else 0o644)


def public_profile(ice, destination, frontend_files=()):
    names = ["default.yaml", *frontend_files]
    names += [f"{s}.{suffix}" for s in SCHEMAS
              for suffix in ("schema.yaml", "table.bin", "reverse.bin", "prism.bin")]
    for name in names:
        copy(ice / "build" / name, destination / "build" / name)
    for pattern in ("lua/**/*.lua", "lua/lunar.db", "opencc/emoji.json", "opencc/emoji.txt",
                    "opencc/others.txt", "en_dicts/cn_en.txt", "en_dicts/*.dict.yaml"):
        files = list(ice.glob(pattern))
        if not files:
            raise ValueError(f"Incomplete public dictionary: {pattern}")
        for src in files:
            copy(src, destination / src.relative_to(ice))


def profile(ice, destination):
    public_profile(ice, destination, ("squirrel.yaml",))
    # Only the later, explicit dictionary updater needs the web-slang import.
    template = (ice / "rime_ice.dict.yaml").read_text()
    tables, tail = template.split("\n...", 1)
    (destination.parent / "rime_ice.dict.yaml").write_text(
        tables + "\n  - cn_dicts/web-slang\n..." + tail)


def models():
    config = {m["name"]: m for m in json.loads((ROOT / "eval/config.json").read_text(encoding="utf-8"))["models"]}
    lock = {m["name"]: m for m in json.loads((ROOT / "eval/models.lock.json").read_text(encoding="utf-8"))}
    for name in ("Qwen3-0.6B-Base", "Qwen3-1.7B-Base"):
        entry, cfg = lock[name], config[name]
        if any(entry[k] != cfg[k] for k in ("sha256", "file")) or Path(entry["file"]).name != entry["file"]:
            raise ValueError(f"Inconsistent model lock: {name}")
        yield {**entry, "url": f"https://huggingface.co/{cfg['repo']}/resolve/main/{cfg['file']}"}


def offline_models(dest):
    for entry in models():
        src = ROOT / "models" / entry["file"]
        with src.open("rb") as f:
            checksum = hashlib.file_digest(f, "sha256").hexdigest()
        if src.stat().st_size != entry["size"] or checksum != entry["sha256"]:
            raise ValueError(f"Invalid offline model: {src}")
        copy(src, dest / src.name)


def python_runtime(python, ai):
    # The arm64 standalone interpreter links the modules needed by the
    # daemon statically. No pip, user site-packages, local config or pyc.
    copy(python / "bin/python3.12", ai / "bin/python3.12")
    stdlib = python / "lib/python3.12"
    lib = ai / "lib"
    lib.mkdir()
    # CPython uses this directory as its exec_prefix landmark even in
    # isolated mode. Include a file so archive tools preserve the directory.
    copy(stdlib / "LICENSE.txt", lib / "python3.12/lib-dynload/LICENSE.txt")
    excluded = {"site-packages", "test", "tests", "tkinter", "turtledemo", "idlelib", "ensurepip", "venv"}
    with zipfile.ZipFile(lib / "python312.zip", "w", zipfile.ZIP_DEFLATED) as z:
        for path in sorted(stdlib.rglob("*.py")):
            name = path.relative_to(stdlib)
            if excluded.intersection(name.parts) or path.name.startswith("_sysconfigdata"):
                continue
            if path.is_symlink():
                raise ValueError(path)
            z.writestr(str(name), path.read_bytes())
    copy(stdlib / "LICENSE.txt", ai.parent / "Licenses/Python.txt")


def prepare(resources, source, python):
    ice = source / "rime-ice-2026.06.30"
    profile(ice, resources / "Profile")
    ai = resources / "AI"
    for module in TOOLS:
        copy(ROOT / f"tools/{module}.py", ai / f"tools/{module}.py")
    copy(DEPS / "llama-build/bin/llama-server", ai / "bin/llama-server")
    python_runtime(python, ai)
    (ai / "models.json").write_text(json.dumps(list(models()), indent=2) + "\n")
    lexicon = ai / "lexicon"
    for table in ("rime_ice.dict.yaml", "cn_dicts/8105.dict.yaml"):
        copy(ice / table, lexicon / table)
    # Explicit public path bypasses the developer's cache and user dictionaries.
    vocab = chinese_words.load_vocab(ice / "rime_ice.dict.yaml")
    if len(vocab) < 1_000_000:
        raise ValueError(f"Incomplete public vocabulary: {len(vocab)}")
    vocab.save_binary(lexicon / "compact_vocab.bin")
    print(f"Public segmentation vocabulary: {len(vocab):,}")
    for origin, name in ((ice, "rime-ice"), (source / "librime-1.16.0", "librime"),
                         (next(DEPS.glob("llama.cpp-17152752*")), "llama.cpp")):
        copy(origin / "LICENSE", resources / f"Licenses/{name}.txt")


if __name__ == "__main__":
    if sys.argv[1] == "--models":
        offline_models(Path(sys.argv[2]))
    else:
        prepare(*map(Path, sys.argv[1:]))
