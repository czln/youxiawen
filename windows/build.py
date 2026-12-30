"""构建 Windows x64 输入法。所有临时词库和测试账户只位于 build/。"""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile

from deps import CUDA, CUDART, DEPS, HERE, ICE, LLAMA, LLVM, OPENCC, PYTHON, RIME, ROOT, digest, fetch
from prepare import TOOLS, chinese_words, copy, models, public_profile

OUT = ROOT / "build/windows"
NATIVE = OUT / "x64"
BIN = NATIVE / "bin"
BIN32 = OUT / "x86/bin"
SDK = OUT / "sdk"
TOOLCHAIN = DEPS / Path(LLVM).stem


def run(*args, **kwargs):
    subprocess.run(args, check=True, **kwargs)


def unpack_sdk():
    SDK.mkdir(parents=True, exist_ok=True)
    tar = Path(os.environ["SystemRoot"]) / "System32/tar.exe"
    run(tar, "-xf", DEPS / RIME, "-C", SDK, "dist/include", "dist/lib/rime.dll")
    run(tar, "-xf", DEPS / OPENCC, "-C", SDK, "share/opencc")
    if not (TOOLCHAIN / "bin/i686-w64-mingw32-clang++.exe").is_file():
        run(tar, "-xf", DEPS / LLVM, "-C", DEPS)


def native():
    for architecture, compiler in (("x64", "x86_64"), ("x86", "i686")):
        out = OUT / architecture
        prefix = (TOOLCHAIN / "bin" / f"{compiler}-w64-mingw32-").as_posix()
        args = [f"-DRIME_INCLUDE={SDK / 'dist/include'}", f"-DDEPS={DEPS}"] if architecture == "x64" else []
        run("cmake", "-S", HERE, "-B", out, "-G", "Ninja", "-DCMAKE_BUILD_TYPE=Release",
            "-DCMAKE_SYSTEM_NAME=Windows", f"-DCMAKE_SYSTEM_PROCESSOR={architecture}",
            f"-DCMAKE_CXX_COMPILER={prefix}clang++.exe", f"-DCMAKE_RC_COMPILER={prefix}windres.exe", *args)
        run("cmake", "--build", out, "--parallel", "4")


def public_data(work, app):
    with tarfile.open(DEPS / ICE) as archive:
        # Only the upstream public sources, never a local Rime installation.
        for member in archive:
            parts = Path(member.name).parts
            if (member.isfile() and len(parts) >= 2 and parts[0] == "rime-ice-2026.06.30"
                    and ".." not in parts and (parts[1] in {"cn_dicts", "en_dicts", "lua", "opencc"}
                                               or member.name.endswith((".yaml", "/LICENSE")))):
                archive.extract(member, work, filter="data")
    ice = work / "rime-ice-2026.06.30"
    (ice / "default.custom.yaml").write_text(
        "patch:\n  schema_list:\n    - schema: rime_ice\n  menu/page_size: 9\n", encoding="utf-8")
    copy(HERE / "src/capitalized_word.lua", ice / "lua/capitalized_word.lua")
    (ice / "rime_ice.custom.yaml").write_text(
        'patch:\n  "engine/translators/@before 0": "lua_translator@*capitalized_word"\n', encoding="utf-8")
    copy(SDK / "dist/lib/rime.dll", app / "rime.dll")
    run(BIN / "rime_smoke.exe", "deploy", app / "rime.dll", SDK / "share", ice)
    profile = app / "Resources/Profile"
    public_profile(ice, profile)
    for src in (SDK / "share/opencc").iterdir():
        if src.suffix in {".json", ".ocd2"}:
            copy(src, profile / "opencc" / src.name)
    licenses = app / "Licenses"
    copy(ice / "LICENSE", licenses / "rime-ice.txt")
    copy(DEPS / "opencc.LICENSE", licenses / "OpenCC.txt")
    for name in ("nlohmann", "rime-lua", "rime-octagram", "rime-predict"):
        copy(DEPS / f"{name}.LICENSE", licenses / f"{name}.txt")
    copy(TOOLCHAIN / "LICENSE.TXT", licenses / "llvm-mingw.txt")
    copy(ROOT / "ime/LICENSE.txt", licenses / "Youxiawen.txt")
    with tarfile.open(DEPS / "librime-1.16.0.tgz") as archive:
        (licenses / "librime.txt").write_bytes(archive.extractfile("librime-1.16.0/LICENSE").read())
    run(BIN / "rime_smoke.exe", "test", app / "rime.dll", profile, work / "临时账户 空白词库")
    return ice


