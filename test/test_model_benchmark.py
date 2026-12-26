import json
import random
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import numpy as np

from preprocessing import model_benchmark, qwen_embedding


class ModelBenchmarkTests(unittest.TestCase):
    def test_metrics_and_numpy_values_are_json_serializable(self):
        metrics = model_benchmark.scores(
            [True, False],
            np.asarray([True, False], dtype=np.bool_),
        )
        self.assertTrue(all(type(value) in {int, float} for value in metrics.values()))

        payload = model_benchmark._jsonable({
            "bool": np.bool_(True),
            "integer": np.int64(4),
            "float": np.float32(0.5),
            "matrix": np.asarray([[1, 2]], dtype=np.int64),
        })
        self.assertEqual(
            json.loads(json.dumps(payload)),
            {
                "bool": True,
                "integer": 4,
                "float": 0.5,
                "matrix": [[1, 2]],
            },
        )

    def test_embedding_model_fallback_logs_full_failure_reason(self):
        requested_model = "Qwen/Qwen3-Embedding-8B"
        fallback_model = "BAAI/bge-large-en-v1.5"
        calls = []

        class FakeLease:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        class FakeModel:
            max_seq_length = 0

            def __getitem__(self, _index):
                raise IndexError

            def get_embedding_dimension(self):
                return 4

        def load_model(model_id, **_kwargs):
            calls.append(model_id)
            if model_id == requested_model:
                raise OSError("mock checkpoint unavailable")
            return FakeModel()

        sentence_transformers = types.ModuleType("sentence_transformers")
        sentence_transformers.SentenceTransformer = load_model
        torch = types.ModuleType("torch")
        torch.bfloat16 = "bf16"
        torch.float16 = "fp16"
        torch.float32 = "fp32"
        logs = StringIO()
        gpu_log = unittest.mock.Mock()
        with (
            patch.dict(
                sys.modules,
                {"sentence_transformers": sentence_transformers, "torch": torch},
            ),
            patch.object(qwen_embedding, "MODEL_ID", requested_model),
            patch.object(qwen_embedding, "FALLBACK_MODEL_ID", fallback_model),
            patch.object(qwen_embedding, "_MODEL", None),
            patch.object(qwen_embedding, "_MODEL_ID", None),
            patch.object(qwen_embedding, "_MODEL_REVISION", None),
            patch.object(qwen_embedding, "_PRECISION", None),
            patch.object(qwen_embedding, "_MODEL_LEASE", None),
            patch.object(qwen_embedding, "_LOAD_SECONDS", 0.0),
            patch.object(qwen_embedding, "_FALLBACK_REASON", None),
            patch.object(qwen_embedding, "_FALLBACK_DETAIL", None),
            patch.object(model_benchmark.runtime, "preferred_device", return_value="cuda"),
            patch.object(model_benchmark.runtime, "gpu_model_lease", return_value=FakeLease()),
            patch.object(model_benchmark.runtime, "log_gpu_stage", gpu_log),
            patch.object(model_benchmark.runtime, "empty_gpu_cache"),
            redirect_stdout(logs),
        ):
            model = qwen_embedding.get_model()
            self.assertIsInstance(model, FakeModel)
            self.assertEqual(calls, [requested_model, fallback_model])
            self.assertEqual(
                qwen_embedding._FALLBACK_DETAIL,
                "OSError: mock checkpoint unavailable",
            )
            self.assertEqual(
                gpu_log.call_args.kwargs["extra"]["fallback_failure_reason"],
                "OSError: mock checkpoint unavailable",
            )
            qwen_embedding.release_model()

        event_line = next(
            line for line in logs.getvalue().splitlines()
            if line.startswith("[MODEL FALLBACK] ")
        )
        event = json.loads(event_line.removeprefix("[MODEL FALLBACK] "))
        self.assertEqual(event["status"], "fallback")
        self.assertEqual(event["reason"], "OSError")
        self.assertEqual(
            event["failure_reason"],
            "OSError: mock checkpoint unavailable",
        )

    def test_embedding_cache_miss_runs_and_logs_inference(self):
        encoded_batches = []

        class FakeModel:
            max_seq_length = 32

            def get_embedding_dimension(self):
                return 4

            def encode(self, texts, **_kwargs):
                encoded_batches.append(list(texts))
                return np.tile(
                    np.asarray([[1.0, 0.0, 0.0, 0.0]], dtype=np.float32),
                    (len(texts), 1),
                )

        model = FakeModel()
        gpu_log = unittest.mock.Mock()
        with tempfile.TemporaryDirectory() as directory:
            with (
                patch.object(
                    qwen_embedding,
                    "CACHE_PATH",
                    Path(directory) / "embeddings.sqlite3",
                ),
                patch.object(qwen_embedding, "_MODEL", model),
                patch.object(qwen_embedding, "_MODEL_ID", "Qwen/Qwen3-Embedding-8B"),
                patch.object(qwen_embedding, "_MODEL_REVISION", "test-revision"),
                patch.object(qwen_embedding, "_PRECISION", "fp32"),
                patch.object(qwen_embedding, "get_model", return_value=model),
                patch.object(
                    model_benchmark.runtime,
                    "next_batch_size",
                    side_effect=lambda size, *_args, **_kwargs: size,
                ),
                patch.object(model_benchmark.runtime, "log_gpu_stage", gpu_log),
            ):
                encoded = qwen_embedding.encode_texts(
                    ["mock article", "mock article", "another article"],
                    task="event_title",
                    batch_size=3,
                )

        self.assertEqual(encoded.shape, (3, 4))
        self.assertEqual(encoded_batches, [["mock article", "another article"]])
        gpu_log.assert_called_once()
        self.assertEqual(gpu_log.call_args.kwargs["stage"], "embedding")

    def test_candidate_threshold_sweep_reports_holdout_failure_and_distribution(self):
        report = model_benchmark._candidate_threshold_report(
            [True, True, True, True, False, False, False, False],
            np.asarray([0.9, 0.8, 0.3, 0.2, 0.4, 0.1, 0.05, 0.0]),
            [True, True, False, False],
            np.asarray([0.9, 0.1, 0.3, 0.0]),
            minimum_recall=0.95,
        )

        self.assertEqual(report["threshold"], 0.2)
        self.assertFalse(report["deployment_ready"])
        self.assertEqual(report["holdout"]["recall"], 0.5)
        self.assertIn("below required 0.9500", report["failure_reason"])
        self.assertTrue(
            any(
                item["holdout_recall_met"]
                and not item["selected_on_train"]
                for item in report["threshold_metrics"]
            )
        )
        self.assertFalse(
            any(
                item["deployment_ready"]
                and not item["selected_on_train"]
                for item in report["threshold_metrics"]
            )
        )
        self.assertEqual(report["validation_distribution"]["count"], 4)
        self.assertEqual(
            report["validation_distribution"]["positive"]["count"],
            2,
        )
        self.assertEqual(
            report["threshold_search"]["strategy"],
            "all_unique_training_similarity_scores",
        )
        self.assertEqual(
            report["threshold_search"]["selection_basis"],
            "training_recall_only",
        )
        self.assertEqual(
            report["threshold_search"]["holdout_use"],
            "diagnostic_only",
        )
        self.assertTrue(
            all(
                {"precision", "recall", "f1"}.issubset(item["holdout"])
                for item in report["threshold_metrics"]
            )
        )

    def test_model_status_logs_and_progress_survive_late_failure(self):
        rows = [
            {
                "article_a": f"article-a-{index}",
                "article_b": f"article-b-{index}",
                "same_event": index < 12,
            }
            for index in range(24)
        ]
        fallback_enabled = {"value": False}
        calibration_fail = {"value": False}
        original_cache = Path("/existing/qwen-cache.sqlite3")
        shuffle_rng = random.Random(42)
        shuffled_positives = list(range(12))
        shuffled_negatives = list(range(12, 24))
        shuffle_rng.shuffle(shuffled_positives)
        shuffle_rng.shuffle(shuffled_negatives)
        shuffled_rows = [
            {"article_a": f"article-a-{index}", "same_event": True}
            for index in shuffled_positives
        ] + [
            {"article_a": f"article-a-{index}", "same_event": False}
            for index in shuffled_negatives
        ]
        shuffle_rng.shuffle(shuffled_rows)
        shuffled_labels = [row["same_event"] for row in shuffled_rows]
        positive_holdout = [
            index for index, label in enumerate(shuffled_labels) if label
        ]
        shuffle_rng.shuffle(positive_holdout)
        holdout_positive_index = int(
            shuffled_rows[positive_holdout[9]]["article_a"].rsplit("-", 1)[1]
        )

        class FakeLease:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        class FakeSentenceTransformer:
            def __init__(self, model_name, **_kwargs):
                if model_name == model_benchmark.ec.LEGACY_MODEL_NAME:
                    raise OSError("mock model unavailable")
                self.max_seq_length = 256

            def encode(self, texts, **_kwargs):
                return np.tile(
                    np.asarray([[1.0, 0.0, 0.0, 0.0]], dtype=np.float32),
                    (len(texts), 1),
                )

        sentence_transformers = types.ModuleType("sentence_transformers")
        sentence_transformers.SentenceTransformer = FakeSentenceTransformer
        torch = types.ModuleType("torch")
        torch.set_num_threads = lambda _count: None
        def fake_encode(texts, *, task, batch_size):
            self.assertNotEqual(qwen_embedding.CACHE_PATH, original_cache)
            self.assertEqual(qwen_embedding.CACHE_PATH.name, "embeddings.sqlite3")
            if fallback_enabled["value"]:
                qwen_embedding._FALLBACK_REASON = "OSError"
                qwen_embedding._FALLBACK_DETAIL = "OSError: mock Qwen fallback"
            if calibration_fail["value"] and not fallback_enabled["value"]:
                vectors = []
                for text in texts:
                    index = int(text.rsplit("-", 1)[1])
                    is_pair_end = "-b-" in text
                    is_negative = index >= 12
                    missed_holdout_positive = (
                        index == holdout_positive_index and is_pair_end
                    )
                    vectors.append(
                        [0.0, 1.0]
                        if is_pair_end and (is_negative or missed_holdout_positive)
                        else [1.0, 0.0]
                    )
                return np.asarray(vectors, dtype=np.float32)
            return np.tile(
                np.asarray([[1.0, 0.0, 0.0, 0.0]], dtype=np.float32),
                (len(texts), 1),
            )

        def fake_identity(task):
            return {
                "model_id": (
                    "BAAI/bge-large-en-v1.5"
                    if fallback_enabled["value"]
                    else "Qwen/Qwen3-Embedding-8B"
                ),
                "task": task,
            }

        logs = StringIO()
        with tempfile.TemporaryDirectory() as directory:
            successful_path = Path(directory) / "successful.json"
            failed_path = Path(directory) / "failed.json"
            fallback_path = Path(directory) / "fallback.json"
            model_cache_dir = Path(directory) / "models"
            with (
                patch.dict(
                    sys.modules,
                    {
                        "sentence_transformers": sentence_transformers,
                        "torch": torch,
                    },
                ),
                patch.object(model_benchmark.runtime, "preferred_device", return_value="cuda"),
                patch.object(model_benchmark.runtime, "memory_snapshot", return_value={}),
                patch.object(model_benchmark.runtime, "MODEL_CACHE_DIR", model_cache_dir),
                patch.object(model_benchmark.runtime, "gpu_model_lease", side_effect=lambda *_args, **_kwargs: FakeLease()),
                patch.object(model_benchmark.runtime, "empty_gpu_cache"),
                patch.object(qwen_embedding, "CACHE_PATH", original_cache),
                patch.object(qwen_embedding, "encode_texts", side_effect=fake_encode),
                patch.object(qwen_embedding, "model_identity", side_effect=fake_identity),
                patch.object(qwen_embedding, "release_model"),
                patch.object(qwen_embedding, "_FALLBACK_REASON", None),
                patch.object(qwen_embedding, "_FALLBACK_DETAIL", None),
                patch("preprocessing.qwen_reranker.rerank_pairs", return_value=np.ones(24)),
                patch("preprocessing.qwen_reranker.identity", return_value={"model_id": "Qwen/Qwen3-Reranker-8B"}),
                patch("preprocessing.qwen_reranker.release_model"),
                redirect_stdout(logs),
            ):
                result = model_benchmark.benchmark(rows, output_path=successful_path)
                self.assertEqual(result["status"], "completed")
                self.assertNotIn("modernbert", result)
                self.assertEqual(
                    json.loads(successful_path.read_text(encoding="utf-8"))["status"],
                    "completed",
                )

                calibration_fail["value"] = True
                calibration_result = model_benchmark.benchmark(
                    rows,
                    write_threshold=True,
                    output_path=failed_path,
                )
                self.assertEqual(calibration_result["status"], "completed")
                self.assertFalse(
                    calibration_result["candidate_thresholds"]["event_title"][
                        "deployment_ready"
                    ]
                )

                calibration_fail["value"] = False
                fallback_enabled["value"] = True
                fallback_result = model_benchmark.benchmark(
                    rows,
                    write_threshold=True,
                    output_path=fallback_path,
                )

            saved_failure = json.loads(failed_path.read_text(encoding="utf-8"))
            self.assertEqual(saved_failure["status"], "completed")
            self.assertNotIn("modernbert", saved_failure)
            self.assertFalse(
                saved_failure["candidate_thresholds"]["event_title"][
                    "deployment_ready"
                ]
            )
            self.assertEqual(
                saved_failure["candidate_thresholds"]["event_title"]["status"],
                "failed",
            )
            self.assertEqual(
                saved_failure["threshold_write"]["status"],
                "skipped",
            )
            summary = saved_failure["candidate_threshold_summary"]
            self.assertFalse(summary["overall"]["deployment_ready"])
            for task in ("event_title", "event_article"):
                self.assertEqual(summary[task]["status"], "failed")
                self.assertIsNotNone(summary[task]["selected_threshold"])
                self.assertIn("below required 0.9500", summary[task]["failure_reason"])
                self.assertTrue(
                    {"precision", "recall", "f1"}.issubset(
                        summary[task]["holdout"]
                    )
                )
            self.assertFalse(
                (model_cache_dir / "event_similarity_calibration.json").exists()
            )
            saved_fallback = json.loads(fallback_path.read_text(encoding="utf-8"))
            self.assertEqual(fallback_result["status"], "completed")
            self.assertEqual(saved_fallback["status"], "completed")
            self.assertEqual(saved_failure["status"], "completed")
            self.assertEqual(
                saved_fallback["models"]["Qwen/Qwen3-Embedding-8B"]["status"],
                "fallback",
            )
            self.assertEqual(
                saved_fallback["models"]["Qwen/Qwen3-Embedding-8B"][
                    "fallback_failure_reason"
                ],
                "OSError: mock Qwen fallback",
            )
            self.assertEqual(
                saved_fallback["models"][model_benchmark.ec.LEGACY_MODEL_NAME]["status"],
                "failed",
            )
            self.assertEqual(
                saved_fallback["qwen_reranker"]["status"],
                "success",
            )

        events = [
            json.loads(line.removeprefix("[MODEL BENCHMARK] "))
            for line in logs.getvalue().splitlines()
            if line.startswith("[MODEL BENCHMARK] ")
        ]
        self.assertTrue(
            any(
                event["model"] == "Qwen/Qwen3-Embedding-8B"
                and event["status"] == "success"
                for event in events
            )
        )
        self.assertTrue(
            any(
                event["model"] == "Qwen/Qwen3-Embedding-8B"
                and event["status"] == "fallback"
                and event["failure_reason"] == "OSError: mock Qwen fallback"
                for event in events
            )
        )
        self.assertTrue(
            any(
                event["model"] == model_benchmark.ec.LEGACY_MODEL_NAME
                and event["status"] == "failed"
                and "mock model unavailable" in event["failure_reason"]
                for event in events
            )
        )
        self.assertTrue(
            any(
                event["status"] == "threshold_summary"
                and not event["threshold_summary"]["overall"]["deployment_ready"]
                for event in events
            )
        )


if __name__ == "__main__":
    unittest.main()
