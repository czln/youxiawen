#!/usr/bin/env python3
"""Verify final archives with a synthetic macOS home and no input source or login item changes."""
import argparse
import hashlib
from pathlib import Path
import plistlib
import subprocess
import tempfile
import zipfile

from inference import probe

ROOT = Path(__file__).resolve().parents[2]
PACKAGES = ROOT / "build/standalone"
LABEL = "local.inputmethod.BlueRows.ai"
SOURCE_INFO = plistlib.loads((ROOT / "ime/Info.plist").read_bytes())


def run(*args, expected=0, cwd=None):
    result = subprocess.run(args, cwd=cwd, capture_output=True, text=True, timeout=150)
    if result.returncode != expected:
        raise RuntimeError(f"Exit {result.returncode} instead of {expected} for {args}:\n"
                           f"{result.stdout[-1000:]}\n{result.stderr[-1000:]}")
    return result.stdout


def unpack(work, filename, hashes):
    src = PACKAGES / filename
    with src.open("rb") as f:
        assert hashlib.file_digest(f, "sha256").hexdigest() == hashes[filename]
    verify_zip_name(src, "有下文安装器.app")
    folder = work / src.stem
    run("/usr/bin/ditto", "-x", "-k", src, folder)
    app, = folder.glob("*.app")
    verify_signature(app)
    verify_brand(app, "有下文安装器", "YouxiawenSetup", ".setup")
    resources = app / "Contents/Resources"
    verify_zip_name(resources / "Youxiawen.zip", "有下文.app")
    assert (resources / "Models").is_dir() == (filename == "有下文-离线版.zip")
    with (resources / "Youxiawen.zip").open("rb") as f:
        assert hashlib.file_digest(f, "sha256").hexdigest() == (resources / "Youxiawen.sha256").read_text().strip()
    return app / "Contents/MacOS/YouxiawenSetup"


def verify_zip_name(archive, root):
    # Check the standard ZIP decoding path as well as macOS ditto extraction.
    with zipfile.ZipFile(archive) as z:
        assert {p.split("/", 1)[0] for p in z.namelist()} == {root}
        assert z.getinfo(root + "/Contents/Info.plist").flag_bits & 0x800


def verify_signature(app):
    run("/usr/bin/codesign", "--verify", "--deep", "--strict", app)


def verify_brand(app, name, executable, suffix=""):
    contents = app / "Contents"
    res = contents / "Resources"
    info = plistlib.loads((contents / "Info.plist").read_bytes())
    identifier = "local.inputmethod.BlueRows"
    assert app.name == name + ".app"
    assert info["CFBundleDisplayName"] == info["CFBundleName"] == name
    assert info["CFBundleIdentifier"] == identifier + suffix
    assert info["CFBundleExecutable"] == executable and (contents / "MacOS" / executable).is_file()
    for key in ("CFBundleShortVersionString", "CFBundleVersion"):
        assert info[key] == SOURCE_INFO[key], (app.name, key, info[key], SOURCE_INFO[key])
    assert int(info["CFBundleVersion"]) > 8
    assert not (res / "Rime.icns").exists() and not (res / "rime.pdf").exists()
    icons = ["Youxiawen.icns"]
    assert info["CFBundleIconFile"] == icons[0]
    if not suffix:
        source = identifier + ".Hans"
        assert info["TISInputSourceID"] == identifier
        assert info["InputMethodConnectionName"] == identifier + "_Connection"
        modes = info["ComponentInputModeDict"]
        assert modes["tsVisibleInputModeOrderedArrayKey"] == [source]
        mode = modes["tsInputModeListKey"][source]
        assert mode["TISInputSourceID"] == source
        icons.extend(["YouxiawenMenu.pdf", "YouxiawenPalette.pdf"])
        assert info["tsInputMethodIconFileKey"] == mode["tsInputModeMenuIconFileKey"] == icons[1]
        assert mode["tsInputModePaletteIconFileKey"] == icons[2]
        for lang in ("zh-Hans", "en"):
            strings = res / f"{lang}.lproj/InfoPlist.strings"
            labels = plistlib.loads(run("plutil", "-convert", "xml1", "-o", "-", strings).encode())
            assert all(labels[k] == name for k in ("CFBundleName", "CFBundleDisplayName", identifier, source))
    for icon in icons:
        assert (res / icon).read_bytes() == (ROOT / "ime/Brand" / icon).read_bytes()


