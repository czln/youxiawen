"""Offline synthetic coverage for phrase replay and anonymous measurements."""
import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import eval_phrase_chaining as ep  # noqa: E402


def prediction(text, score=0.20, raw=None):
    return {"pred": text, "scores": {"combined": score}, "raw": raw or text, "n_candidates": 2}


def fixture(*items):
    decoder = Mock()
    decoder.predict.side_effect = items
    memory = Mock()
    memory.retrieve.return_value = []
    memory.build_l1_prompt.side_effect = lambda case, _: "提示" + case["prefix"]
    memory.prefix_memory_candidates.return_value = []
    return decoder, memory


class PhraseReplayTests(unittest.TestCase):
    def test_retrieval_and_decoding_are_repeated_with_accepted_prefix(self):
        row = {"prefix": "请先", "target": "复现一下再提交", "msg_id": "k", "ts": "1", "history": ["示例"]}
        decoder, memory = fixture(prediction("复现一下", raw="复现一下另一个结尾"), prediction("再提交"))
        with patch.object(ep.time, "perf_counter", side_effect=[0, .120, 1, 1.060]):
            result = ep.evaluate([row], decoder, memory, vocab=set())
        self.assertEqual(row["prefix"], "请先")
        for fn in (memory.retrieve, memory.build_l1_prompt, memory.prefix_memory_candidates):
            contexts = [call.args[0] for call in fn.call_args_list]
            self.assertEqual([case["prefix"] for case in contexts], ["请先", "请先复现一下"])
            self.assertTrue(all(case["msg_id"] == "k" and case["ts"] == "1" and "target" not in case
                                for case in contexts))
        self.assertEqual(decoder.predict.call_args.args, ("提示请先复现一下", "请先复现一下"))
        counts = result["counts"]
        self.assertEqual(counts["both_2_6_han_exact"], 1)
        self.assertEqual(counts["exact_chars"], 4)
        self.assertEqual(counts["next_exact_chars"], 3)
        self.assertEqual(counts["net_chars_after_tab_cost"], 5)
        self.assertEqual(result["latency_ms"]["first"]["p50"], 120)
        self.assertEqual(result["latency_ms"]["next"]["p95"], 60)
        self.assertNotIn("复现", json.dumps(result, ensure_ascii=False))

    def test_do_not_chain_empty_low_confidence_wrong_overshoot_or_complete(self):
        decoder, memory = fixture(prediction(""), prediction("甲乙", .19), prediction("甲乙新"),
                                  prediction("甲乙丙丁"), prediction("甲乙丙"))
        result = ep.evaluate([{"prefix": "示例", "target": "甲乙丙"}] * 5, decoder, memory, vocab=set())
        c = result["counts"]
        self.assertEqual((c["shown"], c["hit2"], c["exact"], c["next_possible"]), (3, 3, 1, 0))
        self.assertEqual((c["correct_chars"], c["wrong_chars"], c["net_chars_after_tab_cost"]), (8, 2, 2))
        self.assertEqual(result["metrics"]["wrong_tail_mean"], .666667)
        self.assertIsNone(result["metrics"]["next_exact_given_possible"])
        self.assertIsNone(result["latency_ms"]["next"]["p95"])
        json.dumps(result, allow_nan=False)

    def test_next_threshold_mismatch_and_no_double_count(self):
        decoder, memory = fixture(prediction("开"), prediction("会", .19), prediction("开"),
                                  prediction("门"), prediction("开"), prediction("会"))
        result = ep.evaluate([{"prefix": "今天", "target": "开会"}] * 3, decoder, memory, vocab=set())
        c = result["counts"]
        self.assertEqual((c["next_possible"], c["next_shown"], c["next_exact"]), (3, 2, 1))
        self.assertEqual(result["metrics"]["next_exact_given_shown"], .5)
        self.assertEqual(c["both_2_6_han_exact"], 0)
        self.assertEqual(c["net_chars_after_tab_cost"], 0)

    def test_boundary_proxy_excludes_full_memory_and_mixed_text(self):
        decoder, memory = fixture(prediction("运行脚", raw="运行脚本"), prediction("运行脚", raw="运行脚本"),
                                  prediction("main.txt"))
        memory.prefix_memory_candidates.side_effect = [[], [("运行脚本", .45)], []]
        result = ep.evaluate([{"prefix": "测试", "target": "示例"}] * 3, decoder, memory,
                             vocab={"运行", "脚本"})
        c = result["counts"]
        self.assertEqual((c["han"], c["han2_6"], c["han_before_han"], c["han_inside_word_proxy"]), (1, 1, 1, 1))
        self.assertEqual((c["full_memory"], c["len2_6"], c["len7_plus"]), (1, 2, 1))

    def test_missing_or_invalid_inputs_do_not_generate_misleading_metrics(self):
        for rows, threshold in [([], .2), ([{"prefix": "我", "target": ""}], .2),
                                ([{"prefix": "我", "target": "家", "suffix": "里"}], .2),
                                ([{"prefix": "我", "target": "家"}], float("nan"))]:
            with self.assertRaises(ValueError):
                ep.evaluate(rows, *fixture(), vocab=set(), threshold=threshold)
        with self.assertRaises(ValueError):
            ep.evaluate([{"prefix": "我", "target": "家"}], *fixture(prediction("家", float("nan"))),
                        vocab=set())


