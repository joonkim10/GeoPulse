import hashlib
import json
import os
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from io import StringIO
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from analysis import local_llm, news_importance_verifier as importance
from analysis.stock_extractor import _filter_local_rows
from preprocessing import event_cluster, local_model_runtime, qwen_embedding, qwen_reranker


class _VllmMockHandler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        return

    def do_GET(self):
        if self.path == "/is_sleeping":
            body = json.dumps({"is_sleeping": self.server.sleeping}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_error(404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length)
        if self.path == "/tokenize":
            self._json({"count": 12, "max_model_len": 16384})
            return
        if self.path == "/wake_up?tags=weights":
            self.server.control_paths.append(self.path)
            self._json({"status": "sleeping"})
            return
        if self.path == "/collective_rpc":
            self.server.control_paths.append(json.loads(raw)["method"])
            self._json({"results": [None]})
            return
        if self.path == "/wake_up":
            self.server.control_paths.append(self.path)
            self.server.sleeping = False
            self._json({"ok": True})
            return
        if self.path.startswith("/sleep?"):
            self.server.sleeping = True
            self.server.control_paths.append(self.path)
            self._json({"ok": True})
            return
        if self.path == "/v1/chat/completions":
            request = json.loads(raw)
            self.server.chat_requests.append(request)
            self._json(
                {
                    "id": "chatcmpl-mock",
                    "object": "chat.completion",
                    "created": 1,
                    "model": request.get("model", "mock"),
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "content": (
                                    '{"results":[{"article_id":"a1",'
                                    '"verdict":"IMPORTANT","reason":"Concrete event."}]}'
                                ),
                            },
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {
                        "prompt_tokens": 12,
                        "completion_tokens": 7,
                        "total_tokens": 19,
                    },
                }
            )
            return
        self.send_error(404)

    def _json(self, payload):
        body = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class LocalMockServerTests(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _VllmMockHandler)
        self.server.sleeping = True
        self.server.control_paths = []
        self.server.chat_requests = []
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.temp_dir = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.temp_dir.cleanup()

    def test_local_chat_schema_and_sleep_wake_flow(self):
        base_url = f"http://127.0.0.1:{self.server.server_port}/v1"
        with (
            patch.dict(
                os.environ,
                {
                    "GEOPULSE_LOCAL_LLM_BASE_URL": base_url,
                    "GEOPULSE_LOCAL_LLM_API_KEY": "local",
                    "GEOPULSE_LOCAL_LLM_GPU_MANAGEMENT": "1",
                    "GEOPULSE_LOCAL_LLM_MODEL": "mock-qwen",
                },
                clear=False,
            ),
            patch.object(
                local_model_runtime,
                "GPU_LOCK_PATH",
                Path(self.temp_dir.name) / "gpu.lock",
            ),
        ):
            os.environ.pop("GEOPULSE_LOCAL_LLM_SLEEP_LEVEL", None)
            parsed, response = local_llm.chat_json(
                "Classify the item.",
                [{"article_id": "a1"}],
                {
                    "type": "object",
                    "properties": {"results": {"type": "array"}},
                    "required": ["results"],
                },
                name="mock_result",
                reasoning="none",
                allow_cloud_fallback=False,
            )
            self.assertEqual(parsed["results"][0]["verdict"], "IMPORTANT")
            self.assertEqual(response.geopulse_provider, "local_vllm")
            self.assertFalse(self.server.sleeping)
            self.assertEqual(
                self.server.control_paths,
                ["/wake_up"],
            )
            request = self.server.chat_requests[0]
            self.assertEqual(request["model"], "mock-qwen")
            self.assertEqual(
                request["response_format"]["type"],
                "json_schema",
            )
            self.assertFalse(
                request.get("chat_template_kwargs", {}).get(
                    "enable_thinking",
                    request.get("extra_body", {})
                    .get("chat_template_kwargs", {})
                    .get("enable_thinking", True),
                )
            )
            local_model_runtime.sleep_local_inference_server()
            self.assertTrue(self.server.sleeping)
            self.assertIn("/sleep?level=1", self.server.control_paths)

    def test_level_one_preserves_weights_and_failed_level_two_reload_blocks_generation(self):
        with (
            patch.dict(os.environ, GEOPULSE_LOCAL_LLM_GPU_MANAGEMENT="1",
                       GEOPULSE_LOCAL_LLM_BASE_URL="http://mock/v1"),
            patch.object(local_model_runtime, "GPU_LOCK_PATH", Path(self.temp_dir.name) / "gpu.lock"),
            patch.object(local_model_runtime, "_control_request") as request,
        ):
            with patch.dict(os.environ, GEOPULSE_LOCAL_LLM_SLEEP_LEVEL="1"):
                request.side_effect = [{"is_sleeping": True}, {"is_sleeping": True}, {}, {"is_sleeping": False}]
                self.assertTrue(local_model_runtime._ensure_server_awake()[0])
                self.assertEqual(
                    [call.args[0] for call in request.call_args_list],
                    ["/is_sleeping", "/is_sleeping", "/wake_up", "/is_sleeping"],
                )
            with patch.dict(os.environ, GEOPULSE_LOCAL_LLM_SLEEP_LEVEL="2"):
                request.side_effect = [
                    {"is_sleeping": True}, {"is_sleeping": True}, {}, RuntimeError("reload failed"),
                ]
                with self.assertRaisesRegex(RuntimeError, "reload failed"):
                    with local_model_runtime.local_llm_lease():
                        self.fail("inference must not start with discarded weights")
                self.assertEqual(request.call_args.args[0], "/collective_rpc")
                self.assertEqual(request.call_args.kwargs["payload"], {"method": "reload_weights"})


