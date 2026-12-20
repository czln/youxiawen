import json
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import eval_run as er  # noqa: E402
import retriever as rt  # noqa: E402
from retriever import PersonalMemory  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent.parent


class CausalityAndLeakageTest(unittest.TestCase):
    def test_future_and_equal_timestamps_never_leak(self):
        corpus = [
            {
                "id": "m_past",
                "source": "antigravity",
                "session": "s1",
                "ts": "2026-12-10T09:00:00Z",
                "text": "先检查一下基础配置。",
            },
            {
                "id": "m_equal_z",
                "source": "antigravity",
                "session": "s2",
                "ts": "2026-12-10T10:00:00Z",
                "text": "帮我跑一下未来专属回归套件。",
            },
            {
                "id": "m_equal_offset",
                "source": "codex",
                "session": "s3",
                "ts": "2026-12-10T18:00:00+08:00",  # exact same UTC instant as 10:00:00Z
                "text": "帮我跑一下时区等价泄露短语。",
            },
            {
                "id": "m_future_1ns",
                "source": "antigravity",
                "session": "s4",
                "ts": "2026-12-10T10:00:00.000000001Z",
                "text": "帮我跑一下纳秒级未来泄露短语。",
            },
            {
                "id": "m_future_day",
                "source": "antigravity",
                "session": "s5",
                "ts": "2026-12-11T10:00:00Z",
                "text": "帮我跑一下明日全量基准测试。",
            },
        ]
        pm = PersonalMemory(corpus)
        case = {
            "id": "c1",
            "msg_id": "m_curr",
            "source": "antigravity",
            "app": "Antigravity",
            "session": "s_curr",
            "ts": "2026-12-10T10:00:00+00:00",
            "history": [],
            "in_msg": "",
            "prefix": "帮我跑一下",
            "target": "未来专属回归套件",
        }

        retrieved = pm.retrieve(case, top_k=4, max_chars=320)
        for s in retrieved:
            self.assertNotIn("未来专属", s)
            self.assertNotIn("时区等价", s)
            self.assertNotIn("纳秒级", s)
            self.assertNotIn("明日全量", s)

        cands = pm.prefix_memory_candidates(case, max_cands=5)
        self.assertEqual(cands, [])

        for leaked_cont in (
            "未来专属回归套件",
            "时区等价泄露短语",
            "纳秒级未来泄露短语",
            "明日全量基准测试",
        ):
            # None of the leaked 2/3/4-grams exist in m_past ("先跑一下基础检查"), except possibly "一下" inside prefix
            # Check unique leaked continuation body directly:
            self.assertEqual(pm.ngram_bonus({**case, "prefix": "独特起头"}, leaked_cont), 0.0)

    def test_msg_id_excluded_even_if_backdated(self):
        corpus = [
            {
                "id": "m_self",
                "source": "codex",
                "session": "s1",
                "ts": "2026-01-01T00:00:00Z",  # artificially earlier than case["ts"]
                "text": "自我消息绝不能被检索或计入短语记忆。",
            },
        ]
        pm = PersonalMemory(corpus)
        case = {
            "id": "c_self",
            "msg_id": "m_self",
            "source": "codex",
            "app": "Codex",
            "session": "s1",
            "ts": "2026-06-01T00:00:00Z",
            "history": [],
            "in_msg": "",
            "prefix": "自我消息",
            "target": "绝不能被检索或计入短语记忆",
        }
        self.assertEqual(pm.retrieve(case), [])
        self.assertEqual(pm.prefix_memory_candidates(case), [])
        self.assertEqual(pm.ngram_bonus(case, "绝不能被检索或计入短语记忆"), 0.0)

    def test_bit_for_bit_strict_causal_invariance(self):
        causal_msgs = [
            {
                "id": "m1",
                "source": "antigravity",
                "session": "s1",
                "ts": "2026-12-01T08:00:00Z",
                "text": "先运行单元测试确认没有回归。然后再提交。",
            },
            {
                "id": "m2",
                "source": "codex",
                "session": "s2",
                "ts": "2026-12-02T09:30:00+00:00",
                "text": "检查一下 token_healing 的边界条件处理。",
            },
        ]
        adversarial_extra = [
            {
                "id": "m_self_curr",
                "source": "antigravity",
                "session": "s_curr",
                "ts": "2026-12-01T01:00:00Z",  # backdated self msg_id
                "text": "先运行单元测试并输出详细覆盖率报告。",
            },
            {
                "id": "m_eq",
                "source": "antigravity",
                "session": "s3",
                "ts": "2026-12-03T12:00:00+00:00",  # equal to case ts
                "text": "先运行单元测试并输出详细覆盖率报告。",
            },
            {
                "id": "m_fut",
                "source": "antigravity",
                "session": "s4",
                "ts": "2026-12-04T00:00:00Z",  # future
                "text": "先运行单元测试并输出详细覆盖率报告。",
            },
        ]
        case = {
            "id": "c_inv",
            "msg_id": "m_self_curr",
            "source": "antigravity",
            "app": "Antigravity",
            "session": "s_curr",
            "ts": "2026-12-03T12:00:00Z",
            "history": [],
            "in_msg": "",
            "prefix": "先运行",
            "target": "单元测试并输出详细覆盖率报告",
        }
        pm_clean = PersonalMemory(causal_msgs)
        pm_adv = PersonalMemory(causal_msgs + adversarial_extra)

        self.assertEqual(pm_clean.retrieve(case), pm_adv.retrieve(case))
        self.assertEqual(
            pm_clean.prefix_memory_candidates(case),
            pm_adv.prefix_memory_candidates(case),
        )
        for probe in ("单元测试确认没有回归", "单元测试并输出详细覆盖率报告", "随便写点别的"):
            self.assertEqual(
                pm_clean.ngram_bonus(case, probe),
                pm_adv.ngram_bonus(case, probe),
            )

    def test_history_messages_excluded_from_l1_retrieve(self):
        corpus = [
            {
                "id": "m_cross",
                "source": "antigravity",
                "session": "s_other",
                "ts": "2026-12-01T10:00:00Z",
                "text": "跨会话保留的历史习惯表达。",
            },
            {
                "id": "m_in_hist",
                "source": "antigravity",
                "session": "s_curr",
                "ts": "2026-12-02T10:00:00Z",
                "text": "第一行已在历史里。\n第二行也在当前会话历史里。",
            },
        ]
        pm = PersonalMemory(corpus)
        # make_cases.history_for joins newlines with spaces
        case = {
            "id": "c_hist",
            "msg_id": "m_now",
            "source": "antigravity",
            "app": "Antigravity",
            "session": "s_curr",
            "ts": "2026-12-02T10:05:00Z",
            "history": ["第一行已在历史里。 第二行也在当前会话历史里。"],
            "in_msg": "",
            "prefix": "历史",
            "target": "习惯表达",
        }
        exs = pm.retrieve(case, top_k=4, max_chars=320)
        self.assertEqual(exs, ["跨会话保留的历史习惯表达"])


