#!/usr/bin/env python3
"""Fetch only the pinned build inputs. Never execute a downloaded installer."""
import hashlib
import subprocess
from pathlib import Path

DEPS = Path(__file__).resolve().parents[1] / "build/deps"
LLAMA = "171527522610996f5f0acf12334e185156ca8f44"
FILES = {
    "llama-1.1.0.tar.gz": (
        f"https://codeload.github.com/ggml-org/llama.cpp/tar.gz/{LLAMA}",
        "00fe7d900aac2906edb7fee0a11c7255709f72c022ac1ba54a58984562eaf60c"),
    "librime-1.16.0.tgz": (
        "https://codeload.github.com/rime/librime/tar.gz/refs/tags/1.16.0",
        "9d6469246d3f0c3b94ebc05a5299fb2e65fdd3600179617df15eacafa1085788"),
    "Squirrel-1.1.2.pkg": (
        "https://github.com/rime/squirrel/releases/download/1.1.2/Squirrel-1.1.2.pkg",
        "614746013212937623d5bbab9901e9c43d1ec937aa32307d6b6092a05e308287"),
    "rime-ice-sources.tgz": (
        "https://codeload.github.com/iDvel/rime-ice/tar.gz/refs/tags/2026.06.30",
        "ae1d8af6f4525e2454dd0afc7f583833d5a534e22889fb31ad62bace92fa1177"),
    "python-3.12.13.tar.gz": (
        "https://github.com/astral-sh/python-build-standalone/releases/download/20260510/"
        "cpython-3.12.13%2B20260510-aarch64-apple-darwin-install_only_stripped.tar.gz",
        "55bc1a5edbc8ac4da0081f4f5731ed2d1ed10c57cb37a820b2a0dbc7cad742e9"),
}


def main():
    DEPS.mkdir(parents=True, exist_ok=True)
    for name, (url, expected) in FILES.items():
        target = DEPS / name
        path = target if target.exists() else target.with_name(name + ".partial")
        if path != target:
            subprocess.run(["/usr/bin/curl", "--proto", "=https", "--proto-redir", "=https",
                            "-fLSs", "--retry", "3", "--connect-timeout", "20",
                            "--max-time", "3600", "-C", "-", "-o", path, url], check=True)
        actual = hashlib.sha256(path.read_bytes()).hexdigest()
        if actual != expected:
            if path != target:
                path.unlink()
            raise SystemExit(f"{path} SHA-256 mismatch: {actual}")
        if path != target:
            path.replace(target)
        print("Verified", name, flush=True)


if __name__ == "__main__":
    main()
