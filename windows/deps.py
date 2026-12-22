"""下载并校验 Windows 构建输入。只使用本机 tar.exe 解开已锁定的 7z 包。"""
import hashlib
from pathlib import Path
import subprocess
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "packaging"))
from fetch_deps import DEPS, FILES as COMMON  # noqa: E402

RIME = "rime-a251145-Windows-msvc-x64.7z"
OPENCC = "rime-deps-a251145-Windows-msvc-x64.7z"
ICE = "rime-ice-sources.tgz"
LLAMA = "llama-b13580-bin-win-cpu-x64.zip"
CUDA = "llama-b13580-bin-win-cuda-13.5-x64.zip"
CUDART = "cudart-llama-bin-win-cuda-13.5-x64.zip"
CUDA_FILES = {
    CUDA: ("https://github.com/ggml-org/llama.cpp/releases/download/b13580/" + CUDA,
           "b5abfa1ddd5087f58cfbcc8df3980b91ed4e805bf3ab0f05419a85674bfdbac0"),
    CUDART: ("https://github.com/ggml-org/llama.cpp/releases/download/b13580/" + CUDART,
             "c2bf4cc202bfbaaa7a0b75f5082457c3811326947bb216059b72839d844e9cba"),
}
PYTHON = "python-3.14.11-embed-amd64.zip"
LLVM = "llvm-mingw-20261215-ucrt-x86_64.zip"
RIME_RELEASE = "https://github.com/rime/librime/releases/download/1.16.0/"
FILES = {
    ICE: COMMON[ICE],
    "librime-1.16.0.tgz": COMMON["librime-1.16.0.tgz"],
    RIME: (RIME_RELEASE + RIME, "c81dbb8e2b7e17a7e5b3fcaa5729790b8f7bab2d35555190352d0611c4025c50"),
    OPENCC: (RIME_RELEASE + OPENCC, "8ddfa46881a8f20c37fbbfdc3b9d0e9c5f7958f486cce4335a18be6ea8277af2"),
    "opencc.LICENSE": (
        "https://raw.githubusercontent.com/BYVoid/OpenCC/ver.1.1.9/LICENSE",
        "b534e465949558eec2597b04f5092b5e161236a68dfbfd04d547592ac3964308"),
    "json.hpp": (
        "https://raw.githubusercontent.com/nlohmann/json/v3.12.0/single_include/nlohmann/json.hpp",
        "aaf127c04cb31c406e5b04a63f1ae89369fccde6d8fa7cdda1ed4f32dfc5de63"),
    "nlohmann.LICENSE": (
        "https://raw.githubusercontent.com/nlohmann/json/v3.12.0/LICENSE.MIT",
        "46a65cffd1ea955132d95a8dd921640714a8d6b537d2e4e482d31145ae95b603"),
    "rime-lua.LICENSE": (
        "https://raw.githubusercontent.com/hchunhui/librime-lua/68f9c36/LICENSE",
        "c6bd4f58b13ae9d45c5e53adddeea5049114a25862797c6c6f64920431eea249"),
    "rime-octagram.LICENSE": (
        "https://raw.githubusercontent.com/lotem/librime-octagram/dfcc151/LICENSE",
        "8ceb4b9ee5adedde47b31e975c1d90c73ad27b6b165a1dcd80c7c545eb65b903"),
    "rime-predict.LICENSE": (
        "https://raw.githubusercontent.com/rime/librime-predict/920bd41/LICENSE",
        "9b1bbdf15a381884b47dfd9422e68f6382170b2841c476afc076f2d448c7a59f"),
    LLVM: (
        "https://github.com/mstorsjo/llvm-mingw/releases/download/20261215/" + LLVM,
        "3a8a99a53ba23f48e8f9c41214e3170a97aeb1b0b7d9dd2eb4e2c514669a2797"),
    PYTHON: (
        "https://www.python.org/ftp/python/3.14.11/" + PYTHON,
        "52b9775fe08eb7344068fb2ea161482cd78fdccbbe921603271cd60aaaec5964"),
    LLAMA: (
        "https://github.com/ggml-org/llama.cpp/releases/download/b13580/" + LLAMA,
        "227b0c48d9f150eaa96b9fe5f62cd58809cb7075fe365225db90bdf5d8e51159"),
    "llama.LICENSE": (
        "https://raw.githubusercontent.com/ggml-org/llama.cpp/b13580/LICENSE",
        "94f29bbed6a22c35b992c5c6ebf0e7c92f13b836b90f36f461c9cf2f0f1d010d"),
}


def digest(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def fetch(offline=False, *, cuda=False):
    DEPS.mkdir(parents=True, exist_ok=True)
    files = {**FILES, **CUDA_FILES} if cuda else FILES
    for name, (url, expected) in files.items():
        dest = DEPS / name
        if dest.exists():
            if dest.is_symlink() or digest(dest) != expected:
                raise ValueError(f"构建缓存校验失败，请检查 {dest}")
        elif offline:
            raise FileNotFoundError(f"离线构建缺少 {dest}")
        else:
            partial = dest.with_suffix(dest.suffix + ".part")
            subprocess.run(["curl.exe", "--proto", "=https", "--proto-redir", "=https",
                            "-fsSL", "--retry", "3", "--connect-timeout", "20",
                            "--max-time", "1200", "-o", partial, url], check=True)
            if digest(partial) != expected:
                raise ValueError(f"下载校验失败 {name}")
            partial.replace(dest)
        print(f"已校验 {name}", flush=True)


if __name__ == "__main__":
    fetch()
