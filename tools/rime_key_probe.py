"""Optional macOS replay of synthetic pinyin with the public standalone build."""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
import hashlib
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile

BUILD = Path(__file__).resolve().parents[1] / "build"
MAX_KEYS = 128
RIME = "librime-1.16.0"
HEADER_SHA256 = "6eb5629162c44761e7b878f1b122f464de5c8685bd3cd5ac1e8519badc6d6424"
CONTENTS = "有下文.app/Contents/"
# Accept only paths issued by a live public_profile(), never a real user directory.
_active: dict[Path, Path] = {}
# Match packaging/prepare.py's public profile and lexicon only. No user DB or model.
ASSETS = re.compile(
    r"Frameworks/(?:librime\.1|rime-plugins/librime-(?:lua|octagram|predict))\.dylib|"
    r"Resources/AI/lexicon/(?:compact_vocab\.bin|cn_dicts/8105\.dict\.yaml|rime_ice\.dict\.yaml)|"
    r"Resources/Profile/(?:build/(?:default\.yaml|(?:rime_ice|melt_eng|radical_pinyin)"
    r"\.(?:schema\.yaml|(?:table|prism|reverse)\.bin))|lua/(?:lunar\.db|(?:\w+/)*\w+\.lua)|"
    r"opencc/(?:emoji\.json|emoji\.txt|others\.txt)|en_dicts/(?:cn_en\.txt|\w+\.dict\.yaml))"
)


def _public_assets(work: Path) -> Path:
    for kind in ("online", "offline"):
        payload = BUILD / "standalone" / kind / "有下文安装器.app/Contents/Resources/Youxiawen.zip"
        if payload.is_file():
            break
    else:
        raise FileNotFoundError("Rime probe needs the public installer from python3 -B packaging/build.py")
    with payload.open("rb") as stream:
        expected = payload.with_suffix(".sha256").read_text().strip()
        if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
            raise ValueError("Standalone installer payload SHA-256 mismatch")
        stream.seek(0)
        with zipfile.ZipFile(stream) as archive:
            for entry in archive.infolist():
                if entry.filename.startswith(CONTENTS) and ASSETS.fullmatch(entry.filename[len(CONTENTS):]):
                    archive.extract(entry, work)
    return work / CONTENTS


def _prepare(work: Path) -> Path:
    contents = _public_assets(work)
    # packaging/build.py normally keeps only the pinned source tarball.
    header = BUILD / "deps" / RIME / "src/rime_api.h"
    if header.is_file():
        data = header.read_bytes()
    else:
        with tarfile.open(BUILD / "deps" / f"{RIME}.tgz") as source:
            data = source.extractfile(f"{RIME}/src/rime_api.h").read()
    if hashlib.sha256(data).hexdigest() != HEADER_SHA256:
        raise ValueError("Unexpected librime API header")
    (work / "rime_api.h").write_bytes(data)
    try:
        subprocess.run(["/usr/bin/xcrun", "--sdk", "macosx", "clang", "-I", work,
                        Path(__file__).with_suffix(".c"), contents / "Frameworks/librime.1.dylib",
                        f"-Wl,-rpath,{contents / 'Frameworks'}", "-o", work / "probe"],
                       cwd=work, env=_env(work), capture_output=True, check=True, timeout=60)
    except subprocess.SubprocessError:
        raise RuntimeError("Could not compile the Rime probe. Check Xcode and the standalone build.") from None
    return contents / "Resources/Profile"


def _env(home: Path) -> dict:
    return {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(home), "TMPDIR": str(home),
            "CFFIXED_USER_HOME": str(home)}


def _one(profile: Path, home: Path, keys: str) -> dict:
    # These two readers require their data under user_data_dir.
    user = home / "user"
    for name in ("lua/lunar.db", "en_dicts/cn_en.txt"):
        (user / name).parent.mkdir(parents=True)
        shutil.copyfile(profile / name, user / name)
    try:
        output = subprocess.check_output([home.parent / "probe", profile, user], input=keys.encode(),
                                         cwd=home, env=_env(home), stderr=subprocess.DEVNULL, timeout=10)
    except subprocess.TimeoutExpired:
        raise RuntimeError("Rime probe exceeded 10 seconds for one sequence") from None
    except subprocess.CalledProcessError as error:
        if error.returncode == 2:
            raise RuntimeError("Could not load the public rime_ice profile and Lua module") from None
        if error.returncode == 6:
            raise ValueError("Rime could not select the requested candidate") from None
        raise RuntimeError(f"Rime probe failed with exit code {error.returncode}") from None
    preview, *candidates, partial, commit = output.decode().split("\0")
    return {"keys": keys, "preview": preview, "candidates": candidates,
            "partial": partial == "1", "commit": commit if partial == "0" else ""}


@contextmanager
def public_profile() -> Iterator[Path]:
    """Share a temporary public profile, sibling AI lexicon and compiled probe."""
    if sys.platform != "darwin":
        raise RuntimeError("The optional Rime key probe requires macOS")
    with tempfile.TemporaryDirectory(prefix="yxw-rime-") as tmp:
        work = Path(tmp).resolve()
        profile = _prepare(work)
        _active[profile] = work
        try:
            yield profile
        finally:
            del _active[profile]


def probe(keys: list[str], *, profile: Path | None = None) -> list[dict]:
    """Type each pinyin sequence in a fresh session. A final digit replaces Space.

    For each string k the cost is len(k) for a numbered choice or len(k) + 1 for plain pinyin.
    """
    if not isinstance(keys, list) or any(
        not isinstance(k, str) or not re.fullmatch(rf"[a-z]{{1,{MAX_KEYS}}}[1-9]?", k) for k in keys
    ):
        raise ValueError(f"Expected 1–{MAX_KEYS} lowercase ASCII letters per sequence and an optional digit 1–9")
    if not keys:
        return []
    results = []
    with public_profile() if profile is None else nullcontext(profile) as current:
        if current not in _active:
            raise ValueError("Pass the path from an active public_profile() context")
        for k in keys:
            # Reopening a session alone still shares learned candidates via userdb.
            with tempfile.TemporaryDirectory(dir=_active[current]) as home:
                results.append(_one(current, Path(home), k))
    return results
