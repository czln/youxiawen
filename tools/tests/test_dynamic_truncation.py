#!/usr/bin/env python3
"""100% synthetic unit tests for Dynamic Confidence Truncation (decoder + composing gate)."""
from __future__ import annotations

import math
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent.parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from ai_daemon import DaemonState  # noqa: E402
from decoder import CompletionDecoder, _RolledCandidate  # noqa: E402


class _MockServer:
    def __init__(self, handler):
        self.cfg = {"seed": 42, "n_parallel": 2}
        self._handler = handler

    def completion(self, payload: dict) -> dict:
        return self._handler(payload)


def _lp(p: float) -> float:
    return math.log(max(p, 1e-12))


class TestDynamicTruncation(unittest.TestCase):
    def _make_decoder(self, **cfg_overrides) -> CompletionDecoder:
        cfg = {
            "heal_tokens": False,
            "beam_width": 1,
            "ext_bar": 0.25,
            "dynamic_truncation": True,
            **cfg_overrides,
        }
        return CompletionDecoder(_MockServer(lambda _p: {"content": "", "completion_probabilities": []}), cfg=cfg)

    def test_progressive_survival_decay_cuts_speculative_tail(self) -> None:
        dec = self._make_decoder()
        # Each token individually clears base ext_bar=0.25, yet cumulative survival
        # collapses and progressive mid/long bars reject trailing guesses.
        # "核对" (anchor) -> "一下" (cum=0.60 >= 0.22) -> "航班" (0.55 >= 0.45, cum=0.33 >= 0.32)
        # -> "应该" (cum=0.1815 < 0.32) CUT!
        pieces = ["核对", "一下", "航班", "应该", "可以"]
        lps = [_lp(0.75), _lp(0.60), _lp(0.55), _lp(0.55), _lp(0.55)]
        pred, kept_lps, kept_pieces = dec._apply_truncation("".join(pieces), pieces, lps)  # noqa: SLF001
        self.assertEqual(pred, "核对一下航班")
        self.assertEqual(len(kept_lps), len(kept_pieces))
        self.assertEqual("".join(kept_pieces), pred)

        # High sustained probability clears progressive bars and cumulative survival.
        hi_pieces = ["核对", "一下", "航班", "信息"]
        hi_lps = [_lp(0.95), _lp(0.92), _lp(0.90), _lp(0.88)]
        hi_pred, _, _ = dec._apply_truncation("".join(hi_pieces), hi_pieces, hi_lps)  # noqa: SLF001
        self.assertEqual(hi_pred, "核对一下航班信息")

    def test_probability_cliff_cut_after_high_prob_word(self) -> None:
        dec = self._make_decoder()
        # "日志" (p=0.90) -> "输出" (p=0.72) -> cliff drop to "格式" (p=0.30, <0.38 and <0.72*0.50).
        pieces = ["日志", "输出", "格式"]
        lps = [_lp(0.90), _lp(0.72), _lp(0.30)]
        pred, _, _ = dec._apply_truncation("".join(pieces), pieces, lps)  # noqa: SLF001
        self.assertEqual(pred, "日志输出")

        # When dynamic_truncation=False and ext_bar=0.25, "格式" (0.30 >= 0.25) survives.
        dec_static = self._make_decoder(dynamic_truncation=False)
        pred_static, _, _ = dec_static._apply_truncation("".join(pieces), pieces, lps)  # noqa: SLF001
        self.assertEqual(pred_static, "日志输出格式")

    def test_intra_token_clause_gate_cuts_comma_combo_tokens(self) -> None:
        dec = self._make_decoder()
        # Single BPE token "，但" / "，把" with moderate prob (< clause_drop_bar=0.62) MUST cut before comma.
        for combo in ("，但", "，把"):
            pieces = ["跑测试", combo, "顺便看看"]
            lps = [_lp(0.82), _lp(0.45), _lp(0.80)]
            pred, kept_lps, kept_pieces = dec._apply_truncation("".join(pieces), pieces, lps)  # noqa: SLF001
            self.assertEqual(pred, "跑测试")
            self.assertEqual(len(kept_lps), len(kept_pieces))

        # Prefix text before comma inside the same token is preserved cleanly ("先跑，但" -> "先跑").
        pieces2 = ["先跑，但", "看看"]
        lps2 = [_lp(0.48), _lp(0.80)]
        pred2, _, _ = dec._apply_truncation("".join(pieces2), pieces2, lps2)  # noqa: SLF001
        self.assertEqual(pred2, "先跑")

        # Very high confidence combo token clears clause_drop_bar and cumulative survival.
        pieces_hi = ["跑测试", "，并", "提交"]
        lps_hi = [_lp(0.92), _lp(0.88), _lp(0.86)]
        pred_hi, _, _ = dec._apply_truncation("".join(pieces_hi), pieces_hi, lps_hi)  # noqa: SLF001
        self.assertEqual(pred_hi, "跑测试，并提交")

    def test_clean_boundary_strips_dangling_delims_and_unmatched_openers(self) -> None:
        dec = self._make_decoder()
        cases = [
            (["跑测试", "，", "然后"], [_lp(0.85), _lp(0.75), _lp(0.10)], "跑测试"),
            (["调用函数", "（", "参数"], [_lp(0.85), _lp(0.75), _lp(0.10)], "调用函数"),
            (["打开文件", "“", "配置"], [_lp(0.85), _lp(0.75), _lp(0.10)], "打开文件"),
            (["查看（", "细节"], [_lp(0.85), _lp(0.10)], "查看"),
            (['设置"', "数值"], [_lp(0.85), _lp(0.10)], "设置"),
            (["运行“示例”", "，", "完成"], [_lp(0.85), _lp(0.80), _lp(0.10)], "运行“示例”"),
        ]
        for pieces, lps, expected in cases:
            pred, kept_lps, kept_pieces = dec._apply_truncation("".join(pieces), pieces, lps)  # noqa: SLF001
            self.assertEqual(pred, expected, f"failed tidy for {pieces}")
            self.assertEqual("".join(kept_pieces), pred)
            self.assertEqual(len(kept_lps), len(kept_pieces))

    def test_l1_memory_unlocks_long_phrase_in_predict(self) -> None:
        # Mock server produces a 4-token rollout where token 3 drops below dynamic long bar;
        # without L1 agreement it cuts to "运行测试", with strong L1 extra_candidate it preserves full phrase.
        def handler(payload: dict) -> dict:
            if payload.get("n_predict", 1) == 1:
                return {"completion_probabilities": [{"top_probs": [{"token": "运行", "prob": 0.90}]}]}
            return {
                "content": "测试并输出完整报告",
                "completion_probabilities": [
                    {"token": "测试", "logprob": _lp(0.85)},
                    {"token": "并", "logprob": _lp(0.50)},
                    {"token": "输出", "logprob": _lp(0.45)},
                    {"token": "完整报告", "logprob": _lp(0.42)},
                ],
            }

        dec = CompletionDecoder(
            _MockServer(handler),
            cfg={"heal_tokens": False, "beam_width": 1, "ext_bar": 0.25, "early_exit_prob": 0.10},
        )
        r_no_mem = dec.predict("我：先", prefix="先")
        self.assertEqual(r_no_mem["pred"], "运行测试并")

        r_mem = dec.predict("我：先", prefix="先", extra_candidates=[("运行测试并输出完整报告", 0.72)])
        self.assertEqual(r_mem["pred"], "运行测试并输出完整报告")

    def test_tail_coherence_score_safeguard(self) -> None:
        dec = self._make_decoder()
        strong = _RolledCandidate(
            pred="先跑测试看看",
            raw="先跑测试看看",
            pieces=["先跑", "测试", "看看"],
            lps=[_lp(0.90), _lp(0.88), _lp(0.86)],
            sent_pieces=["先跑", "测试", "看看"],
            sent_lps=[_lp(0.90), _lp(0.88), _lp(0.86)],
            healed_chars=0,
        )
        weak_tail = _RolledCandidate(
            pred="先跑测试看看",
            raw="先跑测试看看",
            pieces=["先跑", "测试", "看看"],
            lps=[_lp(0.90), _lp(0.88), _lp(0.02)],
            sent_pieces=["先跑", "测试", "看看"],
            sent_lps=[_lp(0.90), _lp(0.88), _lp(0.02)],
            healed_chars=0,
        )
        s_strong = dec._compute_scores(strong)  # noqa: SLF001
        s_weak = dec._compute_scores(weak_tail)  # noqa: SLF001
        self.assertLess(s_weak["gm_all"], 0.55 * s_weak["gm2"])
        self.assertLess(s_weak["combined"], s_strong["combined"])

    def test_composing_gate_drops_weak_tail_and_blocks_preview_piggyback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            def mk_state(head_tok: str, head_p: float, cont_text: str, cont_p: float):
                def h(payload: dict) -> dict:
                    if payload.get("n_predict", 1) == 1:
                        return {"completion_probabilities": [{"top_probs": [{"token": head_tok, "prob": head_p}]}]}
                    if not cont_text:
                        return {"content": "", "completion_probabilities": []}
                    return {
                        "content": cont_text,
                        "completion_probabilities": [{"token": cont_text, "logprob": _lp(cont_p)}],
                    }

                st = DaemonState(model_path=Path(td) / "m.gguf", corpus_path=None, history_path=None, default_threshold=0.20)
                st._seg_vocab = {"部署", "检查", "测试"}
                st._ready = True
                st._decoder = CompletionDecoder(
                    _MockServer(h),
                    cfg={"heal_tokens": False, "beam_width": 1, "ext_bar": 0.25, "early_exit_prob": 0.05},
                )
                return st

            # 1) Useful abbreviated head ("部署" != preview "部") with weak cont_text ("试试", p=0.14 < 0.24):
            #    MUST drop weak tail and return clean "部署" alone (without caching weak tail!).
            st1 = mk_state("部署", 0.72, "试试", 0.14)
            r1 = st1.predict({
                "app": "com.google.antigravity",
                "session": "dt1",
                "req_id": 1,
                "history": [],
                "in_msg": "",
                "prefix": "今天先",
                "threshold": 0.20,
                "composing": {"pinyin": "bs", "preview": "部", "candidates": ["部", "部署"], "converted_prefix": ""},
            })
            self.assertTrue(r1["show"])
            self.assertEqual(r1["text"], "部署")
            self.assertEqual(st1._cache.get(st1._cache_key("antigravity", "dt1", [], "", "今天先部署", mem_version=st1._mem_version)), None)  # noqa: SLF001

            # 2) Repeating Rime preview ("部署" == preview "部署") with very weak cont_text ("试试", p=0.10 < 0.17):
            #    MUST hide instead of piggybacking a noisy tail.
            st2 = mk_state("部署", 0.78, "试试", 0.10)
            r2 = st2.predict({
                "app": "com.google.antigravity",
                "session": "dt2",
                "req_id": 1,
                "history": [],
                "in_msg": "",
                "prefix": "今天先",
                "threshold": 0.20,
                "composing": {"pinyin": "bushu", "preview": "部署", "candidates": ["部署"], "converted_prefix": ""},
            })
            self.assertFalse(r2["show"])
            self.assertEqual(r2["text"], "")

            # 3) Repeating Rime preview with strong cont_text ("服务", p=0.72) still shows full phrase!
            st3 = mk_state("部署", 0.78, "服务", 0.72)
            r3 = st3.predict({
                "app": "com.google.antigravity",
                "session": "dt3",
                "req_id": 1,
                "history": [],
                "in_msg": "",
                "prefix": "今天先",
                "threshold": 0.20,
                "composing": {"pinyin": "bushu", "preview": "部署", "candidates": ["部署"], "converted_prefix": ""},
            })
            self.assertTrue(r3["show"])
            self.assertEqual(r3["text"], "部署服务")

    def test_t1_closing_quotes_preserved_and_mid_bracket_rolled_back(self) -> None:
        dec = self._make_decoder()
        # 1a) Closing quote/backtick opened in `prefix` MUST be preserved after comma cut.
        p_q, _, _ = dec._apply_truncation(  # noqa: SLF001
            'demo"，然后重启', ['demo"', "，", "然后重启"], [_lp(0.92), _lp(0.80), _lp(0.10)], prefix='设置 name="'
        )
        self.assertEqual(p_q, 'demo"')
        p_bt, _, _ = dec._apply_truncation(  # noqa: SLF001
            "status`，并检查", ["status`", "，并检查"], [_lp(0.92), _lp(0.30)], prefix="执行 `git "
        )
        self.assertEqual(p_bt, "status`")
        # Opening quote added inside output (not opened in prefix) IS stripped.
        p_open, _, _ = dec._apply_truncation(  # noqa: SLF001
            'name="demo', ['name="', "demo"], [_lp(0.90), _lp(0.10)], prefix="设置 "
        )
        self.assertEqual(p_open, "name=")
        # Standalone closing quote after ASCII token is not misread as opener.
        p_standalone, _, _ = dec._apply_truncation(  # noqa: SLF001
            'demo"，然后', ['demo"', "，", "然后"], [_lp(0.92), _lp(0.80), _lp(0.10)]
        )
        self.assertEqual(p_standalone, 'demo"')
        # Contractions do not corrupt single-quote parity.
        p_contr, _, _ = dec._apply_truncation(  # noqa: SLF001
            "don't stop'", ["don't ", "stop'", "，", "now"], [_lp(0.92), _lp(0.90), _lp(0.80), _lp(0.10)], prefix="say '"
        )
        self.assertEqual(p_contr, "don't stop'")

        # 1b) Mid-parenthesis cut rolls back to before unclosed opener.
        p_br, l_br, pc_br = dec._apply_truncation(  # noqa: SLF001
            "配置文件（位于目录）",
            ["配置文件", "（", "位于", "目录", "）"],
            [_lp(0.92), _lp(0.85), _lp(0.80), _lp(0.20), _lp(0.90)],
        )
        self.assertEqual(p_br, "配置文件")
        self.assertEqual("".join(pc_br), p_br)
        self.assertEqual(len(l_br), len(pc_br))

    def test_t2_context_aware_clause_preserves_technical_tokens(self) -> None:
        # Isolate the context-aware clause gate (clause_drop_bar=0.62) from long-tier length bars.
        dec = self._make_decoder(
            ext_mid_bar=0.45,
            ext_long_bar=0.45,
            ext_cum_mid=0.20,
            ext_cum_long=0.20,
            ext_max_unbacked_chars=32,
        )
        tech_cases = [
            (["今天", "12:30", "开会"], [_lp(0.85), _lp(0.50), _lp(0.80)], "今天12:30开会"),
            (["连接 ", "127.0.0.1", ":18181"], [_lp(0.90), _lp(0.88), _lp(0.52)], "连接 127.0.0.1:18181"),
            (["使用 ", "std::vector", " 容器"], [_lp(0.90), _lp(0.50), _lp(0.80)], "使用 std::vector 容器"),
            (["上限 ", "65,536", " 字节"], [_lp(0.90), _lp(0.52), _lp(0.80)], "上限 65,536 字节"),
        ]
        for pieces, lps, expected in tech_cases:
            pred, _, _ = dec._apply_truncation("".join(pieces), pieces, lps)  # noqa: SLF001
            self.assertEqual(pred, expected, f"tech token mangled for {pieces}")

        # Prose ASCII colon followed by space still triggers the clause gate (0.50 < 0.62).
        p_prose, _, _ = dec._apply_truncation("Note: check", ["Note", ":", " check"], [_lp(0.90), _lp(0.80), _lp(0.50)])  # noqa: SLF001
        self.assertEqual(p_prose, "Note")

    def test_t3_t4_composing_cache_score_and_l1_overlap(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # T3: When `best_head="配置文件"` extends beyond `matched_head="配置"` and weak `cont_text="试试"`
            # is dropped, speculative cache for "打开配置" MUST cache "文件" with head confidence (NOT 0.08)!
            def h_t3(payload: dict) -> dict:
                if payload.get("n_predict", 1) == 1:
                    return {"completion_probabilities": [{"top_probs": [{"token": "配置文件", "prob": 0.85}]}]}
                return {"content": "试试", "completion_probabilities": [{"token": "试试", "logprob": _lp(0.08)}]}

            st = DaemonState(model_path=Path(td) / "m.gguf", corpus_path=None, history_path=None, default_threshold=0.20)
            st._seg_vocab = {"配置", "文件", "配置文件"}
            st._ready = True
            st._decoder = CompletionDecoder(
                _MockServer(h_t3), cfg={"heal_tokens": False, "beam_width": 1, "ext_bar": 0.25, "early_exit_prob": 0.05}
            )
            r1 = st.predict({
                "app": "com.google.antigravity",
                "session": "t3",
                "req_id": 1,
                "history": [],
                "in_msg": "",
                "prefix": "打开",
                "threshold": 0.20,
                "composing": {"pinyin": "peizhi", "preview": "配置", "candidates": ["配置"], "converted_prefix": ""},
            })
            self.assertTrue(r1["show"])
            self.assertEqual(r1["text"], "配置文件")
            # Post-commit lookup hits warm cache with strong head-derived score, NOT dropped 0.08!
            r_post = st.predict({
                "app": "com.google.antigravity",
                "session": "t3",
                "req_id": 2,
                "history": [],
                "in_msg": "",
                "prefix": "打开配置",
                "threshold": 0.20,
            })
            self.assertTrue(r_post["show"])
            self.assertEqual(r_post["text"], "文件")
            self.assertGreaterEqual(r_post["score"], 0.80)

            # T4: Single-char L1 candidate "的" must NOT unlock multi-char hallucination "的胡乱猜测".
            def h_t4(payload: dict) -> dict:
                if payload.get("n_predict", 1) == 1:
                    return {"completion_probabilities": [{"top_probs": [{"token": "日志", "prob": 0.80}]}]}
                return {
                    "content": "的胡乱猜测",
                    "completion_probabilities": [{"token": "的胡乱猜测", "logprob": _lp(0.11)}],
                }

            st4 = DaemonState(model_path=Path(td) / "m.gguf", corpus_path=None, history_path=None, default_threshold=0.20)
            st4._seg_vocab = {"日志"}
            st4._ready = True
            st4._decoder = CompletionDecoder(
                _MockServer(h_t4), cfg={"heal_tokens": False, "beam_width": 1, "ext_bar": 0.25, "early_exit_prob": 0.05}
            )
            st4.record({"app": "com.google.antigravity", "session": "t4", "text": "打开日志的"})
            r4 = st4.predict({
                "app": "com.google.antigravity",
                "session": "t4",
                "req_id": 1,
                "history": [],
                "in_msg": "",
                "prefix": "打开",
                "threshold": 0.20,
                "composing": {"pinyin": "rizhi", "preview": "日志", "candidates": ["日志"], "converted_prefix": ""},
            })
            self.assertFalse(r4["show"])

    def test_t5_straddling_bpe_token_across_memory_backed_len(self) -> None:
        dec = self._make_decoder()
        pred, kept_lps, kept_pieces = dec._apply_truncation(  # noqa: SLF001
            "运行单元测试，顺便删库",
            ["运行", "单元", "测试，顺便删库"],
            [_lp(0.90), _lp(0.85), _lp(0.30)],
            memory_backed_len=6,
        )
        self.assertEqual(pred, "运行单元测试")
        self.assertEqual("".join(kept_pieces), pred)
        self.assertEqual(len(kept_lps), len(kept_pieces))

    def test_t6_leading_comma_after_prefix_or_best_head_blocked(self) -> None:
        dec = self._make_decoder()
        # Post-commit EOL onset comma is gated by confidence scores (not erased at token 0),
        # while a weak trailing token after the onset phrase is still trimmed cleanly.
        p_eol, _, _ = dec._apply_truncation(  # noqa: SLF001
            "，顺便猜一下", ["，顺便", "猜一下"], [_lp(0.55), _lp(0.20)], prefix="打开配置文件"
        )
        self.assertEqual(p_eol, "，顺便")
        # Tail clause extension (`initial_chars=4`, even at 0.50 < clause_drop_bar=0.62) MUST still be cut.
        p_tail_cut, _, _ = dec._apply_truncation(  # noqa: SLF001
            "，顺便看看", ["，顺便", "看看"], [_lp(0.50), _lp(0.50)], prefix="打开配置文件", initial_chars=4
        )
        self.assertEqual(p_tail_cut, "")

        # Composing rollout with initial_chars=len("配置文件")=4 enforces progressive & clause gates immediately.
        with tempfile.TemporaryDirectory() as td:
            def h_t6(payload: dict) -> dict:
                if payload.get("n_predict", 1) == 1:
                    return {"completion_probabilities": [{"top_probs": [{"token": "配置文件", "prob": 0.88}]}]}
                return {
                    "content": "，顺便猜一下",
                    "completion_probabilities": [
                        {"token": "，顺便", "logprob": _lp(0.35)},
                        {"token": "猜一下", "logprob": _lp(0.30)},
                    ],
                }

            st6 = DaemonState(model_path=Path(td) / "m.gguf", corpus_path=None, history_path=None, default_threshold=0.20)
            st6._seg_vocab = {"配置", "文件", "配置文件"}
            st6._ready = True
            st6._decoder = CompletionDecoder(
                _MockServer(h_t6), cfg={"heal_tokens": False, "beam_width": 1, "ext_bar": 0.25, "early_exit_prob": 0.05}
            )
            r6 = st6.predict({
                "app": "com.google.antigravity",
                "session": "t6",
                "req_id": 1,
                "history": [],
                "in_msg": "",
                "prefix": "打开",
                "threshold": 0.20,
                "composing": {"pinyin": "peizhi", "preview": "配置", "candidates": ["配置"], "converted_prefix": ""},
            })
            self.assertTrue(r6["show"])
            self.assertEqual(r6["text"], "配置文件")


if __name__ == "__main__":
    unittest.main()
