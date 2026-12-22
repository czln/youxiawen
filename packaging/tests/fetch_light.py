"""Download only the project's locked light model for CI, never for distribution."""
from pathlib import Path
import hashlib
import json
import subprocess

ROOT = Path(__file__).resolve().parents[2]
models = json.loads((ROOT / "eval/models.lock.json").read_text())
config = json.loads((ROOT / "eval/config.json").read_text())["models"]
model = next(m for m in models if m["name"] == "Qwen3-0.6B-Base")
source = next(m for m in config if m["name"] == model["name"])
assert source["file"] == model["file"] and source["sha256"] == model["sha256"]
target = ROOT / "build/models" / model["file"]
target.parent.mkdir(parents=True, exist_ok=True)
candidate = target.with_suffix(".part")
subprocess.run(["curl", "--fail", "--location", "--retry", "2", "--max-time", "900",
                "--proto", "=https", "--proto-redir", "=https", "--output", str(candidate),
                f"https://huggingface.co/{source['repo']}/resolve/main/{model['file']}"], check=True)
with candidate.open("rb") as f:
    digest = hashlib.file_digest(f, "sha256").hexdigest()
assert candidate.stat().st_size == model["size"] and digest == model["sha256"], "Model lock mismatch"
candidate.replace(target)
print("Verified locked CI model:", target, flush=True)