class PlaceholderAndIndexingTest(unittest.TestCase):
    def test_all_placeholders_excluded_while_clean_siblings_kept(self):
        placeholders = ["<KEY>", "<SECRET>", "<IP>", "<URL>", "<EMAIL>", "<PHONE>", "<ID>", "<CARD>"]
        lines = [f"包含敏感占位符 {ph} 的句子" for ph in placeholders]
        lines.append("完全干净且包含 <iovec> 标识符的技术句子")
        corpus = [
            {
                "id": "m0",
                "source": "codex",
                "session": "s0",
                "ts": "2026-12-01T00:00:00Z",
                "text": "。".join(lines) + "。",
            }
        ]
        pm = PersonalMemory(corpus)
        self.assertEqual(pm.sentence_count, 1)
        self.assertEqual(pm.skipped_placeholder_sentences, len(placeholders))

        case = {
            "id": "c0",
            "msg_id": "m1",
            "source": "codex",
            "app": "Codex",
            "session": "s1",
            "ts": "2026-12-02T00:00:00Z",
            "history": [],
            "in_msg": "测试包含敏感占位符 iovec",
            "prefix": "包含",
            "target": "某种内容",
        }
        exs = pm.retrieve(case)
        self.assertEqual(exs, ["完全干净且包含 <iovec> 标识符的技术句子"])
        for ph in placeholders:
            self.assertEqual(pm.ngram_bonus(case, f"密码是 {ph}"), 0.0)
        cands = pm.prefix_memory_candidates(case)
        for suf, _ in cands:
            for ph in placeholders:
                self.assertNotIn(ph, suf)