class PhraseCliTests(unittest.TestCase):
    def test_replay_with_real_retrieval_respects_limit_and_excludes_future_text(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cases = root / "cases.jsonl"
            row = {"prefix": "月光洒在", "target": "桥上", "msg_id": "1", "ts": "2026-05-01"}
            cases.write_text((json.dumps(row) + "\n") * 2, encoding="utf-8")
            corpus = root / "corpus.jsonl"
            records = [dict(text="月光洒在桥上", ts="2026-05-02", id="2"),
                       dict(text="月光洒在桥上", ts="2026-04-01", id="1")]
            corpus.write_text("\n".join(map(json.dumps, records)), encoding="utf-8")
            model = root / "fake.gguf"
            model.touch()
            with (patch.object(ep.socket, "socket"), patch.object(ep.aid, "LocalLlamaServer") as server,
                  patch.object(ep.cw, "load_vocab", return_value={"桥上"}),
                  patch.object(ep, "CompletionDecoder") as dec, contextlib.redirect_stdout(io.StringIO()) as out):
                dec.return_value.predict.return_value = prediction("桥上", .2)
                ep.main(["--cases", str(cases), "--corpus", str(corpus), "--model", str(model), "--limit", "1"])
                call = dec.return_value.predict.call_args
                self.assertFalse(call.kwargs["extra_candidates"])
                self.assertNotIn("桥上", call.args[0])
                self.assertEqual(dec.call_args.kwargs["cfg"]["phrase_vocab"], {"桥上"})
                server.return_value.stop.assert_called_once()
            result = json.loads(out.getvalue())
            self.assertEqual((result["counts"]["n"], result["counts"]["exact"]), (1, 1))
            self.assertNotIn("桥上", json.dumps(result, ensure_ascii=False))

    def test_failure_stops_private_server_sanitizes_error_and_preserves_old_report(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cases = root / "cases.jsonl"
            cases.write_text(json.dumps(dict(prefix="我", target="家", msg_id="k", ts="1")), encoding="utf-8")
            corpus = root / "corpus.jsonl"
            corpus.touch()
            model = root / "fake.gguf"
            model.touch()
            out = root / "summary.json"
            out.write_text("previous", encoding="utf-8")
            error = io.StringIO()
            with (patch.object(ep.socket, "socket") as sock, patch.object(ep.aid, "LocalLlamaServer") as server,
                  patch.object(ep.cw, "load_vocab", return_value=set()), patch.object(ep, "CompletionDecoder") as dec,
                  contextlib.redirect_stderr(error)):
                probe = sock.return_value.__enter__.return_value
                probe.getsockname.return_value = ("127.0.0.1", 51234)
                dec.return_value.predict.side_effect = RuntimeError("PRIVATE_PREDICTION")
                with self.assertRaises(SystemExit):
                    ep.main(["--cases", str(cases), "--model", str(model), "--corpus", str(corpus), "--out", str(out)])
                probe.bind.assert_called_once_with(("127.0.0.1", 0))
                self.assertEqual(server.call_args.kwargs["port"], 51234)
                self.assertTrue(server.call_args.kwargs["api_key"])
                server.return_value.stop.assert_called_once()
            self.assertNotIn("PRIVATE_PREDICTION", error.getvalue())
            self.assertEqual(out.read_text(encoding="utf-8"), "previous")

    def test_behavior_is_weighted_and_does_not_start_inference(self):
        rows = [
            dict(final_chars=50, keystrokes=105, tab_accepts=3, corrected_within_2s=1),
            dict(final_chars=150, keystrokes=200, tab_accepts=1, corrected_within_2s=0),
        ]
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "counts.jsonl"
            path.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
            out = Path(td) / "summary.json"
            with patch.object(ep, "replay") as replay, contextlib.redirect_stdout(io.StringIO()) as stdout:
                self.assertEqual(ep.main(["--behavior", str(path), "--out", str(out)]), 0)
                replay.assert_not_called()
            self.assertEqual(stdout.getvalue(), out.read_text(encoding="utf-8"))
            self.assertEqual(json.loads(stdout.getvalue())["metrics"],
                             {"keystrokes_per_100_chars": 152.5, "correction_rate_2s": .25})

    def test_behavior_rejects_raw_text_and_invalid_counts(self):
        row = dict(final_chars=10, keystrokes=5, tab_accepts=0, corrected_within_2s=0)
        self.assertIsNone(ep.summarize_behavior([row])["metrics"]["correction_rate_2s"])
        for change in [dict(text="原文"), dict(keystrokes=-1), dict(final_chars=True),
                       dict(corrected_within_2s=1), dict(tab_accepts=6), dict(tab_accepts="1")]:
            with self.assertRaises(ValueError):
                ep.summarize_behavior([{**row, **change}])

    def test_observed_chains_weight_each_rate_by_its_own_denominator(self):
        # One task includes a third Tab. It counts towards total acceptances only.
        rows = [
            dict(final_chars=60, keystrokes=85, tab_accepts=7, corrected_within_2s=1,
                 first_tab_accepts=4, second_shown=3, second_tab_accepts=2, second_visible_ms_total=480),
            dict(final_chars=40, keystrokes=55, tab_accepts=1, corrected_within_2s=0,
                 first_tab_accepts=1, second_shown=1, second_tab_accepts=0, second_visible_ms_total=240),
        ]
        report = ep.summarize_behavior(rows)
        self.assertEqual(report["counts"]["tab_accepts"], 8)
        self.assertEqual(report["metrics"], {
            "keystrokes_per_100_chars": 140, "correction_rate_2s": .125,
            "second_show_rate": .8, "second_accept_given_shown": .5,
            "second_accept_given_first": .4, "second_visible_ms_mean": 180,
        })

    def test_observed_chains_distinguish_no_data_from_no_second_acceptance(self):
        row = dict(final_chars=10, keystrokes=10, tab_accepts=0, corrected_within_2s=0,
                   first_tab_accepts=0, second_shown=0, second_tab_accepts=0, second_visible_ms_total=0)
        self.assertIsNone(ep.summarize_behavior([row])["metrics"]["second_show_rate"])
        metrics = ep.summarize_behavior([dict(row, first_tab_accepts=1, tab_accepts=1)])["metrics"]
        self.assertEqual(metrics["second_show_rate"], 0)
        self.assertEqual(metrics["second_accept_given_first"], 0)
        self.assertIsNone(metrics["second_accept_given_shown"])
        self.assertIsNone(metrics["second_visible_ms_mean"])

    def test_observed_chains_reject_incomplete_mixed_invalid_or_identifying_data(self):
        base = dict(final_chars=10, keystrokes=8, tab_accepts=4, corrected_within_2s=0)
        full = dict(base, first_tab_accepts=3, second_shown=2, second_tab_accepts=1, second_visible_ms_total=120)
        invalid = [
            dict(base, first_tab_accepts=3), dict(full, second_shown=4), dict(full, second_tab_accepts=3),
            dict(full, first_tab_accepts=4), dict(full, second_tab_accepts=0),
            dict(full, tab_accepts=3, second_shown=0, second_tab_accepts=0),
            dict(full, second_visible_ms_total=-1), dict(full, second_visible_ms_total=1.25),
            dict(full, second_shown=True), dict(full, text="原文"),
        ]
        for rows in [[base, full], [full, base], *[[bad] for bad in invalid]]:
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                ep.summarize_behavior(rows)


class PairedBehaviorTests(unittest.TestCase):
    @staticmethod
    def plain(chars, keys):
        return dict(final_chars=chars, keystrokes=keys, tab_accepts=0, corrected_within_2s=0)

    def test_pooled_savings_keep_chain_statistics_and_count_all_physical_keys(self):
        ai = [
            dict(final_chars=50, keystrokes=140, tab_accepts=3, corrected_within_2s=1,
                 first_tab_accepts=2, second_shown=2, second_tab_accepts=1, second_visible_ms_total=220),
            dict(final_chars=150, keystrokes=160, tab_accepts=1, corrected_within_2s=0,
                 first_tab_accepts=1, second_shown=0, second_tab_accepts=0, second_visible_ms_total=0),
        ]
        result = ep.compare_behavior(iter(ai), iter([self.plain(50, 180), self.plain(150, 220)]))
        self.assertEqual(result["task_count"], 2)
        self.assertEqual(result["baseline_counts"]["keystrokes"], 400)
        self.assertEqual(result["counts"]["keystrokes"], 300)
        m = result["metrics"]
        self.assertEqual(m["baseline_keystrokes_per_100_chars"], 200)
        self.assertEqual(m["keystrokes_per_100_chars"], 150)
        self.assertEqual(m["net_saved_keystrokes_per_100_chars"], 50)
        self.assertEqual(m["net_keystroke_saving_rate"], .25)
        self.assertEqual(m["correction_rate_2s"], .25)
        self.assertEqual(m["second_visible_ms_mean"], 110)

    def test_negative_savings_and_zero_baseline_keys(self):
        ai = [self.plain(50, 90)]
        m = ep.compare_behavior(ai, [self.plain(50, 75)])["metrics"]
        self.assertEqual(m["net_saved_keystrokes_per_100_chars"], -30)
        self.assertEqual(m["net_keystroke_saving_rate"], -.2)
        m = ep.compare_behavior(ai, [self.plain(50, 0)])["metrics"]
        self.assertEqual(m["net_saved_keystrokes_per_100_chars"], -180)
        self.assertIsNone(m["net_keystroke_saving_rate"])

    def test_invalid_pairs_rejected_even_if_total_chars_match(self):
        a, b, z = self.plain(10, 20), self.plain(20, 40), self.plain(0, 0)
        for trial, baseline in [
            ([], []), ([a], []), ([a], [a, b]), ([a, b], [a]), ([a, b], [b, a]), ([z], [z]),
            ([a], [dict(a, tab_accepts=1)]), ([a], [dict(a, corrected_within_2s=1)]),
            ([a], [dict(a, keystrokes=True)]), ([a], [dict(a, text="示例")]),
        ]:
            with self.subTest(trial=trial, baseline=baseline), self.assertRaises(ValueError):
                ep.compare_behavior(trial, baseline)

    def test_cli_rejects_input_aliases_missing_trial_and_untrusted_data_without_echo(self):
        with tempfile.TemporaryDirectory() as td, patch.object(ep, "replay") as replay:
            trial, base, out = [Path(td) / name for name in ("ai.jsonl", "base.jsonl", "summary.json")]
            row = json.dumps(self.plain(10, 20))
            trial.write_text(row, encoding="utf-8")
            base.write_text(row, encoding="utf-8")
            args = ["--behavior", str(trial), "--baseline-behavior", str(base)]
            with contextlib.redirect_stdout(io.StringIO()) as stdout:
                self.assertEqual(ep.main([*args, "--out", str(out)]), 0)
            self.assertEqual(json.loads(stdout.getvalue())["metrics"]["net_keystroke_saving_rate"], 0)
            alias = Path(td) / "other.jsonl"
            alias.hardlink_to(base)
            with contextlib.redirect_stderr(io.StringIO()) as stderr:
                for bad in [args[2:], *[[*args, "--out", str(p)] for p in (trial, base, alias)]]:
                    with self.assertRaises(SystemExit):
                        ep.main(bad)
                for bad_row in [row + "\n\n", "PRIVATE", '{"keystrokes":"PRIVATE",' + row[1:]]:
                    base.write_text(bad_row, encoding="utf-8")
                    with self.assertRaises(SystemExit):
                        ep.main([*args, "--out", str(out)])
            self.assertNotIn("PRIVATE", stderr.getvalue())
            self.assertEqual(out.read_text(encoding="utf-8"), stdout.getvalue())
            self.assertEqual(trial.read_text(encoding="utf-8"), row)
            replay.assert_not_called()


if __name__ == "__main__":
    unittest.main()