def ai_runtime(ice, app, *, cuda=False):
    ai = app / "Resources/AI"
    for module in TOOLS:
        copy(ROOT / f"tools/{module}.py", ai / f"tools/{module}.py")
    for module in ("worker", "model_store"):
        copy(HERE / f"{module}.py", ai / f"tools/{module}.py")
    (ai / "models.json").write_text(json.dumps(list(models()), indent=2) + "\n", encoding="utf-8")
    with zipfile.ZipFile(DEPS / PYTHON) as bundle:
        for name in ("python.exe", "python314.dll", "python3.dll", "python314.zip", "python314._pth",
                     "vcruntime140.dll", "vcruntime140_1.dll", "_socket.pyd", "_ssl.pyd", "select.pyd",
                     "_hashlib.pyd", "_ctypes.pyd", "libffi-8.dll", "libcrypto-3.dll", "libssl-3.dll",
                     "_queue.pyd", "_decimal.pyd", "unicodedata.pyd", "_bz2.pyd", "_lzma.pyd",
                     "_zstd.pyd", "pyexpat.pyd", "_uuid.pyd"):
            bundle.extract(name, ai / "python")
        (app / "Licenses/Python.txt").write_bytes(bundle.read("LICENSE.txt"))
    with zipfile.ZipFile(DEPS / LLAMA) as bundle:
        for name in bundle.namelist():
            if name in {"ggml.dll", "ggml-base.dll", "llama-common.dll", "llama.dll", "libomp.dll",
                        "llama-server.exe", "llama-server-impl.dll", "mtmd.dll"} or (
                        name.startswith("ggml-cpu-") and name.endswith(".dll")):
                bundle.extract(name, ai / "bin")
        (app / "Licenses/LLVM-OpenMP.txt").write_bytes(bundle.read("LICENSE-LLVM-OpenMP"))
    if cuda:
        # Both archives use the exact same b13580 CPU/server binaries. Keep
        # the optional GPU DLLs separate so the fallback cannot reload them.
        gpu = ai / "bin/cuda"
        with zipfile.ZipFile(DEPS / CUDA) as bundle:
            for name in ("ggml-base.dll", "ggml.dll", "llama.dll", "llama-server-impl.dll"):
                if bundle.read(name) != (ai / "bin" / name).read_bytes():
                    raise ValueError(f"CUDA 后端与推理引擎不匹配 {name}")
            bundle.extract("ggml-cuda.dll", gpu)
        with zipfile.ZipFile(DEPS / CUDART) as bundle:
            for name in ("cublas64_13.dll", "cublasLt64_13.dll", "cudart64_13.dll"):
                bundle.extract(name, gpu)
    copy(DEPS / "llama.LICENSE", app / "Licenses/llama.cpp.txt")
    lexicon = ai / "lexicon"
    for table in ("rime_ice.dict.yaml", "cn_dicts/8105.dict.yaml"):
        copy(ice / table, lexicon / table)
    vocab = chinese_words.load_vocab(ice / "rime_ice.dict.yaml")
    if len(vocab) < 1_000_000:
        raise ValueError(f"公共词表不完整，共 {len(vocab)} 词")
    vocab.save_binary(lexicon / "compact_vocab.bin")
    print(f"公共词表 {len(vocab):,} 词", flush=True)
    run(ai / "python/python.exe", "-I", "-S", "-B", ai / "tools/worker.py", "--check")


def archive(app, destination):
    files = sorted(path for path in app.rglob("*") if path.is_file())
    forbidden = {"user.yaml", "installation.yaml", "custom_phrase.txt", "corpus_extract.py"}
    for path in files:
        if path.is_symlink() or path.name in forbidden or path.suffix in {
                ".gguf", ".jsonl", ".sqlite", ".log", ".pyc", ".pdb"} or any(
                part.lower().endswith(".userdb") for part in path.relative_to(app).parts):
            raise ValueError(f"禁止打包 {path}")
    manifest = app / "SHA256SUMS"
    manifest.write_text("".join(f"{digest(p)}  {p.relative_to(app).as_posix()}\n" for p in files),
                        encoding="utf-8")
    package_path = destination / "Youxiawen-Windows-x64.zip"
    pending = package_path.with_suffix(".zip.part")
    with zipfile.ZipFile(pending, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as output:
        for path in [*files, manifest]:
            output.write(path, path.relative_to(app.parent))
    with zipfile.ZipFile(pending) as package:
        if bad := package.testzip():
            raise RuntimeError(f"ZIP 校验失败 {bad}")
    pending.replace(package_path)
    (destination / "SHA256SUMS").write_text(f"{digest(package_path)}  {package_path.name}\n", encoding="utf-8")
    print(package_path, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline", action="store_true", help="只读取已校验的下载缓存")
    parser.add_argument("--cuda", action="store_true", help="在 cuda 子目录构建带 NVIDIA 加速和 CPU 回退的版本")
    parser.add_argument("--native-only", action="store_true", help="只编译原生程序和测试")
    args = parser.parse_args()
    if sys.platform != "win32" or sys.maxsize < 2**32:
        parser.error("需要 64 位 Windows 和 64 位 Python")
    fetch(args.offline, cuda=args.cuda and not args.native_only)
    unpack_sdk()
    native()
    if args.native_only:
        return
    destination = OUT / "cuda" if args.cuda else OUT
    destination.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=OUT) as staging:
        work = Path(staging)
        app = work / "Youxiawen"
        ice = public_data(work, app)
        ai_runtime(ice, app, cuda=args.cuda)
        for name in ("Youxiawen.exe", "YouxiawenEngine.exe", "YouxiawenTIP.dll"):
            copy(BIN / name, app / name)
        copy(BIN32 / "YouxiawenTIP32.dll", app / "YouxiawenTIP32.dll")
        # Windows PowerShell 5.1 needs a BOM for Chinese script messages.
        (app / "Setup.ps1").write_text((HERE / "Setup.ps1").read_text(encoding="utf-8-sig"),
                                      encoding="utf-8-sig")
        copy(ROOT / "docs/windows.md", app / "README.md")
        archive(app, destination)
        shutil.copytree(app, destination / app.name, dirs_exist_ok=True)


if __name__ == "__main__":
    main()
