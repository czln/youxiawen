"""No dependency on a running IME, Rime toolchain, GGUF file or user data."""
import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import eval_key_savings as ev  # noqa: E402


TASK = ev.Task("请先帮我", "打开", "配置文件", "da kai", "pei zhi wen jian", "切换桌面")


def fixture(task=TASK, *, split=True, continuous=False, digit=False, partial=False):
    calls = []

    def probe(keys):
        calls.append(keys)
        result = []
        for k in keys:
            candidates, text = [], ""
            if k == "dk" and split:
                text = TASK.head
                candidates = [text, "大概"]
            if k == "pzwj" and split:
                if digit:
                    candidates = ["凭证文件", TASK.tail]
                    text = candidates[0]
                else:
                    text = TASK.tail
            if k == "pzwj2":
                text = TASK.tail
            if k in ("dkpzwj", "dakaipeizhiwenjian") and continuous:
                text = TASK.target
            result.append(dict(keys=k, preview=text, candidates=candidates, commit=text,
                               partial=partial and k == "pzwj2"))
        return result

    return ev.prepare([task], probe), calls


def predict(*texts):
    return Mock(side_effect=[ev.Suggestion(t) if isinstance(t, str) else t for t in texts])


class ReplayTests(unittest.TestCase):
    def test_all_fixed_tasks_have_valid_spellings_and_composing_points(self):
        for task in ev.load_tasks("office") + ev.load_tasks("daily"):
            self.assertEqual(len(task.head), len(task.head_py.split()))
            self.assertEqual(len(task.tail), len(task.tail_py.split()))
            self.assertNotEqual(task.target, task.alternative)
            for path in ev.plans(task):
                cue = ev.cue(task, path[0])
                self.assertTrue(cue and path[0].startswith(cue))

    def test_shortest_verified_path_and_digits_cost_one(self):
        data, calls = fixture(digit=True)
        self.assertEqual(calls[1], ["pzwj2"])
        self.assertEqual(data["pzwj"]["commit"], "凭证文件")
        self.assertEqual(ev.cheapest(TASK, data), ("dk", "pzwj"))
        c = ev.run_task(TASK, data, predict("", "", ""))
        self.assertEqual((c["assisted_keys"], c["baseline_keys"]), (8, 8))
        data, _ = fixture(continuous=True)
        self.assertEqual(ev.cheapest(TASK, data), ("dkpzwj",))
        self.assertEqual(ev.run_task(TASK, data, predict("", ""))["baseline_keys"], 7)

    def test_partial_digit_or_impossible_task_fails_closed(self):
        for data, _ in [fixture(digit=True, partial=True), fixture(split=False)]:
            with self.assertRaisesRegex(ValueError, "verified"):
                ev.run_task(TASK, data, predict(TASK.target))

    def test_ninth_candidate_is_a_real_key_but_only_first_five_go_to_ai(self):
        calls = []

        def probe(keys):
            calls.extend(keys)
            results = []
            for k in keys:
                word = TASK.target if k == "dkpzwj9" else ""
                options = ["错"] * 8 + [TASK.target] if k == "dkpzwj" else ["打"] * 9
                results.append(dict(keys=k, preview="打", candidates=options, commit=word, partial=False))
            return results

        data = ev.prepare([TASK], probe)
        self.assertIn("dkpzwj9", calls)
        fn = predict("")
        c = ev.run_task(TASK, data, fn, start_typing=True)
        self.assertEqual(c["baseline_keys"], 7)
        self.assertEqual(len(fn.call_args.args[1]["candidates"]), 5)

    def test_one_initial_skips_composing_but_full_spelling_is_still_eligible(self):
        task = ev.Task("今天的晚霞", "真", "好看", "zhen", "hao kan", "像彩虹")
        self.assertEqual(ev.cue(task, "zhenhk"), "zhen")
        self.assertEqual(ev.cue(task, "zhk"), "z")
        data = {k: dict(commits=[]) for path in ev.plans(task) for k in path}
        data["z"]["commits"].append(task.head)
        data["hk"]["commits"].append(task.tail)
        fn = predict(task.tail)
        c = ev.run_task(task, data, fn, start_typing=True)
        self.assertEqual((c["assisted_keys"], c["baseline_keys"]), (3, 5))
        fn.assert_called_once_with(task.prefix + task.head, None)

    def test_continuous_after_typing_and_whole_acceptance(self):
        data, _ = fixture(continuous=True)
        for answers, keys, tabs in [
            ([TASK.target], 1, 1),
            (["", TASK.target], 3, 1),
            ([TASK.head, TASK.tail], 2, 2),
            ([TASK.head, ""], 6, 1),
            (["", TASK.head], 7, 0),  # splitting now would cost more on a miss
            ([TASK.target + "夹", "无关"], 7, 0),
        ]:
            c = ev.run_task(TASK, data, predict(*answers))
            self.assertEqual((c["assisted_keys"], c["tab_accepts"]), (keys, tabs))
            self.assertEqual(c["second_tab_accepts"], int(tabs == 2))
            self.assertEqual(c["requests"], len(answers))

    def test_pinyin_only_does_not_precharge_letters_or_leak_target(self):
        data, _ = fixture()
        fn = predict(TASK.head, TASK.tail)
        c = ev.run_task(TASK, data, fn, start_typing=True)
        self.assertEqual((c["assisted_keys"], c["tab_accepts"], c["second_tab_accepts"]), (4, 2, 1))
        args = [call.args for call in fn.call_args_list]
        self.assertEqual(args, [(TASK.prefix, {"pinyin": "dk", "preview": "打开", "candidates": ["打开", "大概"]}),
                                (TASK.prefix + TASK.head, None)])

    def test_split_commit_is_not_a_tab_and_aligned_handoff_is_not_requeried(self):
        data, _ = fixture()
        c = ev.run_task(TASK, data, predict("错误", "", TASK.tail))
        self.assertEqual((c["assisted_keys"], c["tab_accepts"], c["second_tab_accepts"]), (4, 1, 0))
        self.assertEqual((c["shown"], c["wrong"]), (2, 1))
        c = ev.run_task(TASK, data, predict("", "打开图片"))
        self.assertEqual((c["requests"], c["handoffs"], c["assisted_keys"]), (2, 1, 8))

    def test_histories_are_isolated_counts_only_and_start_typing_is_explicit(self):
        data, _ = fixture()
        factory = Mock(side_effect=lambda history: predict(TASK.target))
        result = ev.evaluate([TASK], data, factory, start_typing=True)
        a, b = TASK.prefix + TASK.target, TASK.prefix + TASK.alternative
        self.assertEqual([c.args[0] for c in factory.call_args_list], [[], [a], [a, b] * 2, [b, a] * 2])
        self.assertTrue(result["start_typing"])
        self.assertEqual(result["counts"]["tasks"], 4)
        self.assertEqual(result["metrics"]["net_keystroke_saving_rate"], .625)
        self.assertNotIn(TASK.head, json.dumps(result, ensure_ascii=False, allow_nan=False))

    def test_unavailable_malformed_or_nonreplaceable_prediction_is_not_a_miss(self):
        for response in [
            {"text": "", "show": True}, {"text": "未显示", "show": False},
            {"text": "上屏", "show": True, "replace_composing": False},
            {"text": "上屏", "show": True, "replace_composing": True, "matched_head": "错"},
            {"stale": True}, {"warming_up": True}, {"error": "failure"},
        ]:
            with self.assertRaises(ValueError):
                ev.Suggestion.from_response(response, True)
        self.assertEqual(ev.Suggestion.from_response({"show": False, "text": ""}, True).text, "")

    def test_model_hardlink_cannot_be_replaced_by_results(self):
        with tempfile.TemporaryDirectory() as d, patch.object(ev, "replay") as replay:
            model = Path(d) / "model"
            model.write_text("fixture")
            out = Path(d) / "out"
            out.hardlink_to(model)
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                ev.main(["--model", str(model), "--out", str(out)])
            replay.assert_not_called()
            self.assertEqual(out.read_text(), "fixture")


if __name__ == "__main__":
    unittest.main()
