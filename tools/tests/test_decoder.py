import math
import struct
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from decoder import CompletionDecoder, VocabIndex  # noqa: E402


class DeterministicMockServer:
    """In-memory mock of llama-server /tokenize and /completion for deterministic unit tests."""

    def __init__(self, vocab: list[str], next_token_dists: dict[str, list[tuple[str, float]]]):
        self.port = 0
        self.cfg = {"seed": 42}
        self.vocab = list(vocab)
        self.str_to_id = {s: i for i, s in enumerate(self.vocab)}
        self.id_to_str = {i: s for i, s in enumerate(self.vocab)}
        # Map prompt_str -> list of (tok_str, raw_prob)
        self.dists = next_token_dists
        self.completion_calls: list[dict] = []

    def tokenize(self, text: str) -> list[dict]:
        """Greedy forward longest-match tokenizer over self.vocab (falls back to 1-char pieces)."""
        tokens: list[dict] = []
        i = 0
        n = len(text)
        while i < n:
            best_s = None
            for k in range(min(6, n - i), 0, -1):
                cand = text[i : i + k]
                if cand in self.str_to_id:
                    best_s = cand
                    break
            if best_s is None:
                best_s = text[i]
            tid = self.str_to_id.get(best_s, -1)
            tokens.append({"id": tid, "piece": best_s})
            i += len(best_s)
        return tokens

    @staticmethod
    def _parse_grammar_prefix(grammar: str | None) -> str | None:
        if not grammar:
            return None
        # Parse root ::= "..." [^\n]*
        start = grammar.find('"')
        if start < 0:
            return None
        out = []
        i = start + 1
        while i < len(grammar):
            ch = grammar[i]
            if ch == "\\" and i + 1 < len(grammar):
                nxt = grammar[i + 1]
                out.append({"n": "\n", "r": "\r", "t": "\t", '"': '"', "\\": "\\"}.get(nxt, nxt))
                i += 2
                continue
            if ch == '"':
                break
            out.append(ch)
            i += 1
        return "".join(out)

    def _step_dist(
        self,
        cur_prompt: str,
        req_prefix: str | None,
        banned_ids: set[int],
    ) -> tuple[list[tuple[int, str, float]], list[tuple[int, str, float]]]:
        """Return (raw_dist, filtered_renorm_dist) as lists of (tid, tok_str, prob)."""
        raw_pairs = self.dists.get(cur_prompt, [("\n", 1.0)])
        raw_full = [(self.str_to_id.get(s, 9000 + idx), s, p) for idx, (s, p) in enumerate(raw_pairs)]
        raw_full.sort(key=lambda x: x[2], reverse=True)

        filtered = []
        for tid, s, p in raw_full:
            if tid in banned_ids:
                continue
            if req_prefix is not None:
                # GBNF prefix automaton accepts proper prefixes of req_prefix OR strings starting with req_prefix
                if not (s.startswith(req_prefix) or req_prefix.startswith(s)):
                    continue
                if len(s) > len(req_prefix) and "\n" in s[len(req_prefix) :]:
                    continue
            filtered.append((tid, s, p))

        z = sum(x[2] for x in filtered)
        if z > 0:
            renorm = [(tid, s, p / z) for tid, s, p in filtered]
        else:
            renorm = []
        renorm.sort(key=lambda x: x[2], reverse=True)
        return raw_full, renorm

    def completion(self, payload: dict) -> dict:
        self.completion_calls.append(payload)
        prompt = payload["prompt"]
        n_predict = int(payload.get("n_predict", 1))
        post_probs = bool(payload.get("post_sampling_probs", False))
        n_probs = int(payload.get("n_probs", 1))
        stops = payload.get("stop", ["\n"])
        grammar_pfx = self._parse_grammar_prefix(payload.get("grammar"))

        banned_ids: set[int] = set()
        for entry in payload.get("logit_bias", []):
            if len(entry) == 2 and entry[1] is False:
                banned_ids.add(int(entry[0]))

        cur = prompt
        rem_prefix = grammar_pfx
        gen_pieces: list[str] = []
        cps: list[dict] = []

        for _step in range(n_predict):
            raw_full, renorm = self._step_dist(cur, rem_prefix, banned_ids)
            if not renorm:
                break
            win_tid, win_s, win_p_renorm = renorm[0]
            raw_lookup = {tid: p for tid, _s, p in raw_full}
            win_p_raw = raw_lookup.get(win_tid, 1e-12)

            if post_probs:
                top_probs = [
                    {"id": tid, "token": s, "bytes": list(s.encode("utf-8")), "prob": p}
                    for tid, s, p in renorm[:n_probs]
                ]
                cps.append({
                    "id": win_tid,
                    "token": win_s,
                    "bytes": list(win_s.encode("utf-8")),
                    "prob": win_p_renorm,
                    "top_probs": top_probs,
                })
            else:
                top_lps = [
                    {"id": tid, "token": s, "bytes": list(s.encode("utf-8")), "logprob": math.log(max(p, 1e-15))}
                    for tid, s, p in raw_full[:n_probs]
                ]
                cps.append({
                    "id": win_tid,
                    "token": win_s,
                    "bytes": list(win_s.encode("utf-8")),
                    "logprob": math.log(max(win_p_raw, 1e-15)),
                    "top_logprobs": top_lps,
                })

            if any(st and st in win_s for st in stops):
                idx = min(win_s.find(st) for st in stops if st and st in win_s)
                if idx > 0:
                    gen_pieces.append(win_s[:idx])
                break

            gen_pieces.append(win_s)
            cur += win_s
            if rem_prefix is not None:
                if len(win_s) >= len(rem_prefix):
                    rem_prefix = None
                else:
                    rem_prefix = rem_prefix[len(win_s) :]

        return {
            "content": "".join(gen_pieces),
            "completion_probabilities": cps,
        }


