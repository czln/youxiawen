"""Causal pinyin head selection and cross-token alignment. Only synthetic text."""
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ai_daemon import DaemonState  # noqa: E402
from pinyin_dict import PinyinMatcher  # noqa: E402


BASE = "这个问题建议先"
A = BASE + "重新启动输入法"
B = BASE + "等待更新完成"
OTHER = BASE + "重新签订合同"
CUE = dict(pinyin="cxq", preview="曹雪芹", candidates=["曹雪芹"])
PY = {
    "重": ("chong", "zhong"), "新": ("xin",), "启": ("qi",), "动": ("dong",), "签": ("qian",),
    "安": ("an",), "装": ("zhuang",), "按": ("an",), "照": ("zhao",),
    "曹": ("cao",), "雪": ("xue",), "芹": ("qin",), "等": ("deng",), "待": ("dai",),
    "检": ("jian",), "查": ("cha",), "一": ("yi",), "仪": ("yi",), "下": ("xia",),
    "后": ("hou",), "天": ("tian",), "输": ("shu",), "入": ("ru",), "法": ("fa",),
}


def fixture(records=(), first=("等待", .66), tail="动输入法", score=.86):
    state = DaemonState(
        model_path=Path("/unused"), corpus_path=None, history_path=None,
        vocab_loader=lambda: {"重新", "启动", "输入法", "检查", "一下", "曹雪芹"},
        pinyin_matcher=PinyinMatcher(PY),
    )
    state._decoder = Mock(spec=["predict"])
    state._decoder.predict.return_value = {"pred": tail, "scores": {"combined": score, "p_first": score}}
    state._get_step1_probs = Mock(return_value=[first])
    state._ready = True
    for s in records:
        assert state.record(dict(app="test", session="s", text=s))["recorded"]
    return state


def ask(state, cue=CUE, prefix=BASE, **kw):
    return state.predict({"app": "test", "session": "s", "prefix": prefix, "req_id": 1,
                          "composing": cue, **kw})


