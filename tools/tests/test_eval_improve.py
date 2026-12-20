import inspect
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import eval_improve as ei  # noqa: E402
import eval_metrics as em  # noqa: E402
import eval_report as erp  # noqa: E402


class MockMemory:
    def __init__(self, corpus):
        self.corpus = corpus
        self.retrieve_calls = []
        self.prefix_calls = []
        self.ngram_calls = []

    def retrieve(self, case: dict, top_k: int = 4, max_chars: int = 320) -> list[str]:
        self.retrieve_calls.append((case["id"], top_k))
        return ["历史句子一", "历史句子二"][:top_k]

    @staticmethod
    def build_l1_prompt(case: dict, examples: list[str]) -> str:
        if not examples:
            return f"以下是我在{case['app']}里给 AI 助手发的消息。\n我：{case['in_msg']}{case['prefix']}"
        lines = [f"以下是我在{case['app']}里发过的相关历史原话："]
        lines += [f"我：{ex}" for ex in examples]
        lines.append("以下是当前对话我刚发的消息：")
        lines += [f"我：{h}" for h in case["history"]]
        lines.append(f"我：{case['in_msg']}{case['prefix']}")
        return "\n".join(lines)

    def ngram_bonus(self, case: dict, continuation: str) -> float:
        self.ngram_calls.append((case["id"], continuation))
        return 0.8 if continuation.startswith("什么") else 0.1

    def prefix_memory_candidates(self, case: dict, max_cands: int = 3) -> list[tuple[str, float]]:
        self.prefix_calls.append(case["id"])
        return [("什么这样", 0.75)]


class MockServer:
    def __init__(self):
        self.port = 18080
        self.cfg = {"seed": 42}
        self.complete_calls = []

    def complete(self, prompt: str, n_predict: int, stop: list[str], cache_prompt: bool = True) -> dict:
        self.complete_calls.append((prompt, n_predict, cache_prompt))
        return {"content": "x", "lps": [-0.2], "wall_ms": 5.0}


class MockDecoder:
    def __init__(self, server, cfg=None, model_path=None):
        self.server = server
        self.cfg = cfg or {}
        self.model_path = model_path
        self.calls = []

    def predict(
        self,
        prompt: str,
        prefix: str,
        rerank_bonus_fn=None,
        extra_candidates=None,
        cache_prompt: bool = True,
    ) -> dict:
        bonus = rerank_bonus_fn("什么这样") if rerank_bonus_fn is not None else 0.0
        self.calls.append({
            "prompt": prompt,
            "prefix": prefix,
            "has_rerank": rerank_bonus_fn is not None,
            "bonus_val": bonus,
            "extra_candidates": extra_candidates,
            "cache_prompt": cache_prompt,
        })
        if self.cfg.get("beam_width", 1) > 1 and extra_candidates:
            pred = "什么这样"
            healed = 2
            comb = 0.72
        elif self.cfg.get("heal_tokens"):
            pred = "什么这样呢。多余"
            healed = 2
            comb = 0.48
        else:
            pred = "的"
            healed = 0
            comb = 0.12
        return {
            "pred": em.truncate_prediction(pred),
            "raw": pred,
            "lps": [-0.3, -0.4],
            "healed_chars": healed,
            "n_candidates": 3 if self.cfg.get("beam_width", 1) > 1 else 1,
            "scores": {"p_first": 0.4, "gm2": 0.45, "gm_all": 0.42, "combined": comb},
            "wall_ms": 12.5,
        }


