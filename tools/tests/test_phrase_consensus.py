"""Deterministic phrase-selection tests. All history is synthetic and in-memory."""
from __future__ import annotations

import math
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from ai_daemon import DaemonState  # noqa: E402
from decoder import CompletionDecoder  # noqa: E402
from pinyin_dict import PinyinMatcher  # noqa: E402
from retriever import PersonalMemory  # noqa: E402


PREFIX = "帮我把这个问题"
COMMON = "复现一下"
A = COMMON + "，再提交修复"
B = COMMON + "，先不要改代码"


class ScriptedServer:
    """Provide a first-token distribution and one greedy continuation per branch."""

    def __init__(self, branches):
        self.branches = branches
        self.calls = []
        self.tail_probability = .99

    def completion(self, payload):
        self.calls.append(payload)
        if payload["n_predict"] == 1:
            top = [{"token": t, "prob": p} for t, p, _ in self.branches]
            return {"completion_probabilities": [{"top_probs": top}]}
        if "<|fim_middle|>" in payload["prompt"]:
            first, prob, tail = self.branches[0]
            pieces = [(first, prob)]
        else:
            tail = next(tail for t, _, tail in self.branches if payload["prompt"].endswith(t))
            pieces = []
        pieces += [(token, self.tail_probability) for token in tail]
        return {
            "content": "".join(t for t, _ in pieces),
            "completion_probabilities": [{"token": t, "logprob": math.log(p)} for t, p in pieces],
        }


def decoder(*branches, **cfg):
    return CompletionDecoder(ScriptedServer(branches), {
        "heal_tokens": False, "beam_width": 2, "fast_dominance": True, "ext_bar": .25,
        "phrase_vocab": {"复现", "一下", "提交", "修复", "代码", "打开", "运行", "脚本", "整理好"},
        **cfg,
    })


def history(endings, prefix=PREFIX):
    return PersonalMemory([
        dict(session="test", id=str(i), ts=f"2026-01-01T10:00:0{i}Z", source="test",
             text=prefix + text) for i, text in enumerate(endings)
    ])


def predict_with_history(dec, memory, prefix=PREFIX, recent=()):
    case = dict(prefix=prefix, history=list(recent), in_msg="", session="test",
                ts="2026-01-01T11:00:00Z", msg_id="next", source="test")
    return dec.predict(prefix, prefix, extra_candidates=memory.prefix_memory_candidates(case),
                       rerank_bonus_fn=lambda t: memory.ngram_bonus(case, t))


