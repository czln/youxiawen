import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import chinese_words as cw  # noqa: E402
import identifier_index as ii  # noqa: E402


class IdentifierIndexTests(unittest.TestCase):
    def setUp(self):
        self.seg_vocab = set(cw.FALLBACK_VOCAB) | {
            "我们", "测试", "事实", "时间", "可以", "代码", "修改", "热情", "的", "是",
        }
        self.corpus = [
            {
                "id": "m1",
                "source": "antigravity",
                "text": "修复 SquirrelInputController 和 GhostPanel，启动 llama-server --no-webui。",
            },
            {
                "id": "m2",
                "source": "antigravity",
                "text": "检查 ime/AICompletionClient.swift 与 tools/ai_daemon.py 的 /predict /rerank。",
            },
            {
                "id": "m3",
                "source": "codex",
                "text": "确认 select_candidate_on_current_page 和 ATTR_COUNT 约束。",
            },
            {
                "id": "m4",
                "source": "codex",
                "text": "key is sk-proj-AbCdEfGhIjKlMnOp1234567890 sha 4468c0ff5fe5703b171f02a33e4a8242",
            },
        ]
        self.idx = ii.IdentifierIndex(self.corpus)

    def test_extract_and_secret_hash_filtering(self):
        extracted = ii.extract_identifiers(
            "Check AICompletionClient.swift, --no-webui, /rerank, req_id, "
            "sk-proj-AbCdEfGhIjKlMnOp1234567890, ghp_1234567890abcdefghijklmnop, "
            "4468c0ff5fe5703b171f02a33e4a8242, user@example.com, <KEY>, this that return."
        )
        for want in ("AICompletionClient.swift", "AICompletionClient", "--no-webui", "/rerank", "req_id"):
            self.assertIn(want, extracted)
        for bad in (
            "sk-proj-AbCdEfGhIjKlMnOp1234567890",
            "ghp_1234567890abcdefghijklmnop",
            "4468c0ff5fe5703b171f02a33e4a8242",
            "user@example.com",
            "<KEY>",
            "this",
            "that",
            "return",
        ):
            self.assertNotIn(bad, extracted, msg=f"Should filter out {bad}")

    def test_direct_ascii_suffix_and_complete_guard(self):
        m = self.idx.match_direct_ascii(
            in_msg="检查 ime/AICompletionClient.swift",
            prefix="打开 ime/AICompletion",
            history=[],
            source="antigravity",
        )
        self.assertIsNotNone(m)
        self.assertEqual(m.text, "Client.swift")
        self.assertEqual(m.first_word, "Client")
        self.assertFalse(m.replace_composing)

        # Complete identifier should not force .swift/.py when already complete in Tier 1
        m_comp = self.idx.match_direct_ascii(
            in_msg="AICompletionClient 和 AICompletionClient.swift",
            prefix="查看 AICompletionClient",
            history=[],
            source="antigravity",
        )
        self.assertIsNone(m_comp)

        # Secret must NEVER match
        m_sec = self.idx.match_direct_ascii(
            in_msg="key is sk-proj-AbCdEfGhIjKlMnOp1234567890",
            prefix="use sk-p",
            history=[],
            source="codex",
        )
        self.assertIsNone(m_sec)

    def test_composing_mixed_code_and_acronym_and_converted_prefix(self):
        # Rule B: impossible Mandarin pinyin "squ" -> SquirrelInputController
        m1 = self.idx.match_composing(
            raw_input="squ",
            preview="Squ",
            converted_prefix="",
            in_msg="先修改 SquirrelInputController 和 req_id",
            prefix="再看下 ",
            history=[],
            source="antigravity",
            seg_vocab=self.seg_vocab,
        )
        self.assertIsNotNone(m1)
        self.assertEqual(m1.text, "SquirrelInputController")
        self.assertTrue(m1.replace_composing)
        self.assertGreaterEqual(m1.score, 0.85)

        # Rule C: ambiguous lowercase "req" with non-word preview "热q" + Tier 1 hot identifier
        m2 = self.idx.match_composing(
            raw_input="req",
            preview="热q",
            converted_prefix="",
            in_msg="先修改 SquirrelInputController 和 req_id",
            prefix="再看下 ",
            history=[],
            source="antigravity",
            seg_vocab=self.seg_vocab,
        )
        self.assertIsNotNone(m2)
        self.assertEqual(m2.text, "req_id")

        # Preserves converted_prefix
        m3 = self.idx.match_composing(
            raw_input="squ",
            preview="修改了Squ",
            converted_prefix="修改了",
            in_msg="先修改 SquirrelInputController",
            prefix="",
            history=[],
            source="antigravity",
            seg_vocab=self.seg_vocab,
        )
        self.assertIsNotNone(m3)
        self.assertEqual(m3.text, "修改了SquirrelInputController")
        self.assertEqual(m3.matched_head, "修改了SquirrelInputController")

        # Rule A: uppercase acronym "SIC" -> SquirrelInputController
        m4 = self.idx.match_composing(
            raw_input="SIC",
            preview="SIC",
            converted_prefix="",
            in_msg="",
            prefix="",
            history=[],
            source="antigravity",
            seg_vocab=self.seg_vocab,
        )
        self.assertIsNotNone(m4)
        self.assertEqual(m4.text, "SquirrelInputController")

    def test_pinyin_non_interference_zero_hijack(self):
        in_msg = "修改 decoder.py, retriever.py, showPanel, commit, init, session, daima_test"
        for raw, prev in [
            ("de", "的"),
            ("shi", "是"),
            ("women", "我们"),
            ("ceshi", "测试"),
            ("daima", "代码"),
            ("shishi", "事实"),
            ("shijian", "时间"),
            ("keyi", "可以"),
        ]:
            m = self.idx.match_composing(
                raw_input=raw,
                preview=prev,
                converted_prefix="",
                in_msg=in_msg,
                prefix="",
                history=[],
                source="antigravity",
                seg_vocab=self.seg_vocab,
            )
            self.assertIsNone(m, msg=f"Chinese pinyin {raw!r} ({prev}) was hijacked by {m}")

    def test_is_plausible_pinyin(self):
        self.assertTrue(ii.is_plausible_pinyin("women"))
        self.assertTrue(ii.is_plausible_pinyin("daima"))
        self.assertTrue(ii.is_plausible_pinyin("xianzai"))
        self.assertFalse(ii.is_plausible_pinyin("squ"))
        self.assertFalse(ii.is_plausible_pinyin("gho"))
        self.assertFalse(ii.is_plausible_pinyin("clie"))
        self.assertFalse(ii.is_plausible_pinyin("attr"))
        self.assertFalse(ii.is_plausible_pinyin("swift"))


if __name__ == "__main__":
    unittest.main()