class UxMetricsAndGatingTest(unittest.TestCase):
    def test_tab_accept_ux_metrics(self):
        # Exact prefix: pressing Tab inserts 0 wrong characters
        m_exact = em.case_metrics("什么这样", "什么这样改一下")
        self.assertEqual(m_exact["saved"], 4)
        self.assertTrue(m_exact["hit2"])
        self.assertTrue(m_exact["exact_prefix"])
        self.assertEqual(m_exact["wrong_tail"], 0)

        # Overshoot past target: full=True, but Tab inserts 1 wrong trailing char!
        m_over = em.case_metrics("不用等我了", "不用等我")
        self.assertTrue(m_over["full"])
        self.assertFalse(m_over["exact_prefix"])
        self.assertEqual(m_over["wrong_tail"], 1)

        # Spec scenario: "模型效果" vs "模型效果很好" (0 wrong tail) and "模型参数" vs "模型训练" (2 wrong tail)
        s1 = em.case_metrics("模型效果", "模型效果很好")
        s2 = em.case_metrics("模型参数", "模型训练")
        self.assertTrue(s1["exact_prefix"])
        self.assertEqual(s1["wrong_tail"], 0)
        self.assertFalse(s2["exact_prefix"])
        self.assertEqual(s2["wrong_tail"], 2)

        # Empty prediction MUST NEVER count as exact_prefix even though saved == len(pred) == 0
        m_empty = em.case_metrics("", "不用等我")
        self.assertEqual(m_empty["saved"], 0)
        self.assertFalse(m_empty["exact_prefix"])
        self.assertEqual(m_empty["wrong_tail"], 0)

    def test_fine_thresholds_grid(self):
        thrs = em.fine_thresholds()
        self.assertEqual(len(thrs), 50)
        self.assertEqual(thrs[0], 0.0)
        self.assertEqual(thrs[-1], 0.98)
        self.assertEqual(thrs[1], 0.02)

    def test_threshold_sweep_ignores_empty_pred_and_computes_ux(self):
        rows = [
            # Empty pred with high score (e.g. step-1 sentence end truncated to "") -> NOT shown!
            {"pred": "", **em.case_metrics("", "目标文本"), "scores": {"combined": 0.90}},
            # Exact prefix hit (3 chars, 0 wrong tail)
            {"pred": "看一下", **em.case_metrics("看一下", "看一下这个问题"), "scores": {"combined": 0.80}},
            # Partial hit2 with 2 wrong trailing chars
            {"pred": "看一下别的", **em.case_metrics("看一下别的", "看一下这个问题"), "scores": {"combined": 0.60}},
            # Wrong suggestion (0 saved, 4 wrong tail)
            {"pred": "完全不对", **em.case_metrics("完全不对", "看一下这个问题"), "scores": {"combined": 0.30}},
        ]
        sw = em.threshold_sweep(rows, "combined", [0.0, 0.5, 0.7])
        # At t=0.0: 3 non-empty suggestions shown out of 4 cases -> show_rate = 0.75
        self.assertAlmostEqual(sw[0]["show_rate"], 3 / 4)
        self.assertAlmostEqual(sw[0]["precision"], 2 / 3)
        self.assertAlmostEqual(sw[0]["exact_prefix_rate"], 1 / 3)
        self.assertAlmostEqual(sw[0]["wrong_tail_mean"], (0 + 2 + 4) / 3)
        # At t=0.7: only "看一下" is shown (empty pred at 0.90 excluded) -> 100% precision & exact_prefix
        self.assertAlmostEqual(sw[2]["show_rate"], 1 / 4)
        self.assertAlmostEqual(sw[2]["precision"], 1.0)
        self.assertAlmostEqual(sw[2]["exact_prefix_rate"], 1.0)
        self.assertAlmostEqual(sw[2]["wrong_tail_mean"], 0.0)

    def test_usability_gate_and_fallback_dev_to_test(self):
        # Case 1: dev achieves precision >= 0.50 at t=0.60 (show_rate=0.20)
        dev_rows = []
        for i in range(20):
            # Top 4 cases (20%): score 0.70, 3/4 hit2 -> 75% precision >= 50%
            if i < 3:
                p, t, s = "修改代码", "修改代码逻辑", 0.70
            elif i == 3:
                p, t, s = "错误建议", "修改代码逻辑", 0.70
            else:
                p, t, s = "低分错误", "修改代码逻辑", 0.20
            dev_rows.append({
                "pred": p,
                **em.case_metrics(p, t),
                "scores": {"p_first": s * 0.5, "gm2": s * 0.6, "gm_all": s * 0.4, "combined": s},
            })
        # Test rows intentionally have a different optimal threshold to verify zero test cherry-picking
        test_rows = []
        for i in range(20):
            if i < 2:
                p, t, s = "修改代码", "修改代码逻辑", 0.70
            elif i < 4:
                p, t, s = "错误建议", "修改代码逻辑", 0.70
            else:
                p, t, s = "低分错误", "修改代码逻辑", 0.20
            test_rows.append({
                "pred": p,
                **em.case_metrics(p, t),
                "scores": {"p_first": s * 0.5, "gm2": s * 0.6, "gm_all": s * 0.4, "combined": s},
            })

        thrs = em.fine_thresholds()
        dev_acc = {
            "auc": {k: em.auc(dev_rows, k) for k in em.DEFAULT_SCORES},
            "sweeps": {k: em.threshold_sweep(dev_rows, k, thrs) for k in em.DEFAULT_SCORES},
        }
        test_acc = {
            "auc": {k: em.auc(test_rows, k) for k in em.DEFAULT_SCORES},
            "sweeps": {k: em.threshold_sweep(test_rows, k, thrs) for k in em.DEFAULT_SCORES},
        }
        ops = em.select_operating_points(dev_acc, test_acc)
        ug = ops["usability_gate"]
        self.assertEqual(ug["chosen_on"], "dev")
        self.assertTrue(ug["met_precision_on_dev"])
        self.assertFalse(ug["fallback_used"])
        self.assertTrue(ug["meets_bar_dev"])  # dev: show=20% >= 15%, prec=75% >= 50%
        # On test at that frozen threshold: show=20% >= 15%, prec=2/4=50% >= 50% -> True
        self.assertAlmostEqual(ug["test"]["show_rate"], 0.20)
        self.assertAlmostEqual(ug["test"]["precision"], 0.50)
        self.assertTrue(ug["meets_bar_test"])

        # Case 2: fallback when dev max precision < 0.50 across all thresholds
        low_prec_sweep = [
            {"threshold": 0.0, "show_rate": 1.0, "precision": 0.10, "wrong_show_rate": 0.90,
             "saved_mean": 0.30, "exact_prefix_rate": 0.05, "wrong_tail_mean": 3.0},
            {"threshold": 0.4, "show_rate": 0.08, "precision": 0.35, "wrong_show_rate": 0.052,
             "saved_mean": 0.15, "exact_prefix_rate": 0.25, "wrong_tail_mean": 1.5},
            {"threshold": 0.8, "show_rate": 0.02, "precision": 0.45, "wrong_show_rate": 0.011,
             "saved_mean": 0.04, "exact_prefix_rate": 0.40, "wrong_tail_mean": 1.0},
        ]
        fb = em.pick_usability_threshold(low_prec_sweep, min_precision=0.50, fallback_min_show=0.05)
        self.assertFalse(fb["met_precision_on_dev"])
        self.assertTrue(fb["fallback_used"])
        self.assertEqual(fb["threshold"], 0.4)  # show_rate 0.08 >= 0.05 fallback