class TestPhraseConsensus(unittest.TestCase):
    def test_same_session_context_does_not_resolve_a_fork_by_recency(self):
        # A live daemon supplies the four most recent messages when the
        # client has no explicit history. Their context scores differ.
        for prefix, common, a, b in [
            (PREFIX, COMMON, A, B),
            ("请先把资料", "整理好", "整理好，发给小组", "整理好，等我确认"),
        ]:
            for first, second in ((a, b), (b, a)):
                with self.subTest(prefix=prefix, first=first):
                    endings = [first, second] * 2
                    mem = history(endings, prefix)
                    recent = [prefix + text for text in endings]
                    for preferred in (first, second):
                        tail = preferred[len(common):]
                        dec = decoder((common, .99, [tail]))
                        result = predict_with_history(dec, mem, prefix, recent)
                        self.assertEqual(result["pred"], common)
                        self.assertGreaterEqual(result["scores"]["combined"], .20)
                        dec = decoder(("，", .99, [tail[1:]]))
                        pending = predict_with_history(dec, mem, prefix + common, recent)
                        self.assertEqual(pending["pred"], "")
                        self.assertEqual(pending["scores"]["combined"], 0)
                        dec = decoder((tail[2:], .99, []))
                        resolved = predict_with_history(dec, mem, prefix + common + tail[:2], recent)
                        self.assertEqual(resolved["pred"], tail[2:])

    def test_conflicting_memory_order_with_and_without_model_dominance(self):
        for first, second in ((A, B), (B, A)):
            mem = history([first, second] * 2)
            for prob in (.015, .99):
                with self.subTest(first=first, prob=prob):
                    dec = decoder(("复现", prob, ["一下", "，", first[len(COMMON) + 1:]]))
                    result = predict_with_history(dec, mem)
                    self.assertEqual(result["pred"], COMMON)
                    self.assertGreaterEqual(result["scores"]["combined"], .20)
                    self.assertEqual(len(result["lps"]), 2 if prob > .5 else 1)
                    self.assertEqual(len(dec.server.calls), 2 if prob > .5 else 1)

    def test_next_step_stays_quiet_until_user_resolves_fork(self):
        mem = history([A, B] * 2)
        for prefix, first, tail in [(PREFIX + COMMON, "，", "再提交修复"),
                                    (PREFIX + COMMON + "，", "先", "不要改代码")]:
            dec = decoder((first, .99, [tail]))
            result = predict_with_history(dec, mem, prefix)
            self.assertEqual(result["pred"], "")
            self.assertEqual(result["scores"]["combined"], 0)
            self.assertEqual(result["lps"], [])
        resolved = predict_with_history(decoder(("提交", .99, ["修复"])), mem, PREFIX + COMMON + "，再")
        self.assertEqual(resolved["pred"], "提交修复")

    def test_two_model_rollouts_agree_before_comma(self):
        dec = decoder(("复现", .39, ["一下", "，", "再提交修复"]),
                      ("复", .38, ["现", "一下", "，", "先不要改代码"]))
        result = dec.predict(PREFIX, PREFIX)
        self.assertEqual(result["pred"], COMMON)
        self.assertEqual(result["n_candidates"], 2)
        self.assertEqual(len(dec.server.calls), 3)

    def test_score_of_common_phrase_does_not_include_discarded_tail(self):
        scores = []
        for p in (.26, .99):
            dec = decoder(("检查", .30, ["日志"]))
            dec.server.tail_probability = p
            result = dec.predict("请先", "请先", extra_candidates=[("检查日志", .38), ("检查配置", .38)])
            self.assertEqual(result["pred"], "检查")
            self.assertEqual(result["lps"], [math.log(.30)])
            scores.append(result["scores"]["combined"])
        self.assertAlmostEqual(scores[0], scores[1])
        self.assertLess(scores[0], .45)

    def test_shared_text_must_end_at_a_word_boundary_in_both_candidates(self):
        # Only the second candidate contains a known word that straddles the cut.
        dec = decoder(("运行脚架", .39, []), ("运行脚本", .38, []))
        result = dec.predict("请先", "请先")
        self.assertEqual(result["pred"], "运行")
        self.assertEqual(len(result["lps"]), 1)

    def test_close_unrelated_openings_suppress_even_on_fast_path(self):
        for top, runner, calls in ((.39, .38, 3), (.48, .47, 2)):
            dec = decoder(("修复", top, ["代码"]), ("重构", runner, ["代码"]))
            result = dec.predict(PREFIX, PREFIX)
            self.assertEqual(result["pred"], "")
            self.assertEqual(result["scores"]["combined"], 0)
            self.assertEqual(result["n_candidates"], calls - 1)
            self.assertEqual(len(dec.server.calls), calls)

    def test_empty_rollouts_have_no_candidates_or_scores(self):
        dec = decoder(("运行", .33, []), ("部署", .32, []))
        result = dec.predict("请先", "请先", initial_chars=2)
        self.assertEqual(result["pred"], "")
        self.assertEqual(result["lps"], [])
        self.assertEqual(result["n_candidates"], 0)
        self.assertFalse(any(result["scores"].values()))

    def test_shared_character_completes_known_pinyin_head_only(self):
        dec = decoder(("开文件", .39, []), ("开窗口", .38, []))
        result = dec.predict("请打", "请打", initial_chars=1)
        self.assertEqual(result["pred"], "开")
        self.assertEqual(len(result["lps"]), 1)
        self.assertEqual(dec.predict("请打", "请打")["pred"], "")
        self.assertEqual(dec.predict("请写", "请写", initial_chars=1)["pred"], "")
        dec = decoder(("好", .99, ["，发给小组"]))
        extras = [("好，发给小组", .66), ("好，等我确认", .59)]
        for head, expected in (("整理", "好"), ("办理", "")):
            prefix = "请先把资料" + head
            result = dec.predict(prefix, prefix, extra_candidates=extras, initial_chars=len(head))
            self.assertEqual(result["pred"], expected)

    def test_strong_context_or_single_stable_answer_keeps_full_phrase(self):
        dec = decoder(("修复", .39, ["代码"]), ("重构", .38, ["代码"]))
        for preferred in ("修复代码", "重构代码"):
            reranked = dec.predict(PREFIX, PREFIX, rerank_bonus_fn=lambda s: float(s == preferred))
            self.assertEqual(reranked["pred"], preferred)
            self.assertEqual(reranked["n_candidates"], 2)
        for complete in (A, "浙江大学医学院附属第一医院", "AICompletionClient.swift"):
            dec = decoder(("其他", .015, []))
            result = dec.predict(PREFIX, PREFIX, extra_candidates=[(complete, .90), (B, .40)])
            self.assertEqual(result["pred"], complete)

    def test_fim_normalizes_right_overlap_before_comparing_evidence(self):
        suffix = "后再处理"
        dec = decoder(("复现", .99, ["一下", "，", "再提交修复", suffix]))
        result = dec.predict(PREFIX, PREFIX, suffix=suffix,
                             extra_candidates=[(A + suffix, .60), (B + suffix, .61)])
        self.assertEqual(result["pred"], COMMON)
        self.assertEqual(len(result["lps"]), 2)
        self.assertFalse(result["scores"]["bridged_suffix"])
        self.assertEqual(result["scores"]["fim_close_prob"], 0)
        self.assertEqual(len(dec.server.calls), 1)
        single = dec.predict(PREFIX, PREFIX, suffix=suffix, extra_candidates=[(A, .65), (A + suffix, .66)])
        self.assertEqual(single["pred"], A)
        self.assertTrue(single["scores"]["bridged_suffix"])
        self.assertEqual(single["scores"]["fim_close_prob"], 0)

    def test_fim_discarded_branch_cannot_raise_shared_phrase_score(self):
        dec = decoder(("检查", .30, ["日志"]))
        scores = []
        for tail_probability in (.26, .99):
            dec.server.tail_probability = tail_probability
            result = dec.predict("请先", "请先", suffix="的内容",
                                 extra_candidates=[("检查日志", .38), ("检查配置", .38)])
            self.assertEqual(result["pred"], "检查")
            self.assertEqual(result["lps"], [math.log(.30)])
            scores.append(result["scores"]["combined"])
        self.assertEqual(scores[0], scores[1])
        self.assertLess(scores[0], .45)

    def test_fim_keeps_independent_first_step_stop_probability(self):
        dec = decoder(("归档", .60, ["后发我"]))
        reply = dec.server.completion({"prompt": "<|fim_middle|>", "n_predict": 8})
        reply["completion_probabilities"][0]["top_probs"] = [
            {"token": "归档", "prob": .60}, {"token": "<|fim_pad|>", "prob": .25},
            {"token": "后发给", "prob": .15},
        ]
        with patch.object(dec.server, "completion", return_value=reply):
            result = dec.predict("请把日志", "请把日志", suffix="后发我",
                                 extra_candidates=[("归档", .66), ("打印", .62)])
        self.assertEqual(result["pred"], "")
        self.assertFalse(result["scores"]["bridged_suffix"])
        self.assertEqual(result["scores"]["fim_close_prob"], .25)

    def test_fim_direct_overlap_scores_only_the_matching_tokens(self):
        for first, tail, expected in [
            ("后发我", ["操作日志"], .33), ("后发", [], .33), ("后发", ["其他结果"], 0),
        ]:
            with self.subTest(first=first, tail=tail):
                dec = decoder((first, .33, tail))
                result = dec.predict("请把日志", "请把日志", suffix="后发我")
                self.assertEqual(result["pred"], "")
                self.assertEqual(result["scores"]["bridged_suffix"], bool(expected))
                self.assertEqual(result["scores"]["fim_close_prob"], expected)

    def test_composing_fim_requires_evidence_for_the_displayed_gap(self):
        # The preview is already 日志. An overlap *after* a rejected insertion
        # (请把日志归档|后发我) must not endorse the bare head (请把日志|后发我).
        vocab = {"日志", "记录", "归档", "打印"}
        for branch, memory, expected in [
            (("归档", .99, ["后发我"]), [("归档", .66), ("打印", .62)], ""),
            (("归档", .99, []), [("归档后发我", .66), ("打印后发我", .62)], ""),
            (("去", .99, ["后发我"]), [], ""),
            (("后发我", .99, []), [], "日志"),
            (("<|fim_pad|>", .99, []), [("后发我", .66)], "日志"),
            (("归档", .99, ["后发我"]), [], "日志归档"),
            (("记录", .99, ["归档", "后发我"]), [("记录归档", .66), ("记录打印", .62)], "日志记录"),
        ]:
            with self.subTest(branch=branch, memory=memory):
                state = DaemonState(
                    model_path=Path("/unused"), corpus_path=None, history_path=None,
                    vocab_loader=lambda: vocab, pinyin_matcher=PinyinMatcher({"日": ("ri",), "志": ("zhi",)}),
                )
                dec = decoder(branch, phrase_vocab=vocab)
                state._decoder = dec
                state._ready = True
                with patch.object(dec, "build_fim_token_ids", return_value=[1, 2]), \
                     patch.object(state._memory, "prefix_memory_candidates", return_value=memory):
                    result = state.predict({
                        "app": "test", "session": "test", "req_id": 1, "history": [],
                        "prefix": "请把", "suffix": "后发我", "threshold": .45,
                        "composing": {"pinyin": "rizhi", "preview": "日志", "candidates": ["日志"]},
                    })
                self.assertEqual(result["show"], bool(expected), result)
                self.assertEqual(result["text"], expected)
                if not expected:
                    self.assertLess(result["score"], .2)

    def test_legacy_configs_retain_original_winner(self):
        for cfg in ({"ext_bar": 0.0}, {"dynamic_truncation": False}):
            dec = decoder(("修复", .39, ["代码"]), ("重构", .38, ["代码"]), **cfg)
            self.assertEqual(dec.predict(PREFIX, PREFIX)["pred"], "修复代码")


if __name__ == "__main__":
    unittest.main()