class RetrievalScoringAndPromptTest(unittest.TestCase):
    def test_hybrid_scoring_budget_and_dedup(self):
        long_clause = "，".join([f"无关铺垫分句编号{i:02d}" for i in range(15)])
        corpus = [
            {
                "id": "m1",
                "source": "opencode",
                "session": "s1",
                "ts": "2026-12-01T08:00:00Z",
                "text": "帮我检查 CompletionDecoder 的 logprob 校准逻辑。",
            },
            {
                "id": "m2",
                "source": "antigravity",
                "session": "s2",
                "ts": "2026-12-01T09:00:00Z",
                "text": "帮我检查 CompletionDecoder 的 logprob 校准逻辑。",  # exact duplicate
            },
            {
                "id": "m3",
                "source": "antigravity",
                "session": "s3",
                "ts": "2026-12-01T10:00:00Z",
                "text": f"{long_clause}，帮我检查 token_healing 的回退边界处理是否越界。",
            },
        ]
        pm = PersonalMemory(corpus)
        case = {
            "id": "c1",
            "msg_id": "m9",
            "source": "antigravity",
            "app": "Antigravity",
            "session": "s9",
            "ts": "2026-12-02T00:00:00Z",
            "history": ["刚才改完了 CompletionDecoder"],
            "in_msg": "",
            "prefix": "帮我检查",
            "target": "一下单测",
        }
        exs = pm.retrieve(case, top_k=2, max_chars=140)
        self.assertLessEqual(len(exs), 2)
        self.assertLessEqual(sum(len(x) for x in exs), 140)
        self.assertEqual(len(exs), len(set(exs)))
        self.assertEqual(exs[0], "帮我检查 CompletionDecoder 的 logprob 校准逻辑")

    def test_build_l1_prompt_with_and_without_examples(self):
        case = {
            "app": "Codex",
            "source": "codex",
            "history": ["上一条消息"],
            "in_msg": "先这样。",
            "prefix": "然后",
        }
        # Empty examples -> exact match with eval_run.build_prompt(case, "ctx")
        p_empty = PersonalMemory.build_l1_prompt(case, [])
        self.assertEqual(p_empty, er.build_prompt(case, "ctx"))

        # Non-empty examples -> L1 block placed before current session history
        pm = PersonalMemory([])
        p_l1 = pm.build_l1_prompt(case, ["历史原话一", "历史原话二"])
        expected = (
            "以下是我在Codex里发过的相关历史原话：\n"
            "我：历史原话一\n"
            "我：历史原话二\n"
            "以下是当前对话我刚发的消息：\n"
            "我：上一条消息\n"
            "我：先这样。然后"
        )
        self.assertEqual(p_l1, expected)
        self.assertEqual(rt.build_l1_prompt(case, ["历史原话一", "历史原话二"]), expected)
        # Prefix remains cleanly detachable at the end for KV cache reuse
        self.assertTrue(p_l1.endswith(case["prefix"]))


