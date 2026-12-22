#!/usr/bin/env python3
"""Build signed, per-user Apple Silicon test installers. Does not install or register anything."""
import argparse
import hashlib
import os
from pathlib import Path
import plistlib
import re
import shutil
import subprocess
import tempfile
import zipfile

import fetch_deps
from prepare import DEPS, ROOT, copy, offline_models, prepare

HERE = ROOT / "packaging"
OUTPUT = ROOT / "build/standalone"
IDENTITY = os.environ.get("SIGN_IDENTITY", "-")
APP_NAME = "有下文安装器.app"
SETTINGS_NAME = "有下文 AI 设置.app"
ICON = "Youxiawen.icns"


def run(*args, **kwargs):
    subprocess.run(args, check=True, **kwargs)


def sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def sign(path):
    run("codesign", "--force", "--sign", IDENTITY, "--timestamp=none", path)
    run("codesign", "--verify", "--strict", "--deep", path)


def archive(src, dest):
    # ditto can omit ZIP's UTF-8 flag even for Chinese paths. Keep the app
    # root and Unix executable modes readable by both macOS and other tools.
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as z:
        for entry in [src, *sorted(src.rglob("*"))]:
            if entry.is_symlink():
                raise ValueError(f"Unexpected link in application: {entry}")
            z.write(entry, entry.relative_to(src.parent),
                    compress_type=zipfile.ZIP_STORED if entry.suffix == ".zip" else None)


def extract(name, into):
    run("/usr/bin/tar", "-xzf", DEPS / name, "-C", into)


def build_engine():
    source = DEPS / f"llama.cpp-{fetch_deps.LLAMA}"
    binary = DEPS / "llama-build/bin/llama-server"
    stamp = DEPS / "llama.sha256"
    script = HERE / "build-llama.zsh"
    key = sha(script) + " " + sha(DEPS / "llama-1.1.0.tar.gz") + " "
    if (stamp.is_file() and binary.is_file() and (source / "LICENSE").is_file()
            and stamp.read_text() == key + sha(binary)):
        return
    for path in (source, DEPS / "llama-build"):
        if path.exists():
            shutil.rmtree(path)
    extract("llama-1.1.0.tar.gz", DEPS)
    run("/bin/zsh", script)
    stamp.write_text(key + sha(binary))


def check_binary(path):
    # Every non-system install name must resolve within the input method.
    linked = subprocess.check_output(["otool", "-arch", "arm64", "-L", path], text=True)
    for line in linked.splitlines()[1:]:
        dep = line.split(" (compatibility")[0].strip()
        if not dep.startswith(("/System/Library/", "/usr/lib/", "@rpath/librime",
                               "@loader_path/../librime", "@executable_path/../Frameworks/librime")):
            raise ValueError(f"{path} uses nonportable dependency: {dep}")
    build = subprocess.check_output(["vtool", "-arch", "arm64", "-show-build", path], text=True)
    versions = re.findall(r"minos (\d+)\.(\d+)", build)
    if not versions or any((int(a), int(b)) > (14, 0) for a, b in versions):
        raise ValueError(f"{path} exceeds macOS 14.0: {versions}")


def check_payload(app, scratch):
    contents = app / "Contents"
    ai = contents / "Resources/AI"
    info = plistlib.loads((contents / "Info.plist").read_bytes())
    if "BlueRowsAICtlScript" in info or not info.get("BlueRowsStandalone"):
        raise ValueError("Developer app accidentally included")
    # The input source and the per-mode menu and palette have separate icon keys.
    source_id = info["TISInputSourceID"] + ".Hans"
    mode = info["ComponentInputModeDict"]["tsInputModeListKey"][source_id]
    menu, palette = "YouxiawenMenu.pdf", "YouxiawenPalette.pdf"
    for owner, key, expected in ((info, "tsInputMethodIconFileKey", menu),
                                 (mode, "tsInputModeMenuIconFileKey", menu),
                                 (mode, "tsInputModePaletteIconFileKey", palette)):
        if owner.get(key) != expected:
            raise ValueError(f"Unexpected input source icon in {key}")
    for icon in (ICON, menu, palette):
        if sha(contents / "Resources" / icon) != sha(ROOT / "ime/Brand" / icon):
            raise ValueError(f"Unexpected input method icon: {icon}")
    forbidden = {"data", "corpus", "__pycache__", "site-packages", "Models", "user.yaml",
                 "installation.yaml", "custom_phrase.txt", "corpus_extract.py", "ime_ctl.sh",
                 "Rime.icns", "rime.pdf"}
    for file in app.rglob("*"):
        if file.is_symlink() or file.name in forbidden or file.suffix in {
                ".jsonl", ".gguf", ".userdb", ".log", ".sqlite", ".pyc", ".pem", ".key"}:
            raise ValueError(f"Unexpected payload: {file}")
        if not file.is_file():
            continue
        if file.name in ("Youxiawen", "YouxiawenSetup", "llama-server", "python3.12") or file.suffix == ".dylib":
            check_binary(file)
        data = file.read_bytes()
        if str(ROOT).encode() in data or str(Path.home()).encode() in data:
            raise ValueError(f"Build host path in {file}")
    env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(scratch)}
    run(contents / "MacOS/Youxiawen", "--smoke-first-run", scratch / "空白 用户", env=env, cwd=scratch)
    run(ai / "bin/python3.12", "-I", "-S", "-B", "-c", """
import sys
sys.path.insert(0, sys.argv[1])
import ai_daemon as ad, ai_resources, pinyin_dict
assert ai_resources.BUNDLED and ad.DEFAULT_CORPUS is None
vocab = ad.cw.load_vocab()
chars, _ = pinyin_dict.load_pinyin_table()
assert len(vocab) >= 1000000 and len(chars) >= 8000
assert "输入法" in vocab and ad.PinyinMatcher().is_full_pinyin_match("输入法", "shurufa")
assert all(p.startswith(str(ai_resources.ROOT) + "/") for p in sys.path), sys.path
print("Runtime vocabulary:", len(vocab), "words,", len(chars), "characters")
""", ai / "tools", env=env, cwd=scratch)


