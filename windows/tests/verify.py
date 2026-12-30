"""用合成文本验证解压后的 Windows 成品。不会注册输入法或读取用户配置。"""
from __future__ import annotations

import argparse
import hashlib
import json
import mmap
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import time
import zipfile

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "build/windows"


def require(value, message):
    if not value:
        raise RuntimeError(message)


def sha(path):
    with path.open("rb") as fp:
        return hashlib.file_digest(fp, "sha256").hexdigest()


def machine(path):
    with path.open("rb") as fp:
        require(fp.read(2) == b"MZ", f"无效的可执行文件 {path.name}")
        fp.seek(0x3C)
        fp.seek(struct.unpack("<I", fp.read(4))[0])
        require(fp.read(4) == b"PE\0\0", "PE 头无效")
        return struct.unpack("<H", fp.read(2))[0]


def run(*args, env, **kwargs):
    return subprocess.run(args, env=env, check=True, timeout=150, **kwargs)


def verify_files(work, cuda):
    folder = OUT / "cuda" if cuda else OUT
    archive = folder / "Youxiawen-Windows-x64.zip"
    expected, name = (folder / "SHA256SUMS").read_text(encoding="utf-8").strip().split("  ")
    require(name == archive.name and sha(archive) == expected, "压缩包校验失败")
    with zipfile.ZipFile(archive) as z:
        require(not z.testzip(), "ZIP 数据损坏")
        for name in z.namelist():
            require(name.startswith("Youxiawen/") and ".." not in Path(name).parts, "错误的打包路径")
        z.extractall(work)
    app = work / "Youxiawen"
    manifest = app / "SHA256SUMS"
    listed = set()
    for row in manifest.read_text(encoding="utf-8").splitlines():
        digest, relative = row.split("  ", 1)
        require(relative not in listed and sha(app / relative) == digest, f"校验失败 {relative}")
        listed.add(relative)
    files = {p.relative_to(app).as_posix() for p in app.rglob("*") if p.is_file()}
    require(files == listed | {"SHA256SUMS"}, "包内有未列出的文件")
    for name in files:
        require(not any(s in name.lower() for s in (".jsonl", ".userdb", ".gguf", "corpus_extract",
                                                      ".sqlite", "custom_phrase", "installation.yaml",
                                                      "user.yaml", "settings.json", "__pycache__")),
                f"禁止打包 {name}")
    for name in ("Youxiawen.exe", "YouxiawenEngine.exe", "YouxiawenTIP.dll", "rime.dll"):
        require(machine(app / name) == 0x8664, f"架构不正确 {name}")
    require(machine(app / "YouxiawenTIP32.dll") == 0x014C, "缺少 32 位客户端")
    gpu = app / "Resources/AI/bin/cuda"
    if cuda:
        for name in ("ggml-cuda.dll", "cublas64_13.dll", "cublasLt64_13.dll", "cudart64_13.dll"):
            require(machine(gpu / name) == 0x8664, f"CUDA 模块不正确 {name}")
    else:
        require(not gpu.exists(), "CPU 包意外包含 CUDA 组件")
    print(f"已检查 {len(listed)} 个文件和两种架构", flush=True)
    return app


def exercise_engine(app, env, mode, disable=None, *, stress=False, cuda=False, layout=False, comless_shift=False):
    with subprocess.Popen([app / "YouxiawenEngine.exe"], env=env) as engine:
        try:
            # Make sure we are observing this specific instance's idle exit.
            time.sleep(0.4)
            require(engine.poll() is None, "输入引擎未启动")
            for arch, dll in (("x64", "YouxiawenTIP.dll"), ("x86", "YouxiawenTIP32.dll")):
                tools = OUT / arch / "bin"
                print(f"{arch} · {mode}", flush=True)
                tsf_args = []
                if mode != "off":
                    tsf_args.append("--layout-ai" if layout else "--context-ai")
                elif comless_shift:
                    tsf_args.append("--comless-shift")
                run(tools / "tsf_smoke.exe", app / dll, *tsf_args, env=env)
                arg = "--pinyin" if mode == "off" else "--cuda" if cuda else "--ai"
                run(tools / "input_smoke.exe", app, arg, env=env)
                if stress:
                    run(tools / "input_smoke.exe", app, "--stress", env=env)
            if disable:
                with subprocess.Popen([OUT / "x64/bin/input_smoke.exe", app, "--disable"],
                                      stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env) as process:
                    try:
                        require(process.stdout.readline().strip() == b"pending", "请求未发出")
                        run(*disable, env=env)
                        output, _ = process.communicate(b"disabled\n", timeout=15)
                        require(process.returncode == 0 and b"Live model disable passed" in output,
                                "运行中关闭模型后仍采用旧建议")
                        print("运行中切换到纯拼音通过", flush=True)
                    finally:
                        if process.poll() is None:
                            process.terminate()
            require(engine.wait(timeout=20) == 0, "引擎未正常空闲退出")
        finally:
            if engine.poll() is None:
                # Release mapped dictionaries and CUDA libraries before the
                # temporary directory is removed, even on a client failure.
                try:
                    engine.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    engine.terminate()
                    engine.wait(timeout=5)


