"""Synthetic cases for credential boundaries in live and imported text."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import ai_daemon as aid  # noqa: E402
import corpus_extract as ce  # noqa: E402


def state(history=None):
    return aid.DaemonState(model_path=Path("unused.gguf"), corpus_path=None, history_path=history,
                           pinyin_matcher=object(), vocab_loader=set)


CASES = (
    ("密码是ab！HiddenPart42！", "Hidd", "HiddenPart42"),
    ("token是Piano9_Dummy", "Pia", "Piano9_Dummy"),
    ('password: "Blue Rain\n  Piano9_Dummy"', "Pia", "Piano9_Dummy"),
    ('密码为“第一行\r\n  Piano9_Dummy', "Pia", "Piano9_Dummy"),
)


class TestCredentialBoundaries(unittest.TestCase):
    def test_plain_punctuation_and_adjacent_assignments(self):
        for punct in "!！?？,，;；。、|&{＂":
            with self.subTest(punct=punct):
                text = f"口令为ab{punct}HiddenPart42{punct}"
                self.assertIn("secret", ce.find_leaks(text))
                self.assertEqual(ce.redact(text), "口令为<SECRET>")
                pair = f'password=DemoPass42{punct}token="Piano9_Dummy"'
                self.assertEqual(ce.redact(pair), f'password=<SECRET>{punct}token="<SECRET>"')
        for text in ["密码：aa＂HiddenPart42＂", "password=ab{HiddenPart42}", 'token=abc|password="HiddenPart42"',
                     "密码是ab!中HiddenPart42", "password=ab?中HiddenPart42", "密码是abc！中HiddenPart42"]:
            self.assertIn("secret", ce.find_leaks(text))
            self.assertNotIn("HiddenPart42", ce.redact(text))
            self.assertEqual(state().predict({"in_msg": text, "prefix": "Hidd"})["text"], "")
        self.assertEqual(ce.redact("口令为DemoPass42,请换一张卡片"), "口令为<SECRET>,请换一张卡片")

    def test_connectors_and_negative_controls(self):
        for prefix in ["token是", "accessToken为", "API_KEY 为", "clientSecret是 ", "密码＝", "“令牌”是"]:
            for value in ["Piano9_Dummy", '"Piano9_Dummy"', "‘Piano9_Dummy’"]:
                with self.subTest(prefix=prefix, value=value):
                    self.assertIn("secret", ce.find_leaks(prefix + value))
                    self.assertNotIn("Piano9_Dummy", ce.redact(prefix + value))
        for text in ["密码是什么？", "token是否支持API", "token 是什么？你用过GPT吗", "max_token是256",
                     "maxTokens为1024", "num_tokens = 128", 'tokenizer="AutoTokenizer"']:
            self.assertEqual(ce.find_leaks(text), [])
            self.assertEqual(ce.redact(text), text)

    def test_multiline_quoted_values_and_unterminated_escapes(self):
        for opening, closing in [('"', '"'), ("'", "'"), ("“", "”"), ("‘", "’"), ("＂", "＂")]:
            key = f"password: {opening}"
            for newline in ("\n", "\r", "\r\n", "\\\n"):
                value = "Blue\\" + closing + "Rain" + newline + "Piano9_Dummy"
                for end in [closing + " 后文保留", "", "\\"]:
                    text = key + value + end
                    with self.subTest(text=text):
                        self.assertIn("secret", ce.find_leaks(text))
                        redacted = ce.redact(text)
                        self.assertEqual(redacted, key + "<SECRET>" + (end if end.startswith(closing) else ""))
                        self.assertEqual(ce.find_leaks(redacted), [])
                        self.assertEqual(ce.redact(redacted), redacted)

    def test_live_rejection_reload_and_scrub(self):
        with tempfile.TemporaryDirectory() as td:
            history = Path(td) / "test.jsonl"
            live = state(history)
            for sample, prefix, _ in CASES:
                for request in ({"text": sample}, {"text": "普通片段", "full_paragraph": sample},
                                {"sentences": ["普通片段", sample]}):
                    ack = live.record({"app": "notes", **request})
                    self.assertEqual(ack["reason"], "sensitive_dropped")
                    self.assertFalse(ack["recorded"] or ack["allow_history"])
                self.assertEqual(live.predict({"app": "chrome", "prefix": prefix})["text"], "")
            self.assertFalse(history.exists())

            # Simulate records written before the fix. Rescreen on load and on manual scrubbing.
            records = [x[0] for x in CASES] + ["正常记录内容"]
            history.write_text("".join(json.dumps({"id": f"live-{i:06d}", "text": text}) + "\n"
                                       for i, text in enumerate(records)))
            reloaded = state(history)
            self.assertEqual(reloaded.health_payload()["history_count"], 1)
            for _, prefix, _ in CASES:
                self.assertEqual(reloaded.predict({"app": "chrome", "prefix": prefix})["text"], "")
            self.assertEqual(aid.scrub_history_file(history), (1, len(CASES)))
            self.assertEqual(json.loads(history.read_text())["text"], "正常记录内容")

    def test_predict_and_rerank_do_not_receive_the_tail(self):
        live = state()
        for sample, prefix, tail in CASES:
            for context in ({"in_msg": sample}, {"suffix": sample}, {"history": [sample]}):
                request = {"app": "chrome", "prefix": prefix, **context}
                with self.subTest(sample=sample, field=next(iter(context))):
                    self.assertEqual(live.predict(request)["text"], "")
                    with (patch.object(live, "_ready", True),
                          patch.object(live, "_decoder", object()),
                          patch.object(live, "_get_step1_probs", return_value=None) as step,
                          patch.object(live._memory, "retrieve", return_value=[]) as retrieve):
                        live.rerank({**request, "candidates": ["的", "地"]})
                        self.assertNotIn(tail, str(retrieve.call_args_list))
                        self.assertNotIn(tail, str(step.call_args_list))
        blocked, *_ = aid._sanitize_request_context('password: "Blue Rain', '  Piano9_Dummy", Pia', "")
        self.assertTrue(blocked)
        # Fully closed fields should not disable unrelated completion on a subsequent line.
        reply = live.predict({"prefix": "执行 SquirrelInput",
                              "in_msg": 'password: "Blue Rain\nPiano9_Dummy"\n检查 SquirrelInputController.swift'})
        self.assertEqual(reply["text"], "Controller.swift")


if __name__ == "__main__":
    unittest.main()