class FakeEmbeddingModel:
    max_seq_length = 32

    def __init__(self):
        self.calls = 0

    def get_embedding_dimension(self):
        return 4

    def encode(self, texts, **kwargs):
        self.calls += 1
        if kwargs.get("batch_size", 1) > 1:
            raise RuntimeError("CUDA out of memory")
        rows = []
        for text in texts:
            digest = hashlib.sha256(text.encode()).digest()
            vector = np.asarray([digest[i] + 1 for i in range(4)], dtype=np.float32)
            rows.append(vector / np.linalg.norm(vector))
        return np.vstack(rows)


class EmbeddingCacheAndBatchTests(unittest.TestCase):
    def test_batch_tuning_uses_free_vram_and_throughput(self):
        self.assertEqual(
            local_model_runtime.next_batch_size(
                2,
                8,
                free_memory_mb=7000,
                recent_items_per_second=100,
                previous_items_per_second=100,
            ),
            3,
        )
        self.assertEqual(
            local_model_runtime.next_batch_size(
                2,
                8,
                free_memory_mb=7000,
                recent_items_per_second=60,
                previous_items_per_second=100,
            ),
            2,
        )
        self.assertEqual(
            local_model_runtime.next_batch_size(
                2,
                8,
                free_memory_mb=5000,
                recent_items_per_second=100,
                previous_items_per_second=100,
            ),
            2,
        )

    def test_task_separated_cache_and_oom_batch_reduction_do_not_skip(self):
        model = FakeEmbeddingModel()
        with tempfile.TemporaryDirectory() as directory:
            with (
                patch.object(qwen_embedding, "CACHE_PATH", Path(directory) / "vectors.db"),
                patch.object(qwen_embedding, "OUTPUT_DIMENSIONS", 4),
                patch.object(qwen_embedding, "INITIAL_BATCH_SIZE", 4),
                patch.object(qwen_embedding, "MAX_LENGTH", 32),
                patch.object(qwen_embedding, "_MODEL", model),
                patch.object(qwen_embedding, "_MODEL_ID", "Qwen/Qwen3-Embedding-8B"),
                patch.object(qwen_embedding, "_MODEL_REVISION", "test-revision"),
                patch.object(qwen_embedding, "_PRECISION", "bf16"),
                patch.object(qwen_embedding, "get_model", return_value=model),
            ):
                with redirect_stdout(StringIO()):
                    vectors = qwen_embedding.encode_texts(
                        ["alpha", "beta", "gamma"],
                        task="event_article",
                        batch_size=3,
                    )
                    calls_after_first = model.calls
                    repeated = qwen_embedding.encode_texts(
                        ["alpha", "beta", "gamma"],
                        task="event_article",
                        batch_size=3,
                    )
                    self.assertEqual(model.calls, calls_after_first)
                    qwen_embedding.encode_texts(
                        ["alpha", "beta", "gamma"],
                        task="importance_query",
                        batch_size=3,
                    )
                self.assertEqual(vectors.shape, (3, 4))
                np.testing.assert_allclose(vectors, repeated)
                self.assertGreater(model.calls, calls_after_first)
                event_identity = qwen_embedding.model_identity("event_article")
                importance_identity = qwen_embedding.model_identity("importance_query")
                self.assertNotEqual(event_identity["task"], importance_identity["task"])
                self.assertEqual(event_identity["dimensions"], 4)


