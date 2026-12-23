"""Synthetic history tests for context specificity after accepting a phrase."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from ai_daemon import DaemonState  # noqa: E402
from decoder import CompletionDecoder  # noqa: E402
from pinyin_dict import PinyinMatcher  # noqa: E402
from retriever import PersonalMemory  # noqa: E402


START = "请把崩溃日志"
PREFIX = START + "整理好"
LOGS = PREFIX + "发给开发组"
REPORT = "请把财务报表整理好留作备份"
ALTERNATIVE = PREFIX + "留作备份"


def record(msg_id, text, day=1):
    return {"id": str(msg_id), "source": "test", "session": "s", "text": text,
            "ts": f"2026-01-{day:02d}T00:00:00Z"}


def candidates(rows, prefix=PREFIX, suffix=""):
    case = {"prefix": prefix, "suffix": suffix, "msg_id": "current", "source": "test",
            "session": "s", "ts": "2026-01-02T00:00:00Z"}
    return PersonalMemory(rows).prefix_memory_candidates(case)


class ScriptedModel:
    """Control only the generated tokens, keeping retrieval and ranking real."""

    def __init__(self, first, tail):
        self.first, self.tail = first, tail

    def completion(self, payload):
        if payload["n_predict"] == 1:
            return {"completion_probabilities": [{"top_probs": [{"token": self.first, "prob": .99}]}]}
        probs = [{"token": self.tail, "logprob": -.01}] if self.tail else []
        return {"content": self.tail, "completion_probabilities": probs}


class PrefixContextTest(unittest.TestCase):
    def test_two_tabs_keep_the_topic_and_stop_at_a_real_fork_in_either_order(self):
        vocab = {"整理好", "发给", "开发组", "留作", "备份"}
        for other, expected in [(REPORT, "发给开发组"), (ALTERNATIVE, "")]:
            for pair in [(LOGS, other), (other, LOGS)]:
                with self.subTest(pair=pair):
                    state = DaemonState(
                        model_path=Path("/unused"), corpus_path=None, history_path=None,
                        vocab_loader=lambda: vocab, pinyin_matcher=PinyinMatcher({"整": ("zheng",)}),
                    )
                    state._ready = True
                    for text in pair * 2:
                        self.assertTrue(state.record({"app": "test", "session": "s", "text": text})["recorded"])

                    def predict(req_id, prefix, first, tail):
                        state._decoder = CompletionDecoder(ScriptedModel(first, tail), {
                            "heal_tokens": False, "beam_width": 2, "fast_dominance": True,
                            "ext_bar": .25, "phrase_vocab": vocab,
                        })
                        return state.predict({"app": "test", "session": "s", "history": [],
                                              "req_id": req_id, "prefix": prefix, "threshold": .20})

                    # At an actual fork, even a strong model preference must stop at the shared phrase.
                    first = predict(1, START, "整理好", "发给开发组" if other == ALTERNATIVE else "")
                    self.assertEqual(first["text"], "整理好")
                    second = predict(2, START + first["text"], "发给", "开发组")
                    self.assertEqual(second["text"], expected)
                    self.assertEqual(second["show"], bool(expected))

    def test_keep_fallback_for_weak_evidence_and_long_near_matches(self):
        for prefix, texts in [
            (PREFIX, [LOGS, REPORT]),
            (PREFIX, [LOGS + "。" + LOGS, REPORT]),
            (PREFIX, [LOGS, PREFIX + "了", REPORT]),
            ("先整理好", ["先整理好发给开发组"] * 2 + [REPORT]),
            ("今天" + PREFIX, [LOGS, REPORT] * 2),
            (PREFIX, [LOGS, LOGS, "请把系统日志整理好留作备份"]),
            (PREFIX, [LOGS, LOGS, ALTERNATIVE, REPORT]),
        ]:
            with self.subTest(prefix=prefix, texts=texts):
                rows = [record(i, text) for i, text in enumerate(texts)]
                self.assertEqual(set(dict(candidates(rows, prefix))), {"发给开发组", "留作备份"})

    def test_future_same_time_and_self_cannot_turn_one_match_into_two(self):
        past = [record(1, LOGS), record(2, REPORT)]
        ignored = [record("current", LOGS), record(3, LOGS, day=2), record(4, LOGS, day=3)]
        self.assertEqual(candidates(past), candidates(past + ignored))
        self.assertIn("留作备份", dict(candidates(past)))
        self.assertNotIn("留作备份", dict(candidates(past + [record(5, LOGS)])))

    def test_mid_sentence_keeps_right_context_and_gap_candidates(self):
        rows = [record(1, LOGS), record(2, LOGS), record(3, REPORT + "后发我")]
        choices = dict(candidates(rows, suffix="后发我"))
        self.assertIn("留作备份", choices)
        self.assertIn("留作备份后发我", choices)


if __name__ == "__main__":
    unittest.main()
