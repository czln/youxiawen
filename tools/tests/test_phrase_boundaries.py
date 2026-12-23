"""Synthetic tests for phrase boundaries, including staged and mid-line decoding."""
from __future__ import annotations

import math
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import chinese_words as cw  # noqa: E402
from decoder import CompletionDecoder, _RolledCandidate, _Step1Cand, trim_suffix_overlap  # noqa: E402


class PhraseBoundariesTest(unittest.TestCase):
    def decoder(self, **overrides):
        return CompletionDecoder(None, {
            "ext_bar": .25, "n_predict": 10, "heal_tokens": False,
            "phrase_vocab": cw.FALLBACK_VOCAB, **overrides,
        })

    def cut(self, dec, parts, **options):
        tokens, probs = zip(*parts)
        pred, kept, pieces = dec._apply_truncation(
            "".join(tokens), list(tokens), list(map(math.log, probs)), **options
        )
        self.assertEqual("".join(pieces), pred)
        self.assertEqual(kept, list(map(math.log, probs[:len(pieces)])))
        return pred

    def test_word_boundary_uses_uncut_context_and_preserves_known_subwords(self):
        for vocab in (cw.FALLBACK_VOCAB, {"运行", "脚本", "运行脚本"}):
            dec = self.decoder(phrase_vocab=vocab)
            for pieces in ([("运行", .82), ("脚", .90), ("本", .30)], [("运行脚", .90), ("本", .30)]):
                self.assertEqual(self.cut(dec, pieces, prefix="请先"), "运行")
            self.assertEqual(self.cut(dec, [("运行", .82), ("脚", .90), ("本", .92)]), "运行脚本")
        dec = self.decoder(phrase_vocab={"输入法"})
        self.assertEqual(self.cut(dec, [("输入", .90), ("法", .10)]), "")

    def test_shorter_dictionary_entry_must_not_break_a_complete_compound(self):
        dec = self.decoder(phrase_vocab={"明天", "下午", "明天下", "明天下午"})
        self.assertEqual(dec._safe_phrase_prefix("明天下午", 3), "明天")
        self.assertEqual(dec._safe_phrase_prefix("明天下午", 4), "明天下午")

    def test_injected_and_cached_lexicons(self):
        with mock.patch.object(cw, "load_vocab", return_value=cw.FALLBACK_VOCAB) as load:
            self.assertEqual(self.decoder()._safe_phrase_prefix("运行脚本", 3), "运行")
            dec = self.decoder(phrase_vocab=None)
            self.assertEqual(dec._safe_phrase_prefix("运行脚本", 4), "运行脚本")
            load.assert_not_called()
            for _ in range(2):
                self.assertEqual(dec._safe_phrase_prefix("运行脚本", 3), "运行")
            load.assert_called_once_with()

    def test_weak_word_ending_is_not_reintroduced_except_by_full_memory(self):
        pieces = [("运行", .90), ("脚", .90), ("本", .15)]
        self.assertEqual(self.cut(self.decoder(), pieces, memory_backed_len=3), "运行")
        self.assertEqual(self.cut(self.decoder(), pieces, memory_backed_len=4), "运行脚本")
        self.assertEqual(self.cut(self.decoder(ext_bar=0), pieces), "运行脚本")
        self.assertEqual(self.cut(self.decoder(dynamic_truncation=False), pieces), "运行脚")

    def test_safe_prefix_preserves_complete_identifiers_and_existing_suffix(self):
        dec = self.decoder()
        for name in ("Client.swift", "build/src/core.cpp", "fetch_user", "std::vector", "12:30"):
            with self.subTest(name=name):
                full = "打开" + name
                self.assertEqual(dec._safe_phrase_prefix(full, len(full)), full)
                self.assertEqual(dec._safe_phrase_prefix(full, len(full) - 1), "打开")
        self.assertEqual(dec._safe_phrase_prefix("Client.swift", 6, suffix=".swift"), "Client")
        self.assertEqual(dec._safe_phrase_prefix("配置文件", 3, suffix="件已保存"), "配置文")

    def test_technical_name_before_an_uncertain_language_switch(self):
        def select(parts, last=.55, mem=0., suffix="", initial=0, **cfg):
            text = "".join(parts)
            lps = [math.log(.97)] * (len(parts) - 1) + [math.log(last)]
            rc = _RolledCandidate(text, text, lps, parts, lps[:], parts[:], 0, mem_conf=mem)
            scores = []
            win, _ = self.decoder(**cfg)._select_phrase(
                [rc], lambda s: scores.append(s) or .1, [], prefix="请打开", suffix=suffix, initial_chars=initial
            )
            self.assertEqual("".join(win.pieces), win.pred)
            self.assertEqual(win.sent_lps, win.lps)
            self.assertEqual(win.sent_pieces, win.pieces)
            self.assertEqual(len(win.pieces), len(win.lps))
            self.assertEqual(scores[-1], win.pred)
            return win.pred

        for name in ("API", "src/main.py", "Foo::bar", "get_data", "v3.2"):
            self.assertEqual(select([name, " 功能"]), name)
            self.assertEqual(select([name, " ", "功能"]), name)
            for options in ({"last": .95}, {"mem": .6}, {"suffix": "后"}, {"initial": 2},
                            {"ext_bar": 0}, {"dynamic_truncation": False}):
                self.assertEqual(select([name, "功能"], **options), name + "功能")
        for parts in (["12", "月份"], ["A", "计划"], ["运行", "命令"], ["AP", "I功能"]):
            self.assertEqual(select(parts[:]), "".join(parts))

    def test_composing_head_counts_towards_both_step_and_survival_gates(self):
        dec = self.decoder()
        for parts, want in (
            ([("开", .92), ("文件", .12)], "开"),
            ([("开", .92), ("这个", .52), ("文件", .59)], "开这个"),
        ):
            self.assertEqual(self.cut(dec, parts, initial_chars=1, prefix="请先打"), want)
            self.assertEqual(self.cut(dec, [("打", .83)] + parts, prefix="请先"), "打" + want)

    def test_composing_head_participates_in_segmentation_across_tokens(self):
        dec = self.decoder(phrase_vocab={"整理", "整理好", "好会议", "会议", "资料", "人工智能"})
        self.assertEqual(self.cut(dec, [("好", .92), ("会议资料", .12)], prefix="请整理", initial_chars=2), "好")
        self.assertEqual(self.cut(dec, [("整理", .92), ("好", .92), ("会议资料", .12)]), "整理好")
        self.assertEqual(self.cut(dec, [("智", .92), ("能", .12)], prefix="人工", initial_chars=2), "")

    def test_empty_or_short_rollbacks_clean_delimiters_and_unpaired_openers(self):
        dec = self.decoder()
        for left, right in (("【", "】"), ("“", "”"), ("(", ")")):
            parts = [(left, .87), ("配置", .86), ("文件", .89), (right, .31)]
            self.assertEqual(self.cut(dec, parts), "")
            self.assertEqual(self.cut(dec, parts, suffix=right + "页面"), left + "配置文件")
            self.assertEqual(self.cut(dec, parts, suffix="\n" + right), "")
            self.assertEqual(self.cut(dec, parts, suffix="再选" + left + "其他" + right), "")
        self.assertEqual(self.cut(dec, [("好", .90), ("，", .83), ("提交", .11)]), "好")
        self.assertEqual(dec._safe_phrase_prefix("，", 1), "")
        self.assertEqual(dec._safe_phrase_prefix("好，", 2), "好")

    def test_fim_initial_and_memory_retry_use_existing_right_bracket(self):
        dec = self.decoder()
        for opener_p, extras in ((.90, []), (.10, [("打开【配置", .55)])):
            parts = [("打开", .85), ("【", opener_p), ("配置", .95), ("文件", .15)]
            answer = {
                "content": "".join(t for t, _ in parts),
                "completion_probabilities": [{"token": t, "logprob": math.log(p)} for t, p in parts],
            }
            with mock.patch.object(dec, "_raw_completion", return_value=answer):
                res = dec.predict("请", "请", suffix="】页面", extra_candidates=extras)
            self.assertEqual("请" + res["pred"] + "】页面", "请打开【配置】页面")
            self.assertEqual(len(res["lps"]), 3)
        self.assertEqual(trim_suffix_overlap("打开【配置】", "】页面"), "打开【配置")

    def test_straight_quotes_and_code_spans_roll_back_to_the_opener(self):
        dec = self.decoder()
        for quote in ('"', "'", "`", "```"):
            with self.subTest(quote=quote):
                parts = [("打开", .90), (quote, .95), ("配置", .95), ("文件", .10)]
                self.assertEqual(self.cut(dec, parts), "打开")
                self.assertEqual(self.cut(dec, parts[1:]), "")
                self.assertEqual(self.cut(dec, parts, suffix=quote + "页面"), "打开" + quote + "配置")
                self.assertEqual(self.cut(dec, parts, suffix="再看" + quote + "其他" + quote), "打开")
                completed = "配置" + quote
                self.assertEqual(self.cut(dec, [(completed, .90), ("，然后", .10)], prefix="打开" + quote), completed)

    def test_literal_quotes_and_contractions_are_unchanged(self):
        dec = self.decoder()
        for phrase in ("don't retry", "I'm ready", "users' settings", r'显示\"配置', r"显示\`字符",
                       r'设置 "a\"b"', "`echo 'hello'`", "``a`b``", '打印 "("', '`echo "【"`'):
            with self.subTest(phrase=phrase):
                self.assertEqual(self.cut(dec, [(phrase, .90), ("，然后", .10)]), phrase)
        self.assertEqual(self.cut(dec, [(r'显示\\"配置', .90), ("，然后", .10)]), "显示\\\\")
        self.assertEqual(self.cut(dec, [('打开， "配置', .90), ("文件", .10)]), "打开")

    def test_compact_and_mapped_vocabularies_detect_only_longer_words(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "small.dict.yaml"
            path.write_text("---\nname: small\n...\n人工智能\tren gong\n人工降雨\tren gong\n", encoding="utf-8")
            vocab = cw.load_vocab(path)
            binary = path.with_suffix(".bin")
            vocab.save_binary(binary)
            mapped = cw.CompactWordSet.load_binary(binary)
            self.assertIsNotNone(mapped)
            try:
                for words in (vocab, mapped):
                    self.assertIn("人工智能", words)
                    self.assertTrue(words.has_longer_prefix("人工智"))
                    self.assertFalse(words.has_longer_prefix("人工智能"))
                    self.assertFalse(words.has_longer_prefix("人工智力"))
                    dec = self.decoder(phrase_vocab=words)
                    self.assertTrue(dec._cut_needs_lookahead("检查人工智", 3))
                    self.assertFalse(dec._cut_needs_lookahead("检查人工智", 2))
                    self.assertFalse(dec._cut_needs_lookahead("检查人工智，", 3))
            finally:
                mapped.close()

    def test_staged_probe_waits_only_when_more_tokens_could_change_a_word(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "small.dict.yaml"
            path.write_text("---\nname: small\n...\n人工智能\tren gong\n", encoding="utf-8")
            vocab = cw.load_vocab(path)

        def answer(req):
            chosen = parts[:req["n_predict"]]
            return {
                "stop_type": "limit" if len(chosen) < len(parts) else "eos",
                "content": "".join(t for t, _ in chosen),
                "completion_probabilities": [{"token": t, "logprob": math.log(p)} for t, p in chosen],
            }

        head = _Step1Cand("检查", "检查", .90, 0)
        for parts, want, staged_calls in (
            ([("试用", .92), ("输", .94), ("入", .12), ("法", .98)], "检查试用", [3, 9]),
            ([("人", .92), ("工", .12), ("智", .94), ("能", .98)], "检查", [3, 9]),
            ([("脚", .92), ("本", .12), ("的", .94), ("问题", .98)], "检查", [3]),
        ):
            for cache, calls in ((None, [9]), ({}, staged_calls)):
                dec = self.decoder(phrase_vocab=vocab, inference_cache=cache)
                with mock.patch.object(dec, "_raw_completion", side_effect=answer) as request:
                    rolled = dec._rollout_branch("请", head, True)
                self.assertEqual(rolled.pred, want)
                self.assertEqual([c.args[0]["n_predict"] for c in request.call_args_list], calls)


if __name__ == "__main__":
    unittest.main()
