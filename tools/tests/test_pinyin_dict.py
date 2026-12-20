import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import pinyin_dict as pd  # noqa: E402


class PinyinDictTests(unittest.TestCase):
    def setUp(self):
        # Use fallback table only for deterministic standalone tests
        self.matcher = pd.PinyinMatcher(char_pinyin=pd.FALLBACK_CHAR_PINYIN)

    def test_normalize_pinyin(self):
        self.assertEqual(pd.normalize_pinyin("ba'ri zhi"), "barizhi")
        self.assertEqual(pd.normalize_pinyin("Wo3 Men5"), "women")
        self.assertEqual(pd.normalize_pinyin("  n'm'x'd "), "nmxd")

    def test_extended_han_from_public_character_table(self):
        with tempfile.TemporaryDirectory() as tmp:
            table = Path(tmp) / "mini.dict.yaml"
            table.write_text("㐀\tqiu1\t10\n𠀀\the1\t2\n😀\txiao4\t1\n", encoding="utf-8")
            chars, _ = pd.load_pinyin_table(table, include_words=True)
            self.assertEqual(chars["㐀"], ("qiu",))
            self.assertEqual(chars["𠀀"], ("he",))
            self.assertNotIn("😀", chars)

    def test_full_partial_and_initials_matching(self):
        # Full syllables
        self.assertEqual(self.matcher.match_prefix("我们", "women"), (True, 2))
        self.assertTrue(self.matcher.is_full_pinyin_match("我们", "women"))
        self.assertEqual(self.matcher.match_prefix("现在", "xianzai"), (True, 2))
        self.assertTrue(self.matcher.is_full_pinyin_match("现在", "xianzai"))

        # Trailing partial syllable
        self.assertEqual(self.matcher.match_prefix("把路", "bal"), (True, 2))
        self.assertEqual(self.matcher.match_prefix("把了", "bal"), (True, 2))
        self.assertEqual(self.matcher.match_prefix("现在", "xian"), (True, 1))
        self.assertFalse(self.matcher.is_full_pinyin_match("把路", "bal"))
        # Partial prefix helper handles 1-char Rime preview "把" against "bal"
        self.assertEqual(self.matcher.is_partial_pinyin_prefix("把", "bal"), (True, 1))
        self.assertEqual(self.matcher.match_prefix("把", "bal"), (False, 0))

        # Syllable initials / abbreviations
        self.assertEqual(self.matcher.match_prefix("把日志", "brz"), (True, 3))
        self.assertEqual(self.matcher.match_prefix("你们先点", "nmxd"), (True, 4))
        self.assertFalse(self.matcher.is_full_pinyin_match("把日志", "brz"))

        # Mismatches
        self.assertEqual(self.matcher.match_prefix("你好", "women"), (False, 0))
        self.assertEqual(self.matcher.match_prefix("hello", "he"), (False, 0))
        self.assertEqual(self.matcher.match_prefix("我们", ""), (False, 0))

    def test_vocab_index_lookup(self):
        vocab = {10: "我们", 11: "为什么", 12: "把路", 13: "你好", 14: "hello"}
        self.matcher.index_vocab_tokens(vocab)
        hits = self.matcher.vocab_candidates_for_pinyin("wm")
        self.assertEqual(hits, [(10, "我们", 2)])
        hits_partial = self.matcher.vocab_candidates_for_pinyin("bal")
        self.assertEqual(hits_partial, [(12, "把路", 2)])

    def test_load_rime_yaml_header_and_tones(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "mini.dict.yaml"
            p.write_text(
                "---\nname: mini\n...\n"
                "测\tce4\t100\n"
                "测试\tce4 shi4\t90\n",
                encoding="utf-8",
            )
            cm, wm = pd.load_pinyin_table(p, include_words=True)
            self.assertIn("ce", cm["测"])
            self.assertIn(("ce", "shi"), wm["测试"])


if __name__ == "__main__":
    unittest.main()