def exercise_ai(app, work, env, mode, cuda, expected_fallback=False, *, layout=False):
    ai = app / "Resources/AI"
    python = [ai / "python/python.exe", "-I", "-B", "-S"]
    store = ai / "tools/model_store.py"
    folder = Path(env["LOCALAPPDATA"]) / "Youxiawen"
    catalog = json.loads((ai / "models.json").read_text(encoding="utf-8"))
    entry = catalog[0 if mode == "light" else 1]
    model = ROOT / "build/models" / entry["file"]
    require(model.exists(), f"请先准备测试模型 {model}")
    settings = folder / "settings.json"
    progress = f"Local\\Youxiawen-Model-{os.getpid()}-{time.monotonic_ns()}"
    with mmap.mmap(-1, 8, tagname=progress) as control:
        control[:5] = b"YXW1\1"
        args = [*python, store, mode, "--import-file", model, "--preset", "2", "--progress", progress]
        before = settings.read_bytes() if settings.exists() else None
        cancelled = subprocess.run(args, env=env, timeout=10)
        after = settings.read_bytes() if settings.exists() else None
        require(cancelled.returncode == 4 and after == before, "取消后不应改变设置")
        control[4] = 0
        run(*args, env=env)
        require(control[5:7] == bytes([3, 100]), "模型导入进度通道未更新")
    prior = settings.read_bytes()
    require(json.loads(prior)["model"] == mode, "模型激活失败")
    bad = work / "invalid.gguf"
    bad.write_bytes(b"bad input")
    failed = subprocess.run([*python, store, mode, "--import-file", bad], env=env, timeout=30)
    require(failed.returncode == 2 and settings.read_bytes() == prior, "无效模型改变了配置")
    payloads = [{"id": 1, "prefix": "中华人民共和国的首都是"},
                {"id": 2, "prefix": "中华人民共和", "pinyin": "guo", "candidates": ["过", "国", "果"]},
                {"id": 3, "prefix": "如果您有任何问题，请随时"}]
    batch = b"".join(json.dumps(p).encode("ascii") + b"\n" for p in payloads)
    response = run(*python, ai / "tools/worker.py", input=batch, capture_output=True, env=env)
    rows = [json.loads(line) for line in response.stdout.splitlines()]
    require(len(rows) == 4 and rows[0].get("ready"), "推理进程未就绪")
    require(rows[0].get("backend") == ("cuda" if cuda and not expected_fallback else "cpu"), "未启用待测试的后端")
    require(rows[1].get("text", "").startswith("北京"), "真实续写未命中")
    require(rows[2].get("order", [0])[0] == 1 and sorted(rows[2]["order"]) == [0, 1, 2], "同音重排未命中")
    print(mode, rows[0]["backend"], "真实推理", rows[1]["text"], "重排", rows[2]["order"], flush=True)
    if cuda:
        masked = dict(env, CUDA_VISIBLE_DEVICES="-1")
        result = run(*python, ai / "tools/worker.py", input=batch, capture_output=True, env=masked)
        fallback = [json.loads(line) for line in result.stdout.splitlines()]
        require(len(fallback) == 4 and fallback[0].get("backend") == "cpu"
                and fallback[1].get("text", "").startswith("北京")
                and fallback[2].get("order", [0])[0] == 1, "CUDA 不可用时 CPU 回退失败")
        print(mode, "模拟设备不可用，CPU 回退通过", flush=True)
    exercise_engine(app, env, mode, [*python, store, "off"], cuda=cuda and not expected_fallback, layout=layout)
    require(json.loads(settings.read_bytes())["model"] == "off", "关闭模型失败")
    require((folder / "Models" / entry["file"]).is_file(), "关闭模型时删除了权重")
    require(not list(folder.rglob("*.jsonl")), "不应产生 AI 输入历史")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stress", action="store_true", help="分别在两种位数下循环离线组字、翻页和取消")
    parser.add_argument("--comless-shift", action="store_true", help="在前台窗口验证 COM-less 宿主的 Shift 切换")
    parser.add_argument("--cuda", action="store_true", help="验收带 CUDA 的包，推理测试需可用的 NVIDIA 显卡")
    parser.add_argument("--inference", nargs="+", choices=["light", "standard"], default=[])
    parser.add_argument("--layout", action="store_true", help="在前台测试窗口验证灰字定位，需要 --inference")
    parser.add_argument("--scratch-dir", type=Path, default=OUT, help="验收临时目录的父目录（默认 build/windows）")
    parser.add_argument("--expect-cpu-fallback", action="store_true", help="模拟无可用 GPU，验证 CUDA 包回退")
    args = parser.parse_args()
    if args.expect_cpu_fallback and not args.cuda:
        parser.error("--expect-cpu-fallback requires --cuda")
    if args.layout and not args.inference:
        parser.error("--layout requires --inference")
    with tempfile.TemporaryDirectory(dir=args.scratch_dir, prefix="验收 空间-") as test:
        work = Path(test)
        env = dict(os.environ, LOCALAPPDATA=str(work / "测试账户"), PYTHONPATH="", PYTHONHOME="")
        Path(env["LOCALAPPDATA"]).mkdir()
        env.pop("PSMODULEPATH", None)
        if args.expect_cpu_fallback:
            env["CUDA_VISIBLE_DEVICES"] = "-1"
        app = verify_files(work, args.cuda)
        run("powershell.exe", "-NoProfile", "-NonInteractive", "-File", app / "Setup.ps1", "-VerifyOnly", env=env)
        run(OUT / "x64/bin/rime_smoke.exe", "test", app / "rime.dll", app / "Resources/Profile",
            work / "空白账户", env=env)
        exercise_engine(app, env, "off", stress=args.stress, comless_shift=args.comless_shift)
        require(not (work / "测试账户/Youxiawen/Models").exists(), "默认输入时不应准备模型")
        for mode in args.inference:
            exercise_ai(app, work, env, mode, args.cuda, args.expect_cpu_fallback, layout=args.layout)
        print("Windows 成品验收通过", flush=True)


if __name__ == "__main__":
    main()
