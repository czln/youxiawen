import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import chinese_words as cw  # noqa: E402


class ChineseWordsTest(unittest.TestCase):
    def test_fallback_vocab_works_without_external_file(self):
        vocab = cw.load_vocab(Path("/nonexistent/path/to/rime_ice.dict.yaml"))
        self.assertGreaterEqual(len(vocab), 200)
        self.assertIn("为什么", vocab)
        self.assertIn("上下文", vocab)
        for w in cw.FALLBACK_VOCAB:
            self.assertGreaterEqual(len(w), 2)
            self.assertLessEqual(len(w), 4)
            self.assertTrue(all("\u4e00" <= ch <= "\u9fff" for ch in w), w)

    def test_load_vocab_parses_yaml_header_and_filters_lengths(self):
        content = "\n".join([
            "# Rime dictionary",
            "---",
            "name: mini_test",
            'version: "1.0"',
            "...",
            "# comment in body",
            "单\tdan\t100",
            "双字\tshuang zi\t200",
            "八个汉字的最大词\tba\t50",
            "九个汉字超过上限词\tjiu\t50",
            "做个DNA\tzuo\t10",
            "A\tA",
            "",
        ])
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "mini.dict.yaml"
            p.write_text(content, encoding="utf-8")
            vocab = cw.load_vocab(p)
        self.assertIn("双字", vocab)
        self.assertIn("八个汉字的最大词", vocab)
        self.assertNotIn("单", vocab)
        self.assertNotIn("九个汉字超过上限词", vocab)
        self.assertNotIn("做个DNA", vocab)
        self.assertNotIn("A", vocab)
        # Fallback words are always unioned in.
        self.assertIn("大模型", vocab)

    def test_load_vocab_follows_import_tables_and_handles_cycles(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "cn_dicts").mkdir()
            (root / "main.dict.yaml").write_text(
                "---\nname: main\nimport_tables:\n  - cn_dicts/sub  # inline comment\n...\n主词条\tzhu\t10\n",
                encoding="utf-8",
            )
            (root / "cn_dicts" / "sub.dict.yaml").write_text(
                "---\nname: sub\nimport_tables:\n  - main\n...\n子词库词条\tzi\t20\n",
                encoding="utf-8",
            )
            vocab = cw.load_vocab(root / "main.dict.yaml")
        self.assertIn("主词条", vocab)
        self.assertIn("子词库词条", vocab)

    def test_segment_words_forward_max_match_and_max_len_8(self):
        vocab = {"研究", "研究生", "生命", "起源", "一二三四五六七八", "一二三四五六七八九"}
        self.assertEqual(
            cw.segment_words("研究生命的起源", vocab),
            ["研究生", "命", "的", "起源"],
        )
        # Max matching length is capped at 8 even if a 9-char string is passed in a custom set.
        seg = cw.segment_words("一二三四五六七八九", vocab)
        self.assertEqual(seg, ["一二三四五六七八", "九"])
        self.assertEqual("".join(seg), "一二三四五六七八九")

    def test_segment_words_keeps_contiguous_ascii_alnum_and_unmatched_chars(self):
        vocab = cw.load_vocab(Path("/nonexistent/rime_ice.dict.yaml"))
        text = "为什么Box2缺少上下文标记Frame3却只需100ms？"
        tokens = cw.segment_words(text, vocab)
        self.assertEqual("".join(tokens), text)
        self.assertIn("为什么", tokens)
        self.assertIn("Box2", tokens)
        self.assertIn("上下文", tokens)
        self.assertIn("Frame3", tokens)
        self.assertIn("100ms", tokens)
        self.assertEqual(tokens[-1], "？")

    def test_compact_word_set_lossless(self):
        words = ["测试", "输入法", "人工智能", "大模型", "单元测试", "幽灵面板"]
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "test.dict.yaml"
            p.write_text(
                "---\nname: test\n...\n" + "\n".join(f"{w}\tpy\t100" for w in words) + "\n",
                encoding="utf-8",
            )
            vocab = cw.load_vocab(p)
            self.assertIsInstance(vocab, cw.CompactWordSet)
            for w in words:
                self.assertIn(w, vocab)
            for w in cw.FALLBACK_VOCAB:
                self.assertIn(w, vocab)
            self.assertNotIn("不存在的词", vocab)
            self.assertEqual(len(vocab), len(set(words) | set(cw.FALLBACK_VOCAB)))
            self.assertEqual(set(iter(vocab)), set(words) | set(cw.FALLBACK_VOCAB))

    def test_segment_words_empty(self):
        self.assertEqual(cw.segment_words("", set()), [])


if __name__ == "__main__":
    unittest.main()
