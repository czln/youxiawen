import collections
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import corpus_extract as ce  # noqa: E402


class RedactTest(unittest.TestCase):
    def check(self, text, placeholder, raw):
        c = collections.Counter()
        out = ce.redact(text, c)
        self.assertIn(placeholder, out)
        self.assertNotIn(raw, out)
        self.assertEqual(ce.find_leaks(out), [])

    def test_keys(self):
        self.check("用这个 sk-abcdefghijklmnop1234567890 试试", "<KEY>", "sk-abcdefghijklmnop1234567890")
        self.check("token ghp_ABCDEFGHIJKLMNOPQRSTuvwx12 ok", "<KEY>", "ghp_ABCDEFGHIJKLMNOPQRSTuvwx12")
        self.check("AKIAABCDEFGHIJKLMNOP", "<KEY>", "AKIAABCDEFGHIJKLMNOP")

    def test_phone(self):
        self.check("我电话13800000000，打我", "<PHONE>", "13800000000")
        self.check("+86 13800000000", "<PHONE>", "13800000000")

    def test_id(self):
        self.check("身份证99999920000101000X", "<ID>", "99999920000101000X")

    def test_card(self):
        self.check("卡号 4111 1111 1111 1111 好了", "<CARD>", "4111 1111 1111 1111")

    def test_card_luhn_negative(self):
        # 16 digits failing Luhn must not be treated as a card
        out = ce.redact("编号 1234567812345678 不是卡")
        self.assertNotIn("<CARD>", out)

    def test_email(self):
        self.check("发到 foo.bar@example.com 吧", "<EMAIL>", "foo.bar@example.com")

    def test_password_ip_url(self):
        self.check("演示账号demo，口令为DemoPass42,仅用于单元测试", "<SECRET>", "DemoPass42")
        self.check("连接到 192.0.2.42 测试", "<IP>", "192.0.2.42")
        self.check("阅读 https://example.org/samples 了解用法", "<URL>", "example.org/samples")

    def test_version_not_ip(self):
        self.assertNotIn("<IP>", ce.redact("升级到 1.2.3 版本"))

    def test_plain_text_untouched(self):
        s = "松鼠收集了七颗松果，明天准备再去公园看看。"
        self.assertEqual(ce.redact(s), s)

    def test_leak_scan_detects(self):
        self.assertIn("phone", ce.find_leaks("call 13800000000"))
        self.assertIn("key", ce.find_leaks("sk-abcdefghijklmnop1234567890"))


class CleanTest(unittest.TestCase):
    def test_tag_blocks(self):
        s = "你好\n<ADDITIONAL_METADATA>\ntime\n</ADDITIONAL_METADATA>\n<USER_SETTINGS_CHANGE>x</USER_SETTINGS_CHANGE>"
        self.assertEqual(ce.clean(s), "你好")

    def test_fence(self):
        s = "看这个报错\n```\nTraceback (most recent call last):\n  File x\n```\n怎么修"
        out = ce.clean(s)
        self.assertNotIn("Traceback", out)
        self.assertIn("看这个报错", out)
        self.assertIn("怎么修", out)

    def test_log_lines(self):
        s = "跑了一下\n2026-12-01 10:00:01 ERROR something failed badly\n$ npm install\n结果不行"
        out = ce.clean(s)
        self.assertEqual(out.splitlines(), ["跑了一下", "结果不行"])

    def test_non_prose_line(self):
        s = "看下\n" + "x" * 80 + "\n好"
        self.assertEqual(ce.clean(s), "看下\n好")

    def test_truncate(self):
        s = ("这是一段很长的话。" * 300)
        self.assertLessEqual(len(ce.clean(s)), ce.MAX_CHARS)

    def test_auto_generated(self):
        self.assertTrue(ce.is_auto_generated("The following is the Codex agent history added since..."))
        self.assertFalse(ce.is_auto_generated("帮我看看这个"))


class SourcesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def write_jsonl(self, path, rows):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows))

    def test_end_to_end(self):
        item = lambda t, typ="UserMessage": {"type": "event_msg", "payload": {
            "type": "item_completed", "thread_id": "t1", "completed_at_ms": 1_700_000_000_000,
            "item": {"type": typ, "content": [{"type": "text", "text": t}]}}}
        self.write_jsonl(self.home / ".codex/sessions/2026/a.jsonl", [
            item("周五剧场上演童话剧"),
            item("我是助手的回复", "AgentMessage"),
            item("The following is the Codex agent history added since your last approval"),
            item("周五剧场上演童话剧"),  # duplicate
        ])
        self.write_jsonl(self.home / ".codex/history.jsonl",
                         [{"session_id": "s2", "ts": 1_700_000_100, "text": "你能联网吗"}])
        self.write_jsonl(self.home / ".gemini/antigravity/brain/c1/.system_generated/logs/transcript.jsonl", [
            {"source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-12-01T00:00:00Z",
             "content": "<USER_REQUEST>\n看看这个项目\n</USER_REQUEST>\n<ADDITIONAL_METADATA>x</ADDITIONAL_METADATA>"},
            {"source": "SYSTEM", "type": "SYSTEM_MESSAGE", "content": "<USER_REQUEST>子代理提示</USER_REQUEST>"},
            {"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "助手说的话"},
        ])
        db = self.home / ".local/share/opencode/opencode.db"
        db.parent.mkdir(parents=True)
        con = sqlite3.connect(db)
        con.execute("create table session_message (id text, session_id text, type text, seq int, "
                    "time_created int, time_updated int, data text)")
        con.execute("insert into session_message values ('1','o1','user',0,1,1,?)",
                    (json.dumps({"text": "蓝色的帆船靠岸了", "time": {"created": 1_700_000_200_000}}),))
        con.execute("insert into session_message values ('2','o1','assistant',1,1,1,?)",
                    (json.dumps({"text": "助手"}),))
        con.commit()
        con.close()

        rows, summary = ce.build(self.home)
        texts = [r["text"] for r in rows]
        self.assertEqual(sorted(texts), sorted(["周五剧场上演童话剧", "你能联网吗", "看看这个项目", "蓝色的帆船靠岸了"]))
        self.assertEqual(summary["filters"]["auto_generated_dropped"], 1)
        self.assertEqual(summary["filters"]["duplicate_dropped"], 1)
        for r in rows:
            self.assertTrue({"id", "source", "session", "ts"} <= r.keys())

    def test_missing_sources(self):
        rows, summary = ce.build(self.home)
        self.assertEqual(rows, [])
        self.assertIn("opencode", summary["notes"])
        self.assertIn("antigravity", summary["notes"])

    def test_write_checked_rejects_leak(self):
        with self.assertRaises(SystemExit):
            ce.write_checked(self.home / "c.jsonl",
                             [{"id": "m0", "source": "x", "session": "s", "ts": "", "text": "13800000000"}])


if __name__ == "__main__":
    unittest.main()