class EvalImproveHarnessTest(unittest.TestCase):
    CASE = {
        "id": "m00010-0-0-2",
        "msg_id": "m00010",
        "source": "antigravity",
        "app": "Antigravity",
        "session": "s1",
        "ts": "2026-12-10T10:00:00Z",
        "history": ["先跑一下单测"],
        "in_msg": "",
        "prefix": "为什",
        "target": "什么这样改",
        "kind": "sent",
        "k": 2,
    }

    def test_ablation_variants_wiring(self):
        srv = MockServer()
        mem = MockMemory([])
        base_dec = {"n_predict": 16, "latency_n_predict": 8, "stop": ["\n"]}
        v2_cfg = {"l1_top_k": 4, "decoder": {"heal_tokens": True, "beam_width": 3, "ext_bar": 0.15, "ngram_weight": 0.25}}

        # A0_baseline: no L1, no L2, heal_tokens=False, beam_width=1
        d0 = MockDecoder(srv, ei.make_decoder_cfg(base_dec, v2_cfg, "A0_baseline"))
        r0 = ei.evaluate_case(self.CASE, "A0_baseline", d0, memory=mem)
        self.assertEqual(r0["healed_chars"], 0)
        self.assertEqual(r0["l1_n_examples"], 0)
        self.assertFalse(d0.calls[0]["has_rerank"])
        self.assertIsNone(d0.calls[0]["extra_candidates"])

        # A1_heal: heal_tokens=True, beam_width=1, no L1
        d1 = MockDecoder(srv, ei.make_decoder_cfg(base_dec, v2_cfg, "A1_heal"))
        r1 = ei.evaluate_case(self.CASE, "A1_heal", d1, memory=mem)
        self.assertEqual(r1["healed_chars"], 2)
        self.assertEqual(r1["l1_n_examples"], 0)
        self.assertEqual(r1["pred"], "什么这样呢")  # truncated at sentence terminator 。

        # A2_heal_l1: L1 prompt used, no L2
        d2 = MockDecoder(srv, ei.make_decoder_cfg(base_dec, v2_cfg, "A2_heal_l1"))
        r2 = ei.evaluate_case(self.CASE, "A2_heal_l1", d2, memory=mem)
        self.assertEqual(r2["l1_n_examples"], 2)
        self.assertIn("相关历史原话", d2.calls[0]["prompt"])
        self.assertFalse(d2.calls[0]["has_rerank"])

        # A3_full_v2: L1 + L2 extra_candidates + rerank_bonus_fn + beam_width=3
        d3 = MockDecoder(srv, ei.make_decoder_cfg(base_dec, v2_cfg, "A3_full_v2"))
        r3 = ei.evaluate_case(self.CASE, "A3_full_v2", d3, memory=mem)
        self.assertEqual(r3["l1_n_examples"], 2)
        self.assertEqual(r3["l2_n_extra"], 1)
        self.assertTrue(d3.calls[0]["has_rerank"])
        self.assertAlmostEqual(d3.calls[0]["bonus_val"], 0.8)
        self.assertEqual(r3["pred"], "什么这样")
        self.assertTrue(r3["exact_prefix"])
        self.assertEqual(r3["wrong_tail"], 0)

    def test_kind_group_key_char_and_word(self):
        self.assertEqual(ei.kind_group_key({"kind": "sent", "k": 2}), "sent-k2")
        self.assertEqual(ei.kind_group_key({"kind": "clause", "k": 2}), "clause-k2")
        self.assertEqual(ei.kind_group_key({"kind": "sent-w1", "k": 1}), "sent-w1")
        self.assertEqual(ei.kind_group_key({"kind": "clause-w1", "k": 3}), "clause-w1")
        self.assertEqual(ei.kind_group_key({"kind": "sent", "k": "w2"}), "sent-w2")

    def test_latency_harness(self):
        srv = MockServer()
        mem = MockMemory([])
        dec = MockDecoder(srv, {"heal_tokens": True, "beam_width": 3})
        cases = [
            {**self.CASE, "id": f"c{i}", "prefix": "为什" if i % 2 == 0 else "为什么"}
            for i in range(6)
        ]
        lat = ei.run_v2_latency(
            srv,
            dec,
            mem,
            cases,
            decode_cfg={"latency_n_predict": 8, "stop": ["\n"]},
            v2_cfg={"l1_top_k": 4, "decoder": {"stop": ["\n"]}},
            lat_cfg={"sample_size": 4, "warmup": 1},
            seed=42,
        )
        self.assertEqual(lat["n"], 4)
        self.assertEqual(lat["n_predict"], 8)
        for key in ("cold", "warm", "backspace"):
            self.assertGreaterEqual(lat[key]["wall"]["p50"], 0.0)
        # Verify backspace always kept >= 1 char in prefix for 2-char prefixes
        for call in dec.calls:
            self.assertGreaterEqual(len(call["prefix"]), 1)

    def test_report_and_leak_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "eval").mkdir()
            (root / "data/cases").mkdir(parents=True)
            (root / "results/v2_Qwen3-0.6B-Base").mkdir(parents=True)
            (root / "docs/eval").mkdir(parents=True)

            (root / "eval/config.json").write_text(json.dumps({
                "models": [{"name": "Qwen3-0.6B-Base"}],
                "v2": {"l1_top_k": 4, "decoder": {"beam_width": 3, "ext_bar": 0.15, "ngram_weight": 0.25, "early_exit_prob": 0.03},
                       "threshold": {"max_wrong_show_rate": 0.25}},
            }))
            (root / "data/corpus_summary.json").write_text(json.dumps({
                "kept_by_source": {"antigravity": 10}, "kept_chars": 200, "kept_han": 150, "sessions": 2,
            }))
            (root / "data/cases/summary.json").write_text(json.dumps({
                "dev": {"cases": 10, "sessions": 1, "by_source": {"antigravity": 10}, "by_kind_k": {"sent-k2": 10}, "avg_target_chars": 8.0},
                "test": {"cases": 5, "sessions": 1, "by_source": {"antigravity": 5}, "by_kind_k": {"sent-k2": 5}, "avg_target_chars": 8.0},
            }))
            # Private files with secret user text that MUST NOT leak
            (root / "data/corpus.jsonl").write_text(json.dumps({
                "id": "m1", "text": "这是一段绝对不能出现在公开报告里的私密原话。另一句超过八个字的私密子句测试",
            }, ensure_ascii=False) + "\n")
            (root / "data/cases/test_word.jsonl").write_text(json.dumps({
                "id": "w1", "prefix": "私密词切", "target": "不能泄露出去的内容",
            }, ensure_ascii=False) + "\n")

            fake_row = {
                "id": "c1", "source": "antigravity", "kind": "sent", "k": 2,
                "pred": "测试", "target": "测试一下", **em.case_metrics("测试", "测试一下"),
                "scores": {"p_first": 0.6, "gm2": 0.6, "gm_all": 0.6, "combined": 0.7},
                "wall_ms": 20.0,
            }
            fake_row2 = {
                "id": "c2", "source": "antigravity", "kind": "sent", "k": 2,
                "pred": "不对", "target": "测试一下", **em.case_metrics("不对", "测试一下"),
                "scores": {"p_first": 0.1, "gm2": 0.1, "gm_all": 0.1, "combined": 0.1},
                "wall_ms": 20.0,
            }
            acc = ei.summarize_v2_accuracy([fake_row, fake_row2], {"start": 0.0, "stop": 0.98, "step": 0.02}, seed=1)
            gates = em.select_operating_points(acc, acc)
            (root / "results/v2_Qwen3-0.6B-Base/summary.json").write_text(json.dumps({
                "model": "Qwen3-0.6B-Base",
                "file": "Qwen3-0.6B-Base.Q4_K_M.gguf",
                "quant": "Q4_K_M",
                "accuracy": {"dev/A0_baseline": acc, "test/A0_baseline": acc, "dev/A3_full_v2": acc, "test/A3_full_v2": acc},
                "gates": {"A0_baseline": gates, "A3_full_v2": gates},
            }, ensure_ascii=False))

            md_path, js_path = erp.write_v2_report(out_dir=root / "docs/eval", stem="2026-12-19-improved", root=root)
            self.assertTrue(md_path.exists() and js_path.exists())

            # Inject leaked corpus sentence -> leak_check MUST abort
            bad_md = root / "docs/eval/bad.md"
            bad_md.write_text("报告里混入了：这是一段绝对不能出现在公开报告里的私密原话")
            with self.assertRaises(SystemExit):
                erp.leak_check([bad_md], root=root)

            # Inject leaked test_word case -> leak_check MUST abort
            bad_word = root / "docs/eval/bad_word.md"
            bad_word.write_text("混入词切用例：私密词切不能泄露")
            with self.assertRaises(SystemExit):
                erp.leak_check([bad_word], root=root)

    def test_peer_interface_signatures_if_present(self):
        tools_dir = Path(__file__).resolve().parent.parent
        if (tools_dir / "retriever.py").exists():
            cls = ei.get_personal_memory_cls()
            for method in ("retrieve", "ngram_bonus", "prefix_memory_candidates", "build_l1_prompt"):
                self.assertTrue(hasattr(cls, method), f"PersonalMemory missing {method}")
            sig = inspect.signature(cls.retrieve)
            self.assertIn("top_k", sig.parameters)
            # Live integration test of real PersonalMemory with evaluate_case
            pm = cls([
                {"id": "m00001", "source": "antigravity", "session": "s0", "ts": "2026-12-01T00:00:00Z", "text": "为什么这样修改逻辑比较好。"},
                {"id": "m00010", "source": "antigravity", "session": "s1", "ts": "2026-12-10T10:00:00Z", "text": "为什么这样改"},
            ])
            dec = MockDecoder(MockServer(), {"heal_tokens": True, "beam_width": 3})
            row = ei.evaluate_case(self.CASE, "A3_full_v2", dec, memory=pm)
            self.assertGreaterEqual(row["l1_n_examples"], 1)
            self.assertGreaterEqual(row["l2_n_extra"], 1)
        if (tools_dir / "decoder.py").exists():
            cls = ei.get_completion_decoder_cls()
            sig = inspect.signature(cls.predict)
            for param in ("prompt", "prefix", "rerank_bonus_fn", "extra_candidates", "cache_prompt"):
                self.assertIn(param, sig.parameters)


if __name__ == "__main__":
    unittest.main()
