"""Synthetic tests for the Windows-only low-latency inference path."""
import itertools
import math
import os
from pathlib import Path
import queue
import sys
import tempfile
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(HERE), str(HERE.parent / "tools")]
import ai_daemon as daemon  # noqa: E402
import decoder  # noqa: E402
import worker  # noqa: E402


class BackendTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name) / "测试 目录"
        self.gpu = self.root / "bin/cuda"
        self.gpu.mkdir(parents=True)
        self.model = self.root / "test.gguf"
        self.model.touch()
        for name in worker.WindowsServer.CUDA_FILES:
            (self.gpu / name).touch()
        for patch in (mock.patch.object(worker.ai_resources, "ROOT", self.root),
                      mock.patch.dict(os.environ, {"YOUXIAWEN_FORCE_CPU": "0"})):
            patch.start()
            self.addCleanup(patch.stop)

    def server(self):
        return worker.WindowsServer(self.model, 10000, 4)

    def test_optional_cuda_is_scoped_to_local_child(self):
        server = self.server()
        self.assertTrue(server.cuda)
        self.assertEqual(server.cfg["n_gpu_layers"], 99)
        before = os.environ.get("PATH")
        with mock.patch.object(daemon.LocalLlamaServer, "_launch") as launch:
            server._launch(["llama-server"], None, env={"PATH": "base"})
        args, opts = launch.call_args
        self.assertEqual(args[0][-2:], ["--device", "CUDA0"])
        self.assertEqual(args[0][-4:-2], ["--fit", "off"])
        self.assertEqual(opts["cwd"], self.gpu.parent)
        self.assertEqual(opts["env"]["GGML_BACKEND_PATH"], r"cuda\ggml-cuda.dll")
        self.assertEqual(opts["env"]["PATH"].split(os.pathsep)[0], str(self.gpu))
        self.assertEqual(os.environ.get("PATH"), before)

    def test_partial_install_or_opt_out_uses_cpu(self):
        with mock.patch.dict(os.environ, {"YOUXIAWEN_FORCE_CPU": "1"}):
            self.assertFalse(self.server().cuda)
        (self.gpu / "cublasLt64_13.dll").unlink()
        server = self.server()
        self.assertFalse(server.cuda)
        self.assertEqual(server.cfg["n_gpu_layers"], 0)
        with mock.patch.object(daemon.LocalLlamaServer, "_launch") as launch:
            server._launch(["llama-server"], None, env={})
        self.assertEqual(launch.call_args.kwargs["env"], {})

    def test_gpu_start_failure_retries_once_without_accelerator(self):
        server = self.server()
        with mock.patch.object(daemon.LocalLlamaServer, "start",
                               side_effect=[daemon.LlamaStartupError("driver"), None]) as start, \
                mock.patch.object(server, "stop") as stop:
            server.start()
        stop.assert_called_once()
        self.assertEqual(start.call_count, 2)
        self.assertFalse(server.cuda)
        self.assertEqual(server.cfg["n_gpu_layers"], 0)
        self.assertEqual(server.cfg["ctx_size"], 1024 * server.cfg["n_parallel"])

    def test_invalid_model_never_starts_a_backend_or_parses_vocabulary(self):
        with mock.patch.object(worker.ai_resources, "verified_engine", side_effect=RuntimeError("checksum")) as verify, \
                mock.patch.object(worker, "load_vocab_index") as load, \
                mock.patch.object(daemon.subprocess, "Popen") as launch:
            with self.assertRaisesRegex(RuntimeError, "checksum"):
                self.server().start()
        verify.assert_called_once_with(self.model)
        load.assert_not_called()
        launch.assert_not_called()

    def test_fast_path_prioritizes_commit_then_prefetches_first_letter(self):
        responses = queue.Queue()
        state = mock.Mock()
        state.predict.return_value = dict(show=True, text="北京", first_word="北京")
        with mock.patch.object(worker, "send", responses.put):
            stream = worker.StreamingWorker(state, 0.2, True, accelerated=True)
            try:
                stream.submit(dict(id=1, prefix="中国的首都是"))
                self.assertEqual(responses.get(timeout=2)["text"], "北京")
                state.rerank.assert_not_called()
                stream.submit(dict(id=2, prefix="中国的首都是", pinyin="b"))
                self.assertEqual(responses.get(timeout=2), {"id": 2})
                self.assertTrue(state.rerank.call_args.kwargs["prefetch_only"])
                self.assertEqual(state.predict.call_count, 1)
            finally:
                stream.close()


