"""隔离数据目录、模型校验、请求边界及失败回退。只使用合成数据。"""
from __future__ import annotations

import hashlib
import io
import json
import math
import os
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(HERE), str(HERE.parent / "tools")]
import ai_daemon as daemon  # noqa: E402
import model_store as store  # noqa: E402
import worker  # noqa: E402


class ModelStoreTests(unittest.TestCase):
    def setUp(self):
        endpoint = mock.patch.dict(os.environ, {"YOUXIAWEN_HF_ENDPOINT": ""})
        endpoint.start()
        self.addCleanup(endpoint.stop)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.support = self.root / "临时 账户"
        self.settings = self.support / "settings.json"
        self.content = b"GGUF-test-data"
        self.entry = {"name": "Qwen3-0.6B-Base", "size": len(self.content), "file": "light.gguf",
                      "sha256": hashlib.sha256(self.content).hexdigest(), "url": "https://huggingface.co/test"}
        self.source = self.root / "测试模型.gguf"
        self.source.write_bytes(self.content)
        self.target = self.support / "Models/light.gguf"
        self.partial = self.target.with_suffix(".gguf.partial")
        patch = mock.patch.multiple(store, SUPPORT=self.support,
                                    catalog=mock.Mock(return_value={"light": self.entry}))
        patch.start()
        self.addCleanup(patch.stop)

    def test_import_verify_cache_and_disable(self):
        store.configure("light", 2, True, self.source)
        self.assertTrue(store.verified(self.target, self.entry))
        self.assertEqual(json.loads(self.settings.read_bytes()), {"model": "light", "preset": 2, "rerank": True})
        with mock.patch.object(store.urllib.request, "build_opener", side_effect=AssertionError("unexpected network")):
            store.configure("light", 0, False)
            store.configure("off", 1, False)
        self.assertTrue(self.target.exists())
        self.assertEqual(json.loads(self.settings.read_bytes())["model"], "off")

    def test_bad_import_cannot_override_existing_model_or_preferences(self):
        store.configure("light", 0, True, self.source)
        before = self.settings.read_bytes()
        for invalid in (b"", b"x" * len(self.content), self.content + b"junk"):
            with self.subTest(size=len(invalid)):
                self.source.write_bytes(invalid)
                with self.assertRaises(ValueError):
                    store.configure("light", 2, False, self.source)
                self.assertEqual(self.settings.read_bytes(), before)
                self.assertEqual(self.target.read_bytes(), self.content)
        self.assertFalse(list(self.support.rglob("*.partial")))

    def test_corrupt_or_oversize_download_cannot_activate(self):
        store.configure("off", 0, True)
        before = self.settings.read_bytes()
        for data in (self.content + b"extra", b"wrong", b"!" * len(self.content)):
            with self.subTest(size=len(data)), mock.patch.object(store.urllib.request, "build_opener") as opener:
                opener.return_value.open.return_value = io.BytesIO(data)
                with self.assertRaises(ValueError):
                    store.configure("light", 1, False)
                self.assertEqual(self.settings.read_bytes(), before)
                self.assertFalse(self.target.exists())
        with mock.patch.object(store.urllib.request, "build_opener") as opener:
            opener.return_value.open.return_value = io.BytesIO(self.content)
            store.configure("light", 1, True)
        self.assertEqual(self.target.read_bytes(), self.content)

    def test_invalid_settings_and_redirect(self):
        with self.assertRaises(ValueError):
            store.SecureRedirect().redirect_request(None, None, 302, "", {}, "http://plain.example/test")
        for mode, preset in [("light", -1), ("light", 3), ("../private", 1)]:
            with self.assertRaises(ValueError):
                store.configure(mode, preset, False)
        self.assertFalse(self.settings.exists())

    def test_optional_mirror_still_verifies_bytes_and_limits_origin(self):
        self.assertEqual(store.model_url(self.entry), self.entry["url"])
        os.environ["YOUXIAWEN_HF_ENDPOINT"] = "https://mirror.example/"
        with mock.patch.object(store.urllib.request, "build_opener") as opener:
            opener.return_value.open.return_value = io.BytesIO(b"x" * len(self.content))
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                store.configure("light", 2, True)
            self.assertEqual(opener.return_value.open.call_args.args[0].full_url, "https://mirror.example/test")
            self.assertFalse(self.target.exists())
        for endpoint in ("http://mirror.example", "https://foo@mirror.example", "https://mirror.example/x",
                         "https://mirror.example?x=1", "https://mirror.example#token", "file:///data"):
            os.environ["YOUXIAWEN_HF_ENDPOINT"] = endpoint
            with self.subTest(endpoint=endpoint), self.assertRaises(store.InvalidMirror):
                store.model_url(self.entry)

    def test_transfer_cancellation_keeps_resume_data_and_previous_mode(self):
        store.configure("off", 1, True)
        before = self.settings.read_bytes()
        control = bytearray(b"YXW1\0\0\0\0")

        class Interrupt(io.BytesIO):
            def read(self, size):
                data = super().read(size)
                control[4] = 1
                return data

        with mock.patch.object(store.urllib.request, "build_opener") as opener, mock.patch.object(store, "CHUNK", 6):
            opener.return_value.open.return_value = Interrupt(self.content)
            with self.assertRaises(store.Cancelled):
                store.configure("light", 2, True, control=control)
        self.assertEqual(self.partial.read_bytes(), self.content[:6])
        self.assertFalse(self.target.exists())
        self.assertEqual(self.settings.read_bytes(), before)
        control[4] = 0
        with mock.patch.object(store.urllib.request, "build_opener") as opener:
            response = io.BytesIO(self.content[6:])
            response.status = 206
            response.headers = {"Content-Range": f"bytes 6-{len(self.content)-1}/{len(self.content)}"}
            opener.return_value.open.return_value = response
            store.configure("light", 2, True, control=control)
            self.assertEqual(opener.return_value.open.call_args.args[0].get_header("Range"), "bytes=6-")
        self.assertEqual(control[5:7], bytes([store.VERIFY, 100]))
        self.assertEqual(self.target.read_bytes(), self.content)
        self.assertFalse(self.partial.exists())

    def test_ignored_range_restarts_and_invalid_range_does_not_append(self):
        self.partial.parent.mkdir(parents=True)
        self.partial.write_bytes(b"bad")
        with mock.patch.object(store.urllib.request, "build_opener") as opener:
            response = io.BytesIO(self.content[3:])
            response.status, response.headers = 206, {"Content-Range": "bytes 0-11/12"}
            opener.return_value.open.return_value = response
            with self.assertRaisesRegex(ValueError, "下载范围"):
                store.configure("light", 0, False)
            self.assertFalse(self.partial.exists())
            self.assertFalse(self.settings.exists())
            self.partial.write_bytes(b"old")
            opener.return_value.open.return_value = io.BytesIO(self.content)
            store.configure("light", 0, False)
        self.assertEqual(self.target.read_bytes(), self.content)

    def test_completed_download_survives_interruption_before_activation(self):
        self.partial.parent.mkdir(parents=True)
        self.partial.write_bytes(self.content)
        with mock.patch.object(store.urllib.request, "build_opener", side_effect=AssertionError("network")):
            store.configure("light", 2, False)
        self.assertFalse(self.partial.exists())
        self.assertEqual(self.target.read_bytes(), self.content)

    def test_lost_parent_and_concurrent_windows_cannot_save(self):
        for control in (bytearray(8), bytearray(b"YXW1\1\0\0\0")):
            with self.assertRaises(store.Cancelled):
                store.configure("light", 2, True, self.source, control)
        self.support.mkdir(parents=True, exist_ok=True)
        with store.exclusive_setup(), self.assertRaises(store.Busy):
            store.configure("light", 2, True, self.source)
        self.assertFalse(self.target.exists())
        self.assertFalse(self.settings.exists())
        store.configure("off", 1, False)
        self.assertTrue(self.settings.exists())

    def test_failed_settings_write_leaves_previous_configuration(self):
        store.configure("off", 1, False)
        before = self.settings.read_bytes()
        with mock.patch.object(os, "replace", side_effect=OSError("disk full")), self.assertRaises(OSError):
            store.configure("off", 2, False)
        self.assertEqual(self.settings.read_bytes(), before)
        self.assertFalse(list(self.support.rglob("*.tmp")))


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.state = mock.Mock()
        self.state.rerank.return_value = {"changed": True, "order": [1, 0]}
        self.state.predict.return_value = {"show": True, "text": "测试一下", "first_word": "测试",
                                           "replace_composing": True}
        self.request = {"prefix": "我们准备", "suffix": "流程", "id": 17, "pinyin": "ceshi",
                        "candidates": ["侧视", "测试"], "history": ["不能进入推理"], "model": "invalid"}

    def test_tab_chain_only_publishes_the_common_phrase_then_waits_at_the_fork(self):
        def complete(req):
            prompt = req["prompt"]
            if req["n_predict"] == 1:
                options = [("保留", .48), ("删除", .47)] if prompt.endswith("查看一下") else [("查看", .39), ("查", .38)]
                return {"completion_probabilities": [{"top_probs": [
                    {"token": t, "prob": p} for t, p in options
                ]}]}
            if prompt.endswith("查看"):
                tokens = ["一下", "，", "保留", "原文"]
            elif prompt.endswith("查"):
                tokens = ["看", "一下", "，", "删除", "原文"]
            else:
                tokens = ["原文"]
            return {"content": "".join(tokens), "stop_type": "eos",
                    "completion_probabilities": [{"token": t, "logprob": math.log(.99)} for t in tokens]}

        server = mock.Mock(proc=None, model_path=None, cfg={"n_parallel": 2}, completion=mock.Mock(side_effect=complete))
        with tempfile.TemporaryDirectory() as tmp:
            state = daemon.DaemonState(
                model_path=Path(tmp) / "mock.gguf", llama_server=server, history_path=None, corpus_path=None,
                decoder_cfg={"heal_tokens": False}, vocab_loader=lambda: {"查看", "一下", "原文"},
                pinyin_matcher=mock.Mock(), parallel_rerank=True,
            )
            state.initialize(start_llama=False)
            one = worker.answer(state, {"id": 1, "prefix": "请先"}, .20, False)
            self.assertEqual(one, {"id": 1, "text": "查看一下", "first": "查看"})
            two = worker.answer(state, {"id": 2, "prefix": "请先" + one["text"]}, .20, False)
            self.assertEqual(two, {"id": 2})

    def test_composing_and_order(self):
        result = worker.answer(self.state, self.request, 0.45, True)
        self.assertEqual(result, {"id": 17, "order": [1, 0], "text": "测试一下", "first": "测试"})
        args = self.state.predict.call_args.args[0]
        self.assertEqual(args["threshold"], 0.45)
        self.assertEqual(args["suffix"], "流程")
        self.assertEqual(args["composing"]["pinyin"], "ceshi")
        self.assertNotIn("history", args)
        self.assertNotIn("model", args)
        self.state.record.assert_not_called()

    def test_filter_stale_non_replacing_and_control_text(self):
        for change in ({"stale": True}, {"replace_composing": False}, {"text": "一\n二"}, {"show": False},
                       {"text": "甲" * 256}, {"text": "\t"}, {"text": "𠀀" * 128}):
            with self.subTest(change=change):
                self.state.predict.return_value = dict({"show": True, "replace_composing": True,
                                                        "text": "测试"}, **change)
                self.assertEqual(worker.answer(self.state, self.request, 0.20, False), {"id": 17})
        self.state.rerank.assert_not_called()

    def test_invalid_first_word_and_short_pinyin(self):
        self.state.predict.return_value["first_word"] = "其他"
        result = worker.answer(self.state, self.request, 0.12, False)
        self.assertEqual(result["first"], "测试一下")
        self.state.predict.reset_mock()
        self.request["pinyin"] = "c"
        self.assertEqual(worker.answer(self.state, self.request, 0.20, False), {"id": 17})
        self.state.predict.assert_not_called()

    def stream(self, rerank=True):
        responses = queue.Queue()
        patch = mock.patch.object(worker, "send", responses.put)
        patch.start()
        self.addCleanup(patch.stop)
        stream = worker.StreamingWorker(self.state, 0.45, rerank)
        self.addCleanup(stream.close)
        return stream, responses

    def test_rank_arrives_before_ghost_and_slow_ghost_is_discarded(self):
        entered, release = threading.Event(), threading.Event()

        def predict(payload):
            if payload["req_id"] == 17:
                entered.set()
                release.wait(3)
            return {"show": True, "replace_composing": True, "text": "测试"}

        self.state.predict.side_effect = predict
        self.request["suffix"] = ""
        stream, responses = self.stream()
        self.addCleanup(release.set)
        stream.submit(self.request)
        self.assertEqual(responses.get(timeout=2), {"id": 17, "order": [1, 0], "stage": "rank"})
        self.assertTrue(entered.wait(2))
        stream.submit({**self.request, "id": 18})
        self.assertEqual(responses.get(timeout=2), {"id": 18, "order": [1, 0], "stage": "rank"})
        release.set()
        self.assertEqual(responses.get(timeout=2), {"id": 18, "text": "测试", "first": "测试"})
        self.assertTrue(responses.empty())

    def test_blocked_rank_coalesces_to_last_input_and_survives_failure(self):
        entered, release = threading.Event(), threading.Event()

        def rank(payload, **options):
            if payload["req_id"] == 17:
                entered.set()
                release.wait(3)
                return {"changed": True, "order": [1, 0]}
            raise RuntimeError("probe unavailable")

        self.state.rerank.side_effect = rank
        self.request["suffix"] = ""
        stream, responses = self.stream()
        self.addCleanup(release.set)
        stream.submit(self.request)
        self.assertTrue(entered.wait(2))
        for i in range(18, 25):
            stream.submit({**self.request, "id": i})
        release.set()
        self.assertEqual(responses.get(timeout=2), {"id": 24, "stage": "rank"})
        self.assertEqual(responses.get(timeout=2)["id"], 24)
        self.assertEqual([c.args[0]["req_id"] for c in self.state.rerank.call_args_list], [17, 24])
        self.assertEqual(self.state.predict.call_count, 1)

    def test_prefetch_does_not_publish_an_order_or_delay_completion(self):
        entered, release = threading.Event(), threading.Event()

        def prefetch(payload, *, prefetch_only):
            entered.set()
            release.wait(3)
            raise RuntimeError("prefetch unavailable")

        self.state.rerank.side_effect = prefetch
        stream, responses = self.stream()
        self.addCleanup(release.set)
        stream.submit({**self.request, "pinyin": ""})
        self.assertTrue(entered.wait(2))
        self.assertEqual(responses.get(timeout=2), {"id": 17, "text": "测试一下", "first": "测试"})
        self.state.rerank.assert_called_once_with(worker.context(self.request), prefetch_only=True)
        self.state.rerank.side_effect = None
        release.set()
        stream.submit({**self.request, "id": 18, "suffix": ""})
        self.assertEqual(responses.get(timeout=2)["stage"], "rank")

    def test_midline_rank_checks_full_context_even_for_provisional_order(self):
        self.state.rerank.side_effect = [{"changed": True, "order": [1, 0]}, {"changed": False}]
        stream, responses = self.stream()
        stream.submit(self.request)
        self.assertEqual(responses.get(timeout=2), {"id": 17, "stage": "provisional", "order": [1, 0]})
        self.assertEqual(responses.get(timeout=2), {"id": 17, "stage": "rank"})
        self.assertEqual(responses.get(timeout=2)["text"], "测试一下")
        first, second = self.state.rerank.call_args_list
        self.assertEqual(first.args[0]["suffix"], "流程")
        self.assertEqual(first.args, second.args)
        self.assertTrue(first.kwargs["left_only"])
        self.assertFalse(second.kwargs["left_only"])

    def test_no_rank_or_prefetch_when_disabled(self):
        stream, responses = self.stream(False)
        stream.submit({**self.request, "pinyin": ""})
        self.assertEqual(responses.get(timeout=2)["first"], "测试")
        stream.submit({**self.request, "id": 18})
        self.assertEqual(responses.get(timeout=2)["first"], "测试")
        self.state.rerank.assert_not_called()

    def test_first_letter_warms_context_without_predicting_or_reordering(self):
        stream, responses = self.stream()
        stream.submit({**self.request, "pinyin": "c"})
        self.assertEqual(responses.get(timeout=2), {"id": 17})
        self.state.rerank.assert_called_once_with(worker.context(self.request), prefetch_only=True)
        self.state.predict.assert_not_called()


