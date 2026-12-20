import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import chinese_words as cw  # noqa: E402
import make_cases as mc  # noqa: E402

CFG = {
    "seed": 1, "prefix_lengths": [2, 3, 5], "clause_prefix_length": 2, "max_target_chars": 20,
    "min_han_per_sentence": 4, "in_msg_max_chars": 200, "history_max_msgs": 3,
    "history_max_chars": 300, "test_fraction": 0.3,
}


def msg(i, text, session="s1", ts=None, source="codex"):
    return {"id": f"m{i:05d}", "source": source, "session": session,
            "ts": ts or f"2026-12-01T00:00:{i:02d}Z", "text": text}


class SplitTest(unittest.TestCase):
    def test_sentences(self):
        s = mc.split_sentences("出发。午后一起去野餐！\n带上水壶")
        self.assertEqual([x[1] for x in s], ["出发", "午后一起去野餐", "带上水壶"])
        text = "出发。午后一起去野餐！\n带上水壶"
        for start, sent in s:
            self.assertEqual(text[start:start + len(sent)], sent)


class CasesTest(unittest.TestCase):
    def test_prefix_plus_target_is_contiguous(self):
        corpus = [msg(0, "周末参观博物馆，先去大厅取导览图。午后再看画展")]
        cases = mc.make_cases(corpus, CFG)
        self.assertTrue(cases)
        for c in cases:
            self.assertIn(c["prefix"] + c["target"], corpus[0]["text"])
            self.assertTrue(corpus[0]["text"].startswith(c["in_msg"]))
            self.assertGreaterEqual(len(c["target"]), 2)
        kinds = {(c["kind"], c["k"]) for c in cases}
        self.assertIn(("sent", 2), kinds)
        self.assertIn(("clause", 2), kinds)

    def test_short_sentence_skipped(self):
        # "我知道了" has 4 han; k=3 leaves 1 char, k=5 leaves none -> only k=2
        cases = mc.make_cases([msg(0, "我知道了")], CFG)
        self.assertEqual([(c["k"], c["target"]) for c in cases], [(2, "道了")])

    def test_no_cut_inside_ascii_word(self):
        cases = mc.make_cases([msg(0, "打开图册Album再选择封面")], CFG)
        for c in cases:
            self.assertFalse(c["prefix"][-1].isascii() and c["target"][0].isascii()
                             and c["prefix"][-1].isalnum() and c["target"][0].isalnum())

    def test_placeholder_sentence_skipped(self):
        self.assertEqual(mc.make_cases([msg(0, "演示口令为<SECRET>并已失效")], CFG), [])

    def test_history_same_session_only(self):
        corpus = [msg(0, "第一条消息内容"), msg(1, "另一会话的消息", session="s2"), msg(2, "第二条消息内容")]
        cases = [c for c in mc.make_cases(corpus, CFG) if c["msg_id"] == "m00002"]
        self.assertTrue(all(c["history"] == ["第一条消息内容"] for c in cases))

    def test_target_cap(self):
        cases = mc.make_cases([msg(0, "这是一个非常非常非常非常非常非常非常非常非常长的句子")], CFG)
        self.assertTrue(all(len(c["target"]) <= 20 for c in cases))
        self.assertTrue(any(c["target_truncated"] for c in cases))


class DevTestSplit(unittest.TestCase):
    def corpus(self):
        rows = []
        for s in range(10):
            for j in range(3):
                rows.append(msg(s * 3 + j, f"第{s}个会话的第{j}条消息内容比较长", session=f"s{s}",
                                ts=f"2026-12-{s + 1:02d}T00:00:0{j}Z"))
        return rows

    def test_no_session_overlap_and_latest_in_test(self):
        cases = mc.make_cases(self.corpus(), CFG)
        dev, test = mc.split_dev_test(cases, 0.3)
        sd = {c["session"] for c in dev}
        st = {c["session"] for c in test}
        self.assertFalse(sd & st)
        self.assertIn("s9", st)
        self.assertIn("s0", sd)
        self.assertEqual(len(dev) + len(test), len(cases))

    def test_deterministic(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "c.jsonl").write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in self.corpus()))
            (d / "cfg.json").write_text(json.dumps({"cases": CFG}))
            hashes = []
            for i in range(2):
                out = d / f"o{i}"
                mc.main(["--corpus", str(d / "c.jsonl"), "--config", str(d / "cfg.json"),
                         "--out-dir", str(out), "--max-cases", "10"])
                hashes.append(json.loads((out / "summary.json").read_text()))
            self.assertEqual(hashes[0], hashes[1])