class NgramAndPrefixMemoryTest(unittest.TestCase):
    def setUp(self):
        self.corpus = [
            {
                "id": "m1",
                "source": "antigravity",
                "session": "s1",
                "ts": "2026-12-01T10:00:00Z",
                "text": "请整理展览清单确认每件作品齐全。请整理展览清单并装订。",
            },
            {
                "id": "m2",
                "source": "antigravity",
                "session": "s2",
                "ts": "2026-12-02T10:00:00Z",
                "text": "闭馆之前请整理展览清单确认每件作品齐全，再把画册放回架上。",
            },
        ]
        self.pm = PersonalMemory(self.corpus)
        self.case = {
            "id": "c1",
            "msg_id": "m3",
            "source": "antigravity",
            "app": "Antigravity",
            "session": "s3",
            "ts": "2026-12-03T10:00:00Z",
            "history": [],
            "in_msg": "",
            "prefix": "请整理",
            "target": "展览清单确认每件作品齐全",
        }

    def test_list_marker_stripping_and_no_contamination(self):
        # Strip leading Markdown list markers so '1. ' / '4. ' never recall unrelated list items.
        self.assertEqual(rt.strip_list_marker("1. 花园，测试"), "花园，测试")
        self.assertEqual(rt.strip_list_marker("4. "), "")
        self.assertFalse(rt.has_meaningful_prefix("4. "))
        self.assertFalse(rt.has_meaningful_prefix("- "))
        self.assertTrue(rt.has_meaningful_prefix("1. 花园"))
        list_corpus = [
            {
                "id": "m-list-1",
                "source": "codex",
                "session": "s-old",
                "ts": "2026-12-01T00:00:00Z",
                "text": "4. 花园，使用gardenClock记录温室的温度和湿度，傍晚再核对一次",
            },
            {
                "id": "m-list-2",
                "source": "codex",
                "session": "s-old-2",
                "ts": "2026-12-01T01:00:00Z",
                "text": "2. 风筝，收线后记得检查支架和尾翼",
            },
        ]
        pm_list = PersonalMemory(list_corpus)
        for bare_pfx in ("4. ", "1. ", "- "):
            q_list = {
                "id": "q-list",
                "msg_id": "m-cur",
                "source": "codex",
                "app": "Codex",
                "session": "s-cur",
                "ts": "2026-12-02T00:00:00Z",
                "history": [],
                "in_msg": "1. 布置展厅\n2. 确认音响\n3. 整理画册\n",
                "prefix": bare_pfx,
            }
            self.assertEqual(pm_list.prefix_memory_candidates(q_list), [])
            ex_list = pm_list.retrieve(q_list, top_k=4)
            self.assertFalse(
                any("gardenClock" in ex for ex in ex_list),
                msg=f"Bare marker should not retrieve the garden entry: {ex_list!r}",
            )

        # A numbered phrase still matches the text of another numbered item.
        q_pref = {
            "id": "q-pref",
            "msg_id": "m-cur2",
            "source": "codex",
            "app": "Codex",
            "session": "s-cur2",
            "ts": "2026-12-02T00:00:00Z",
            "history": [],
            "in_msg": "",
            "prefix": "1. 花园",
        }
        c_pref = pm_list.prefix_memory_candidates(q_pref)
        self.assertTrue(any("gardenClock" in suf for suf, _ in c_pref))

    def test_ngram_bonus_bounds_and_ranking(self):
        self.assertEqual(self.pm.ngram_bonus(self.case, ""), 0.0)
        self.assertEqual(self.pm.ngram_bonus(self.case, "   "), 0.0)
        self.assertEqual(self.pm.ngram_bonus(self.case, "。\n"), 0.0)

        s_habit = self.pm.ngram_bonus(self.case, "展览清单确认每件作品齐全")
        s_partial = self.pm.ngram_bonus(self.case, "展览清单复印副本")
        s_unseen = self.pm.ngram_bonus(self.case, "完全陌生的火星词汇组合")

        for sc in (s_habit, s_partial, s_unseen):
            self.assertGreaterEqual(sc, 0.0)
            self.assertLessEqual(sc, 1.0)
        self.assertGreater(s_habit, s_partial)
        self.assertGreater(s_partial, s_unseen)

    def test_prefix_memory_candidates_exact_and_tail3_fallback(self):
        cands = self.pm.prefix_memory_candidates(self.case, max_cands=3)
        self.assertGreaterEqual(len(cands), 2)
        self.assertLessEqual(len(cands), 3)
        for cont, conf in cands:
            self.assertGreaterEqual(len(cont.strip()), 2)
            self.assertLessEqual(len(cont), 20)
            self.assertGreaterEqual(conf, 0.0)
            self.assertLessEqual(conf, 1.0)
        # The most frequent continuation appears twice. The alternative appears once.
        self.assertTrue(cands[0][0].startswith("展览清单确认每件作品齐全"))
        self.assertGreater(cands[0][1], cands[1][1])

        # Test prefix[-3:] fallback when full 5-char prefix was never seen verbatim
        tail3_case = {**self.case, "prefix": "明天请整理"}
        tail3_cands = self.pm.prefix_memory_candidates(tail3_case, max_cands=2)
        self.assertTrue(len(tail3_cands) >= 1)
        self.assertTrue(tail3_cands[0][0].startswith("展览清单"))