class MinimalCompleteOnlyServer:
    """Minimal Server mock implementing only .complete(...) like eval_run.Server."""

    def __init__(self, content: str, lps: list[float]):
        self.port = 0
        self.cfg = {"seed": 42}
        self._content = content
        self._lps = lps

    def complete(self, prompt: str, n_predict: int, stop: list[str], cache_prompt: bool = True) -> dict:
        return {"content": self._content, "lps": self._lps, "wall_ms": 1.2}


def _write_minimal_gguf_v3(path: Path, tokens: list[str], token_types: list[int]) -> None:
    """Write a valid minimal GGUF v3 binary file containing GPT-2 encoded tokenizer metadata."""
    bs = (
        list(range(ord("!"), ord("~") + 1))
        + list(range(ord("¡"), ord("¬") + 1))
        + list(range(ord("®"), ord("ÿ") + 1))
    )
    cs = bs[:]
    n = 0
    for b in range(256):
        if b not in bs:
            bs.append(b)
            cs.append(256 + n)
            n += 1
    b2u = {b: chr(c) for b, c in zip(bs, cs)}

    def pack_str(s: str) -> bytes:
        raw = s.encode("utf-8")
        return struct.pack("<Q", len(raw)) + raw

    gpt2_tokens = ["".join(b2u[b] for b in t.encode("utf-8")) for t in tokens]

    with open(path, "wb") as f:
        # magic='GGUF', version=3, n_tensors=0, n_kv=3
        f.write(struct.pack("<4sIQQ", b"GGUF", 3, 0, 3))
        # KV 1: tokenizer.ggml.model = "gpt2" (type 8 = string)
        f.write(pack_str("tokenizer.ggml.model") + struct.pack("<I", 8) + pack_str("gpt2"))
        # KV 2: tokenizer.ggml.tokens (type 9 = array of type 8 strings)
        f.write(pack_str("tokenizer.ggml.tokens") + struct.pack("<IIQ", 9, 8, len(gpt2_tokens)))
        for gt in gpt2_tokens:
            f.write(pack_str(gt))
        # KV 3: tokenizer.ggml.token_type (type 9 = array of type 5 int32)
        f.write(pack_str("tokenizer.ggml.token_type") + struct.pack("<IIQ", 9, 5, len(token_types)))
        f.write(struct.pack(f"<{len(token_types)}i", *token_types))