class HistoryTests(unittest.TestCase):
    def test_sibling_lock_serializes_processes_and_is_reentrant(self):
        script = """
from pathlib import Path
import sys
sys.path.insert(0, sys.argv[1])
import ai_daemon as aid
target = Path(sys.argv[2])
print("ready", flush=True)
with aid._history_file_lock(target):
    target.write_text("done", encoding="utf-8")
"""
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder) / "并发 # 测试.jsonl"
            with daemon._history_file_lock(target), daemon._history_file_lock(target):
                process = subprocess.Popen([sys.executable, "-B", "-c", script, HERE.parent / "tools", target],
                                           stdout=subprocess.PIPE, text=True)
                try:
                    self.assertEqual(process.stdout.readline().strip(), "ready")
                    with self.assertRaises(subprocess.TimeoutExpired):
                        process.wait(timeout=0.15)
                    self.assertFalse(target.exists())
                finally:
                    process.stdout.close()
            self.assertEqual(process.wait(15), 0)
            self.assertEqual(target.read_text(encoding="utf-8"), "done")

    def test_scrub_failure_preserves_original_and_cleans_temporary_file(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "原始输入.jsonl"
            data = '{"text":"合成测试"}\n{"text":"password=Test!DontKeep!"}\n'.encode()
            path.write_bytes(data)
            with mock.patch.object(daemon, "_replace_history", side_effect=OSError("busy")), self.assertRaises(OSError):
                daemon.scrub_history_file(path)
            self.assertEqual(path.read_bytes(), data)
            self.assertFalse(list(path.parent.glob("*.scrub.*")))
            self.assertEqual(daemon.scrub_history_file(path), (1, 1))
            self.assertEqual(json.loads(path.read_bytes())["text"], "合成测试")


if __name__ == "__main__":
    unittest.main()
