import json
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import ai_daemon as ad  # noqa: E402
import pinyin_dict as pd  # noqa: E402


class FakeVocab:
    def __init__(self, tokens: list[str]):
        self.id_to_str = {i: t for i, t in enumerate(tokens)}
        self.bytes_to_ids = {t.encode("utf-8"): [i] for i, t in enumerate(tokens)}


class RerankMockDecoder:
    def __init__(
        self,
        prompt_suffix_probs: list[tuple[str, list[tuple[str, float]]]],
        vocab_tokens: list[str] | None = None,
    ):
        self.prompt_suffix_probs = prompt_suffix_probs
        self.vocab = FakeVocab(vocab_tokens or [])
        self.stop = ["\n"]
        self.seed = 42
        self.probe_calls: list[str] = []
        self.predict_calls: list[str] = []
        self._lock = threading.Lock()

    def _raw_completion(self, payload: dict) -> dict:
        prompt = payload["prompt"]
        with self._lock:
            self.probe_calls.append(prompt)
        best: list[tuple[str, float]] = []
        best_len = -1
        for suf, probs in self.prompt_suffix_probs:
            if prompt.endswith(suf) and len(suf) > best_len:
                best = probs
                best_len = len(suf)
        return {
            "completion_probabilities": [
                {"top_probs": [{"token": tok, "prob": p} for tok, p in best]}
            ]
        }

    @staticmethod
    def _tok_entry_str(entry: dict) -> str | None:
        return entry.get("token")

    def predict(self, prompt: str, prefix: str, **kwargs) -> dict:
        with self._lock:
            self.predict_calls.append(prompt)
        return {
            "pred": "打出来",
            "raw": "打出来",
            "lps": [-0.2],
            "healed_chars": 0,
            "n_candidates": 1,
            "scores": {"p_first": 0.8, "gm2": 0.8, "gm_all": 0.8, "combined": 0.8},
            "wall_ms": 1.0,
        }