class RerankerAndRetrievalTests(unittest.TestCase):
    class FakeReranker:
        def __init__(self):
            self.batch_sizes = []

        def predict(self, pairs, **kwargs):
            self.batch_sizes.append(kwargs["batch_size"])
            if kwargs["batch_size"] > 1:
                raise RuntimeError("CUDA out of memory")
            return np.asarray([len(pair[0]) + len(pair[1]) for pair in pairs])

    def test_reranker_reduces_batch_after_oom_and_returns_all_pairs(self):
        model = self.FakeReranker()
        articles = [{"title": "A"}, {"title": "B"}, {"title": "C"}]
        with patch.object(qwen_reranker, "INITIAL_BATCH_SIZE", 4):
            scores = qwen_reranker.rerank_pairs(
                articles,
                [(0, 1), (1, 2), (0, 2)],
                model=model,
            )
        self.assertEqual(len(scores), 3)
        self.assertTrue(all(size == 1 for size in model.batch_sizes[1:]))

    def test_reranker_oom_caps_batch_and_reports_inference_batches(self):
        class LimitedReranker:
            def __init__(self):
                self.batch_sizes = []

            def predict(self, pairs, **kwargs):
                size = kwargs["batch_size"]
                self.batch_sizes.append(size)
                if size > 2:
                    raise RuntimeError("CUDA out of memory")
                return np.ones(len(pairs), dtype=np.float32)

        model = LimitedReranker()
        articles = [{"title": f"Article {index}"} for index in range(8)]
        pairs = [(index, index + 1) for index in range(7)]
        with (
            patch.object(qwen_reranker, "INITIAL_BATCH_SIZE", 4),
            patch.object(qwen_reranker, "MAX_AUTO_BATCH_SIZE", 8),
            patch.object(
                local_model_runtime,
                "next_batch_size",
                side_effect=lambda current, maximum, **_kwargs: min(
                    current + 1,
                    maximum,
                ),
            ),
            redirect_stdout(StringIO()),
        ):
            scores = qwen_reranker.rerank_pairs(articles, pairs, model=model)

        self.assertEqual(len(scores), len(pairs))
        self.assertEqual(model.batch_sizes[0], 4)
        self.assertTrue(all(size <= 2 for size in model.batch_sizes[1:]))
        self.assertEqual(qwen_reranker._LAST_RUN_STATS["max_batch_size"], 2)
        self.assertEqual(qwen_reranker._LAST_RUN_STATS["oom_retries"], 1)
        self.assertEqual(
            qwen_reranker._LAST_RUN_STATS["batch_size_counts"],
            {"2": 3, "1": 1},
        )

    def test_reranker_adapts_batch_up_to_configured_limit(self):
        class RecordingReranker:
            def __init__(self):
                self.batch_sizes = []

            def predict(self, pairs, **kwargs):
                self.batch_sizes.append(kwargs["batch_size"])
                return np.ones(len(pairs), dtype=np.float32)

        model = RecordingReranker()
        articles = [{"title": f"Article {index}"} for index in range(16)]
        pairs = [(index, index + 1) for index in range(15)]
        with (
            patch.object(qwen_reranker, "INITIAL_BATCH_SIZE", 4),
            patch.object(qwen_reranker, "MAX_AUTO_BATCH_SIZE", 32),
            patch.object(
                local_model_runtime,
                "next_batch_size",
                side_effect=lambda current, maximum, **_kwargs: min(
                    current + 1,
                    maximum,
                ),
            ),
        ):
            scores = qwen_reranker.rerank_pairs(articles, pairs, model=model)

        self.assertEqual(len(scores), len(pairs))
        self.assertEqual(model.batch_sizes, [4, 5, 6])
        self.assertEqual(qwen_reranker._LAST_RUN_STATS["max_batch_size"], 6)

    def test_uncalibrated_retrieval_keeps_low_similarity_top_candidate(self):
        from datetime import datetime, timezone

        now = datetime.now(timezone.utc)
        title = np.asarray([[1.0, 0.1], [0.1, 1.0]], dtype=np.float32)
        combined = title.copy()
        details = {}
        pairs = event_cluster.find_candidate_pairs(
            title,
            combined,
            [now, now],
            24,
            details_out=details,
        )
        self.assertIn((0, 1), pairs)

    def test_rejects_local_stock_urls_not_present_in_event_context(self):
        rows = {
            "evt-1": [
                {
                    "candidates": [
                        {"event_urls": ["https://news.example.com/article/1"]},
                        {"event_urls": ["https://other.example.com/article/9"]},
                    ]
                }
            ]
        }
        contexts = {
            "evt-1": {
                "articles": [
                    {"original_url": "https://news.example.com/article/1"}
                ]
            }
        }
        rejected = _filter_local_rows(rows, contexts)
        self.assertEqual(rejected, 1)
        self.assertEqual(len(rows["evt-1"][0]["candidates"]), 1)