class WordCasesTest(unittest.TestCase):
    def test_word_cuts_sent_and_clause_rules(self):
        vocab = {"清晨", "花园", "花坛", "种子", "埋好", "记得", "浇水", "浇花", "红色", "月季"}
        # Two-character first word, then clauses beginning with one and two characters.
        text = "清晨到花园整理花坛，把种子埋好，记得按时浇水。我去浇花顺便看看红色月季"
        cases = mc.make_word_cases([msg(0, text)], CFG, vocab=vocab)
        by_si_kind = {(c["id"].split("-")[1], c["kind"]): c for c in cases}

        # The first two words are 清晨 and 到.
        self.assertEqual(by_si_kind[("0", "sent-w1")]["prefix"], "清晨")
        self.assertEqual(by_si_kind[("0", "sent-w2")]["prefix"], "清晨到")
        clause_prefixes = [c["prefix"] for c in cases if c["id"].startswith("m00000-0-") and c["kind"] == "clause-w1"]
        self.assertEqual(clause_prefixes, ["把种子", "记得"])

        # With two single-character words, w1 takes both and w2 adds the next word.
        self.assertEqual(by_si_kind[("1", "sent-w1")]["prefix"], "我去")
        self.assertEqual(by_si_kind[("1", "sent-w2")]["prefix"], "我去浇花")

        for c in cases:
            self.assertIn(c["prefix"] + c["target"], text)
            self.assertGreaterEqual(len(c["prefix"]), 3 if c["kind"] == "sent-w2" else 2)
            self.assertTrue(mc.HAN_RE.search(c["prefix"]))
            self.assertGreaterEqual(len(c["target"].strip()), 2)
            self.assertEqual(c["k"], len(c["prefix"]))

    def test_word_mode_never_cuts_inside_ascii(self):
        vocab = cw.load_vocab(Path("/nonexistent/rime_ice.dict.yaml"))
        cases = mc.make_word_cases([msg(0, "请将图册Album2放进目录Box3保存备份")], CFG, vocab=vocab)
        self.assertTrue(cases)
        for c in cases:
            self.assertFalse(c["prefix"][-1].isascii() and c["target"][0].isascii()
                             and c["prefix"][-1].isalnum() and c["target"][0].isalnum())

    def test_word_split_matches_char_session_assignment_and_preserves_char_hashes(self):
        rows = []
        for s in range(6):
            # Vary clause counts across sessions so char vs word case ratios differ slightly.
            extra = "，顺便看看日志，再检查配置" if s % 2 == 0 else ""
            rows.append(msg(s, f"现在我们开始检查第{s}个模块的代码实现{extra}", session=f"s{s}",
                            ts=f"2026-12-{s + 1:02d}T00:00:00Z"))
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            c_path = d / "corpus.jsonl"
            cfg_path = d / "cfg.json"
            missing_dict = d / "no_external.dict.yaml"
            c_path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))
            cfg_path.write_text(json.dumps({"cases": CFG}))

            out_char = d / "char_only"
            out_both = d / "both"
            mc.main(["--corpus", str(c_path), "--config", str(cfg_path), "--out-dir", str(out_char)])
            mc.main(["--corpus", str(c_path), "--config", str(cfg_path), "--out-dir", str(out_both),
                     "--mode", "both", "--dict-path", str(missing_dict)])

            s_char = json.loads((out_char / "summary.json").read_text())
            s_both_char = json.loads((out_both / "summary.json").read_text())
            self.assertEqual(s_char, s_both_char)

            def sessions(p: Path) -> set[tuple[str, str]]:
                return {(json.loads(l)["source"], json.loads(l)["session"])
                        for l in p.read_text().splitlines() if l.strip()}

            dev_s = sessions(out_both / "dev.jsonl")
            test_s = sessions(out_both / "test.jsonl")
            dev_ws = sessions(out_both / "dev_word.jsonl")
            test_ws = sessions(out_both / "test_word.jsonl")

            self.assertFalse(dev_ws & test_ws)
            self.assertEqual(dev_ws, dev_s)
            self.assertEqual(test_ws, test_s)


if __name__ == "__main__":
    unittest.main()