class DecoderUnitTests(unittest.TestCase):
    def _assert_scores_valid(self, scores: dict) -> None:
        self.assertEqual(set(scores.keys()), {"p_first", "gm2", "gm_all", "combined"})
        for k, v in scores.items():
            self.assertIsInstance(v, float, msg=f"{k} is not float")
            self.assertGreaterEqual(v, 0.0, msg=f"{k}={v} < 0")
            self.assertLessEqual(v, 1.0, msg=f"{k}={v} > 1")

    def test_gguf_v3_header_vocab_loader(self):
        with tempfile.TemporaryDirectory() as tmp:
            gguf_path = Path(tmp) / "tiny.gguf"
            _write_minimal_gguf_v3(
                gguf_path,
                tokens=["我", "：", "为什么", "大", "模", "模型", "<|endoftext|>"],
                token_types=[1, 1, 1, 1, 1, 1, 3],
            )
            idx = VocabIndex.from_gguf(gguf_path)
            self.assertIn("为", idx.prefix_has_longer)
            self.assertIn("为什", idx.prefix_has_longer)
            self.assertNotIn("为什么", idx.prefix_has_longer)
            self.assertIn("模", idx.prefix_has_longer)
            # Special token (type=3) must be excluded from prefix_has_longer
            self.assertNotIn("<|end", idx.prefix_has_longer)

    def test_single_char_token_healing_and_tail_stripping(self):
        # "大模" tokenizes as ["大", "模"], while target word is ["大", "模型"]
        vocab = ["我", "：", "大", "模", "模型", "模式", "大样", "很", "快", "。"]
        dists = {
            "我：大模": [("大样", 0.85), ("。", 0.15)],
            "我：大": [("模型", 0.60), ("模式", 0.05), ("模", 0.002), ("快", 0.348)],
            "我：大模型": [("很", 0.80), ("。", 0.20)],
            "我：大模型很": [("快", 0.90), ("。", 0.10)],
            "我：大模型很快": [("。", 1.0)],
        }
        srv = DeterministicMockServer(vocab, dists)

        # Baseline without healing falls into "大样"
        dec_no_heal = CompletionDecoder(srv, {"heal_tokens": False, "beam_width": 1, "vocab": vocab})
        r0 = dec_no_heal.predict("我：大模", "大模")
        self.assertEqual(r0["pred"], "大样")
        self.assertEqual(r0["healed_chars"], 0)
        self._assert_scores_valid(r0["scores"])

        # With healing: backs up "模" (1 char), picks "模型", strips "模" -> "型很快"
        dec_heal = CompletionDecoder(srv, {"heal_tokens": True, "beam_width": 1, "vocab": vocab})
        r1 = dec_heal.predict("我：大模", "大模")
        self.assertEqual(r1["healed_chars"], 1)
        self.assertEqual(r1["pred"], "型很快")
        self.assertFalse(r1["raw"].startswith("模"))
        self.assertGreater(r1["scores"]["p_first"], 0.85)
        self._assert_scores_valid(r1["scores"])

    def test_multi_token_span_healing_wei_shen_me(self):
        # "为什" tokenizes as two 1-char tokens ["为", "什"], while "为什么" is a 3-char token!
        vocab = ["我", "：", "为", "什", "幺", "为什么", "不能", "用", "？"]
        dists = {
            "我：为什": [("幺", 0.70), ("？", 0.30)],
            "我：": [("为什么", 0.18), ("为", 0.03), ("不能", 0.79)],
            "我：为": [("什", 0.001), ("用", 0.999)],
            "我：为什么": [("不能", 0.75), ("？", 0.25)],
            "我：为什么不能": [("用", 0.85), ("？", 0.15)],
            "我：为什么不能用": [("？", 1.0)],
        }
        srv = DeterministicMockServer(vocab, dists)
        dec = CompletionDecoder(srv, {"heal_tokens": True, "beam_width": 2, "vocab": vocab})
        res = dec.predict("我：为什", "为什")
        self.assertEqual(res["healed_chars"], 2)
        self.assertEqual(res["pred"], "么不能用")
        self.assertFalse(res["pred"].startswith("为什"))
        self.assertGreater(res["scores"]["p_first"], 0.90)
        self._assert_scores_valid(res["scores"])

    def test_never_backs_up_past_prefix_into_header_or_in_msg(self):
        # Vocab has "代码库", and prompt is "我：请检查代" + prefix="码" (len(prefix)==1).
        # Even though prompt[:-2] ("我：请检查") + "代码库" would match if crossing prefix were allowed,
        # decoder MUST NEVER back up 2 chars when len(prefix) == 1!
        vocab = ["我", "：", "请", "检", "查", "代", "码", "代码库", "逻辑", "。"]
        dists = {
            "我：请检查": [("代码库", 0.95), ("。", 0.05)],
            "我：请检查代": [("码", 0.90), ("。", 0.10)],
            "我：请检查代码": [("逻辑", 0.80), ("。", 0.20)],
            "我：请检查代码逻辑": [("。", 1.0)],
        }
        srv = DeterministicMockServer(vocab, dists)
        dec = CompletionDecoder(srv, {"heal_tokens": True, "beam_width": 3, "vocab": vocab})
        res = dec.predict("我：请检查代码", prefix="码")
        self.assertEqual(res["healed_chars"], 0)
        self.assertEqual(res["pred"], "逻辑")
        # Verify no completion request ever shortened prompt past "我：请检查代" (len 6)
        for call in srv.completion_calls:
            self.assertTrue(
                call["prompt"].startswith("我：请检查代"),
                msg=f"Backed up past prefix boundary: {call['prompt']!r}",
            )

    def test_prompt_token_boundary_alignment_check(self):
        # "把这个" is a single 3-char token in prompt "我：帮我把这个问" (in_msg="帮我把这", prefix="个问").
        # m=2 ("个问") lands INSIDE token "把这个" and must NOT be backed up; only m=1 ("问") is valid.
        vocab = ["我", "：", "帮我", "把这个", "个问题", "问", "问题", "修好", "。"]
        dists = {
            "我：帮我把这": [("个问题", 0.99)],
            "我：帮我把这个": [("问题", 0.75), ("问", 0.01), ("。", 0.24)],
            "我：帮我把这个问": [("。", 1.0)],
            "我：帮我把这个问题": [("修好", 0.85), ("。", 0.15)],
            "我：帮我把这个问题修好": [("。", 1.0)],
        }
        srv = DeterministicMockServer(vocab, dists)
        dec = CompletionDecoder(srv, {"heal_tokens": True, "beam_width": 2, "vocab": vocab})
        res = dec.predict("我：帮我把这个问", prefix="个问")
        self.assertEqual(res["healed_chars"], 1)
        self.assertEqual(res["pred"], "题修好")

    def test_no_artificial_grammar_prob_inflation_on_rare_merged_token(self):
        # Adversarial calibration test:
        # "阿斯" tokenizes as ["阿", "斯"]. Vocab happens to contain ONE rare merged token "阿斯顿" (p=1e-6),
        # whereas split path "阿" (p=0.20) -> "斯" (p=0.40) -> "匹林" (p=0.85) is vastly more probable!
        # Naive grammar renormalization over {"阿斯顿"} would report prob=1.0 for "顿"!
        vocab = ["我", "：", "阿", "斯", "阿斯顿", "匹林", "。"]
        dists = {
            "我：": [("阿", 0.20), ("阿斯顿", 1e-6), ("。", 0.799999)],
            "我：阿": [("斯", 0.40), ("。", 0.60)],
            "我：阿斯": [("匹林", 0.85), ("。", 0.15)],
            "我：阿斯匹林": [("。", 1.0)],
            "我：阿斯顿": [("。", 1.0)],
        }
        srv = DeterministicMockServer(vocab, dists)
        dec = CompletionDecoder(srv, {"heal_tokens": True, "beam_width": 3, "vocab": vocab})
        res = dec.predict("我：阿斯", prefix="阿斯")
        self.assertEqual(res["pred"], "匹林")
        self.assertEqual(res["healed_chars"], 0)
        self.assertLess(res["scores"]["p_first"], 0.90)
        self._assert_scores_valid(res["scores"])

    def test_extension_bar_truncation_and_clause_drop(self):
        vocab = ["我", "：", "先", "跑测试", "，", "顺便", "看看", "改改", "查查", "。"]
        dists = {
            "我：先": [("跑测试", 0.72), ("看看", 0.10), ("。", 0.18)],
            "我：先跑测试": [("，", 0.55), ("。", 0.45)],
            "我：先跑测试，": [("顺便", 0.24), ("改改", 0.20), ("查查", 0.19), ("看看", 0.19), ("。", 0.18)],
            "我：先跑测试，顺便": [("看看", 0.24), ("改改", 0.20), ("查查", 0.19), ("顺便", 0.19), ("。", 0.18)],
            "我：先跑测试，顺便看看": [("。", 1.0)],
        }
        srv = DeterministicMockServer(vocab, dists)

        # Without ext_bar: keeps trailing low-confidence second clause
        dec_full = CompletionDecoder(srv, {"heal_tokens": False, "beam_width": 1, "ext_bar": 0.0, "vocab": vocab})
        r_full = dec_full.predict("我：先", prefix="先")
        self.assertEqual(r_full["pred"], "跑测试，顺便看看")

        # With ext_bar=0.30: stops before low-confidence second clause AND strips dangling comma "，"
        dec_ext = CompletionDecoder(srv, {"heal_tokens": False, "beam_width": 1, "ext_bar": 0.30, "vocab": vocab})
        r_ext = dec_ext.predict("我：先", prefix="先")
        self.assertEqual(r_ext["pred"], "跑测试")
        self._assert_scores_valid(r_ext["scores"])

    def test_beam_rerank_bonus_and_extra_candidates(self):
        vocab = ["我", "：", "帮我", "修复", "重构", "代码", "。"]
        dists = {
            "我：帮我": [("修复", 0.34), ("重构", 0.28), ("。", 0.38)],
            "我：帮我修复": [("代码", 0.70), ("。", 0.30)],
            "我：帮我修复代码": [("。", 1.0)],
            "我：帮我重构": [("代码", 0.70), ("。", 0.30)],
            "我：帮我重构代码": [("。", 1.0)],
        }
        srv = DeterministicMockServer(vocab, dists)
        dec = CompletionDecoder(
            srv,
            {"heal_tokens": False, "beam_width": 3, "ngram_weight": 0.40, "vocab": vocab},
        )

        # Without rerank bonus: "修复代码" wins
        r_base = dec.predict("我：帮我", prefix="帮我")
        self.assertEqual(r_base["pred"], "修复代码")
        self.assertGreaterEqual(r_base["n_candidates"], 2)

        # With causal L2 n-gram rerank bonus favoring "重构代码": flips winner to "重构代码"
        r_rerank = dec.predict(
            "我：帮我",
            prefix="帮我",
            rerank_bonus_fn=lambda cand: 1.0 if cand.startswith("重构") else 0.0,
        )
        self.assertEqual(r_rerank["pred"], "重构代码")
        self._assert_scores_valid(r_rerank["scores"])

        # Agreement with extra_candidates boosts combined confidence
        r_agree = dec.predict(
            "我：帮我",
            prefix="帮我",
            extra_candidates=[("修复代码", 0.90)],
        )
        self.assertEqual(r_agree["pred"], "修复代码")
        self.assertGreater(r_agree["scores"]["combined"], r_base["scores"]["combined"])

        # Strong personal prefix-memory extra_candidate overrides low-confidence LLM
        low_dists = {"我：帮我": [("修复", 0.06), ("。", 0.94)], "我：帮我修复": [("。", 1.0)]}
        srv_low = DeterministicMockServer(vocab, low_dists)
        dec_low = CompletionDecoder(srv_low, {"heal_tokens": False, "beam_width": 2, "vocab": vocab})
        r_extra = dec_low.predict(
            "我：帮我",
            prefix="帮我",
            extra_candidates=[("跑一下全量单测", 0.92)],
        )
        self.assertEqual(r_extra["pred"], "跑一下全量单测")
        self._assert_scores_valid(r_extra["scores"])

    def test_early_exit_and_minimal_complete_fallback(self):
        vocab = ["我", "：", "随便", "说说", "。"]
        dists = {"我：随便": [("说说", 0.01), ("。", 0.99)], "我：随便说说": [("。", 1.0)]}
        srv = DeterministicMockServer(vocab, dists)
        dec = CompletionDecoder(
            srv,
            {"heal_tokens": False, "beam_width": 3, "early_exit_prob": 0.05, "vocab": vocab},
        )
        res = dec.predict("我：随便", prefix="随便")
        self.assertEqual(res["pred"], "")
        self.assertEqual(res["n_candidates"], 0)
        self.assertEqual(len(srv.completion_calls), 1)  # exited right after step-1 probe!
        self._assert_scores_valid(res["scores"])

        # Fallback compatibility with a minimal Server implementing only .complete(...)
        min_srv = MinimalCompleteOnlyServer("继续执行。后面忽略", [0.0, -0.3])
        dec_min = CompletionDecoder(min_srv, {"heal_tokens": False, "beam_width": 1})
        r_min = dec_min.predict("我：请", prefix="请")
        self.assertEqual(r_min["pred"], "继续执行")
        self._assert_scores_valid(r_min["scores"])

    def test_fast_dominance_short_circuit(self):
        vocab = ["我", "：", "帮我", "修复", "重构", "代码", "。"]
        # Case 1: p1 >= 0.42 dominates even when p2 is close enough without fast_dominance
        dists_hi_p1 = {
            "我：帮我": [("修复", 0.45), ("重构", 0.30), ("。", 0.25)],
            "我：帮我修复": [("代码", 0.80), ("。", 0.20)],
            "我：帮我修复代码": [("。", 1.0)],
            "我：帮我重构": [("代码", 0.80), ("。", 0.20)],
            "我：帮我重构代码": [("。", 1.0)],
        }
        srv_default = DeterministicMockServer(vocab, dists_hi_p1)
        dec_default = CompletionDecoder(srv_default, {"heal_tokens": False, "beam_width": 2, "vocab": vocab})
        r_def = dec_default.predict("我：帮我", prefix="帮我")
        self.assertEqual(r_def["n_candidates"], 2)  # backward-compatible default rolls both

        srv_fast = DeterministicMockServer(vocab, dists_hi_p1)
        dec_fast = CompletionDecoder(
            srv_fast,
            {"heal_tokens": False, "beam_width": 2, "fast_dominance": True, "vocab": vocab},
        )
        r_fast = dec_fast.predict("我：帮我", prefix="帮我")
        self.assertEqual(r_fast["n_candidates"], 1)  # short-circuited branch 2!
        self.assertEqual(r_fast["pred"], "修复代码")
        self.assertEqual(len(srv_fast.completion_calls), 2)  # 1 step-1 probe + 1 rollout

        # Case 2: p1 < 0.42 but p1 >= 2.5 * p2 also short-circuits
        dists_ratio = {
            "我：帮我": [("修复", 0.30), ("重构", 0.10), ("。", 0.60)],
            "我：帮我修复": [("代码", 0.80), ("。", 0.20)],
            "我：帮我修复代码": [("。", 1.0)],
            "我：帮我重构": [("代码", 0.80), ("。", 0.20)],
            "我：帮我重构代码": [("。", 1.0)],
        }
        srv_ratio = DeterministicMockServer(vocab, dists_ratio)
        dec_ratio = CompletionDecoder(
            srv_ratio,
            {"heal_tokens": False, "beam_width": 2, "fast_dominance": True, "vocab": vocab},
        )
        r_ratio = dec_ratio.predict("我：帮我", prefix="帮我")
        self.assertEqual(r_ratio["n_candidates"], 1)
        self.assertEqual(len(srv_ratio.completion_calls), 2)

        # Case 3: close race (p1=0.32 < 0.42 and p1/p2=1.28 < 2.5) keeps both branches
        dists_close = {
            "我：帮我": [("修复", 0.32), ("重构", 0.25), ("。", 0.43)],
            "我：帮我修复": [("代码", 0.80), ("。", 0.20)],
            "我：帮我修复代码": [("。", 1.0)],
            "我：帮我重构": [("代码", 0.80), ("。", 0.20)],
            "我：帮我重构代码": [("。", 1.0)],
        }
        srv_close = DeterministicMockServer(vocab, dists_close)
        dec_close = CompletionDecoder(
            srv_close,
            {"heal_tokens": False, "beam_width": 2, "fast_dominance": True, "vocab": vocab},
        )
        r_close = dec_close.predict("我：帮我", prefix="帮我")
        self.assertEqual(r_close["n_candidates"], 2)
        self.assertEqual(len(srv_close.completion_calls), 3)


if __name__ == "__main__":
    unittest.main()