class RetrievalPerformanceTest(unittest.TestCase):
    @staticmethod
    def performance_data():
        corpus_path = ROOT / "data/corpus.jsonl"
        dev_path = ROOT / "data/cases/dev.jsonl"
        if corpus_path.is_file() and dev_path.is_file():
            corpus = [json.loads(line) for line in corpus_path.read_text().splitlines() if line.strip()]
            dev = [json.loads(line) for line in dev_path.read_text().splitlines() if line.strip()]
            return corpus, dev

        # Exercise the same case builder and retrieval budget in a clean checkout.
        import make_cases
        subjects = ("天文台", "植物园", "陶艺馆", "露天剧场", "图书馆", "美术馆", "动物园")
        actions = ("检查照明设备", "清点纪念卡片", "更换导览地图", "确认明天的开放时间")
        corpus = [
            {
                "id": f"demo-{i}", "source": "codex", "session": f"visit-{i // 12}",
                "ts": f"2024-05-{1 + i // 24:02d}T{i % 24:02d}:00:00Z",
                "text": f"第{i + 1}站到达{subjects[i % len(subjects)]}，请{actions[i % len(actions)]}。",
            }
            for i in range(240)
        ]
        cfg = json.loads((ROOT / "eval/config.json").read_text())["cases"]
        cases = make_cases.make_cases(corpus, cfg)
        dev, _ = make_cases.split_dev_test(cases, cfg["test_fraction"])
        return corpus, dev

    def test_dev_latency_and_prompt_fallback(self):
        corpus, dev = self.performance_data()
        self.assertGreater(len(dev), 0)

        pm = PersonalMemory(corpus)
        self.assertGreater(pm.sentence_count, 100)

        t0 = time.perf_counter()
        for c in dev:
            exs = pm.retrieve(c, top_k=4, max_chars=320)
            self.assertLessEqual(len(exs), 4)
            self.assertLessEqual(sum(len(x) for x in exs), 320)
            cands = pm.prefix_memory_candidates(c, max_cands=3)
            self.assertLessEqual(len(cands), 3)
            for s, conf in cands:
                self.assertTrue(2 <= len(s) <= 20)
                self.assertTrue(0.0 <= conf <= 1.0)
            b = pm.ngram_bonus(c, c["target"][:8])
            self.assertTrue(0.0 <= b <= 1.0)
            if not exs:
                self.assertEqual(pm.build_l1_prompt(c, exs), er.build_prompt(c, "ctx"))
        per_case_ms = ((time.perf_counter() - t0) * 1000.0) / len(dev)
        # Combined L1 retrieve + L2 prefix_memory_candidates + L2 ngram_bonus must be < 5 ms/case
        self.assertLess(per_case_ms, 5.0, f"Expected < 5.0 ms/case, got {per_case_ms:.3f} ms/case")


if __name__ == "__main__":
    unittest.main()
