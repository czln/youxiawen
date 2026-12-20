"""Exercise a staged LaunchAgent on ephemeral ports, optionally through a temporary job."""
import contextlib
import http.client
import json
import os
from pathlib import Path
import plistlib
import socket
import subprocess
import sys
import time
import uuid


def request(port, path, data=None):
    with contextlib.closing(http.client.HTTPConnection("127.0.0.1", port, timeout=20)) as client:
        client.request("POST" if data is not None else "GET", path,
                       json.dumps(data) if data is not None else None,
                       {"Content-Type": "application/json"})
        response = client.getresponse()
        if response.status != 200:
            raise RuntimeError(f"{path} returned HTTP {response.status}")
        return json.loads(response.read())


@contextlib.contextmanager
def running(agent, args, directory, launchd):
    if launchd:
        home = Path(agent["EnvironmentVariables"]["HOME"]).resolve()
        assert (home / ".bluerows-test").read_text() == "isolated"
        assert home != Path.home().resolve() and directory.resolve().is_relative_to(home)
        assert Path(args[0]).resolve().is_relative_to(home)
        label = "local.inputmethod.BlueRows.verify." + uuid.uuid4().hex
        domain = f"gui/{os.getuid()}"
        job = domain + "/" + label
        path = directory / f"{label}.plist"
        path.write_bytes(plistlib.dumps({**agent, "Label": label, "ProgramArguments": args}))
        path.chmod(0o600)
        ctl = "/bin/launchctl"
        subprocess.run([ctl, "bootstrap", domain, path], check=True)
        try:
            print("Bootstrapped temporary job", label, flush=True)
            yield None
        finally:
            subprocess.run([ctl, "bootout", job], check=True)
            for _ in range(50):
                if subprocess.run([ctl, "print", job], capture_output=True).returncode:
                    break
                time.sleep(0.1)
            else:
                raise RuntimeError(f"Temporary job still loaded: {label}")
            path.unlink()
        return
    with (directory / "test.log").open("w") as log:
        proc = subprocess.Popen(args, env=agent["EnvironmentVariables"], cwd=directory, stdout=log,
                                stderr=subprocess.STDOUT, start_new_session=True)
        try:
            yield proc
        finally:
            if proc.poll() is None:
                proc.terminate()
            try:
                proc.wait(15)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, 9)
                proc.wait()


def probe(agent, launchd=False):
    args = list(agent["ProgramArguments"])
    directory = Path(agent["WorkingDirectory"])
    with socket.socket() as first, socket.socket() as second:
        first.bind(("127.0.0.1", 0))
        second.bind(("127.0.0.1", 0))
        port, engine = first.getsockname()[1], second.getsockname()[1]
    args[args.index("--port") + 1] = str(port)
    args[args.index("--llama-port") + 1] = str(engine)
    assert min(port, engine) > 18181
    with running(agent, args, directory, launchd) as proc:
        for _ in range(240):
            if proc is not None and proc.poll() is not None:
                raise RuntimeError((directory / "test.log").read_text()[-1400:])
            try:
                health = request(port, "/health")
                if health["ready"]:
                    break
            except OSError:
                pass
            time.sleep(0.5)
        else:
            raise TimeoutError("Embedded inference did not start")
        print("health", health, flush=True)
        assert health["model"] in Path(args[args.index("--model") + 1]).name
        assert health["indexed_sentences"] == health["history_count"] == 0
        # A decoder may legitimately suppress one prefix. Require real,
        # non-empty output and no decoder errors across the entire set.
        completions = []
        for i, prefix in enumerate(("中华人民共和国的首都是", "今天天气真", "非常感谢您的", "如果您有任何问题，请随时"), 1):
            response = request(port, "/predict", {"req_id": i, "session": "setup",
                                                   "prefix": prefix, "threshold": 0.0})
            assert response["req_id"] == i and not response.get("error"), response
            if response["show"]:
                assert response["text"] and response["score"] > 0, response
                completions.append((prefix, response["text"]))
        print("predict", completions, flush=True)
        assert completions, "All inference requests returned empty"
        rerank = request(port, "/rerank", {"req_id": 5, "session": "setup", "prefix": "我们准备",
                                          "pinyin": "ceshi", "candidates": ["测试", "侧视"]})
        print("rerank", str(rerank)[:350], flush=True)
        assert sorted(rerank["order"]) == [0, 1] and rerank["top_score"] > 0 and "error" not in rerank

    for check in (port, engine):
        for _ in range(50):
            with socket.socket() as sock:
                if sock.connect_ex(("127.0.0.1", check)) != 0:
                    break
            time.sleep(0.1)
        else:
            raise RuntimeError(f"Server left listening on {check}")
    print("Both test ports released", flush=True)


if __name__ == "__main__":
    probe(plistlib.loads(Path(sys.argv[1]).read_bytes()))
