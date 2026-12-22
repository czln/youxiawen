"""在隔离的离线配置中测量按键阻塞、候选可见时间和重排。"""
import argparse
import csv
import json
import math
import os
from pathlib import Path
import statistics
import subprocess
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "build/windows"


def describe(path, edit=False, commit=False):
    with path.open(encoding="utf-8", newline="") as fp:
        rows = list(csv.DictReader(fp))
    modes = ("burst", "typing", "edit") if edit else ("burst", "typing")
    if commit:
        modes += ("commit",)
    if len(rows) != len(modes)*24:
        raise RuntimeError(f"样本不完整 {len(rows)}")
    for mode in modes:
        items = [row for row in rows if row["mode"] == mode]
        if [int(row["index"]) for row in items] != list(range(24)):
            raise RuntimeError(f"{mode} 用例编号或数量不符")
        print(f"{mode} {len(items)} cases, "
              f"reordered {sum(row['order'] != '012345678'[:len(row['order'])] for row in items)}, "
              f"top changed {sum(row['original'] != row['final'] for row in items)}, "
              f"visible swaps {sum(int(row['swaps']) for row in items)}, "
              f"rank fallbacks {sum(int(row.get('fallback', 0)) for row in items)}")
        for name in ("key_ms", "list_ms", "rank_ms", "done_ms", "ghost_ms"):
            vals = sorted(float(row[name]) for row in items if row.get(name))
            if not vals:
                continue
            print(f"  {name} n={len(vals)} p50 {statistics.median(vals):.2f}, p95 {vals[math.ceil(0.95*len(vals))-1]:.2f}, "
                  f"max {max(vals):.2f}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, default=OUT / "Youxiawen-Windows-x64.zip")
    parser.add_argument("--client", type=Path, default=OUT / "x64/bin/latency.exe")
    parser.add_argument("--out", type=Path, default=OUT / "latency.csv")
    parser.add_argument("--mode", default="standard", choices=["light", "standard"])
    parser.add_argument("--window-timer", action="store_true", help="通过 Windows 消息队列定时获取结果")
    parser.add_argument("--timer-only", action="store_true", help="只用定时器，关闭提前唤醒以测量回退路径")
    parser.add_argument("--cpu", action="store_true", help="在本次测试的子进程强制使用 CPU")
    parser.add_argument("--long-context", action="store_true", help="在每个样例之前加入约 500 字文档")
    parser.add_argument("--single-line", action="store_true", help="将长文档中的换行换成空格，测试连续长段落")
    parser.add_argument("--edit", action="store_true", help="另测 24 例移动光标后继续输入的情形")
    parser.add_argument("--commit", action="store_true", help="另测 24 例已上屏文本的直接补全")
    args = parser.parse_args()
    options = (["--window-timer"] if args.window_timer else []) + (["--edit"] if args.edit else [])
    if args.commit:
        options.append("--commit")
    if args.long_context:
        options.append("--long-context")
    if args.single_line:
        if not args.long_context:
            parser.error("--single-line requires --long-context")
        options.append("--single-line")
    if args.timer_only:
        if not args.window_timer:
            parser.error("--timer-only requires --window-timer")
        options.append("--timer-only")
    with tempfile.TemporaryDirectory(dir=OUT, prefix="latency-") as test:
        work = Path(test)
        with zipfile.ZipFile(args.archive) as zipped:
            zipped.extractall(work)
        app = work / "Youxiawen"
        ai = app / "Resources/AI"
        catalog = json.loads((ai / "models.json").read_text(encoding="utf-8"))
        entry = catalog[0 if args.mode == "light" else 1]
        model = ROOT / "build/models" / entry["file"]
        env = dict(os.environ, LOCALAPPDATA=str(work / "profile"), PYTHONPATH="", PYTHONHOME="")
        if args.cpu:
            env["YOUXIAWEN_FORCE_CPU"] = "1"
        subprocess.run([ai / "python/python.exe", "-I", "-B", "-S", ai / "tools/model_store.py",
                        args.mode, "--preset", "1", "--import-file", model], env=env, check=True, timeout=60)
        with subprocess.Popen([app / "YouxiawenEngine.exe"], env=env) as engine:
            try:
                with args.out.open("wb") as fp:
                    subprocess.run([args.client, app, *options], env=env, check=True, timeout=260, stdout=fp)
                describe(args.out, args.edit, args.commit)
                if engine.wait(timeout=25):
                    raise RuntimeError("引擎退出失败")
            finally:
                if engine.poll() is None:
                    # Give the broker's job time to close the model and DLLs,
                    # even when the benchmark client exits with an error.
                    try:
                        engine.wait(timeout=15)
                    except subprocess.TimeoutExpired:
                        engine.kill()
                        engine.wait(timeout=5)


if __name__ == "__main__":
    main()
