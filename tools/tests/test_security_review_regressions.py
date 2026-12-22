#!/usr/bin/env python3
"""Regression unit tests covering all backend findings (#1, #2, #6, #8, #9, #10, #11, #12, #13, #14) from BlueRows-review-e9cf7bf."""
from __future__ import annotations

import contextlib
import io
import json
import os
import random
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

TOOLS_DIR = Path(__file__).resolve().parent.parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import ai_daemon as aid  # noqa: E402
import corpus_extract as ce  # noqa: E402
import eval_fim_suffix as efs  # noqa: E402
import eval_report as erp  # noqa: E402
import make_cases as mc  # noqa: E402
from ai_daemon import DaemonState, find_sensitive_leaks, scrub_history_file  # noqa: E402
from decoder import CompletionDecoder  # noqa: E402
from identifier_index import IdentifierIndex, _is_safe_text_token  # noqa: E402
from retriever import PersonalMemory  # noqa: E402


class _MockServer:
    def __init__(self, handler):
        self.cfg = {"seed": 42, "n_parallel": 2}
        self._handler = handler

    def completion(self, payload: dict) -> dict:
        return self._handler(payload)


class TestSecurityReviewRegressions(unittest.TestCase):
    def test_f1_record_contract_and_history_sanitization(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            hist = Path(td) / "hist.jsonl"
            state = DaemonState(model_path=Path(td) / "m.gguf", corpus_path=None, history_path=hist)
            state._ready = True
            state._decoder = CompletionDecoder(_MockServer(lambda _p: {"content": "", "completion_probabilities": []}), cfg={"heal_tokens": False})

            # Sensitive full_paragraph drops even if trailing `text` is clean!
            r_bad = state.record({
                "app": "com.google.antigravity",
                "session": "s1",
                "text": "这一句看起来正常",
                "full_paragraph": "登录密码是DemoPass42，这一句看起来正常",
                "record_seq": 7,
            })
            self.assertFalse(r_bad["recorded"])
            self.assertEqual(r_bad["reason"], "sensitive_dropped")
            self.assertFalse(r_bad["allow_history"])
            self.assertEqual(r_bad["record_seq"], 7)
            self.assertFalse(hist.exists())

            # Clean short text returns allow_history=True
            r_short = state.record({"app": "com.google.antigravity", "session": "s1", "text": "好", "record_seq": 8})
            self.assertFalse(r_short["recorded"])
            self.assertTrue(r_short["allow_history"])
            self.assertEqual(r_short["record_seq"], 8)

            # History carrying secret must NOT leak into IdentifierIndex or /predict!
            p_res = state.predict({
                "app": "com.google.antigravity",
                "session": "s1",
                "req_id": 1,
                "history": ["{\"password\":\"Piano9_Dummy\"}"],
                "in_msg": "",
                "prefix": "Pi",
            })
            self.assertFalse(p_res["show"])
            self.assertNotIn("Piano9", str(p_res.get("text", "")))

            # Sensitive prefix in /rerank returns identity without crashing or leaking
            rr = state.rerank({
                "app": "com.google.antigravity",
                "session": "s1",
                "req_id": 1,
                "history": ["密码是DemoPass42"],
                "in_msg": "",
                "prefix": "password=DemoPass42",
                "candidates": ["事实", "试试"],
            })
            self.assertFalse(rr["changed"])

    def test_f2_unified_password_and_grouped_phone_redaction(self) -> None:
        positives = [
            '{"password":"Piano9_Dummy"}',
            "密码是DemoPass42",
            "联系我 138-0000-0000 谢谢",
            "联系我 138 0000 0000 谢谢",
            "联系我 +86 138 0000 0000 谢谢",
            "联系我 13800000000 谢谢",
        ]
        for s in positives:
            self.assertTrue(find_sensitive_leaks(s), f"expected leak for {s!r}")
            redacted = ce.redact(s)
            self.assertNotIn("Piano9_Dummy", redacted)
            self.assertNotIn("DemoPass42", redacted)
            self.assertNotIn("138-0000-0000", redacted)
            self.assertNotIn("138 0000 0000", redacted)
            self.assertNotIn("13800000000", redacted)

        negatives = [
            "日期 2026-12-20",
            "版本 v1.16.0",
            "编号 100-0000-0000",
            "提交 PR-1234-5678",
            "时间 2026 12 20",
        ]
        for s in negatives:
            self.assertFalse(find_sensitive_leaks(s), f"false positive for {s!r}")

    def test_f8_incremental_append_record_matches_full_rebuild(self) -> None:
        base = [
            {"id": "m1", "source": "antigravity", "session": "s1", "ts": "2026-01-01T10:00:00Z", "text": "先看看这里报错的堆栈信息"},
            {"id": "m2", "source": "antigravity", "session": "s1", "ts": "2026-01-01T10:01:00Z", "text": "重启服务之前先跑一遍测试"},
        ]
        extra = [
            {"id": "m3", "source": "antigravity", "session": "s2", "ts": "2026-01-01T10:02:00Z", "text": "我们把核心流程日志打印出来"},
            {"id": "m4", "source": "antigravity", "session": "s2", "ts": "2026-01-01T10:03:00Z", "text": "优化内存占用到五百兆以内"},
        ]
        mem_inc = PersonalMemory(base)
        for rec in extra:
            self.assertGreaterEqual(mem_inc.append_record(rec), 1)
        mem_full = PersonalMemory(base + extra)

        self.assertEqual(mem_inc.sentence_count, mem_full.sentence_count)
        case = {"id": "q", "msg_id": "q", "source": "antigravity", "session": "s3", "ts": "2026-01-02T00:00:00Z", "history": [], "in_msg": "内存占用", "prefix": "优化"}
        self.assertEqual(mem_inc.retrieve(case), mem_full.retrieve(case))
        self.assertEqual(mem_inc.prefix_memory_candidates(case), mem_full.prefix_memory_candidates(case))
        self.assertAlmostEqual(mem_inc.ngram_bonus(case, "内存占用"), mem_full.ngram_bonus(case, "内存占用"), places=9)

    def test_f9_prefix_memory_candidates_linear_equivalence_and_speed(self) -> None:
        rng = random.Random(42)
        vocab = ["甲", "乙", "丙", "丁", "戊", "己"]
        corpus = []
        for i in range(60):
            tail = "".join(rng.choice(vocab) for _ in range(rng.randint(2, 12)))
            corpus.append({
                "id": f"r{i}",
                "source": "antigravity",
                "session": "s1",
                "ts": f"2026-01-01T10:{i:02d}:00Z",
                "text": f"测试前缀{tail}",
            })
        mem = PersonalMemory(corpus)
        case = {
            "id": "q",
            "msg_id": "q",
            "source": "antigravity",
            "session": "s2",
            "ts": "2026-01-02T00:00:00Z",
            "history": [],
            "in_msg": "",
            "prefix": "测试前缀",
        }
        got = mem.prefix_memory_candidates(case, max_cands=5)
        self.assertTrue(got)
        # Verify causality: older timestamp excludes later records
        case_old = {**case, "ts": "2026-01-01T10:00:00Z"}
        self.assertEqual(mem.prefix_memory_candidates(case_old, max_cands=5), [])

        # Confirm O(M * 20) handles 1,000+ distinct tails rapidly (< 150ms)
        big_corpus = [
            {
                "id": f"b{i}",
                "source": "antigravity",
                "session": "s1",
                "ts": f"2026-01-01T00:00:{i // 60:02d}.{i % 60:03d}Z",
                "text": f"锚点词语_{i:04d}_尾部内容",
            }
            for i in range(1000)
        ]
        big_mem = PersonalMemory(big_corpus)
        t0 = time.perf_counter()
        _ = big_mem.prefix_memory_candidates({**case, "prefix": "锚点词语_"}, max_cands=3)
        dt_ms = (time.perf_counter() - t0) * 1000.0
        self.assertLess(dt_ms, 150.0, f"prefix_memory_candidates too slow: {dt_ms:.1f}ms")

    def test_f10_booting_server_not_restarted_by_concurrent_requests(self) -> None:
        started = threading.Event()
        release = threading.Event()
        calls = 0

        class _SlowLlama:
            port = 18180
            cfg = {"n_parallel": 2}
            proc = None

            def start(self, wait_timeout: float = 120.0) -> None:
                nonlocal calls
                calls += 1
                started.set()
                release.wait(timeout=3.0)

            def is_running(self) -> bool:
                return started.is_set() and not release.is_set()

            def stop(self) -> None:
                pass

        with tempfile.TemporaryDirectory() as td:
            state = DaemonState(model_path=Path(td) / "m.gguf", corpus_path=None, history_path=None, llama_server=_SlowLlama())
            t = threading.Thread(target=state.initialize, kwargs={"start_llama": True}, daemon=True)
            t.start()
            self.assertTrue(started.wait(timeout=2.0))
            r = state.predict({"app": "com.google.antigravity", "session": "s", "req_id": 1, "in_msg": "", "prefix": "测试"})
            self.assertFalse(r["show"])
            self.assertTrue(r.get("warming_up"))
            self.assertEqual(calls, 1)
            release.set()
            t.join(timeout=2.0)
            self.assertEqual(calls, 1)

    def test_f11_unified_no_memory_mid_sentence_closure_controls(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            def mk_state(p_tok: float, *, with_fim: bool = True):
                def h(payload: dict) -> dict:
                    if payload.get("n_predict", 1) == 1:
                        return {"completion_probabilities": [{"top_probs": [{"token": "日志", "prob": p_tok}]}]}
                    return {"content": "", "completion_probabilities": []}

                st = DaemonState(model_path=Path(td) / "m.gguf", corpus_path=None, history_path=None, default_threshold=0.45)
                st._seg_vocab = {"日志", "西瓜"}
                st._ready = True
                dec = CompletionDecoder(_MockServer(h), cfg={"heal_tokens": False, "n_predict": 10})
                if with_fim:
                    dec.build_fim_token_ids = lambda _p, _s: [101, 102, 103]  # type: ignore[method-assign]
                st._decoder = dec
                return st

            # 1) p=0.30 no-mem passes strict=0.45
            st_hi = mk_state(0.30)
            r1 = st_hi.predict({
                "app": "com.google.antigravity", "session": "c1", "req_id": 1, "history": [], "in_msg": "",
                "prefix": "先别动核心流程，把", "suffix": "打印出来方便定位", "threshold": 0.45,
                "composing": {"pinyin": "rizhi", "preview": "日志", "candidates": ["日志"], "converted_prefix": ""},
            })
            self.assertTrue(r1["show"])
            self.assertGreaterEqual(r1["score"], 0.45)

            # 2) p=0.14 no-mem passes balanced=0.20, hides at strict=0.45
            st_mid = mk_state(0.14)
            r2_bal = st_mid.predict({
                "app": "com.google.antigravity", "session": "c2", "req_id": 1, "history": [], "in_msg": "",
                "prefix": "先别动核心流程，把", "suffix": "打印出来方便定位", "threshold": 0.20,
                "composing": {"pinyin": "rizhi", "preview": "日志", "candidates": ["日志"], "converted_prefix": ""},
            })
            r2_str = st_mid.predict({
                "app": "com.google.antigravity", "session": "c2b", "req_id": 1, "history": [], "in_msg": "",
                "prefix": "先别动核心流程，把", "suffix": "打印出来方便定位", "threshold": 0.45,
                "composing": {"pinyin": "rizhi", "preview": "日志", "candidates": ["日志"], "converted_prefix": ""},
            })
            self.assertTrue(r2_bal["show"])
            self.assertFalse(r2_str["show"])

            # 3) unrelated xigua hides even at 0.20
            r3 = st_hi.predict({
                "app": "com.google.antigravity", "session": "c3", "req_id": 1, "history": [], "in_msg": "",
                "prefix": "先别动核心流程，把", "suffix": "打印出来方便定位", "threshold": 0.20,
                "composing": {"pinyin": "xigua", "preview": "西瓜", "candidates": ["西瓜"], "converted_prefix": ""},
            })
            self.assertFalse(r3["show"])

    def test_f13_make_cases_timestamp_order_and_batching(self) -> None:
        corpus = [
            {"id": "a", "source": "codex", "session": "s1", "ts": "2026-01-01T10:00:00Z", "text": "第一条基准消息内容足够长"},
            {"id": "b", "source": "codex", "session": "s1", "ts": "2026-01-01T10:00:00.100Z", "text": "第二条较晚消息不应该泄露"},
            {"id": "c", "source": "codex", "session": "s1", "ts": "2026-01-01T10:00:00.000Z", "text": "同毫秒消息也不应该互见"},
        ]
        cfg = {
            "history_max_msgs": 4,
            "history_max_chars": 400,
            "min_han_per_sentence": 4,
            "prefix_lengths": [2],
            "clause_prefix_length": 2,
            "max_target_chars": 20,
            "in_msg_max_chars": 200,
        }
        cases = mc.make_cases(corpus, cfg)
        for c in cases:
            if c["msg_id"] in ("a", "c"):
                self.assertEqual(c["history"], [], f"future or same-ts leaked into {c['msg_id']}: {c['history']}")
            elif c["msg_id"] == "b":
                self.assertEqual(len(c["history"]), 2)

    def test_f14_eval_report_gate_requires_dev(self) -> None:
        test_only = {
            "accuracy": {
                "test/ctx": {
                    "auc": {"gm2": 0.75},
                    "sweeps": {"gm2": [{"threshold": 0.20, "wrong_show_rate": 0.15, "saved_mean": 0.4, "show_rate": 0.3, "precision": 0.4}]},
                }
            }
        }
        gt = erp.gate(test_only, "test/ctx", "dev/ctx", 0.25)
        self.assertIsNotNone(gt)
        assert gt is not None
        self.assertFalse(gt["available"])
        self.assertIsNone(gt["chosen_on"])
        self.assertEqual(gt["reason"], "missing_dev")

        with_dev = {
            "accuracy": {
                **test_only["accuracy"],
                "dev/ctx": {
                    "auc": {"gm2": 0.72},
                    "sweeps": {"gm2": [{"threshold": 0.22, "wrong_show_rate": 0.20, "saved_mean": 0.35}]},
                },
            }
        }
        gt2 = erp.gate(with_dev, "test/ctx", "dev/ctx", 0.25)
        self.assertIsNotNone(gt2)
        assert gt2 is not None
        self.assertTrue(gt2["available"])
        self.assertEqual(gt2["chosen_on"], "dev")

    def test_r1_secret_patterns_quoted_bearer_and_placeholders(self) -> None:
        samples = [
            "token：DemoPass42",
            "token 是 DemoPass42",
            "密码是123",
            "password=abc",
            '{"password":"abc defg"}',
            '{"password":"Hello123 Piano9_Dummy"}',
            '{"password":"a\\"b Piano9_Dummy"}',
            '{"password":"' + "Piano9_Dummy_" * 20 + '"}',
            '{"password":"Piano9_Dummy',
            "password=(DemoPass42)",
            "token=~DemoPass42",
            "密码是【DemoPass42】",
            "api_key=DemoPass42",
            "access_token: DemoPass42",
            "auth_token=DemoPass42",
            "client_secret=DemoPass42",
            "db_password=DemoPass42",
            "Bearer Piano9_Dummy",
        ]
        for s in samples:
            self.assertTrue(ce.find_leaks(s), f"expected leak detection for {s!r}")
            red = ce.redact(s)
            self.assertFalse(ce.find_leaks(red), f"redacted text still leaked: {red!r}")
            self.assertNotIn("Piano9_Dummy", red)
            self.assertNotIn("DemoPass42", red)
            self.assertNotIn("abc defg", red)

        # Negative controls: pure-Chinese phrases and non-secret LLM/shell config identifiers.
        for benign in (
            "密码是什么",
            "密码是否正确",
            "口令怎么修改",
            "max_token = 256",
            "stop_token = '<|endoftext|>'",
            "eos_token = 151643",
            "fim_prefix_token = 151659",
            "old_pwd = '/tmp/work'",
            "tokenizer = AutoTokenizer",
            "passwordReset()",
        ):
            self.assertEqual(ce.find_leaks(benign), [], f"unexpected leak flag on {benign!r}")

        # IdentifierIndex must ignore placeholder words such as SECRET / HEX / EMAIL.
        for tag in ("<SECRET>", "<HEX>", "<EMAIL>", "SECRET", "HEX"):
            self.assertFalse(_is_safe_text_token(tag))

        with tempfile.TemporaryDirectory() as td:
            hist = Path(td) / "hist.jsonl"
            state = DaemonState(model_path=Path(td) / "m.gguf", corpus_path=None, history_path=hist)
            state._ready = True
            state._decoder = CompletionDecoder(_MockServer(lambda _p: {"content": "", "completion_probabilities": []}), cfg={"heal_tokens": False})

            for s in samples:
                rec = state.record({"app": "com.google.antigravity", "session": "s1", "text": s})
                self.assertFalse(rec["recorded"], f"should refuse recording {s!r}")
                self.assertFalse(rec["allow_history"])
            self.assertFalse(hist.exists())

            # Suffix containing Bearer secret must not yield identifier completion.
            pred = state.predict({
                "app": "com.google.antigravity",
                "session": "s2",
                "req_id": 1,
                "in_msg": "",
                "prefix": "Pia",
                "suffix": "Bearer Piano9_Dummy",
                "threshold": 0.1,
            })
            self.assertFalse(pred["show"])
            self.assertNotIn("no9_Dummy", pred.get("text", ""))

    def test_r4_startup_rescreens_legacy_history_and_scrub_cli(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            hist = Path(td) / "hist.jsonl"
            rows = [
                {"id": "live-000001", "source": "codex", "session": "s", "ts": "2026-01-01T00:00:01Z", "text": "正常历史记录内容"},
                {"id": "live-000002", "source": "codex", "session": "s", "ts": "2026-01-01T00:00:02Z", "text": "token：DemoPass42"},
            ]
            hist.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")

            state = DaemonState(model_path=Path(td) / "m.gguf", corpus_path=None, history_path=hist)
            state.initialize(start_llama=False)
            texts = [s.text for s in state._memory._sents]  # noqa: SLF001
            self.assertIn("正常历史记录内容", texts)
            self.assertNotIn("token：DemoPass42", texts)

            # Next recorded ID must advance past max_live_seq (live-000002 -> live-000003).
            rec = state.record({"app": "codex", "session": "s", "text": "新增第三条安全记录"})
            self.assertTrue(rec["recorded"])
            last_obj = json.loads(hist.read_text(encoding="utf-8").strip().splitlines()[-1])
            self.assertEqual(last_obj["id"], "live-000003")

            # scrub_history_file rewrites atomically with 0600 permissions and drops sensitive line.
            kept, dropped = scrub_history_file(hist)
            self.assertEqual((kept, dropped), (2, 1))
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(os.stat(hist).st_mode), 0o600)
            after_lines = [json.loads(ln)["text"] for ln in hist.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(after_lines, ["正常历史记录内容", "新增第三条安全记录"])

    def test_r8_reader_writer_publish_and_cache_epoch(self) -> None:
        mem = PersonalMemory([
            {"id": "m1", "source": "codex", "session": "s1", "ts": "2026-01-01T00:00:01Z", "text": "第一条消息内容测试"},
        ])
        orig_ts_append = mem._ts_keys.append  # noqa: SLF001
        entered = threading.Event()
        release = threading.Event()
        reader_errors: list[Exception] = []

        class _PausedList(list):
            def append(self, val):
                entered.set()
                release.wait(timeout=2.0)
                super().append(val)

        mem._ts_keys = _PausedList(mem._ts_keys)  # noqa: SLF001
        case = {"id": "q", "msg_id": "q", "source": "codex", "session": "s1", "ts": "2026-01-01T00:00:10Z", "prefix": "第一"}

        def writer():
            mem.append_record({"id": "m2", "source": "codex", "session": "s1", "ts": "2026-01-01T00:00:02Z", "text": "第二条消息内容测试"})

        def reader():
            if entered.wait(timeout=2.0):
                try:
                    _ = mem._causal_window(case)  # noqa: SLF001
                except Exception as exc:  # pragma: no cover
                    reader_errors.append(exc)
                finally:
                    release.set()

        tw = threading.Thread(target=writer)
        tr = threading.Thread(target=reader)
        tw.start()
        tr.start()
        tw.join(timeout=3.0)
        tr.join(timeout=3.0)
        self.assertEqual(reader_errors, [])
        self.assertEqual(mem.sentence_count, 2)
        _ = orig_ts_append

        # Cache version epoch changes after /record so stale keys cannot be reused.
        with tempfile.TemporaryDirectory() as td:
            st = DaemonState(model_path=Path(td) / "m.gguf", corpus_path=None, history_path=None)
            k0 = st._cache_key("codex", "s1", [], "", "测试", mem_version=st._mem_version)  # noqa: SLF001
            st.record({"app": "codex", "session": "s1", "text": "测试完成继续推进"})
            k1 = st._cache_key("codex", "s1", [], "", "测试", mem_version=st._mem_version)  # noqa: SLF001
            self.assertNotEqual(k0, k1)

    def test_r9_eval_fim_suffix_checked_post_fails_on_service_errors(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out_md = Path(td) / "out.md"
            with (
                mock.patch.object(efs, "post_json", return_value=({"show": False, "text": "", "warming_up": True}, 1.0)),
                mock.patch.object(efs, "vmmap_mb", return_value=(1, 10.0, 10.0)),
                mock.patch.object(erp, "leak_check"),
                mock.patch("time.sleep"),
                mock.patch.object(sys, "argv", ["eval_fim_suffix.py", "--base", "http://127.0.0.1:18181", "--out", str(out_md)]),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                rc = efs.main()
            self.assertEqual(rc, 1)
            report = out_md.read_text(encoding="utf-8")
            self.assertIn("service_error", report)
            self.assertIn("0/60", report)
            self.assertIn("**148**", report)

            # S3: Valid non-error JSON failing regression baselines MUST exit 1 with summary tags.
            out_md2 = Path(td) / "out_baseline.md"

            def _ok_but_wrong(url: str, body: dict):
                if url.endswith("/rerank"):
                    cands = body.get("candidates") or []
                    return {"candidates": list(reversed(cands))}, 1.0
                return {"show": False, "text": ""}, 1.0

            with (
                mock.patch.object(efs, "post_json", side_effect=_ok_but_wrong),
                mock.patch.object(efs, "vmmap_mb", return_value=(1, 10.0, 10.0)),
                mock.patch.object(erp, "leak_check"),
                mock.patch.object(sys, "argv", ["eval_fim_suffix.py", "--base", "http://127.0.0.1:18181", "--out", str(out_md2)]),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                rc2 = efs.main()
            self.assertEqual(rc2, 1)
            report2 = out_md2.read_text(encoding="utf-8")
            self.assertIn("REG_RR_BASELINE:", report2)
            self.assertIn("REG_ID_A:", report2)
            self.assertIn("REG_ID_B:", report2)

    def test_r10_split_dev_test_and_word_cases_timestamp_order(self) -> None:
        cases = [
            {"id": "c_late", "msg_id": "l", "source": "codex", "session": "late_sess", "ts": "2026-01-01T00:00:00.100Z"},
            {"id": "c_early", "msg_id": "e", "source": "codex", "session": "early_sess", "ts": "2026-01-01T00:00:00Z"},
        ]
        dev, test = mc.split_dev_test(cases, 0.5)
        self.assertEqual([c["session"] for c in dev], ["early_sess"])
        self.assertEqual([c["session"] for c in test], ["late_sess"])

        # Unknown word-only session ordered via _ts_sort_key against test cutoff.
        w_cases = [
            {"id": "w_early", "msg_id": "we", "source": "codex", "session": "w_early_sess", "ts": "2026-01-01T00:00:00Z"},
            {"id": "w_late", "msg_id": "wl", "source": "codex", "session": "w_late_sess", "ts": "2026-01-01T00:00:00.100Z"},
        ]
        w_dev, w_test = mc.split_word_cases_aligned(w_cases, cases, 0.5)
        self.assertEqual([c["session"] for c in w_dev], ["w_early_sess"])
        self.assertEqual([c["session"] for c in w_test], ["w_late_sess"])

    def test_r11_partial_prefix_token_and_missing_fim_never_boost(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            def mk(step1_probs: list[tuple[str, float]], *, with_fim: bool):
                def h(payload: dict) -> dict:
                    if payload.get("n_predict", 1) == 1:
                        return {"completion_probabilities": [{"top_probs": [{"token": t, "prob": p} for t, p in step1_probs]}]}
                    return {"content": "", "completion_probabilities": []}

                st = DaemonState(model_path=Path(td) / "m.gguf", corpus_path=None, history_path=None, default_threshold=0.45)
                st._seg_vocab = {"日志", "日历"}
                st._ready = True
                dec = CompletionDecoder(_MockServer(h), cfg={"heal_tokens": False, "n_predict": 10})
                if with_fim:
                    dec.build_fim_token_ids = lambda _p, _s: [1, 2, 3]  # type: ignore[method-assign]
                st._decoder = dec
                return st

            # Partial 1-char token "日" (0.31) must NOT boost 2-char "日志" even with FIM enabled.
            r_partial = mk([("日", 0.31)], with_fim=True).predict({
                "app": "com.google.antigravity", "session": "r11a", "req_id": 1, "history": [], "in_msg": "",
                "prefix": "接下来把", "suffix": "历翻到五月", "threshold": 0.45,
                "composing": {"pinyin": "rizhi", "preview": "日志", "candidates": ["日志"], "converted_prefix": ""},
            })
            self.assertFalse(r_partial["show"])

            # Missing build_fim_token_ids (None) must NOT boost even if full-word token has p=0.30.
            r_nofim = mk([("日志", 0.30)], with_fim=False).predict({
                "app": "com.google.antigravity", "session": "r11b", "req_id": 1, "history": [], "in_msg": "",
                "prefix": "先别动核心流程，把", "suffix": "打印出来方便定位", "threshold": 0.45,
                "composing": {"pinyin": "rizhi", "preview": "日志", "candidates": ["日志"], "converted_prefix": ""},
            })
            self.assertFalse(r_nofim["show"])

            # Full-word FIM prob 0.20 boosts >= 0.62; 0.30 boosts >= 0.68.
            r_20 = mk([("日志", 0.20)], with_fim=True).predict({
                "app": "com.google.antigravity", "session": "r11c", "req_id": 1, "history": [], "in_msg": "",
                "prefix": "先别动核心流程，把", "suffix": "打印出来方便定位", "threshold": 0.45,
                "composing": {"pinyin": "rizhi", "preview": "日志", "candidates": ["日志"], "converted_prefix": ""},
            })
            self.assertTrue(r_20["show"])
            self.assertGreaterEqual(r_20["score"], 0.62)

            r_30 = mk([("日志", 0.30)], with_fim=True).predict({
                "app": "com.google.antigravity", "session": "r11d", "req_id": 1, "history": [], "in_msg": "",
                "prefix": "先别动核心流程，把", "suffix": "打印出来方便定位", "threshold": 0.45,
                "composing": {"pinyin": "rizhi", "preview": "日志", "candidates": ["日志"], "converted_prefix": ""},
            })
            self.assertTrue(r_30["show"])
            self.assertGreaterEqual(r_30["score"], 0.68)

    def test_p32_identifier_hit_not_blocked_by_slow_decoder_init(self) -> None:
        started = threading.Event()
        release = threading.Event()

        class _DummyLlama:
            def is_running(self) -> bool:
                return True

            def start(self, *_a, **_kw) -> None:
                return None

            def stop(self) -> None:
                return None

        def _slow_decoder(*_a, **_kw):
            started.set()
            release.wait(timeout=2.0)
            return CompletionDecoder(_MockServer(lambda _p: {"content": "", "completion_probabilities": []}), cfg={"heal_tokens": False})

        with tempfile.TemporaryDirectory() as td:
            st = DaemonState(model_path=Path(td) / "m.gguf", corpus_path=None, history_path=None, llama_server=_DummyLlama())
            st._ident_index.add_record({"id": "id1", "source": "codex", "session": "s", "ts": "2026-01-01T00:00:00Z", "text": "调用 fetchUserProfile 接口"})
            with mock.patch.object(aid, "CompletionDecoder", side_effect=_slow_decoder):
                t = threading.Thread(target=st.initialize, kwargs={"start_llama": True}, daemon=True)
                t.start()
                self.assertTrue(started.wait(timeout=2.0))
                t0 = time.perf_counter()
                r = st.predict({
                    "app": "codex",
                    "session": "s",
                    "req_id": 1,
                    "in_msg": "",
                    "prefix": "fetchU",
                    "threshold": 0.1,
                })
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                release.set()
                t.join(timeout=2.0)
            self.assertTrue(r["show"])
            self.assertEqual(r["source"], "identifier")
            self.assertLess(elapsed_ms, 50.0)

    def test_record_sentences_atomic_batch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            hist = Path(td) / "hist.jsonl"
            st = DaemonState(model_path=Path(td) / "m.gguf", corpus_path=None, history_path=hist)
            bad = st.record({
                "app": "codex",
                "session": "s",
                "sentences": ["password=Demo!", "HiddenPart42!"],
            })
            self.assertFalse(bad["recorded"])
            self.assertFalse(bad["allow_history"])
            self.assertFalse(hist.exists())

            ok = st.record({
                "app": "codex",
                "session": "s",
                "sentences": ["第一句安全文本内容", "第二句安全文本内容", "第二句安全文本内容"],
            })
            self.assertTrue(ok["recorded"])
            lines = [json.loads(ln)["text"] for ln in hist.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(lines, ["第一句安全文本内容", "第二句安全文本内容"])

    def test_a1_a2_review_37a1864_patterns_and_full_string_sanitize(self) -> None:
        positives = [
            '密码是"Piano9_Dummy"',
            "密码为'Piano9_Dummy'",
            "密钥:Piano9_Dummy",
            "令牌=Piano9_Dummy",
            '{"accessToken":"Piano9_Dummy"}',
            '{"clientSecret":"Piano9_Dummy"}',
            '{"refreshToken":"Piano9_Dummy"}',
            '{"apiKey":"Piano9_Dummy"}',
            '{"privateKey":"Piano9_Dummy"}',
            '{"authToken":"Piano9_Dummy"}',
            '{"dbPassword":"Piano9_Dummy"}',
            "password=ab!HiddenPart42!",
            "password=Demo!HiddenPart42!",
            '{"password":\n  "Piano9_Dummy"}',
        ]
        for s in positives:
            self.assertTrue(ce.find_leaks(s), f"expected leak for {s!r}")
            red = ce.redact(s)
            self.assertFalse(ce.find_leaks(red), f"residual leak after redact: {red!r}")
            self.assertNotIn("Piano9_Dummy", red)
            self.assertNotIn("HiddenPart42", red)
            san = aid._sanitize_text_fail_closed(s)  # noqa: SLF001
            self.assertNotIn("Piano9_Dummy", san)
            self.assertNotIn("HiddenPart42", san)

        for benign in ("max_token = 256", "maxTokens: 256", "num_tokens = 128", "密码是什么", "密码错误"):
            self.assertEqual(ce.find_leaks(benign), [], f"false positive on {benign!r}")

        # Half-cut placeholder trimming on suffix/in_msg slices.
        self.assertFalse(aid._safe_head("a" * 298 + "<SECRET>", 300).endswith("<S"))  # noqa: SLF001
        self.assertFalse(aid._safe_tail("<SECRET>" + "b" * 598, 600).startswith("ECRET>"))  # noqa: SLF001

    def test_c2_record_utf16_and_http_413_limits(self) -> None:
        self.assertEqual(aid.MAX_RECORD_UTF16, 4096)
        self.assertEqual(aid.MAX_RECORD_BODY_BYTES, 65536)
        with tempfile.TemporaryDirectory() as td:
            st = DaemonState(model_path=Path(td) / "m.gguf", corpus_path=None, history_path=Path(td) / "h.jsonl")
            # 4096 Han chars succeeds; 4097 rejects cleanly as too_long.
            r_ok = st.record({"app": "codex", "session": "s", "full_paragraph": "文" * 4096, "text": "文" * 4096})
            self.assertTrue(r_ok["recorded"])
            r_bad = st.record({"app": "codex", "session": "s", "full_paragraph": "文" * 4097, "text": "文" * 4097})
            self.assertFalse(r_bad["recorded"])
            self.assertEqual(r_bad["reason"], "too_long")

            # HTTP 413 payload_too_large on oversized Content-Length.
            handler_cls = aid.make_handler(st)
            h = object.__new__(handler_cls)
            h.path = "/record"
            h.headers = {"Content-Length": str(aid.MAX_RECORD_BODY_BYTES + 1)}
            h.rfile = io.BytesIO(b"")
            replies: list[tuple[int, dict]] = []
            h._send_json = lambda status, data: replies.append((status, data))  # noqa: SLF001
            h.do_POST()
            self.assertEqual(replies[0][0], 413)
            self.assertEqual(replies[0][1]["error"], "payload_too_large")

    def test_c3_scrub_interleave_and_write_failure_retry(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "scrub.jsonl"
            st = DaemonState(model_path=Path(td) / "m.gguf", corpus_path=None, history_path=p)
            self.assertTrue(st.record({"app": "codex", "session": "s", "text": "第一条普通记录"})["recorded"])
            real_replace = aid._replace_history

            def interleave(src, dst):
                self.assertTrue(st.record({"app": "codex", "session": "s", "text": "第二条普通记录"})["recorded"])
                return real_replace(src, dst)

            with mock.patch.object(aid, "_replace_history", side_effect=interleave):
                scrub_history_file(p)

            reloaded = DaemonState(model_path=Path(td) / "m.gguf", corpus_path=None, history_path=p)
            reloaded.initialize(start_llama=False)
            self.assertEqual(reloaded.health_payload()["history_count"], 2)

            p2 = Path(td) / "retry.jsonl"
            st2 = DaemonState(model_path=Path(td) / "m.gguf", corpus_path=None, history_path=p2)
            with mock.patch.object(aid.os, "write", side_effect=OSError(28, "full disk")):
                with self.assertRaises(OSError):
                    st2.record({"app": "codex", "session": "s", "text": "普通记录重试"})
            r_retry = st2.record({"app": "codex", "session": "s", "text": "普通记录重试"})
            self.assertTrue(r_retry["recorded"])
            self.assertGreater(p2.stat().st_size, 0)

    def test_credential_fragments_across_sentences_and_client_history(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "history.jsonl"
            st = DaemonState(model_path=Path(td) / "m.gguf", corpus_path=None, history_path=path)
            st._ready = True
            st._decoder = mock.Mock()
            for fragments, prefix in (
                (["密码是ab", "！HiddenPart42！"], "Hidd"),
                (["token是", "Piano9_Dummy"], "Pia"),
                (["Header", "token是", "Piano9_Dummy"], "Pia"),
                (["Header", "accessToken=", "Piano9_Dummy"], "Pia"),
                (['password: "Blue Rain', 'Piano9_Dummy"'], "Pia"),
                (['password: "Blue Rain', "line2", "line3", "line4", 'Piano9_Dummy"'], "Pia"),
            ):
                with self.subTest(fragments=fragments):
                    ack = st.record({"sentences": fragments})
                    self.assertFalse(ack["allow_history"])
                    self.assertEqual(ack["reason"], "sensitive_dropped")
                    self.assertFalse(path.exists())
                    self.assertEqual(st.health_payload()["history_count"], 0)
                    self.assertEqual(st._normalize_history(fragments, ["FallbackName"]), [])
                    # The identifier index runs even while the model is asleep.
                    with mock.patch.object(st, "is_ready", return_value=False):
                        result = st.predict({"prefix": prefix, "history": fragments})
                    self.assertFalse(result["show"])
                    self.assertEqual(result["text"], "")
                    rr = st.rerank({"history": fragments, "candidates": ["的", "地"]})
                    self.assertFalse(rr["changed"])
            self.assertEqual(st._normalize_history(["普通记录甲", "普通记录乙"], []), ["普通记录甲", "普通记录乙"])

            # Session fallback is passed to the identifier matcher separately from client history.
            st._session_history["notes:s"].extend(["token是", "Piano9_Dummy"])
            with mock.patch.object(st, "is_ready", return_value=False):
                result = st.predict({"app": "notes", "session": "s", "prefix": "Pia"})
            self.assertEqual(result["text"], "")

    def test_credentials_completed_by_marked_text_without_suffix(self) -> None:
        st = DaemonState(model_path=Path("unused.gguf"), corpus_path=None, history_path=None)
        st._ready = True
        st._decoder = mock.Mock()
        with mock.patch.object(st._ident_index, "match_composing") as match, \
                mock.patch.object(st._memory, "retrieve") as retrieve:
            response = st.predict({
                "prefix": "token是",
                "composing": {"pinyin": "Piano9_Dummy", "preview": "拼"},
            })
            self.assertFalse(response["show"])
            match.assert_not_called()
            rr = st.rerank({"prefix": "密码是ab", "pinyin": "HiddenPart42", "candidates": ["的", "地"]})
            self.assertFalse(rr["changed"])
            retrieve.assert_not_called()

    def test_history_metadata_failures_never_truncate_existing_rows(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            for owner, operation in ((aid, "_private_file"), (os, "fstat")):
                with self.subTest(operation=operation):
                    path = Path(td) / f"{operation}.jsonl"
                    st = DaemonState(model_path=Path(td) / "m.gguf", corpus_path=None, history_path=path)
                    for text in ("普通记录甲", "普通记录乙"):
                        self.assertTrue(st.record({"text": text})["recorded"])
                    original = path.read_bytes()
                    ino = path.stat().st_ino
                    fstat = os.fstat
                    real_op = getattr(owner, operation)

                    def fail_history_fd(fd, *args):
                        # The sibling lockfile must still work.
                        if fstat(fd).st_ino == ino:
                            raise OSError(5, "simulated history metadata failure")
                        return real_op(fd, *args)

                    with mock.patch.object(owner, operation, side_effect=fail_history_fd), \
                            mock.patch.object(os, "ftruncate", wraps=os.ftruncate) as rollback:
                        with self.assertRaisesRegex(OSError, "metadata failure"):
                            st.record({"text": "待重试记录"})
                        rollback.assert_not_called()
                    self.assertEqual(path.read_bytes(), original)
                    self.assertEqual(st.health_payload()["history_count"], 2)
                    reloaded = DaemonState(model_path=Path(td) / "m.gguf", corpus_path=None, history_path=path)
                    self.assertEqual(reloaded.health_payload()["history_count"], 2)
                    self.assertTrue(st.record({"text": "待重试记录"})["recorded"])
                    self.assertEqual(len(path.read_bytes().splitlines()), 3)

    def test_partial_history_append_rolls_back_only_the_failed_batch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            for fail_with_zero in (False, True):
                with self.subTest(fail_with_zero=fail_with_zero):
                    path = Path(td) / f"partial-{fail_with_zero}.jsonl"
                    st = DaemonState(model_path=Path(td) / "m.gguf", corpus_path=None, history_path=path)
                    self.assertTrue(st.record({"text": "成功记录"})["recorded"])
                    original = path.read_bytes()
                    real_write = os.write
                    payload = {"sentences": ["待写记录甲", "待写记录乙"]}

                    def partial_then_fail(fd, buf):
                        if os.fstat(fd).st_size == len(original):
                            return real_write(fd, buf[:len(buf) // 2 + 4])
                        if fail_with_zero:
                            return 0
                        raise OSError(28, "simulated full disk")

                    with mock.patch.object(os, "write", side_effect=partial_then_fail):
                        with self.assertRaises(OSError):
                            st.record(payload)
                    self.assertEqual(path.read_bytes(), original)
                    self.assertEqual(st.health_payload()["history_count"], 1)
                    self.assertTrue(st.record(payload)["recorded"])
                    self.assertEqual([json.loads(line)["text"] for line in path.read_bytes().splitlines()],
                                     ["成功记录", *payload["sentences"]])

    def test_c5_rerank_not_ready_and_eval_strict_candidate_validation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            st = DaemonState(model_path=Path(td) / "m.gguf", corpus_path=None, history_path=None)
            r = st.rerank({"app": "codex", "session": "s", "req_id": 1, "candidates": ["的", "地"]})
            self.assertTrue(r.get("not_ready"))
            self.assertEqual(r["candidates"], ["的", "地"])

            out_md = Path(td) / "out.md"

            def _bad_rerank(url: str, body: dict):
                if url.endswith("/rerank"):
                    return {"candidates": []}, 1.0
                return {"show": False, "text": ""}, 1.0

            with (
                mock.patch.object(efs, "post_json", side_effect=_bad_rerank),
                mock.patch.object(efs, "vmmap_mb", return_value=(1, 10.0, 10.0)),
                mock.patch.object(erp, "leak_check"),
                mock.patch("time.sleep"),
                mock.patch.object(sys, "argv", ["eval_fim_suffix.py", "--base", "http://127.0.0.1:18181", "--out", str(out_md)]),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                rc = efs.main()
            self.assertEqual(rc, 1)
            self.assertIn("invalid_candidates" if False else "service_error", out_md.read_text(encoding="utf-8"))

    def test_c6_fim_mode_cache_key_isolation_and_monotonic_closure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            def mk(prob: float, fim_close_prob: float, *, with_fim: bool):
                def h(payload: dict) -> dict:
                    if payload.get("n_predict", 1) == 1:
                        return {"completion_probabilities": [{"top_probs": [{"token": "日志", "prob": prob}]}]}
                    return {"content": "", "completion_probabilities": []}

                st = DaemonState(model_path=Path(td) / "m.gguf", corpus_path=None, history_path=None, default_threshold=0.10)
                st._seg_vocab = {"日志"}
                st._ready = True
                dec = CompletionDecoder(_MockServer(h), cfg={"heal_tokens": False, "n_predict": 10})
                dec.build_fim_token_ids = (lambda _p, _s: [1, 2, 3]) if with_fim else (lambda _p, _s: None)  # type: ignore[method-assign]
                orig_predict = dec.predict
                dec.predict = lambda *a, **kw: {  # type: ignore[method-assign]
                    **orig_predict(*a, **kw),
                    "scores": {"p_first": 0.0, "gm2": 0.0, "gm_all": 0.0, "combined": 0.0, "fim_close_prob": fim_close_prob},
                }
                st._decoder = dec
                return st

            # Mode isolation: cache populated without FIM must NOT be reused when FIM becomes available.
            st_iso = mk(0.30, 0.0, with_fim=False)
            r0 = st_iso.predict({
                "app": "com.google.antigravity", "session": "c6", "req_id": 1, "history": [], "in_msg": "",
                "prefix": "这次演练结束后，把", "suffix": "归档后再检查校验值", "threshold": 0.45,
                "composing": {"pinyin": "rizhi", "preview": "日志", "candidates": ["日志"], "converted_prefix": ""},
            })
            self.assertFalse(r0["show"])
            # Now switch FIM on returning low prob 0.01; must NOT hit old fim0 cache entry (0.30)!
            st_iso._decoder.build_fim_token_ids = lambda _p, _s: [1, 2, 3]  # type: ignore[method-assign]
            st_iso._decoder.server = _MockServer(lambda _p: {"completion_probabilities": [{"top_probs": [{"token": "日志", "prob": 0.01}]}]})  # type: ignore[assignment]
            r1 = st_iso.predict({
                "app": "com.google.antigravity", "session": "c6", "req_id": 2, "history": [], "in_msg": "",
                "prefix": "这次演练结束后，把", "suffix": "归档后再检查校验值", "threshold": 0.45,
                "composing": {"pinyin": "rizhi", "preview": "日志", "candidates": ["日志"], "converted_prefix": ""},
            })
            self.assertFalse(r1["show"])
            self.assertLess(r1["score"], 0.10)

            # Monotonicity with fim_close_prob=0.25 across 0.09 -> 0.10 -> 0.15 -> 0.20.
            scores = []
            for idx, p in enumerate((0.09, 0.10, 0.15, 0.20)):
                res = mk(p, 0.25, with_fim=True).predict({
                    "app": "com.google.antigravity", "session": f"c6m{idx}", "req_id": 1, "history": [], "in_msg": "",
                    "prefix": "这次演练结束后，把", "suffix": "归档后再检查校验值", "threshold": 0.10,
                    "composing": {"pinyin": "rizhi", "preview": "日志", "candidates": ["日志"], "converted_prefix": ""},
                })
                scores.append(res["score"])
            self.assertGreaterEqual(min(scores), 0.62)
            self.assertEqual(scores, sorted(scores))

    def test_d4_parse_ts_key_comma_fractional_seconds(self) -> None:
        from retriever import parse_ts_key

        t_dot = parse_ts_key("2026-01-01T00:00:00.100Z")
        t_comma = parse_ts_key("2026-01-01T00:00:00,200Z")
        self.assertIsNotNone(t_dot)
        self.assertIsNotNone(t_comma)
        assert t_dot is not None and t_comma is not None
        self.assertGreater(t_comma, t_dot)

    def test_v1_v2_v6a_redteam_regressions(self) -> None:
        # V1: Chinese curly quotes & chained CamelCase credential keys.
        v1_positives = [
            "密码是“Piano9_Dummy”",
            "密码是‘Piano9_Dummy’",
            "password=“Piano9_Dummy”",
            '{"newPassword":"Piano9_Dummy"}',
            "myPassword=Piano9_Dummy",
            "confirmPassword: Piano9_Dummy",
            "jwtSecretKey=Piano9_Dummy",
            "apiSecretKey: Piano9_Dummy",
        ]
        for s in v1_positives:
            self.assertTrue(ce.find_leaks(s), f"V1 expected leak for {s!r}")
            red = ce.redact(s)
            self.assertFalse(ce.find_leaks(red), f"V1 residual leak after redact: {red!r}")
            self.assertNotIn("Piano9_Dummy", red)

        v1_negatives = [
            "max_token = 256",
            "maxTokens: 256",
            "num_tokens = 128",
            "stop_token = '<|endoftext|>'",
            "eos_token = 151643",
            "fim_prefix_token = 151659",
            "old_pwd = '/tmp/work'",
            "publicKey = 'abc123'",
            "primaryKey = 'abc123'",
            "cacheKey = 'abc123'",
            "hotkey = 'cmd+k'",
            "monkey = 'banana'",
            "secretariat = 'office'",
            "passwordReset()",
            "tokenizer = AutoTokenizer",
        ]
        for benign in v1_negatives:
            self.assertEqual(ce.find_leaks(benign), [], f"V1 false positive on {benign!r}")

        # V2: Multi-line secret straddling in_msg/prefix (Repro A) and prefix/composing/suffix (Repro B).
        with tempfile.TemporaryDirectory() as td:
            st = DaemonState(model_path=Path(td) / "m.gguf", corpus_path=None, history_path=None)
            st._ready = True
            st._decoder = CompletionDecoder(_MockServer(lambda _p: {"content": "", "completion_probabilities": []}), cfg={"heal_tokens": False})

            repro_a = st.predict({
                "app": "com.google.Chrome",
                "session": "v2a",
                "req_id": 1,
                "in_msg": '{"password":',
                "prefix": '  "Piano9_Dummy", Pia',
                "threshold": 0.1,
            })
            self.assertFalse(repro_a["show"])
            self.assertEqual(repro_a["text"], "")

            repro_b = st.predict({
                "app": "com.google.Chrome",
                "session": "v2b",
                "req_id": 1,
                "in_msg": "",
                "prefix": '{"password":',
                "composing": {"pinyin": "Pia", "preview": "Pia"},
                "suffix": '\n  "Piano9_Dummy"}',
                "threshold": 0.1,
            })
            self.assertFalse(repro_b["show"])
            self.assertEqual(repro_b["text"], "")

            # rerank must also fail closed cleanly (identity, unchanged) on Repro A.
            rr_a = st.rerank({
                "app": "com.google.Chrome",
                "session": "v2rr",
                "req_id": 1,
                "in_msg": '{"password":',
                "prefix": '  "Piano9_Dummy", Pia',
                "candidates": ["的", "地"],
            })
            self.assertFalse(rr_a["changed"])
            self.assertEqual(rr_a["candidates"], ["的", "地"])

        # V6a: Group D _rr path in eval_fim_suffix.py must NOT fall back to payload["candidates"].
        efs_src = (TOOLS_DIR / "eval_fim_suffix.py").read_text(encoding="utf-8")
        self.assertNotIn('or payload["candidates"]', efs_src)


if __name__ == "__main__":
    unittest.main()