class ComposingHistory(unittest.TestCase):
    def test_current_session_resolves_the_typed_branch_in_either_order(self):
        for pair in ((A, B), (B, A)):
            state = fixture(pair * 2)
            r = ask(state)
            self.assertEqual(r["matched_head"], "重新启")
            self.assertEqual(r["first_word"], "重新启动")
            self.assertEqual(r["text"], "重新启动输入法")
            self.assertEqual(state._decoder.predict.call_args.args[1], BASE + "重新启")
            state._decoder.predict.assert_called_once()
            state._get_step1_probs.assert_called_once()

    def test_unverified_single_duplicate_ambiguous_or_cross_session_records_do_not_resolve(self):
        for records, kwargs in [
            ([], {"history": [A, A]}), ([A], {"history": [A, A]}), ([A, B], {}),
            ([A, OTHER] * 2, {}), ([A, B] * 2, {"session": "other", "history": [A, A]}),
            ([A, B] * 2, {"suffix": "。"}),
        ]:
            with self.subTest(records=records, kwargs=kwargs):
                state = fixture(records)
                result = ask(state, **kwargs)
                self.assertNotIn("重新启", result["text"])
                if state._decoder.predict.called:
                    self.assertNotEqual(state._decoder.predict.call_args.args[1], BASE + "重新启")

    def test_short_context_one_syllable_and_two_unconfirmed_initials_stay_out(self):
        state = fixture()
        for prefix, syllables in [(BASE, "chong"), (BASE, "cx"), ("建议先", "cxq"), ("1. 先", "cxq")]:
            hist = [prefix + "重新启动"] * 2
            self.assertFalse(state._recent_pinyin_head(prefix, syllables, hist, hist))
        self.assertEqual(state._recent_pinyin_head(BASE, "chongxin", [A, B] * 2, [A, B] * 2), "重新")
        # Non-prompt records can still be retrieved independently as causal examples.
        self.assertFalse(state._recent_pinyin_head(BASE, "cxq", [B], [A, B] * 2))
        self.assertFalse(state._recent_pinyin_head(BASE, "cxq", [A + A], [A + A, A]))

    def test_common_token_does_not_resolve_the_next_syllable_but_direct_support_still_counts(self):
        prefix = "展馆闭馆之前"
        messages = [prefix + "检查一下门窗锁扣", prefix + "清点展品数量"] * 2
        cue = dict(pinyin="jianchayi", preview="检查仪", candidates=["检查仪"])
        for first, expected in [(("检查", .84), "检查一"), (("检查仪", .84), "检查仪")]:
            state = fixture(messages, first, tail="下门窗锁扣")
            r = ask(state, cue, prefix)
            self.assertEqual(r["matched_head"], expected)

    def test_complete_cross_token_match_and_warm_after_shift_tab(self):
        state = fixture(first=("重新", .77), tail="启动输入法")
        r = ask(state)
        self.assertEqual((r["text"], r["matched_head"], r["first_word"]), ("重新启动输入法", "重新启", "重新启动"))
        self.assertTrue(r["replace_composing"])
        for i, (head, rest) in enumerate([("重新启", "动输入法"), ("重新启动", "输入法")], 2):
            self.assertEqual(ask(state, None, BASE + head, req_id=i)["text"], rest)
        state._decoder.predict.assert_called_once()
        state._get_step1_probs.assert_called_once()

    def test_incomplete_mismatched_or_suppressed_stem_cannot_warm_cache(self):
        for text, confidence in (("", .9), ("安装输入法", .99), ("启动输入法", .08)):
            state = fixture(first=("重新", .65), tail=text, score=confidence)
            r = ask(state)
            self.assertFalse(r["show"])
            self.assertEqual((r["text"], r["matched_head"]), ("", ""))
            self.assertEqual(state._decoder.predict.call_args.args[1], BASE + "重新")
            ask(state, None, BASE + "重新", req_id=2)
            self.assertEqual(state._decoder.predict.call_count, 2)

    def test_no_context_support_for_abbreviation_cannot_borrow_tail_score(self):
        state = fixture(tail="是作家", score=.99)
        self.assertFalse(ask(state)["show"])
        state._decoder.predict.assert_not_called()
        state = fixture(first=("曹雪芹", .71), tail="是作家")
        self.assertEqual(ask(state)["text"], "曹雪芹是作家")

    def test_specific_memory_can_confirm_a_reading_only_if_it_backs_the_returned_tail(self):
        for tail, expected in (("是作家", "曹雪芹是作家"), ("是商人", "")):
            state = fixture(tail=tail)
            state._memory.prefix_memory_candidates = Mock(return_value=[("是作家", .67)])
            self.assertEqual(ask(state)["text"], expected)

    def test_full_or_short_pinyin_and_midline_predictions_keep_their_original_head(self):
        for cue, opts, expected in [
            (dict(pinyin="caoxueqin", preview="曹雪芹"), {}, "曹雪芹"),
            # A longer Rime completion of one complete syllable also has
            # three characters. Only one character consumes the raw input.
            (dict(pinyin="cao", preview="曹雪芹"), {}, "曹雪芹"),
            (dict(pinyin="az", preview="安装"), {}, "安装"),
            (CUE, {"suffix": "。"}, "曹雪芹"),
        ]:
            state = fixture(first=("重新", .77))
            ask(state, cue, **opts)
            self.assertEqual(state._decoder.predict.call_args.args[1], BASE + expected)

    def test_converted_prefix_preserved_exactly_once(self):
        state = fixture(first=("重新", .67), tail="启动输入法")
        r = ask(state, dict(CUE, converted_prefix="建议先", preview="建议先曹雪芹"), "这个问题")
        self.assertEqual(r["text"], "建议先重新启动输入法")
        self.assertEqual(r["matched_head"], "建议先重新启")
        self.assertEqual(r["first_word"], "建议先重新启动")


if __name__ == "__main__":
    unittest.main()