def exercise(work, inference, offline, launchd=False, backend_smoke=None):
    hashes = {name: sha for sha, name in (line.split() for line in (PACKAGES / "SHA256SUMS").read_text().splitlines())}
    setup = unpack(work, "有下文-安装器.zip", hashes)
    full = unpack(work, "有下文-离线版.zip", hashes) if offline else None
    if full:
        assert (setup.parents[1] / "Resources/Youxiawen.sha256").read_bytes() == \
            (full.parents[1] / "Resources/Youxiawen.sha256").read_bytes()
    print("Verified distribution checksums and extracted signatures", flush=True)
    installed = work / "账户 & Test <A>"
    installed.mkdir()
    marker = installed / ".bluerows-test"
    run(setup, "--test-root", installed, "basic", expected=1)
    assert not (installed / "Library").exists()
    marker.write_text("isolated")
    app = installed / "Library/Input Methods/有下文.app"
    binary = app / "Contents/MacOS/Youxiawen"
    helper = app / "Contents/Helpers/有下文 AI 设置.app/Contents/MacOS/YouxiawenSetup"
    profile = installed / "Library/Application Support/BlueRowsIME"
    models = profile / "Models"
    plist = installed / f"Library/LaunchAgents/{LABEL}.plist"

    def action(tool, *args, expected=0):
        return run(tool, "--test-root", installed, *args, expected=expected, cwd=work)

    action(setup, "basic")
    verify_signature(app)
    verify_brand(app, "有下文", "Youxiawen")
    verify_brand(helper.parents[2], "有下文 AI 设置", "YouxiawenSetup", ".settings")
    print("Packaged versions, names, icon files and IMK identifiers passed", flush=True)
    print("升级后请实机核对输入菜单中的名称和图标，以及光标旁的切换提示和展开列表中的「下」图标。", flush=True)
    assert binary.is_file() and helper.is_file() and not plist.exists() and not models.exists()
    assert (profile / "custom_phrase.txt").read_bytes() == b""
    assert not (profile / "rime_ice.userdb").exists(), "installer must not teach its smoke test to the user"
    assert (profile.stat().st_mode & 0o777) == 0o700
    assert not (profile / "ai_history.jsonl").exists()
    run(binary, "--smoke-first-run", work / "另一个空白目录")
    sentinels = {"custom_phrase.txt": "个人短语\tgrdy\t1\n", "ai_history.jsonl": '{"text":"测试历史"}\n',
                 "build/public-dictionary.json": '{"fake":"keep-installed-version"}',
                 "rime_ice.userdb/preserve": "user database", "lua/cold_word_drop/hide_words.lua": "return {}"}
    for relative, text in sentinels.items():
        path = profile / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    lua = profile / "lua/number_translator.lua"
    lua.unlink()
    action(setup, "basic")
    assert lua.is_file()
    assert all((profile / f).read_text() == text for f, text in sentinels.items())
    (profile / "ai_history.jsonl").rename(profile / "history-sentinel")
    print("Empty install, private data preservation, repair, offline nine-candidate smoke passed", flush=True)

    invalid = profile / "lua/date_translator.lua"
    invalid.unlink()
    trap = work / "outside"
    trap.write_text("untouched")
    invalid.symlink_to(trap)
    action(setup, "basic", expected=1)
    assert trap.read_text() == "untouched" and binary.exists()
    invalid.unlink()
    run(binary, "--prepare-profile", profile)
    assert invalid.is_file()
    # An unavailable model on an existing install cannot change the current mode.
    action(helper, "light", expected=1)
    assert not plist.exists()
    if backend_smoke:
        # Real locked model is loaded only in the isolated account. Backend
        # selection is exercised through the installer and installed settings.
        action(helper, "light", "--model-file", backend_smoke, "--cpu")
        cfg = plistlib.loads(plist.read_bytes())
        args = cfg["ProgramArguments"]
        assert args[args.index("--n-gpu-layers") + 1] == "0"
        assert args[args.index("--llama-port") + 1] == "0"
        probe(cfg)
        action(helper, "light")
        cfg = plistlib.loads(plist.read_bytes())
        args = cfg["ProgramArguments"]
        assert args[args.index("--n-gpu-layers") + 1] == "99"
        assert args[args.index("--llama-port") + 1] == "0"
        assert len(list(models.glob("*.gguf"))) == 1
        print("CPU inference, GPU selection and model reuse passed; physical Metal acceleration not asserted", flush=True)
        action(helper, "basic")
        assert not plist.exists() and list(models.glob("*.gguf"))
    if full:
        for selection, expected in [("light", "0.6B"), ("standard", "1.7B")]:
            action(full, selection)
            verify_signature(app)
            cfg = plistlib.loads(plist.read_bytes())
            assert cfg["Label"] == LABEL and Path(cfg["WorkingDirectory"]).samefile(profile)
            args = cfg["ProgramArguments"]
            assert Path(cfg["EnvironmentVariables"]["HOME"]).samefile(installed)
            assert cfg["EnvironmentVariables"]["PATH"] == "/usr/bin:/bin:/usr/sbin:/sbin"
            assert all(Path(value).resolve().is_relative_to(installed) for value in args if value.startswith("/"))
            assert (plist.stat().st_mode & 0o777) == 0o600
            assert args[1:4] == ["-I", "-S", "-B"] and "--corpus" not in args
            assert args[args.index("--host") + 1] == "127.0.0.1"
            model = Path(args[args.index("--model") + 1])
            assert expected in model.name and (models / "selected.txt").read_text() == model.name
            assert (model.stat().st_mode & 0o777) == 0o600
            assert not (profile / "ai_history.jsonl").exists()
            if inference:
                probe(cfg, launchd=launchd)
            print("Verified standalone", selection, flush=True)
        # Same-size corruption must be rejected by the runtime and the installer.
        with model.open("r+b") as f:
            f.write(b"BAD!")
        run(args[0], "-I", "-S", "-B", "-c",
            "import sys;sys.path.insert(0,sys.argv[1]);import ai_resources as r;"
            "r.verified_engine(r.Path(sys.argv[2]))", str(Path(args[4]).parent), model, expected=1)
        action(helper, "standard", expected=1)
        action(helper, "light")
        assert "0.6B" in (models / "selected.txt").read_text()
        model.unlink()
        run(binary, "--smoke", work / "模型损坏后仍可打字")
        action(helper, "basic")
        assert not plist.exists() and not (models / "selected.txt").exists() and list(models.glob("*.gguf"))
        action(helper, "light")
        assert plist.exists()
    (profile / "history-sentinel").rename(profile / "ai_history.jsonl")
    action(setup, "uninstall", "--delete-models")
    assert not app.exists() and not plist.exists() and not list(models.glob("*.gguf"))
    assert all((profile / f).read_text() == text for f, text in sentinels.items())
    assert not any(profile.glob(".install-*"))
    print("Uninstall preserves all user sentinels, removes managed app, plist and selected models", flush=True)

    # Network is always disabled in staged mode. It must still install basic typing.
    action(setup, "light", expected=3)
    assert binary.is_file() and not plist.exists()
    verify_signature(app)
    run(binary, "--smoke", work / "断网首装")
    # A broken payload is rejected before touching a working copy.
    with (setup.parents[1] / "Resources/Youxiawen.zip").open("ab") as f:
        f.write(b"corrupt")
    before = binary.stat().st_ino
    action(setup, "basic", expected=1)
    assert binary.stat().st_ino == before
    verify_signature(app)
    print("No-network fallback, rejection of altered setup payload and links passed", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline", action="store_true", help="also verify the offline ZIP and both model installs")
    parser.add_argument("--inference", action="store_true", help="run both model servers on temporary loopback ports")
    parser.add_argument("--launchd", action="store_true", help="test inference using a unique temporary launchd job")
    parser.add_argument("--backend-smoke", type=Path, help="validate CPU inference using locked light GGUF; switch to GPU configuration")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="bluerows-check-") as folder:
        exercise(Path(folder).resolve(), args.inference or args.launchd, args.offline or args.inference or args.launchd, args.launchd, args.backend_smoke)
