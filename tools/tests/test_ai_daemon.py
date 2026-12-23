import json
import math
import stat
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import ai_daemon as ad  # noqa: E402
import chinese_words as cw  # noqa: E402
import pinyin_dict as pd  # noqa: E402


class FakeDecoder:
    def __init__(
        self,
        pred: str = "打开设置页面确认",
        score: float = 0.54,
        delay_sec: float = 0.0,
        step1_probs: list[tuple[str, float]] | None = None,
    ):
        self.pred = pred
        self.score = score
        self.delay_sec = delay_sec
        self.step1_probs = step1_probs or []
        self.stop = ["\n"]
        self.seed = 42
        self.calls: list[dict] = []
        self._lock = threading.Lock()
        self.started_event = threading.Event()
        self.release_event = threading.Event()
        self.release_event.set()

    def _raw_completion(self, payload: dict) -> dict:
        top_probs = [{"token": tok, "prob": prob} for tok, prob in self.step1_probs]
        return {"completion_probabilities": [{"top_probs": top_probs}]}

    @staticmethod
    def _tok_entry_str(entry: dict) -> str | None:
        return entry.get("token")

    def predict(
        self,
        prompt: str,
        prefix: str,
        rerank_bonus_fn=None,
        extra_candidates=None,
        cache_prompt: bool = True,
    ) -> dict:
        with self._lock:
            self.calls.append({
                "prompt": prompt,
                "prefix": prefix,
                "extra_candidates": list(extra_candidates or []),
                "cache_prompt": cache_prompt,
            })
        self.started_event.set()
        if self.delay_sec > 0:
            time.sleep(self.delay_sec)
        self.release_event.wait(timeout=2.0)
        return {
            "pred": self.pred,
            "raw": self.pred,
            "lps": [-0.3, -0.4],
            "healed_chars": 0,
            "n_candidates": 1,
            "scores": {
                "p_first": self.score,
                "gm2": self.score,
                "gm_all": self.score,
                "combined": self.score,
            },
            "wall_ms": 1.0,
        }