class InferenceTests(unittest.TestCase):
    def setUp(self):
        self.cache = daemon._LRUCache(max_size=48, ttl_sec=5)
        self.server = mock.Mock(spec=["cfg", "proc", "port", "is_running"])
        self.server.is_running.return_value = True
        self.server.proc.poll.return_value = None
        self.server.cfg = {"n_parallel": 3}
        self.options = {"inference_cache": self.cache, "id_slot": 0, "n_predict": 10, "ext_bar": 0.25}
        self.dec = decoder.CompletionDecoder(self.server, self.options)
        self.candidate = decoder._Step1Cand("北", "北", 0.8, 0)
        self.payload = {"prompt": "城市", "id_slot": 1, "n_predict": 1, "temperature": 1.0,
                        "n_probs": 256, "post_sampling_probs": True, "stop": ["\n"], "cache_prompt": True}

    def test_probe_survives_sampled_newline_and_cross_slot_hit(self):
        def send(path, req):
            self.assertEqual(path, "/completion")
            entries = [{"token": "北京", "prob": 0.8}, {"token": "\n", "prob": 0.1}]
            return {"content": "\n", "completion_probabilities": [] if req["stop"] else [{"top_probs": entries}]}
        with mock.patch.object(self.dec, "_post_json", side_effect=send) as post:
            first = self.dec._raw_completion(self.payload)
            second = self.dec._raw_completion({**self.payload, "id_slot": 0})
            self.assertTrue(first["completion_probabilities"])
            self.assertEqual(first["completion_probabilities"], second["completion_probabilities"])
            self.assertEqual(post.call_count, 1)
            self.assertEqual(self.payload["stop"], ["\n"])
            for change in ({"prompt": "城市甲"}, {"n_probs": 128}, {"prompt": [1, 2]}, {"seed": 3}):
                self.dec._raw_completion({**self.payload, **change})
            self.assertEqual(post.call_count, 5)
        self.assertTrue(all(len(key) == 64 for key in self.cache._data))

    def test_errors_and_empty_probabilities_do_not_poison_cache(self):
        values = [{"completion_probabilities": []},
                  {"error": "busy", "completion_probabilities": [{}]},
                  {"truncated": True, "completion_probabilities": [{}]}]
        with mock.patch.object(self.dec, "_post_json", side_effect=values) as post:
            for value in values:
                self.assertIs(self.dec._raw_completion(self.payload), value)
            self.assertEqual(post.call_count, 3)
        self.assertFalse(self.cache._data)

    def test_choice_probe_includes_word_and_partial_byte_tokens(self):
        vocab = decoder.VocabIndex.from_tokens({3: "上", 4: "上海", 5: "伤", 6: "害", 7: "商"})
        vocab.bytes_to_ids["上".encode()[:2]] = (8, 9)
        self.dec.vocab = vocab
        ids = [3, 4, 5, 8, 9]
        payload = {**self.payload, "grammar": 'root ::= "上海" | "伤害"', "n_probs": 3}
        entries = [{"id": i, "prob": .2} for i in ids]
        raw = {"completion_probabilities": [{"top_probs": entries}]}
        with mock.patch.object(self.dec, "_raw_completion", return_value=raw) as post:
            result = self.dec.probe_choices(payload, ["上海", "伤害"])
        post.assert_called_once()
        req = post.call_args.args[0]
        self.assertNotIn("grammar", req)
        self.assertEqual(req["top_k"], len(ids))
        self.assertEqual(req["n_probs"], len(ids))
        self.assertEqual(req["logit_bias"], [[i, 64.0] for i in ids])
        self.assertEqual(result["completion_probabilities"][0]["top_probs"], entries[:3])
        self.assertEqual(len(raw["completion_probabilities"][0]["top_probs"]), len(ids))

    def test_wrong_or_partial_set_retries_with_original_grammar(self):
        payload = {**self.payload, "grammar": 'root ::= "是" | "时"'}
        good = [{"id": 1, "prob": .6}, {"id": 2, "prob": .4}]
        fallback = {"completion_probabilities": [{"top_probs": good}]}
        bad_tables = [good[:1], [good[0], good[0]], [good[0], {"id": 8, "prob": .4}],
                      [good[0], {"id": 2, "prob": .2}], [good[0], {"id": 2, "prob": math.nan}]]
        invalid = [{}, {**fallback, "truncated": True}, {"error": "overload"}]
        invalid.extend({"completion_probabilities": [{"top_probs": row}]} for row in bad_tables)
        for result in invalid:
            with mock.patch.object(self.dec, "_raw_completion", side_effect=[result, fallback]) as post:
                self.assertIs(self.dec._restricted_probe(payload, {1, 2}), fallback)
                self.assertEqual(post.call_args_list[-1], mock.call(payload))

    def test_healing_prefix_lookup_respects_bans_and_newlines(self):
        vocab = decoder.VocabIndex.from_tokens(["北", "北京", "北京市", "北京大学", "北方", "北京\n", "市"])
        vocab.prepare_prefix_lookup()
        self.assertEqual(vocab.prefix_ids("北京".encode(), None), {1, 2, 3})
        self.assertEqual(vocab.prefix_ids("北京".encode(), "北".encode()), {0, 1, 2, 3})
        self.assertFalse(vocab.prefix_ids("未知".encode(), None))
        broad = decoder.VocabIndex.from_tokens(["前缀" + str(i) for i in range(129)])
        broad.prepare_prefix_lookup()
        self.assertFalse(broad.prefix_ids("前缀".encode(), None))

    def test_fim_slot_separate_and_cpu_compatible(self):
        for slots in (2, 3):
            self.server.cfg = {"n_parallel": slots}
            state = daemon.DaemonState(corpus_path=None, history_path=None, llama_server=self.server,
                                       vocab_loader=lambda: set(), pinyin_matcher=mock.Mock(),
                                       parallel_rerank=True)
            with mock.patch.object(state, "_probe_step1_probs", return_value=[]) as probe:
                for text, ranking in [("中文", False), ("中文", True), ([1, 2], True)]:
                    state._get_step1_probs(text, "key", "windows", 1, is_rerank=ranking)
                self.assertEqual([c.kwargs["id_slot"] for c in probe.call_args_list], [0, 1, slots - 1])

    def test_midline_ranking_uses_active_paragraph_after_full_context_check(self):
        state = daemon.DaemonState(corpus_path=None, history_path=None, llama_server=self.server,
                                   vocab_loader=lambda: set(), pinyin_matcher=mock.Mock(),
                                   parallel_rerank=True)
        state._ready = True
        state._decoder = self.dec
        query = dict(req_id=1, prefix="前一段话。\r\n这个问题需要", pinyin="shi",
                     suffix="间解决", candidates=["是", "时", "市"])
        with mock.patch.object(state, "_get_step1_probs", return_value=[("时间", .2), ("是", .04)]) as probe, \
                mock.patch.object(state, "_rank_fim_probs", return_value=[]) as fim:
            self.assertEqual(state.rerank(query)["candidates"][0], "时")
            self.assertNotIn("前一段话", probe.call_args.kwargs["prompt"])
            self.assertTrue(fim.call_args.args[0].endswith("这个问题需要"))
            self.assertEqual(state.rerank({**query, "suffix": "真的"})["candidates"][0], "是")
            state.rerank({**query, "suffix": ""})
            self.assertIn("前一段话", probe.call_args.kwargs["prompt"])
            probe.reset_mock()
            fim.reset_mock()
            private = {**query, "prefix": "password=ExampleSecret12345\n这个问题需要"}
            for options in ({}, {"left_only": True}, {"prefetch_only": True}):
                self.assertFalse(state.rerank(private, **options)["changed"])
            probe.assert_not_called()
            fim.assert_not_called()

    def rollout(self, d, pairs):
        def answer(req):
            take = pairs[:req["n_predict"]]
            self.assertIn("\n", req["stop"])
            self.assertIn("。", req["stop"])
            return {"stop_type": "limit" if len(take) == req["n_predict"] else "eos",
                    "content": "".join(word for word, _ in take),
                    "completion_probabilities": [{"token": word, "logprob": math.log(p)} for word, p in take]}
        with mock.patch.object(d, "_raw_completion", side_effect=answer) as send:
            result = d._rollout_branch("首都是", self.candidate, True)
            return result, [c.args[0]["n_predict"] for c in send.call_args_list]

    def test_do_not_shorten_a_confident_phrase_or_a_rescuable_comma(self):
        for phrase in ("京市区，欢迎您", "京市，欢迎您"):
            text = [(c, .99) for c in phrase]
            result, calls = self.rollout(self.dec, text)
            self.assertEqual(calls, [3, 9])
            self.assertEqual(result.pred, "北" + phrase)
        # The dynamic long-tail gate starts after seven characters. At the
        # eighth, .90**6 < .65 even though each individual token clears .78.
        for phrase, expected in (("京市区，欢迎您", "北京市区，欢迎"), ("京市，欢迎您", "北京市，欢迎您")):
            result, calls = self.rollout(self.dec, [(c, .9) for c in phrase])
            self.assertEqual((result.pred, calls), (expected, [3, 9]))
        result, calls = self.rollout(self.dec, [("京", .9), ("市", .05), ("区", .6), ("南", .8)])
        self.assertEqual((result.pred, calls), ("北京", [3]))

    def test_staged_and_full_decodes_agree_on_ranking_score_and_text(self):
        full = decoder.CompletionDecoder(self.server, {**self.options, "inference_cache": None})
        tokens = [("京", .9), ("城", .2), ("地方", .4), ("，", .9), ("，", .2), ("和，", .6)]
        for tail in itertools.product(tokens, repeat=3):
            text = list(tail) + [("今年", .9), ("春天", .8), ("天气", .1)]
            short, _ = self.rollout(self.dec, text)
            normal, _ = self.rollout(full, text)
            self.assertEqual(short.pred, normal.pred, tail)
            self.assertEqual(self.dec._compute_scores(short), full._compute_scores(normal), tail)
            self.assertEqual(self.dec._candidate_llm_log_score(short), full._candidate_llm_log_score(normal), tail)


if __name__ == "__main__":
    unittest.main()