class RerankTests(unittest.TestCase):
    def _make_state(
        self,
        tmp_dir: Path,
        dec: RerankMockDecoder,
        corpus_rows: list[dict] | None = None,
    ) -> ad.DaemonState:
        corpus_path = None
        if corpus_rows is not None:
            corpus_path = tmp_dir / "corpus.jsonl"
            corpus_path.write_text(
                "\n".join(json.dumps(r, ensure_ascii=False) for r in corpus_rows) + "\n",
                encoding="utf-8",
            )
        state = ad.DaemonState(
            model_path=tmp_dir / "Qwen3-1.7B-Base.Q4_K_M.gguf",
            corpus_path=corpus_path,
            history_path=tmp_dir / "ai_history.jsonl",
            llama_server=None,
            decoder_factory=lambda _srv, _cfg, _mp: dec,
            vocab_loader=lambda: {"对战", "堆栈", "实时", "事实", "试试", "把", "栈"},
            pinyin_matcher=pd.PinyinMatcher(char_pinyin=pd.FALLBACK_CHAR_PINYIN),
        )
        state.initialize(start_llama=False)
        return state

    def test_zero_context_and_same_length_guardrails(self):
        with tempfile.TemporaryDirectory() as tmp:
            dec = RerankMockDecoder(
                prompt_suffix_probs=[("", [("实时", 0.90), ("事实", 0.01)])]
            )
            state = self._make_state(Path(tmp), dec)

            # Empty context -> MUST return changed=False without probing LLM
            r_empty = state.rerank({
                "app": "com.google.antigravity",
                "session": "s-zero",
                "history": [],
                "in_msg": "",
                "prefix": "",
                "pinyin": "shishi",
                "candidates": ["事实", "试试", "实时"],
                "req_id": 1,
            })
            self.assertFalse(r_empty["changed"])
            self.assertEqual(r_empty["order"], [0, 1, 2])
            self.assertEqual(r_empty["candidates"], ["事实", "试试", "实时"])
            self.assertEqual(len(dec.probe_calls), 0)

            # Bare list marker only -> also zero context -> changed=False
            r_list = state.rerank({
                "app": "com.google.antigravity",
                "session": "s-zero",
                "history": [],
                "in_msg": "1. ",
                "prefix": "4. ",
                "pinyin": "shishi",
                "candidates": ["事实", "试试", "实时"],
                "req_id": 2,
            })
            self.assertFalse(r_list["changed"])
            self.assertEqual(len(dec.probe_calls), 0)

            # Shorter/non-Han candidates stay fixed in their slots
            r_len = state.rerank({
                "app": "com.google.antigravity",
                "session": "s-len",
                "history": [],
                "in_msg": "",
                "prefix": "需要低延迟的",
                "pinyin": "shishi",
                "candidates": ["事实", "时", "AI", "实时"],
                "req_id": 3,
            })
            self.assertTrue(r_len["changed"])
            self.assertEqual(r_len["order"], [3, 1, 2, 0])
            self.assertEqual(r_len["candidates"], ["实时", "时", "AI", "事实"])

    def test_direct_and_multi_token_and_split_heal_scoring(self):
        with tempfile.TemporaryDirectory() as tmp:
            dec = RerankMockDecoder(
                prompt_suffix_probs=[
                    # Direct single-token win: 堆栈 beats 对战
                    ("报错", [("堆栈", 0.35), ("对战", 0.002)]),
                    # Multi-token word: 阈 + 值
                    ("调整一下", [("阈", 0.12), ("预", 0.01)]),
                    ("调整一下阈", [("值", 0.80)]),
                    # Cross-boundary 1-char token healing: 报错堆 -> back up 堆 -> 堆栈
                    ("报错", [("堆栈", 0.45), ("堆站", 0.001), ("堆", 0.05)]),
                    ("报错堆", [("站", 0.01), ("战", 0.01), ("栈", 0.002)]),
                ],
                vocab_tokens=["堆栈", "堆", "栈", "站", "战", "阈值", "阈", "值"],
            )
            state = self._make_state(Path(tmp), dec)

            # 1. Direct
            r_dir = state.rerank({
                "app": "com.google.antigravity",
                "session": "s1",
                "in_msg": "",
                "prefix": "先看看报错",
                "pinyin": "duizhan",
                "candidates": ["对战", "对站", "堆栈", "队战", "对"],
                "req_id": 1,
            })
            self.assertTrue(r_dir["changed"])
            self.assertEqual(r_dir["order"][0], 2)
            self.assertEqual(r_dir["order"][4], 4)  # shorter "对" stays fixed!
            self.assertEqual(r_dir["candidates"][0], "堆栈")

            # 2. Multi-token (阈 + 值)
            r_mt = state.rerank({
                "app": "com.google.antigravity",
                "session": "s2",
                "in_msg": "",
                "prefix": "调整一下",
                "pinyin": "yuzhi",
                "candidates": ["预知", "阈值", "玉石"],
                "req_id": 2,
            })
            self.assertTrue(r_mt["changed"])
            self.assertEqual(r_mt["candidates"][0], "阈值")

            # 3. Split-char token healing (报错堆 + 栈)
            r_heal = state.rerank({
                "app": "com.google.antigravity",
                "session": "s3",
                "in_msg": "",
                "prefix": "读取报错堆",
                "pinyin": "zhan",
                "candidates": ["站", "战", "占", "栈"],
                "req_id": 3,
            })
            self.assertTrue(r_heal["changed"])
            self.assertEqual(r_heal["candidates"][0], "栈")

    def test_step1_cache_reuse_and_independent_staleness(self):
        with tempfile.TemporaryDirectory() as tmp:
            dec = RerankMockDecoder(
                prompt_suffix_probs=[("低延迟的", [("实时", 0.40), ("事实", 0.01)])]
            )
            state = self._make_state(Path(tmp), dec)

            # High /predict req_id must NOT stale /rerank req_id=1!
            state.predict({
                "app": "com.google.antigravity",
                "session": "iso",
                "in_msg": "",
                "prefix": "低延迟的",
                "req_id": 1_766_999_999_999,
            })
            self.assertEqual(len(dec.probe_calls), 0)

            r1 = state.rerank({
                "app": "com.google.antigravity",
                "session": "iso",
                "in_msg": "",
                "prefix": "低延迟的",
                "pinyin": "sh",
                "candidates": ["事实", "实时", "试试"],
                "req_id": 1,
            })
            self.assertTrue(r1["changed"])
            self.assertFalse(r1.get("stale", False))
            self.assertEqual(len(dec.probe_calls), 1)

            # Next keystroke with identical context hits _step1_cache (0 extra probes!)
            r2 = state.rerank({
                "app": "com.google.antigravity",
                "session": "iso",
                "in_msg": "",
                "prefix": "低延迟的",
                "pinyin": "shishi",
                "candidates": ["事实", "试试", "实时"],
                "req_id": 2,
            })
            self.assertTrue(r2["changed"])
            self.assertEqual(r2["candidates"][0], "实时")
            self.assertEqual(len(dec.probe_calls), 1)

            # Same-session /predict composing uses the shared _step1_cache for repeated composing calls
            state.predict({
                "app": "com.google.antigravity",
                "session": "iso",
                "in_msg": "",
                "prefix": "低延迟的",
                "composing": {"pinyin": "shishi", "preview": "事实", "candidates": ["事实", "实时"]},
                "req_id": 1_766_999_999_999 + 1,
            })
            self.assertEqual(len(dec.probe_calls), 2)
            state.predict({
                "app": "com.google.antigravity",
                "session": "iso",
                "in_msg": "",
                "prefix": "低延迟的",
                "composing": {"pinyin": "shish", "preview": "事实", "candidates": ["事实", "实时"]},
                "req_id": 1_766_999_999_999 + 2,
            })
            self.assertEqual(len(dec.probe_calls), 2)

    def test_personal_l1_l2_memory_promotion(self):
        with tempfile.TemporaryDirectory() as tmp:
            corpus = [
                {
                    "id": "m-1",
                    "source": "codex",
                    "session": "prev",
                    "ts": "2026-12-01T00:00:00Z",
                    "text": "我们正在优化幽灵面板的渲染性能，避免闪烁问题。",
                },
                {
                    "id": "m-2",
                    "source": "codex",
                    "session": "prev2",
                    "ts": "2026-12-02T00:00:00Z",
                    "text": "每次打开幽灵面板都需要保持非激活状态。",
                },
            ]
            # LLM gives flat low probability; L1/L2 personal memory should still promote 幽灵面板
            dec = RerankMockDecoder(
                prompt_suffix_probs=[("优化", [("幽灵面板", 0.01), ("幽灵棉板", 0.01)])]
            )
            state = self._make_state(Path(tmp), dec, corpus_rows=corpus)
            r = state.rerank({
                "app": "com.openai.codex",
                "session": "cur",
                "in_msg": "继续",
                "prefix": "优化",
                "pinyin": "youlingmianban",
                "candidates": ["幽灵棉板", "幽灵面板"],
                "req_id": 1,
            })
            self.assertTrue(r["changed"])
            self.assertEqual(r["candidates"][0], "幽灵面板")

    def test_http_rerank_endpoint(self):
        with tempfile.TemporaryDirectory() as tmp:
            dec = RerankMockDecoder(
                prompt_suffix_probs=[("报错", [("堆栈", 0.42), ("对战", 0.005)])]
            )
            state = self._make_state(Path(tmp), dec)
            srv = ThreadingHTTPServer(("127.0.0.1", 0), ad.make_handler(state))
            port = srv.server_address[1]
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/rerank",
                    data=json.dumps({
                        "app": "com.google.antigravity",
                        "session": "http-rr",
                        "history": [],
                        "in_msg": "",
                        "prefix": "看看报错",
                        "pinyin": "duizhan",
                        "candidates": ["对战", "堆栈", "对"],
                        "req_id": 7,
                    }).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                )
                with urllib.request.urlopen(req, timeout=2) as r:
                    d = json.loads(r.read())
                self.assertTrue(d["changed"])
                self.assertEqual(d["order"], [1, 0, 2])
                self.assertEqual(d["candidates"], ["堆栈", "对战", "对"])
                self.assertEqual(d["req_id"], 7)
            finally:
                srv.shutdown()
                srv.server_close()


if __name__ == "__main__":
    unittest.main()
