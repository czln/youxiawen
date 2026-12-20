#!/usr/bin/env python3
"""Unit tests for mid-sentence cursor suffix-aware FIM, overlap trimming, gap memory, and Tier 1.5 identifiers."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent.parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from ai_daemon import DaemonState  # noqa: E402
from decoder import CompletionDecoder, VocabIndex, trim_suffix_overlap  # noqa: E402
from identifier_index import IdentifierIndex  # noqa: E402
from retriever import PersonalMemory  # noqa: E402


class TestTrimSuffixOverlap(unittest.TestCase):
    def test_empty_suffix_noop(self) -> None:
        self.assertEqual(trim_suffix_overlap("日志已归档", ""), "日志已归档")
        self.assertEqual(trim_suffix_overlap("日志已归档", "   \n"), "日志已归档")

    def test_already_present_suppression(self) -> None:
        self.assertEqual(trim_suffix_overlap("归档后", "归档后再检查校验值"), "")
        self.assertEqual(trim_suffix_overlap("  归档后", "归档后再检"), "")

    def test_overshoot_cut(self) -> None:
        self.assertEqual(trim_suffix_overlap("日志归档后再检", "归档后再检查校验值"), "日志")
        self.assertEqual(trim_suffix_overlap("日志归档后再检完成", "归档后再检查校验值"), "日志")

    def test_boundary_overlap_and_punct(self) -> None:
        self.assertEqual(trim_suffix_overlap("先看日志。", "。然后重启"), "先看日志")
        self.assertEqual(trim_suffix_overlap("AICompletionClient.sw", ".swift"), "AICompletionClient")
        self.assertEqual(trim_suffix_overlap("查看日志 ", " 报错堆栈"), "查看日志")


class TestSuffixIdentifierIndex(unittest.TestCase):
    def test_mid_identifier_suffix_dedup(self) -> None:
        idx = IdentifierIndex([])
        m = idx.match_direct_ascii(
            in_msg="检查 AICompletionClient.swift",
            prefix="打开 AICompletion",
            history=[],
            source="antigravity",
            suffix=".swift",
        )
        self.assertIsNotNone(m)
        assert m is not None
        self.assertEqual(m.text, "Client")

    def test_already_typed_tail_suppressed(self) -> None:
        idx = IdentifierIndex([])
        m = idx.match_direct_ascii(
            in_msg="检查 AICompletionClient.swift",
            prefix="打开 AICompletionClient",
            history=[],
            source="antigravity",
            suffix=".swift",
        )
        self.assertIsNone(m)

    def test_below_cursor_tier15_composing_and_secret_filter(self) -> None:
        idx = IdentifierIndex([])
        m = idx.match_composing(
            raw_input="squ",
            preview="Squ",
            converted_prefix="",
            in_msg="",
            prefix="请看下面报错里的 ",
            history=[],
            source="antigravity",
            seg_vocab={"我们", "报错"},
            suffix="\nFatal error in SquirrelInputController.swift",
        )
        self.assertIsNotNone(m)
        assert m is not None
        self.assertEqual(m.text, "SquirrelInputController")

        ms = idx.match_direct_ascii(
            in_msg="",
            prefix="use sk-p",
            history=[],
            source="antigravity",
            suffix="\nkey=sk-proj-AbCdEfGhIjKlMnOp1234567890",
        )
        self.assertIsNone(ms)

    def test_attached_broken_suffix_fragment_not_indexed(self) -> None:
        idx = IdentifierIndex([])
        # Broken trailing fragment `.swift` right at cursor should not register as a standalone identifier.
        m = idx.match_direct_ascii(
            in_msg="",
            prefix="打开 swi",
            history=[],
            source="antigravity",
            suffix="ftHelper",
        )
        self.assertIsNone(m)


class TestSuffixPersonalMemory(unittest.TestCase):
    def test_gap_phrase_memory_and_right_ngram_bonus(self) -> None:
        corpus = [
            {
                "id": "m1",
                "session": "s1",
                "source": "antigravity",
                "ts": "2026-01-01T10:00:00",
                "text": "先别动核心流程，把日志打印出来方便排查异常",
            },
            {
                "id": "m2",
                "session": "s1",
                "source": "antigravity",
                "ts": "2026-01-01T10:01:00",
                "text": "请认真地核对每段脚本内容",
            },
        ]
        mem = PersonalMemory(corpus)
        case_gap = {
            "id": "c1",
            "msg_id": "c1",
            "session": "s2",
            "source": "antigravity",
            "ts": "2026-01-02T10:00:00",
            "history": [],
            "in_msg": "",
            "prefix": "先别动核心流程，把",
            "suffix": "打印出来方便排查异常",
        }
        cands = mem.prefix_memory_candidates(case_gap, max_cands=3)
        self.assertTrue(cands)
        self.assertEqual(cands[0][0], "日志")
        self.assertGreaterEqual(cands[0][1], 0.55)

        case_r = {
            "id": "c2",
            "msg_id": "c2",
            "session": "s2",
            "source": "antigravity",
            "ts": "2026-01-02T10:00:00",
            "history": [],
            "in_msg": "",
            "prefix": "请认真",
            "suffix": "核对每段脚本内容",
        }
        s_di = mem.right_ngram_bonus(case_r, "地", "核对每段脚本内容")
        s_de = mem.right_ngram_bonus(case_r, "的", "核对每段脚本内容")
        self.assertGreater(s_di, s_de)


class _MockRichFimServer:
    """Minimal mock llama-server supporting completion() for testing _predict_fim."""

    def __init__(self, handler):
        self.cfg = {"seed": 42, "n_parallel": 2}
        self._handler = handler
        self.calls: list[dict] = []

    def completion(self, payload: dict) -> dict:
        self.calls.append(payload)
        return self._handler(payload)


class TestPredictFimRegression(unittest.TestCase):
    def test_llm_fim_runs_without_extra_candidates_and_slices_lps_by_piece_len(self) -> None:
        def handler(payload: dict) -> dict:
            # First call: greedy FIM returning multi-char token "日志" + overshoot "打印出来"
            if payload.get("n_predict", 1) > 1:
                return {
                    "content": "日志打印出来看看",
                    "completion_probabilities": [
                        {
                            "token": "日志",
                            "logprob": -0.2,
                            "top_logprobs": [{"token": "日志", "logprob": -0.2}, {"token": "数据", "logprob": -2.0}],
                        },
                        {
                            "token": "打印出来",
                            "logprob": -0.1,
                            "top_logprobs": [{"token": "打印出来", "logprob": -0.1}],
                        },
                    ],
                }
            return {"completion_probabilities": []}

        srv = _MockRichFimServer(handler)
        dec = CompletionDecoder(srv, cfg={"heal_tokens": False, "n_predict": 10, "ext_bar": 0.0})
        res = dec.predict(
            prompt="我：先别动核心流程，把",
            prefix="先别动核心流程，把",
            extra_candidates=[],
            suffix="打印出来方便排查异常",
        )
        self.assertEqual(res["pred"], "日志")
        self.assertEqual(len(res["lps"]), 1)  # sliced by piece char len ("日志"), NOT len("日志")==2!
        self.assertGreaterEqual(res["scores"]["combined"], 0.20)
        self.assertEqual(len(srv.calls), 1)

    def test_fim_left_boundary_token_healing_single_char_completion(self) -> None:
        def handler(payload: dict) -> dict:
            p = str(payload.get("prompt", ""))
            if payload.get("n_predict", 1) > 1:
                return {
                    "content": "，以便备份。",
                    "completion_probabilities": [
                        {
                            "token": "，",
                            "logprob": -2.2,
                            "top_logprobs": [{"token": "，", "logprob": -2.2}],
                        },
                    ],
                }
            if "<|fim_prefix|>" in p:
                return {
                    "completion_probabilities": [
                        {
                            "top_probs": [{"token": "文件", "prob": 0.0012}],
                        }
                    ]
                }
            # L2R fallback heal probe from prompt[:-1]
            return {
                "completion_probabilities": [
                    {
                        "top_probs": [
                            {"token": "文件", "prob": 0.12},
                            {"token": "文档", "prob": 0.003},
                        ]
                    }
                ]
            }

        srv = _MockRichFimServer(handler)
        dec = CompletionDecoder(srv, cfg={"heal_tokens": True, "n_predict": 10, "ext_bar": 0.0})
        v = VocabIndex()
        v.prefix_has_longer.add("文")
        dec.vocab = v

        res = dec.predict(
            prompt="我：我们需要把服务器的配置文",
            prefix="我们需要把服务器的配置文",
            extra_candidates=[],
            suffix="保存到本地磁盘",
        )
        self.assertEqual(res["pred"], "件")
        self.assertEqual(res["healed_chars"], 1)
        self.assertGreaterEqual(res["scores"]["combined"], 0.20)

    def test_daemon_composing_with_suffix_ri_and_riz(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            hist_p = td_p / "hist.jsonl"
            for use_corpus in (False, True):
                corpus_p = None
                if use_corpus:
                    corpus_p = td_p / "corpus.jsonl"
                    corpus_p.write_text(
                        '{"id":"m1","session":"s0","source":"antigravity","ts":"2026-01-01T10:00:00","text":"先别动核心流程，把日志打印出来方便定位"}\n',
                        encoding="utf-8",
                    )

                def handler(payload: dict) -> dict:
                    if payload.get("n_predict", 1) == 1:
                        return {
                            "completion_probabilities": [
                                {
                                    "top_probs": [
                                        {"token": "日志", "prob": 0.45},
                                        {"token": "日", "prob": 0.05},
                                    ]
                                }
                            ]
                        }
                    return {
                        "content": "打印出来",
                        "completion_probabilities": [
                            {"token": "打印出来", "logprob": -0.1, "top_logprobs": [{"token": "打印出来", "logprob": -0.1}]},
                        ],
                    }

                srv = _MockRichFimServer(handler)
                dec = CompletionDecoder(srv, cfg={"heal_tokens": False, "n_predict": 10, "ext_bar": 0.0})
                state = DaemonState(
                    model_path=td_p / "fake.gguf",
                    corpus_path=corpus_p,
                    history_path=hist_p,
                    default_threshold=0.20,
                    decoder_cfg={"heal_tokens": False, "n_predict": 10, "ext_bar": 0.0},
                )
                state._seg_vocab = {"日志", "我们"}
                state._ready = True
                state._decoder = dec

                for comp in (
                    {"pinyin": "ri", "preview": "日", "candidates": ["日", "入"], "converted_prefix": ""},
                    {"pinyin": "riz", "preview": "日z", "candidates": ["日志", "日"], "converted_prefix": ""},
                ):
                    res = state.predict({
                        "app": "com.google.antigravity",
                        "session": f"sess-{use_corpus}-{comp['pinyin']}",
                        "req_id": 1,
                        "history": [],
                        "in_msg": "",
                        "prefix": "先别动核心流程，把",
                        "suffix": "打印出来方便定位",
                        "composing": comp,
                    })
                    self.assertTrue(res["show"], f"failed for corpus={use_corpus}, comp={comp}: {res}")
                    self.assertEqual(res["text"], "日志")
                    self.assertTrue(res["replace_composing"])

    def test_full_pinyin_single_word_fim_gap_closure_and_unrelated_suppression(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            hist_p = td_p / "hist.jsonl"

            def handler(payload: dict) -> dict:
                if payload.get("n_predict", 1) == 1:
                    return {
                        "completion_probabilities": [
                            {
                                "top_probs": [
                                    {"token": "日志", "prob": 0.9464},
                                    {"token": "数据", "prob": 0.02},
                                ]
                            }
                        ]
                    }
                # Stage 2 FIM repeats `line_suffix` -> trim_suffix_overlap trims to ""
                return {
                    "content": "打印出来方便定位",
                    "completion_probabilities": [
                        {
                            "token": "打印出来方便定位",
                            "logprob": -0.08,
                            "top_probs": [{"token": "打印出来方便定位", "prob": 0.92}],
                        }
                    ],
                }

            srv = _MockRichFimServer(handler)
            dec = CompletionDecoder(srv, cfg={"heal_tokens": False, "n_predict": 10, "ext_bar": 0.0})
            state = DaemonState(
                model_path=td_p / "fake.gguf",
                corpus_path=None,
                history_path=hist_p,
                default_threshold=0.20,
                decoder_cfg={"heal_tokens": False, "n_predict": 10, "ext_bar": 0.0},
            )
            state._seg_vocab = {"日志", "西瓜"}
            state._ready = True
            state._decoder = dec

            # Full-pinyin single-word closure (`rizh` and `rizhi`, preview == "日志") MUST show!
            for py in ("rizh", "rizhi"):
                res = state.predict({
                    "app": "com.google.antigravity",
                    "session": f"close-{py}",
                    "req_id": 1,
                    "history": [],
                    "in_msg": "",
                    "prefix": "先别动核心流程，把",
                    "suffix": "打印出来方便定位",
                    "composing": {"pinyin": py, "preview": "日志", "candidates": ["日志", "日至"], "converted_prefix": ""},
                })
                self.assertTrue(res["show"], f"expected show=True for {py}: {res}")
                self.assertEqual(res["text"], "日志")
                self.assertGreaterEqual(res["score"], 0.45)

            # End-of-line (`suffix=""`) with identical preview & empty continuation MUST stay hidden!
            def eol_handler(payload: dict) -> dict:
                if payload.get("n_predict", 1) == 1:
                    if str(payload.get("prompt", "")).endswith("日志"):
                        return {"completion_probabilities": [{"top_probs": [{"token": "。", "prob": 0.90}]}]}
                    return {"completion_probabilities": [{"top_probs": [{"token": "日志", "prob": 0.90}]}]}
                return {"content": "", "completion_probabilities": []}

            dec_eol = CompletionDecoder(_MockRichFimServer(eol_handler), cfg={"heal_tokens": False, "n_predict": 10})
            state._decoder = dec_eol
            r_eol = state.predict({
                "app": "com.google.antigravity",
                "session": "eol-same",
                "req_id": 1,
                "history": [],
                "in_msg": "",
                "prefix": "先别动核心流程，把",
                "suffix": "",
                "composing": {"pinyin": "rizhi", "preview": "日志", "candidates": ["日志"], "converted_prefix": ""},
            })
            self.assertFalse(r_eol["show"])

            # Unrelated mid-sentence word ("xigua"/"西瓜") MUST stay hidden!
            def unr_handler(payload: dict) -> dict:
                if payload.get("n_predict", 1) == 1:
                    return {"completion_probabilities": [{"top_probs": [{"token": "日志", "prob": 0.90}]}]}
                return {"content": "", "completion_probabilities": []}

            dec_unr = CompletionDecoder(_MockRichFimServer(unr_handler), cfg={"heal_tokens": False, "n_predict": 10})
            state._decoder = dec_unr
            r_unr = state.predict({
                "app": "com.google.antigravity",
                "session": "unrel",
                "req_id": 1,
                "history": [],
                "in_msg": "",
                "prefix": "先别动核心流程，把",
                "suffix": "打印出来方便定位",
                "composing": {"pinyin": "xigua", "preview": "西瓜", "candidates": ["西瓜"], "converted_prefix": ""},
            })
            self.assertFalse(r_unr["show"])
            self.assertLess(r_unr["score"], 0.20)

    def test_inject_slot_preserves_explicit_rerank_slot(self) -> None:
        class _HttpStub:
            port = 18180
            cfg = {"seed": 42, "n_parallel": 2}

        dec = CompletionDecoder(_HttpStub(), cfg={"id_slot": 0})
        # Stay 100% offline: mock `_transport_mode` instead of probing live 127.0.0.1:18180/health.
        dec._transport_mode = lambda: "http"  # type: ignore[method-assign]
        self.assertEqual(dec._inject_slot({"prompt": "hi"})["id_slot"], 0)
        self.assertEqual(dec._inject_slot({"prompt": "hi", "id_slot": 1})["id_slot"], 1)


if __name__ == "__main__":
    unittest.main()