class ImportanceReviewTests(unittest.TestCase):
    def test_local_review_moves_only_decisive_items_and_keeps_uncertainty(self):
        items = [
            {"uuid": "a", "title": "Important incident", "status": "review"},
            {"uuid": "b", "title": "Routine item", "status": "review"},
            {"uuid": "c", "title": "Unclear item", "status": "review"},
        ]

        def response(system, input_json, schema, **kwargs):
            rows = json.loads(input_json)
            return (
                {
                    "results": [
                        {
                            "article_id": rows[0]["article_id"],
                            "verdict": "IMPORTANT",
                            "reason": "Concrete official announcement.",
                        },
                        {
                            "article_id": rows[1]["article_id"],
                            "verdict": "NOT_IMPORTANT",
                            "reason": "Routine lifestyle coverage.",
                        },
                        {
                            "article_id": rows[2]["article_id"],
                            "verdict": "UNCERTAIN",
                            "reason": "Supplied text lacks event details.",
                        },
                    ]
                },
                SimpleNamespace(
                    usage=SimpleNamespace(input_tokens=12, output_tokens=8),
                    geopulse_provider="local_vllm",
                ),
            )

        with (
            patch.object(local_llm, "configured", return_value=True),
            patch.object(local_llm, "chat_json", side_effect=response),
            patch.dict(
                os.environ,
                {
                    "GEOPULSE_IMPORTANCE_BATCH_SIZE": "4",
                    "GEOPULSE_IMPORTANCE_MAX_CALLS": "3",
                    "GEOPULSE_IMPORTANCE_RETRIES": "1",
                },
                clear=False,
            ),
        ):
            results, audit = importance.verify_uncertain(
                {"passed": [], "review": items, "dropped": []},
                run_id="test-run",
            )
        self.assertEqual([row["uuid"] for row in results["passed"]], ["a"])
        self.assertEqual([row["uuid"] for row in results["dropped"]], ["b"])
        self.assertEqual([row["uuid"] for row in results["review"]], ["c"])
        self.assertEqual(audit["retries"], 0)
        self.assertEqual(audit["api_calls"], 1)

    def test_local_importance_oom_reduces_batch_and_keeps_processing(self):
        class MockGpuOom(Exception):
            body = {"error": "no available memory for cache blocks"}

        items = [
            {"uuid": f"article-{index}", "title": f"Event {index}", "status": "review"}
            for index in range(3)
        ]
        calls = []

        def response(_system, input_json, _schema, **_kwargs):
            rows = json.loads(input_json)
            calls.append(len(rows))
            if len(rows) > 1:
                raise MockGpuOom()
            return (
                {
                    "results": [
                        {
                            "article_id": rows[0]["article_id"],
                            "verdict": "IMPORTANT",
                            "reason": "Specific event details are supplied.",
                        }
                    ]
                },
                SimpleNamespace(usage=SimpleNamespace(input_tokens=4, output_tokens=3)),
            )

        with (
            patch.dict(
                os.environ,
                {
                    "GEOPULSE_LOCAL_LLM_BASE_URL": "http://mock/v1",
                    "GEOPULSE_IMPORTANCE_BATCH_SIZE": "3",
                    "GEOPULSE_IMPORTANCE_MAX_BATCH_SIZE": "4",
                    "GEOPULSE_IMPORTANCE_MAX_CALLS": "8",
                    "GEOPULSE_IMPORTANCE_RETRIES": "2",
                },
                clear=False,
            ),
            patch.object(local_llm, "chat_json", side_effect=response),
            patch.object(local_llm, "configured", return_value=True),
            patch.object(local_model_runtime, "next_batch_size", return_value=2),
            redirect_stdout(StringIO()),
        ):
            updated, audit = importance.verify_uncertain(
                {"passed": [], "review": items, "dropped": []},
                run_id="mock-oom",
            )

        self.assertEqual(len(updated["passed"]), 3)
        self.assertEqual(audit["oom_retries"], 1)
        self.assertEqual(audit["api_calls"], 4)
        self.assertEqual(audit["status"], "completed")
        self.assertEqual(calls, [3, 1, 1, 1])


if __name__ == "__main__":
    unittest.main()


class ModelResidencyTests(unittest.TestCase):
    def test_cpu_offload_keeps_model_object_and_releases_cuda_cache(self):
        class Model:
            device = "cuda:0"

            def __init__(self):
                self.moves = []

            def to(self, device):
                self.moves.append(device)
                self.device = device
                return self

        model = Model()
        with patch.object(local_model_runtime, "empty_gpu_cache") as empty:
            result = local_model_runtime.move_model(model, "cpu")
        self.assertIs(result and model, model)
        self.assertEqual(model.device, "cpu")
        self.assertEqual(model.moves, ["cpu"])
        empty.assert_called_once_with()

    def test_cpu_resident_model_does_not_move_or_clear_cache_twice(self):
        class Model:
            device = "cpu"

            def to(self, device):
                self.fail(f"unexpected transfer to {device}")

        model = Model()
        with patch.object(local_model_runtime, "empty_gpu_cache") as empty:
            self.assertEqual(local_model_runtime.move_model(model, "cpu"), "cpu")
        empty.assert_not_called()