class AIDaemonUnitTests(unittest.TestCase):
    def _make_state(self, tmp_dir: Path, decoder: FakeDecoder, threshold: float = 0.28) -> ad.DaemonState:
        hist = tmp_dir / "ai_history.jsonl"
        state = ad.DaemonState(
            model_path=tmp_dir / "Qwen3-1.7B-Base.Q4_K_M.gguf",
            corpus_path=None,
            history_path=hist,
            default_threshold=threshold,
            llama_server=None,
            decoder_factory=lambda _srv, _cfg, _mp: decoder,
            vocab_loader=lambda: {"打开", "设置", "页面", "确认", "现在", "开始", "检查"},
            pinyin_matcher=pd.PinyinMatcher(char_pinyin=pd.FALLBACK_CHAR_PINYIN),
        )
        state.initialize(start_llama=False)
        return state

    def test_resolve_app_info(self):
        self.assertEqual(ad.resolve_app_info("com.tencent.xinWeChat"), ("WeChat", "wechat"))
        self.assertEqual(ad.resolve_app_info("com.todesktop.230313mzl4w4u92"), ("Cursor", "cursor"))
        self.assertEqual(ad.resolve_app_info("com.microsoft.VSCode"), ("VSCode", "vscode"))
        self.assertEqual(ad.resolve_app_info("com.apple.dt.Xcode"), ("Xcode", "xcode"))
        self.assertEqual(ad.resolve_app_info("com.apple.Terminal"), ("Terminal", "terminal"))
        self.assertEqual(ad.resolve_app_info("com.google.Chrome"), ("Chrome", "chrome"))
        self.assertEqual(ad.resolve_app_info("com.apple.Notes"), ("Notes", "notes"))
        self.assertEqual(ad.resolve_app_info("com.apple.mail"), ("Mail", "mail"))

    def test_supersede_both_slots_only_in_same_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = self._make_state(Path(tmp), FakeDecoder())
            state.supersede_pending("Youxiawen", "windows", 20)
            _, source = ad.resolve_app_info("Youxiawen")
            for stale in (state._is_stale, state._is_rerank_stale):
                self.assertTrue(stale(f"{source}:windows", 19))
                self.assertFalse(stale(f"{source}:windows", 20))
                self.assertFalse(stale(f"{source}:other", 19))

    def test_prefetch_and_provisional_keep_secret_guard_across_caret(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = self._make_state(Path(tmp), FakeDecoder())
            probes = []
            state._probe_step1_probs = lambda *a, **kw: probes.append(a) or [("地", 0.85)]
            query = {"req_id": 1, "prefix": "password=Sec", "suffix": "ret123456",
                     "pinyin": "de", "candidates": ["的", "地"]}
            for options in ({"prefetch_only": True}, {"left_only": True}, {}):
                self.assertFalse(state.rerank(query, **options)["changed"])
            self.assertFalse(probes)
            query.update(prefix="他用手把门轻轻", suffix="关上了")
            state.rerank(query, prefetch_only=True)
            count = len(probes)
            self.assertGreater(count, 0)
            self.assertTrue(state.rerank(query, left_only=True)["changed"])
            self.assertTrue(state.rerank(query)["changed"])
            self.assertEqual(len(probes), count)

    def test_default_threshold_is_020(self):
        with tempfile.TemporaryDirectory() as tmp:
            dec = FakeDecoder(pred="打开设置页面确认", score=0.22)
            state = ad.DaemonState(
                model_path=Path(tmp) / "Qwen3-1.7B-Base.Q4_K_M.gguf",
                corpus_path=None,
                history_path=Path(tmp) / "ai_history.jsonl",
                llama_server=None,
                decoder_factory=lambda _srv, _cfg, _mp: dec,
                vocab_loader=lambda: {"打开", "设置", "页面", "确认"},
                pinyin_matcher=pd.PinyinMatcher(char_pinyin=pd.FALLBACK_CHAR_PINYIN),
            )
            state.initialize(start_llama=False)
            self.assertEqual(state.default_threshold, 0.20)
            self.assertEqual(state.health_payload()["threshold"], 0.20)
            res = state.predict({
                "app": "com.openai.codex",
                "session": "thr-default",
                "in_msg": "",
                "prefix": "你",
                "req_id": 1,
            })
            self.assertTrue(res["show"])

    def test_health_and_predict_threshold_and_first_word(self):
        with tempfile.TemporaryDirectory() as tmp:
            dec = FakeDecoder(pred="打开设置页面确认", score=0.54)
            state = self._make_state(Path(tmp), dec, threshold=0.28)

            h = state.health_payload()
            self.assertEqual(h["status"], "ok")
            self.assertTrue(h["ready"])
            self.assertEqual(h["model"], "Qwen3-1.7B-Base")
            self.assertEqual(h["threshold"], 0.28)
            self.assertEqual(h["history_count"], 0)

            # Above default threshold -> show=True with segmented first_word
            r1 = state.predict({
                "app": "com.tencent.xinWeChat",
                "session": "s1",
                "in_msg": "先排查一下",
                "prefix": "然后",
                "threshold": 0.28,
                "req_id": 1,
            })
            self.assertTrue(r1["show"])
            self.assertEqual(r1["text"], "打开设置页面确认")
            self.assertEqual(r1["first_word"], "打开")
            self.assertEqual(r1["score"], 0.54)
            self.assertEqual(r1["req_id"], 1)

            # Override threshold above score -> show=False (served from cache cleanly)
            r2 = state.predict({
                "app": "com.tencent.xinWeChat",
                "session": "s1",
                "in_msg": "先排查一下",
                "prefix": "然后",
                "threshold": 0.70,
                "req_id": 2,
            })
            self.assertFalse(r2["show"])
            self.assertEqual(r2["text"], "")
            self.assertEqual(r2["first_word"], "")
            self.assertEqual(r2["req_id"], 2)
            self.assertEqual(len(dec.calls), 1)  # hit 30s LRU cache

    def test_record_drops_sensitive_and_persists_clean_with_instant_l1(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            dec = FakeDecoder(pred="跑一下单测", score=0.60)
            state = self._make_state(tmp_path, dec)
            hist_path = tmp_path / "ai_history.jsonl"

            secrets = [
                "我的 key 是 sk-abcdefghijklmnop1234567890",
                "联系手机号 13800000000 吧",
                "密码是 123456",
                "内网地址 192.168.1.25 连不上",
                "邮箱 alice@example.com 发我",
                "身份证 99999920000101000X",
            ]
            for s in secrets:
                res = state.record({"app": "com.apple.Terminal", "session": "sec", "text": s})
                self.assertFalse(res["recorded"], msg=f"Should drop secret: {s}")
                self.assertEqual(res["reason"], "sensitive_dropped")
            self.assertFalse(hist_path.exists())
            self.assertEqual(state.health_payload()["history_count"], 0)

            # Clean sentence is persisted with 0600 permissions and immediately visible to next /predict
            clean_sent = "部署完成后记得检查日志有没有异常输出"
            ok = state.record({
                "app": "com.google.antigravity",
                "session": "work-1",
                "text": clean_sent,
                "accepted_tab": True,
            })
            self.assertTrue(ok["recorded"])
            self.assertEqual(ok["history_count"], 1)
            mode = stat.S_IMODE(hist_path.stat().st_mode)
            if sys.platform == "win32":
                self.assertEqual(mode & 0o600, 0o600)  # ACLs are not exposed in st_mode.
            else:
                self.assertEqual(mode, 0o600)
            disk_text = hist_path.read_text(encoding="utf-8")
            self.assertIn(clean_sent, disk_text)
            for s in secrets:
                self.assertNotIn(s, disk_text)

            # Next /predict with matching prefix sees clean_sent in L1 prompt immediately (0s delay!)
            state.predict({
                "app": "com.google.antigravity",
                "session": "work-2",
                "in_msg": "每次",
                "prefix": "部署完成后",
                "threshold": 0.28,
                "req_id": 10,
            })
            self.assertEqual(len(dec.calls), 1)
            self.assertIn(clean_sent, dec.calls[0]["prompt"])

    def test_stale_req_id_skipped_under_gpu_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            dec = FakeDecoder(pred="继续排查", score=0.65)
            dec.release_event.clear()
            state = self._make_state(Path(tmp), dec)

            results: dict[int, dict] = {}

            def run_req(rid: int, pfx: str):
                results[rid] = state.predict({
                    "app": "com.apple.Terminal",
                    "session": "s-stale",
                    "in_msg": "",
                    "prefix": pfx,
                    "req_id": rid,
                })

            t1 = threading.Thread(target=run_req, args=(1, "先看"))
            t1.start()
            self.assertTrue(dec.started_event.wait(timeout=2.0))

            # Queue req 2 (will be superseded) and req 3 (latest) while req 1 holds the GPU lock
            t2 = threading.Thread(target=run_req, args=(2, "先看看"))
            t2.start()
            time.sleep(0.03)
            t3 = threading.Thread(target=run_req, args=(3, "先看看日"))
            t3.start()
            time.sleep(0.03)

            dec.release_event.set()
            t1.join(timeout=2.0)
            t2.join(timeout=2.0)
            t3.join(timeout=2.0)

            self.assertTrue(results[1].get("stale"))
            self.assertFalse(results[1]["show"])
            self.assertTrue(results[2].get("stale"))
            self.assertFalse(results[2]["show"])
            self.assertTrue(results[3]["show"])
            self.assertEqual(results[3]["text"], "继续排查")
            # Verify epoch-ms req_id in one session does NOT poison a smaller req_id in another session!
            r_other = state.predict({
                "app": "com.apple.Notes",
                "session": "other-session",
                "in_msg": "",
                "prefix": "今天",
                "req_id": 1,
            })
            self.assertFalse(r_other.get("stale"))
            self.assertTrue(r_other["show"])

            # Verify high req_id in session A leaves session B unaffected
            state.predict({"app": "com.apple.Terminal", "session": "s-epoch", "in_msg": "", "prefix": "先", "req_id": 1_766_155_000_000})
            r_b = state.predict({"app": "com.apple.Terminal", "session": "s-curl", "in_msg": "", "prefix": "再", "req_id": 1})
            self.assertFalse(r_b.get("stale"))
            self.assertTrue(r_b["show"])

            # Only req 1 and req 3 in s-stale + r_other + s-epoch + s-curl reached decoder
            self.assertEqual(len(dec.calls), 5)

    def test_suppressed_composition_cannot_mask_post_commit_prediction(self):
        for primed in (False, True):
            with self.subTest(primed=primed), tempfile.TemporaryDirectory() as tmp:
                decoder = FakeDecoder(pred="北京", score=0.35, step1_probs=[("是什么", 0.074), ("是", 0.01)])
                state = self._make_state(Path(tmp), decoder, threshold=0.20)
                state._pinyin = pd.PinyinMatcher({"是": ("shi",), "什": ("shen",), "么": ("me",)})
                common = dict(app="Youxiawen", session="windows")
                prefix = "中华人民共和国的首都"
                if primed:
                    first = state.predict(dict(common, prefix=prefix + "是", req_id=1))
                    self.assertEqual(first["text"], "北京")
                decoder.pred, decoder.score = "弱续写", 0.08
                composing = dict(pinyin="shi", preview="是", candidates=["是", "时"])
                preview = state.predict(dict(common, prefix=prefix, composing=composing, req_id=2))
                self.assertFalse(preview["show"])
                self.assertEqual(decoder.calls[-1]["prefix"], prefix + "是什么")
                decoder.pred, decoder.score = "北京", 0.35
                result = state.predict(dict(common, prefix=prefix + "是", req_id=3))
                self.assertEqual((result["show"], result["text"]), (True, "北京"))
                self.assertEqual(len(decoder.calls), 2)

    def test_warming_requires_visible_composition_and_confident_tail(self):
        # A confident head can lift a weak tail above the display threshold.
        # A weak head can also hide a suggestion with a plausible tail.
        for head, tail, visible in [(0.90, 0.18, True), (0.03, 0.22, False)]:
            with self.subTest(head=head, tail=tail), tempfile.TemporaryDirectory() as tmp:
                decoder = FakeDecoder(pred="别处", score=tail, step1_probs=[("是", head)])
                state = self._make_state(Path(tmp), decoder, threshold=0.20)
                state._pinyin = pd.PinyinMatcher({"是": ("shi",)})
                common = dict(app="Youxiawen", session="windows")
                prefix = "中华人民共和国的首都"
                composing = dict(pinyin="shi", preview="是", candidates=["是", "时"])
                preview = state.predict(dict(common, prefix=prefix, composing=composing, req_id=1))
                self.assertEqual(preview["show"], visible)
                self.assertEqual(decoder.calls[0]["prefix"], prefix + "是")
                decoder.pred, decoder.score = "北京", 0.35
                result = state.predict(dict(common, prefix=prefix + "是", req_id=2))
                self.assertEqual((result["show"], result["text"]), (True, "北京"))
                self.assertEqual(len(decoder.calls), 2)

    def test_composing_prediction_history_and_speculative_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            dec = FakeDecoder(
                pred="开始检查一下",
                score=0.68,
                step1_probs=[("现在", 0.55), ("先", 0.20), ("明天", 0.15)],
            )
            state = self._make_state(Path(tmp), dec, threshold=0.28)

            # 1. Full pinyin "xianzai" with empty prefix, multi-turn history, and 600-char in_msg support
            hist_msg = "刚才把备份目录整理好了"
            r1 = state.predict({
                "app": "com.google.antigravity",
                "session": "comp-1",
                "history": [hist_msg],
                "in_msg": "A" * 10 + "，" + "先确认一下，",
                "prefix": "",
                "composing": {"pinyin": "xianzai", "preview": "现在", "candidates": ["现在", "先在"]},
                "threshold": 0.28,
                "req_id": 10,
            })
            self.assertTrue(r1["show"])
            self.assertTrue(r1["replace_composing"])
            self.assertEqual(r1["matched_head"], "现在")
            self.assertEqual(r1["text"], "现在开始检查一下")
            self.assertEqual(r1["first_word"], "现在")
            self.assertIn(hist_msg, dec.calls[0]["prompt"])
            self.assertEqual(len(dec.calls), 1)

            # 2. Speculative prefetch cache hit: post-commit `/predict` for prefix="现在" returns instantly
            #    WITHOUT invoking decoder again!
            r_cached = state.predict({
                "app": "com.google.antigravity",
                "session": "comp-1",
                "history": [hist_msg],
                "in_msg": "A" * 10 + "，" + "先确认一下，",
                "prefix": "现在",
                "threshold": 0.28,
                "req_id": 11,
            })
            self.assertTrue(r_cached["show"])
            self.assertEqual(r_cached["text"], "开始检查一下")
            self.assertEqual(len(dec.calls), 1)  # served strictly from speculative cache!

            # 3. Initials abbreviation "brz" -> resolves "把日志" from step-1 model probs
            dec2 = FakeDecoder(
                pred="发我看看",
                score=0.62,
                step1_probs=[("把日志", 0.45), ("你们", 0.30)],
            )
            state2 = self._make_state(Path(tmp), dec2, threshold=0.28)
            r_abbr = state2.predict({
                "app": "com.apple.Terminal",
                "session": "comp-2",
                "in_msg": "报错了，",
                "prefix": "",
                "composing": {"pinyin": "brz", "preview": "不认识", "candidates": ["不认识"]},
                "threshold": 0.28,
                "req_id": 20,
            })
            self.assertTrue(r_abbr["show"])
            self.assertEqual(r_abbr["matched_head"], "把日志")
            self.assertEqual(r_abbr["text"], "把日志发我看看")
            self.assertEqual(r_abbr["first_word"], "把日志")

            # 4. Partial trailing syllable "bal" with Rime preview "把"
            dec3 = FakeDecoder(
                pred="存一下",
                score=0.60,
                step1_probs=[("把路", 0.35), ("把", 0.25)],
            )
            state3 = self._make_state(Path(tmp), dec3, threshold=0.28)
            r_part = state3.predict({
                "app": "com.apple.Notes",
                "session": "comp-3",
                "in_msg": "记得",
                "prefix": "",
                "composing": {"pinyin": "bal", "preview": "把", "candidates": ["把", "吧"]},
                "threshold": 0.28,
                "req_id": 30,
            })
            self.assertTrue(r_part["show"])
            self.assertTrue(r_part["replace_composing"])
            self.assertEqual(r_part["text"], "把路存一下")

    def test_single_composing_character_completes_word_without_caching_weak_tail(self):
        def completion(payload):
            if payload["n_predict"] == 1:
                token, prob = ("开", .92) if payload["prompt"].endswith("打") else ("打", .83)
                return {"completion_probabilities": [{"top_probs": [{"token": token, "prob": prob}]}]}
            tail = [("文件", .12)]
            if payload["prompt"].endswith("打"):
                tail.insert(0, ("开", .92))
            return {"content": "".join(t for t, _ in tail), "completion_probabilities": [
                {"token": token, "logprob": math.log(p)} for token, p in tail
            ]}

        server = mock.Mock(proc=None, model_path=None, cfg={}, completion=mock.Mock(side_effect=completion))
        with tempfile.TemporaryDirectory() as tmp:
            state = ad.DaemonState(
                model_path=Path(tmp) / "unused.gguf", corpus_path=None, history_path=None,
                llama_server=server, decoder_cfg={"heal_tokens": False}, vocab_loader=lambda: cw.FALLBACK_VOCAB,
                pinyin_matcher=pd.PinyinMatcher(char_pinyin={"打": ("da",)}),
            )
            state.initialize(start_llama=False)
            query = dict(app="test", session="compose", threshold=.20)
            plain = state.predict(dict(query, prefix="请先", session="plain", req_id=1))
            self.assertEqual((plain["show"], plain["text"]), (True, "打开"))
            first = state.predict(dict(query, prefix="请先", req_id=1,
                                       composing={"pinyin": "da", "preview": "打", "candidates": ["打"]}))
            self.assertEqual((first["show"], first["text"], first["matched_head"]), (True, "打开", "打"))
            requests = server.completion.call_count
            warm = state.predict(dict(query, prefix="请先打", req_id=2))
            self.assertEqual((warm["show"], warm["text"]), (True, "开"))
            self.assertEqual(server.completion.call_count, requests)
            state.predict(dict(query, prefix="请先打开", req_id=3))
            self.assertGreater(server.completion.call_count, requests)

    def test_two_tabs_retrieve_the_next_phrase_from_the_new_context(self):
        # The first message has no second phrase. Only a fresh retrieval
        # after the first acceptance can find the two supporting examples.
        weak = {"completion_probabilities": [{"top_probs": [{"token": "其他", "prob": .01}]}]}
        server = mock.Mock(proc=None, model_path=None, cfg={}, completion=mock.Mock(return_value=weak))
        state = ad.DaemonState(
            model_path=Path("unused.gguf"), corpus_path=None, history_path=None,
            llama_server=server, decoder_cfg={"heal_tokens": False}, vocab_loader=lambda: cw.FALLBACK_VOCAB,
            pinyin_matcher=mock.Mock(),
        )
        state.initialize(start_llama=False)
        ctx = dict(app="test", session="two-tabs")
        for text in ("记得仔细检查一下单元测试", "让同事再检查一下单元测试", "请先帮我检查一下"):
            self.assertTrue(state.record(dict(ctx, text=text))["recorded"])
        prefix = "请先帮我"
        for req_id, expected in enumerate(("检查一下", "单元测试", ""), start=1):
            result = state.predict(dict(ctx, prefix=prefix, req_id=req_id, history=[], threshold=.20))
            self.assertEqual((result["show"], result["text"]), (bool(expected), expected))
            prefix += result["text"]
        self.assertEqual(prefix, "请先帮我检查一下单元测试")

    def test_two_shared_characters_do_not_justify_an_unrelated_weak_tail(self):
        with tempfile.TemporaryDirectory() as tmp:
            dec = FakeDecoder(pred="提交更改", score=.08, step1_probs=[("现在", .80)])
            state = self._make_state(Path(tmp), dec, threshold=.20)
            query = dict(app="test", session="shared", prefix="我们",
                         composing={"pinyin": "xianzai", "preview": "现在", "candidates": ["现在"]})
            with mock.patch.object(state._memory, "prefix_memory_candidates", return_value=[("提交申请", .60)]):
                self.assertFalse(state.predict(dict(query, req_id=1))["show"])
                dec.pred = "提交"
                self.assertEqual(state.predict(dict(query, req_id=2))["text"], "现在提交")

    def test_superseded_decodes_cannot_populate_the_next_phrase_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            for composing in (None, {"pinyin": "xianzai", "preview": "现在", "candidates": ["现在"]}):
                with self.subTest(composing=composing):
                    dec = FakeDecoder(pred="检查设置", step1_probs=[("现在", .80)])
                    state = self._make_state(Path(tmp), dec)
                    query = dict(app="test", session="late", prefix="我们")
                    original = dec.predict

                    def superseded(*args, **kwargs):
                        state.supersede_pending("test", "late", 2)
                        return original(*args, **kwargs)

                    with mock.patch.object(dec, "predict", side_effect=superseded):
                        stale = state.predict(dict(query, req_id=1, composing=composing))
                    self.assertTrue(stale["stale"])
                    dec.pred = "核对版本"
                    updated = state.predict(dict(query, req_id=3, prefix="我们现在" if composing else "我们"))
                    self.assertEqual(updated["text"], "核对版本")
                    self.assertEqual(len(dec.calls), 2)

    def test_superseded_cache_hit_is_not_returned(self):
        with tempfile.TemporaryDirectory() as tmp:
            dec = FakeDecoder(pred="检查设置")
            state = self._make_state(Path(tmp), dec)
            query = dict(app="test", session="late-cache", prefix="我们")
            self.assertTrue(state.predict(dict(query, req_id=1))["show"])
            state.supersede_pending("test", "late-cache", 3)
            old = state.predict(dict(query, req_id=2))
            self.assertTrue(old["stale"])
            self.assertEqual((old["show"], old["text"]), (False, ""))
            self.assertEqual(state.predict(dict(query, req_id=4))["text"], "检查设置")
            self.assertEqual(len(dec.calls), 1)

    def test_composing_is_superseded_while_preparing_cache_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            dec = FakeDecoder(pred="检查设置", step1_probs=[("现在", .80)])
            state = self._make_state(Path(tmp), dec)
            ctx = dict(app="test", session="late-warm")
            make_key = state._cache_key

            def supersede(*args, **kwargs):
                if dec.calls:  # Skip the step-1 key prepared before the rollout.
                    state.supersede_pending("test", "late-warm", 2)
                return make_key(*args, **kwargs)

            with mock.patch.object(state, "_cache_key", side_effect=supersede):
                old = state.predict(dict(ctx, req_id=1, prefix="我们", composing={
                    "pinyin": "xianzai", "preview": "现在", "candidates": ["现在"],
                }))
            self.assertTrue(old["stale"])
            dec.pred = "核对版本"
            self.assertEqual(state.predict(dict(ctx, req_id=3, prefix="我们现在"))["text"], "核对版本")
            self.assertEqual(len(dec.calls), 2)

    def test_bare_list_marker_suppressed_and_no_l1_contamination(self):
        with tempfile.TemporaryDirectory() as tmp:
            corpus_path = Path(tmp) / "seed.jsonl"
            corpus_path.write_text(
                json.dumps(
                    {
                        "id": "m-garden",
                        "source": "codex",
                        "session": "s-old",
                        "ts": "2026-12-01T00:00:00Z",
                        "text": "4. 花园，使用gardenClock记录温室的温度和湿度，傍晚再核对一次",
                    },
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )
            dec = FakeDecoder(pred="园，使用gardenClock", score=0.90)
            state = ad.DaemonState(
                model_path=Path(tmp) / "Qwen3-1.7B-Base.Q4_K_M.gguf",
                corpus_path=corpus_path,
                history_path=Path(tmp) / "ai_history.jsonl",
                default_threshold=0.28,
                llama_server=None,
                decoder_factory=lambda _srv, _cfg, _mp: dec,
                vocab_loader=lambda: {"花园", "温室"},
                pinyin_matcher=pd.PinyinMatcher(char_pinyin=pd.FALLBACK_CHAR_PINYIN),
            )
            state.initialize(start_llama=False)
            for pfx in ("4. ", "1. ", "- ", "12) "):
                res = state.predict({
                    "app": "com.google.antigravity",
                    "session": "list-test",
                    "in_msg": "1. 布置展厅\n2. 确认音响\n3. 整理画册\n",
                    "prefix": pfx,
                    "threshold": 0.0,
                    "req_id": 1,
                })
                self.assertFalse(res["show"], msg=f"Should suppress bare list marker {pfx!r}")
                self.assertEqual(res["text"], "")
                self.assertEqual(res["score"], 0.0)
            # LLM decoder must NEVER have been invoked for bare list markers
            self.assertEqual(len(dec.calls), 0)

    def test_idle_auto_unload_and_auto_model_selection(self):
        with tempfile.TemporaryDirectory() as tmp:
            class FakeProc:
                def __init__(self):
                    self.running = True
                def poll(self):
                    return None if self.running else 0

            class FakeLlama:
                def __init__(self):
                    self.proc = FakeProc()
                    self.stop_calls = 0
                    self.start_calls = 0
                def is_running(self):
                    return self.proc.running
                def stop(self):
                    self.proc.running = False
                    self.stop_calls += 1
                def start(self, wait_timeout=120.0):
                    self.proc.running = True
                    self.start_calls += 1

            fake_llama = FakeLlama()
            dec = FakeDecoder(pred="打开设置页面确认", score=0.60)
            state = ad.DaemonState(
                model_path=Path(tmp) / "Qwen3-1.7B-Base.Q4_K_M.gguf",
                corpus_path=None,
                history_path=Path(tmp) / "ai_history.jsonl",
                llama_server=fake_llama,
                decoder_factory=lambda _srv, _cfg, _mp: dec,
                vocab_loader=lambda: {"打开", "设置", "页面", "确认"},
                pinyin_matcher=pd.PinyinMatcher(char_pinyin=pd.FALLBACK_CHAR_PINYIN),
                idle_unload_sec=10.0,
            )
            state.initialize(start_llama=False)
            self.assertFalse(state.maybe_idle_unload())
            state._last_activity -= 20.0
            self.assertTrue(state.maybe_idle_unload())
            self.assertEqual(fake_llama.stop_calls, 1)
            self.assertFalse(state.is_ready())
            # Health reports sleeping=True
            h = state.health_payload()
            self.assertTrue(h["sleeping"])
            self.assertFalse(h["ready"])
            # Identifier match still returns immediately even while sleeping!
            r_id = state.predict({
                "app": "com.google.antigravity",
                "session": "sleep-id",
                "in_msg": "检查 SquirrelInputController",
                "prefix": "打开 Squ",
                "req_id": 1,
            })
            self.assertTrue(r_id["show"])
            self.assertEqual(r_id["source"], "identifier")
            # Auto model path always returns a Path
            self.assertIsInstance(ad.select_auto_model_path(), Path)

    def test_http_endpoints_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            dec = FakeDecoder(pred="直接运行测试", score=0.72)
            state = self._make_state(Path(tmp), dec)
            srv = ThreadingHTTPServer(("127.0.0.1", 0), ad.make_handler(state))
            port = srv.server_address[1]
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as r:
                    h = json.loads(r.read())
                self.assertTrue(h["ready"])

                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/predict",
                    data=json.dumps({
                        "app": "com.todesktop.230313mzl4w4u92",
                        "session": "http-1",
                        "in_msg": "修完之后",
                        "prefix": "帮我",
                        "threshold": 0.28,
                        "req_id": 42,
                    }).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                )
                with urllib.request.urlopen(req, timeout=2) as r:
                    p = json.loads(r.read())
                self.assertTrue(p["show"])
                self.assertEqual(p["req_id"], 42)
                self.assertEqual(p["text"], "直接运行测试")

                rec_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/record",
                    data=json.dumps({
                        "app": "com.todesktop.230313mzl4w4u92",
                        "session": "http-1",
                        "text": "token=sk-1234567890abcdefghijklmnop",
                    }).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                )
                with urllib.request.urlopen(rec_req, timeout=2) as r:
                    rec_resp = json.loads(r.read())
                self.assertFalse(rec_resp["recorded"])
            finally:
                srv.shutdown()
                srv.server_close()


if __name__ == "__main__":
    unittest.main()
