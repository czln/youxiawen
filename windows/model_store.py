"""在当前用户目录校验并原子切换模型。失败时不改动正在使用的配置。"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
import http.client
import json
import mmap
import os
from pathlib import Path
import re
import sys
import tempfile
import urllib.parse
import urllib.request

ROOT = Path(__file__).resolve().parent.parent
SUPPORT = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local") / "Youxiawen"
OPTIONS = ("light", "standard")
THRESHOLDS = (0.45, 0.20, 0.12)
CHUNK = 1024 * 1024
DOWNLOAD, IMPORT, VERIFY = 1, 2, 3


class Cancelled(Exception):
    pass


class Busy(Exception):
    pass


class IncompleteDownload(ValueError):
    pass


class InvalidMirror(Exception):
    pass


def model_url(entry):
    """Allow a user-supplied, HF-compatible HTTPS origin, without credentials."""
    origin = os.environ.get("YOUXIAWEN_HF_ENDPOINT", "").strip()
    if not origin:
        return entry["url"]
    try:
        parsed = urllib.parse.urlsplit(origin)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.path not in ("", "/") or
                not re.fullmatch(r"[A-Za-z0-9.-]+(?::443)?", parsed.netloc) or
                parsed.query or parsed.fragment or parsed.username is not None):
            raise InvalidMirror
    except ValueError as exc:
        raise InvalidMirror from exc
    return f"https://{parsed.netloc}" + urllib.parse.urlsplit(entry["url"]).path


def progress(control, stage=0, done=0, total=1):
    # The parent owns a session-local 8-byte Windows mapping. It contains
    # only a version tag, cancellation flag, stage and percentage.
    if control is not None:
        if control[:4] != b"YXW1" or control[4]:
            raise Cancelled
        if stage:
            control[5:7] = bytes((stage, min(100, done * 100 // total)))


@contextmanager
def exclusive_setup():
    """Several preview windows must not write the same partial file."""
    with (SUPPORT / "model.lock").open("a+b") as file:
        file.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise Busy from exc
        yield


def catalog() -> dict:
    items = json.loads((ROOT / "models.json").read_text(encoding="utf-8"))
    if [item["name"] for item in items] != ["Qwen3-0.6B-Base", "Qwen3-1.7B-Base"]:
        raise ValueError("模型清单不完整")
    for item in items:
        if (Path(item["file"]).name != item["file"] or not item["file"].endswith(".gguf")
                or not item["url"].startswith("https://huggingface.co/")):
            raise ValueError("模型清单无效")
    return dict(zip(OPTIONS, items))


def verified(path: Path, entry: dict, control=None) -> bool:
    if path.is_symlink() or not path.is_file() or path.stat().st_size != entry["size"]:
        return False
    result = hashlib.sha256()
    with path.open("rb") as file:
        while chunk := file.read(CHUNK):
            progress(control, VERIFY, file.tell(), entry["size"])
            result.update(chunk)
    return result.hexdigest() == entry["sha256"]


class SecureRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not newurl.lower().startswith("https://"):
            raise ValueError("下载地址不安全")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def transfer(reader, output, size, control, stage):
    progress(control, stage, output.tell(), size)
    while chunk := reader.read(CHUNK):
        if output.tell() + len(chunk) > size:
            raise ValueError("文件过大")
        output.write(chunk)
        progress(control, stage, output.tell(), size)
    output.flush()
    os.fsync(output.fileno())
    if output.tell() != size:
        raise IncompleteDownload("文件不完整")


def download(entry, partial, control):
    size = entry["size"]
    if partial.is_symlink() or (partial.exists() and (not partial.is_file() or partial.stat().st_nlink > 1)):
        raise ValueError("无法使用下载缓存")
    offset = partial.stat().st_size if partial.exists() else 0
    if offset >= size:
        if verified(partial, entry, control):
            return
        partial.unlink()
        offset = 0
    progress(control, DOWNLOAD, offset, size)
    request = urllib.request.Request(model_url(entry), headers={"Accept-Encoding": "identity"})
    if offset:
        request.add_header("Range", f"bytes={offset}-")
    try:
        with urllib.request.build_opener(SecureRedirect()).open(request, timeout=30) as response:
            status = getattr(response, "status", 200)
            if status == 206:
                if response.headers.get("Content-Range") != f"bytes {offset}-{size-1}/{size}":
                    raise ValueError("下载范围不匹配")
            elif status == 200:
                offset = 0  # The server ignored the Range header.
            else:
                raise ValueError("下载响应无效")
            progress(control)
            with partial.open("ab" if offset else "wb") as output:
                if output.tell() != offset:
                    raise ValueError("下载进度已改变")
                transfer(response, output, size, control, DOWNLOAD)
        if not verified(partial, entry, control):
            raise ValueError("模型 SHA-256 校验失败")
    except IncompleteDownload:
        raise
    except ValueError:
        partial.unlink(missing_ok=True)
        raise
    # A timeout, network disconnect or cancellation leaves resumable bytes.


def prepare_model(entry: dict, source: Path | None, directory: Path, control=None) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / entry["file"]
    if source is None and verified(target, entry, control):
        return target
    if source is None:
        partial = target.with_suffix(".gguf.partial")
        download(entry, partial, control)
        progress(control)
        partial.replace(target)
        return target
    if not source.is_file() or source.stat().st_size != entry["size"]:
        raise ValueError("模型大小不匹配")
    if source.resolve() == target.resolve():
        if not verified(target, entry, control):
            raise ValueError("模型 SHA-256 校验失败")
        return target
    fd, name = tempfile.mkstemp(dir=directory, suffix=".partial")
    partial = Path(name)
    try:
        with os.fdopen(fd, "wb") as output, source.open("rb") as file:
            transfer(file, output, entry["size"], control, IMPORT)
        if not verified(partial, entry, control):
            raise ValueError("模型 SHA-256 校验失败")
        progress(control)
        if not verified(target, entry, control):
            partial.replace(target)
    finally:
        partial.unlink(missing_ok=True)
    return target


def configure(mode: str, preset: int, rerank: bool, source: Path | None = None, control=None) -> None:
    if mode not in ("off", *OPTIONS) or preset not in range(len(THRESHOLDS)):
        raise ValueError("配置无效")
    progress(control)
    SUPPORT.mkdir(parents=True, exist_ok=True)
    with exclusive_setup():
        if mode != "off":
            prepare_model(catalog()[mode], source, SUPPORT / "Models", control)
        config = {"model": mode, "preset": preset, "rerank": rerank}
        fd, name = tempfile.mkstemp(dir=SUPPORT, suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                json.dump(config, file)
            progress(control)
            os.replace(name, SUPPORT / "settings.json")
        finally:
            Path(name).unlink(missing_ok=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("off", *OPTIONS))
    parser.add_argument("--preset", type=int, choices=range(3), default=1)
    parser.add_argument("--no-rerank", action="store_true")
    parser.add_argument("--import-file", type=Path)
    parser.add_argument("--progress", help=argparse.SUPPRESS)
    args = parser.parse_args()
    try:
        if args.progress:
            if os.name != "nt" or not re.fullmatch(r"Local\\Youxiawen-Model-\d+-\d+", args.progress):
                raise ValueError("进度通道无效")
            with mmap.mmap(-1, 8, tagname=args.progress) as control:
                configure(args.mode, args.preset, not args.no_rerank, args.import_file, control)
        else:
            configure(args.mode, args.preset, not args.no_rerank, args.import_file)
    except Cancelled:
        sys.exit(4)
    except Busy:
        sys.exit(5)
    except InvalidMirror:
        sys.exit(6)
    except IncompleteDownload:
        sys.exit(3)
    except ValueError:
        sys.exit(2)
    except (OSError, http.client.HTTPException):
        sys.exit(3)