def make_gui(app, binary, ime, settings=False):
    contents = app / "Contents"
    res = contents / "Resources"
    name = app.stem
    ime_info = plistlib.loads((ime / "Contents/Info.plist").read_bytes())
    bundle = "local.inputmethod.BlueRows." + ("settings" if settings else "setup")
    copy(binary, contents / "MacOS/YouxiawenSetup")
    copy(ime / "Contents/Resources" / ICON, res / ICON)
    copy(ime / "Contents/Resources/AI/models.json", res / "models.json")
    info = {"CFBundleExecutable": "YouxiawenSetup", "CFBundleIdentifier": bundle,
            "CFBundleName": name, "CFBundleDisplayName": name, "CFBundleVersion": ime_info["CFBundleVersion"],
            "CFBundleShortVersionString": ime_info["CFBundleShortVersionString"], "CFBundlePackageType": "APPL",
            "CFBundleDevelopmentRegion": "zh-Hans", "NSPrincipalClass": "NSApplication",
            "NSHighResolutionCapable": True, "LSMinimumSystemVersion": "14.0",
            "NSAppTransportSecurity": {"NSAllowsLocalNetworking": True},
            "CFBundleIconFile": ICON}
    (contents / "Info.plist").write_bytes(plistlib.dumps(info))
    return res


def build(work, offline):
    sdk = subprocess.check_output(["xcrun", "--sdk", "macosx", "--show-sdk-path"], text=True).strip()
    extract("librime-1.16.0.tgz", work)
    extract("rime-ice-sources.tgz", work)
    run("pkgutil", "--expand-full", DEPS / "Squirrel-1.1.2.pkg", work / "Squirrel")
    extract("python-3.12.13.tar.gz", work)
    headers = work / "librime-1.16.0"
    ice = work / "rime-ice-2026.06.30"
    runtime = work / "Squirrel/Payload/Squirrel.app"
    lib = runtime / "Contents/Frameworks"
    ime = work / "有下文.app"
    res = ime / "Contents/Resources"
    run("xcrun", "--sdk", "macosx", "clang", "-isysroot", sdk, "-arch", "arm64", "-mmacosx-version-min=14.0",
        "-I", headers / "src", HERE / "compile-profile.c", lib / "librime.1.dylib",
        "-Wl,-rpath," + str(lib), "-o", work / "compile-profile")
    (ice / "default.custom.yaml").write_text("patch:\n  schema_list:\n    - schema: rime_ice\n  menu/page_size: 9\n")
    run(work / "compile-profile", runtime / "Contents/SharedSupport", ice)
    run("/bin/zsh", ROOT / "ime/build.zsh", ime, "--standalone",
        env=dict(os.environ, RIME_HEADERS=str(headers), RIME_RUNTIME_APP=str(runtime),
                 RIME_TEMPLATE=str(ice / "rime_ice.dict.yaml")))
    prepare(res, work, work / "python")
    for tool in ("python3.12", "llama-server"):
        sign(res / "AI/bin" / tool)
    binary = work / "YouxiawenSetup"
    run("xcrun", "swiftc", "-O", "-swift-version", "5", "-sdk", sdk, "-target", "arm64-apple-macos14",
        "-module-cache-path", Path(tempfile.gettempdir()) / "bluerows-swiftcache", "-file-prefix-map", f"{ROOT}=.",
        ROOT / "ime/StandaloneAI.swift", *sorted((HERE / "installer").glob("*.swift")), "-o", binary)
    helper = ime / "Contents/Helpers" / SETTINGS_NAME
    make_gui(helper, binary, ime, settings=True)
    sign(helper)
    sign(ime)
    check_payload(ime, work)
    package_installers(work, binary, ime, offline)


def package_installers(work, binary, ime, offline):
    installers = work / "output"
    app = installers / "online" / APP_NAME
    outer = make_gui(app, binary, ime)
    archive(ime, outer / "Youxiawen.zip")
    (outer / "Youxiawen.sha256").write_text(sha(outer / "Youxiawen.zip") + "\n")
    sign(app)
    archive(app, installers / "有下文-安装器.zip")
    if offline:
        full = installers / "offline" / APP_NAME
        shutil.copytree(app, full)
        offline_models(full / "Contents/Resources/Models")
        sign(full)
        archive(full, installers / "有下文-离线版.zip")
    archives = sorted(installers.glob("*.zip"))
    (installers / "SHA256SUMS").write_text("".join(f"{sha(p)}  {p.name}\n" for p in archives))
    OUTPUT.mkdir(parents=True, exist_ok=True)
    for source in installers.iterdir():
        previous = OUTPUT / source.name
        if source.is_dir():
            previous.mkdir(exist_ok=True)
            previous = previous / APP_NAME
            if previous.exists():
                previous.rename(work / ("previous-" + source.name))
            source = source / APP_NAME
        source.replace(previous)
    print(f"Installers: {OUTPUT}", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline", action="store_true", help="also package both local GGUFs from models/")
    args = parser.parse_args()
    fetch_deps.main()
    build_engine()
    with tempfile.TemporaryDirectory(prefix="pack-", dir=ROOT / "build") as directory:
        build(Path(directory), args.offline)
