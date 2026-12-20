import math
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import eval_metrics as em  # noqa: E402
import eval_run as er  # noqa: E402


class MetricsTest(unittest.TestCase):
    def test_spec_example(self):
        m = em.case_metrics("杏花开了", "杏树发新芽")
        self.assertEqual(m["saved"], 1)
        self.assertFalse(m["hit2"])
        self.assertFalse(m["full"])

    def test_lcp_edges(self):
        self.assertEqual(em.lcp("", "abc"), 0)
        self.assertEqual(em.lcp("abc", ""), 0)
        self.assertEqual(em.lcp("不用等我了", "不用等我"), 4)
        m = em.case_metrics("不用等我了", "不用等我")
        self.assertTrue(m["full"] and m["hit2"])

    def test_short_target_hit2(self):
        self.assertTrue(em.case_metrics("吧", "吧")["hit2"])

    def test_truncate(self):
        self.assertEqual(em.truncate_prediction("先点吧。然后"), "先点吧")
        self.assertEqual(em.truncate_prediction("先点吧\n下一行"), "先点吧")
        self.assertEqual(em.truncate_prediction("没有标点"), "没有标点")

    def test_scores(self):
        s = em.scores_from_logprobs([math.log(0.5), math.log(0.2), math.log(0.1)])
        self.assertAlmostEqual(s["p_first"], 0.5)
        self.assertAlmostEqual(s["gm2"], math.sqrt(0.1))
        self.assertEqual(em.scores_from_logprobs([])["gm2"], 0.0)

    def rows(self):
        data = [(0.9, 5, True), (0.8, 3, True), (0.6, 0, False), (0.4, 2, True), (0.2, 0, False), (0.1, 1, False)]
        return [{"scores": {"gm2": s}, "saved": sv, "hit2": h, "full": False, "target_len": 6} for s, sv, h in data]

    def test_sweep_monotonic(self):
        sweep = em.threshold_sweep(self.rows(), "gm2", [i * 0.1 for i in range(10)])
        shows = [s["show_rate"] for s in sweep]
        wrongs = [s["wrong_show_rate"] for s in sweep]
        self.assertEqual(shows, sorted(shows, reverse=True))
        self.assertEqual(wrongs, sorted(wrongs, reverse=True))
        self.assertAlmostEqual(sweep[0]["saved_mean"], 11 / 6)

    def test_pick_threshold(self):
        sweep = em.threshold_sweep(self.rows(), "gm2", [0.0, 0.3, 0.5, 0.7])
        best = em.pick_threshold(sweep, 0.2)
        self.assertLessEqual(best["wrong_show_rate"], 0.2)
        self.assertEqual(best["threshold"], 0.3)  # shows 4, 1 wrong (1/6), saved 10/6
        self.assertIsNone(em.pick_threshold(sweep, -1))

    def test_auc(self):
        self.assertAlmostEqual(em.auc(self.rows(), "gm2"), 8 / 9)

    def test_aggregate_and_ci(self):
        a = em.aggregate(self.rows())
        self.assertEqual(a["n"], 6)
        self.assertAlmostEqual(sum(a["saved_dist"].values()), 1.0)
        lo, hi = em.bootstrap_ci([1.0, 2.0, 3.0], seed=1)
        self.assertLessEqual(lo, 2.0)
        self.assertGreaterEqual(hi, 2.0)
        self.assertEqual(em.bootstrap_ci([1.0, 2.0, 3.0], seed=1), em.bootstrap_ci([1.0, 2.0, 3.0], seed=1))

    def test_percentile(self):
        self.assertEqual(em.percentile([1, 2, 3, 4, 5], 0.5), 3)


class PromptTest(unittest.TestCase):
    CASE = {"app": "Codex", "history": ["上一条消息"], "in_msg": "先这样。", "prefix": "然后"}

    def test_ctx(self):
        p = er.build_prompt(self.CASE, "ctx")
        self.assertEqual(p, "以下是我在Codex里给 AI 助手发的消息。\n我：上一条消息\n我：先这样。然后")
        self.assertEqual(er.context_only(self.CASE, "ctx") + "然后", p)

    def test_bare(self):
        self.assertEqual(er.build_prompt(self.CASE, "bare"), "先这样。然后")

    def test_no_history(self):
        c = {**self.CASE, "history": [], "in_msg": ""}
        self.assertEqual(er.build_prompt(c, "ctx"), "以下是我在Codex里给 AI 助手发的消息。\n我：然后")


if __name__ == "__main__":
    unittest.main()
