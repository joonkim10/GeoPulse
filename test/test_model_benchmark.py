import json
import os
import random
import sys
import tempfile
import types
import unittest
from contextlib import closing, redirect_stdout
from datetime import datetime, timezone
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

    def test_embedding_calibration_can_disable_non_qwen_fallback(self):
        requested_model = "Qwen/Qwen3-Embedding-8B"
        fallback_model = "BAAI/bge-large-en-v1.5"
        calls = []

        class FakeLease:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        def load_model(model_id, **_kwargs):
            calls.append(model_id)
            raise OSError("mock Qwen checkpoint unavailable")

        sentence_transformers = types.ModuleType("sentence_transformers")
        sentence_transformers.SentenceTransformer = load_model
        torch = types.ModuleType("torch")
        torch.bfloat16 = "bf16"
        torch.float16 = "fp16"
        torch.float32 = "fp32"
        with (
            patch.dict(
                sys.modules,
                {"sentence_transformers": sentence_transformers, "torch": torch},
            ),
            patch.object(qwen_embedding, "MODEL_ID", requested_model),
            patch.object(qwen_embedding, "FALLBACK_MODEL_ID", fallback_model),
            patch.object(qwen_embedding, "_MODEL", None),
            patch.object(qwen_embedding, "_MODEL_ID", None),
            patch.object(model_benchmark.runtime, "preferred_device", return_value="cuda"),
            patch.object(
                model_benchmark.runtime,
                "gpu_model_lease",
                return_value=FakeLease(),
            ),
        ):
            with self.assertRaisesRegex(OSError, "mock Qwen checkpoint unavailable"):
                qwen_embedding.get_model(allow_fallback=False, require_cuda=True)

        self.assertEqual(calls, [requested_model])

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

    def test_single_signal_holdout_is_diagnostic_only(self):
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
        self.assertIsNone(report["failure_reason"])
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
            "training_f1_then_precision_subject_to_recall",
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

    def test_candidate_threshold_selection_optimizes_training_f1_then_precision(self):
        train_labels = [True] * 100 + [False] * 100
        train_similarities = np.asarray(
            [0.9] * 95 + [0.8] * 5 + [0.8] + [0.1] * 99
        )
        holdout_labels = [True, False]
        holdout_similarities = np.asarray([0.99, 0.0])

        report = model_benchmark._candidate_threshold_report(
            train_labels,
            train_similarities,
            holdout_labels,
            holdout_similarities,
            minimum_recall=0.95,
        )

        eligible = [
            item
            for item in report["threshold_metrics"]
            if item["train"]["recall"] >= 0.95
        ]
        best_training_metrics = max(
            eligible,
            key=lambda item: (
                item["train"]["f1"],
                item["train"]["precision"],
                item["threshold"],
            ),
        )
        self.assertEqual(report["threshold"], 0.8)
        self.assertEqual(report["threshold"], best_training_metrics["threshold"])
        self.assertGreaterEqual(report["train"]["recall"], 0.95)
        self.assertEqual(report["train"]["precision"], 0.9901)
        self.assertEqual(report["train"]["f1"], 0.995)

        different_holdout_report = model_benchmark._candidate_threshold_report(
            train_labels,
            train_similarities,
            [True, True, False, False],
            np.asarray([0.0, 0.0, 1.0, 1.0]),
            minimum_recall=0.95,
        )
        self.assertEqual(different_holdout_report["threshold"], report["threshold"])
        self.assertNotEqual(
            different_holdout_report["holdout"]["recall"],
            report["holdout"]["recall"],
        )

    def test_candidate_threshold_selection_uses_precision_to_break_f1_ties(self):
        threshold, metrics = model_benchmark.calibrate_candidate_threshold(
            [True, True, False, False, False],
            np.asarray([0.9, 0.8, 0.8, 0.8, 0.1]),
            minimum_recall=0.5,
        )

        self.assertEqual(threshold, 0.9)
        self.assertEqual(metrics["recall"], 0.5)
        self.assertEqual(metrics["precision"], 1.0)
        self.assertEqual(metrics["f1"], 0.6667)

    def test_conservative_policy_prefers_full_fit_recall_even_with_lower_f1(self):
        fit_labels = [True] * 100 + [False] * 100
        fit_title = np.asarray([0.9] * 95 + [0.4] * 5 + [0.5] * 10 + [0.1] * 90)
        fit_article = np.asarray([0.4] * 5 + [0.9] * 95 + [0.5] * 10 + [0.1] * 90)
        calibration_labels = [True] * 100 + [False] * 100
        calibration_title = np.asarray(
            [0.9] * 95 + [0.3] * 5 + [0.5] * 10 + [0.05] * 90
        )
        calibration_article = np.asarray(
            [0.3] * 5 + [0.9] * 95 + [0.5] * 10 + [0.05] * 90
        )
        final_labels = [True, True, False, False]
        final_title = np.asarray([0.9, 0.3, 0.5, 0.05])
        final_article = np.asarray([0.3, 0.9, 0.05, 0.5])

        report = model_benchmark._candidate_policy_sweep(
            fit_labels,
            fit_title,
            fit_article,
            calibration_labels,
            calibration_title,
            calibration_article,
            final_labels,
            final_title,
            final_article,
        )

        self.assertEqual(report["targets"], [0.95, 0.97, 0.99, 1.0])
        self.assertEqual(report["selected_target_recall"], 1.0)
        self.assertEqual(report["holdout_use"], "diagnostic_only")
        selected = report["policies"]["1.00"]
        self.assertEqual(selected["thresholds"]["event_title"], 0.4)
        self.assertEqual(selected["thresholds"]["event_article"], 0.4)
        for task in ("event_title", "event_article", "union_or"):
            self.assertEqual(selected["fit"][task]["false_negative_count"], 0)
        self.assertEqual(selected["calibration"]["union_or"]["recall"], 1.0)
        baseline = report["policies"]["0.95"]
        self.assertEqual(baseline["calibration"]["union_or"]["precision"], 1.0)
        self.assertLess(
            selected["calibration"]["union_or"]["f1"],
            baseline["calibration"]["union_or"]["f1"],
        )
        self.assertEqual(
            baseline["calibration"]["candidate_growth_vs_best_single_percent"],
            5.26,
        )

        changed_final_report = model_benchmark._candidate_policy_sweep(
            fit_labels,
            fit_title,
            fit_article,
            calibration_labels,
            calibration_title,
            calibration_article,
            [False, False, False, False],
            np.asarray([1.0, 1.0, 0.0, 0.0]),
            np.asarray([1.0, 1.0, 0.0, 0.0]),
        )
        self.assertEqual(
            changed_final_report["selected_target_recall"],
            report["selected_target_recall"],
        )
        self.assertEqual(
            changed_final_report["selected_thresholds"],
            report["selected_thresholds"],
        )

    def test_conservative_thresholds_recover_the_reported_or_miss(self):
        # The two low fit scores and the two holdout scores are distinct pairs.
        fit_labels = [True] * 33 + [False] * 10
        holdout = [
            {
                "article_a": "Tel Aviv protesters",
                "article_a_details": {"incipit": "Netanyahu calls for protests."},
                "article_b": "Eisenkot responds",
                "article_b_details": {"incipit": "Protesters demand his removal."},
                "same_event": True,
                "relation": "SAME_EVENT",
            },
            {"same_event": True}, {"same_event": True}, {"same_event": False},
        ]
        report = model_benchmark._candidate_policy_sweep(
            fit_labels,
            [0.57387495] * 32 + [0.45152596] + [0.5] * 10,
            [0.57237780] * 32 + [0.44925451] + [0.5] * 10,
            [True, False], [0.9, 0.5], [0.9, 0.5],
            [row["same_event"] for row in holdout],
            [0.54557943, 0.7, 0.1, 0.2],
            [0.54792070, 0.1, 0.7, 0.2],
            holdout_rows=holdout,
        )
        misses = report["policies"]["0.95"]["holdout_union_false_negative_pairs"]
        self.assertEqual(len(misses), 1)
        self.assertIn("Netanyahu", misses[0]["article_a_lead"])
        self.assertEqual(misses[0]["scores"]["event_title"], 0.54557943)
        self.assertAlmostEqual(misses[0]["score_minus_threshold"]["event_article"], -0.0244571)
        self.assertEqual(report["policies"]["1.00"]["holdout_union_false_negative_pairs"], [])
        self.assertEqual(report["selected_thresholds"], {
            "event_title": 0.45152596, "event_article": 0.44925451,
        })

    def test_calibration_failure_cannot_be_rescued_by_holdout(self):
        report = model_benchmark._candidate_policy_sweep(
            [True, False], [0.8, 0.1], [0.7, 0.1],
            [True, False], [0.6, 0.1], [0.5, 0.1],
            [True, False], [1.0, 0.1], [1.0, 0.1],
        )
        self.assertIsNone(report["selected_thresholds"])
        self.assertFalse(report["policies"]["1.00"]["calibration_recall_met"])
        with patch.object(model_benchmark, "_qwen_pair_scores") as encoder:
            result = model_benchmark._evaluate_independent(
                [{"same_event": True}], None, {}, require_cuda=True,
            )
            encoder.assert_not_called()
        self.assertEqual(result["status"], "skipped")

    def test_recall_gates_do_not_use_rounded_display_metrics(self):
        threshold, _ = model_benchmark.calibrate_candidate_threshold(
            [True] * 25000, [0.1] + [0.9] * 24999, minimum_recall=1.0,
        )
        self.assertEqual(threshold, 0.1)
        self.assertEqual(round(18999 / 19999, 4), 0.95)
        self.assertFalse(model_benchmark._recall_met({
            "positive_count": 19999, "true_positive_count": 18999,
        }))

    def test_repeated_pairs_are_excluded_without_moving_the_old_holdout(self):
        rows = [
            {"article_a": a, "article_b": b, "same_event": same}
            for a, b, same in [
                ("B", "  a ", True), ("d", "C", False), ("E", "F", True),
                ("G", "H", False), ("c", "D", False), ("I", "J", True),
                ("A", "B", True), ("K", "L", False),
            ]
        ]
        holdout = [6, 7]
        fit, calibration = model_benchmark._exclude_repeated_pairs(
            rows, [0, 1, 2, 3], [4, 5], holdout,
        )
        self.assertEqual(fit, [2, 3])
        self.assertEqual(calibration, [4, 5])
        self.assertEqual(holdout, [6, 7])

    def test_reviewed_file_rejects_leakage_duplicates_and_invalid_labels(self):
        history = [{"article_a": "Old title", "article_b": "B", "article_a_id": "old-id"}]
        valid = {"article_a": "First", "article_b": "Second", "same_event": True}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "reviewed.json"
            for items, error in [
                ([], "non-empty"),
                ([dict(valid, same_event="false")], "boolean"),
                ([dict(valid, same_event=False)], "positive"),
                ([dict(valid, relation="RELATED_EVENT")], "inconsistent"),
                ([dict(valid, article_a=" OLD   title ")], "overlaps"),
                ([dict(valid, article_b_id="old-id")], "overlaps"),
                ([dict(valid, article_b="")], "empty title"),
                ([valid, dict(valid, article_a="second", article_b="FIRST")], "duplicates"),
            ]:
                with self.subTest(items=items), self.assertRaisesRegex(ValueError, error):
                    path.write_text(json.dumps(items), encoding="utf-8")
                    model_benchmark.load_independent_rows(path, history)
            item = dict(valid, article_a={"title": "First", "incipit": "Lead with period."})
            path.write_text(json.dumps({"pairs": [item]}), encoding="utf-8")
            loaded = model_benchmark.load_independent_rows(path, history)
            self.assertEqual(loaded[0]["article_a_text"], "First. Lead with period.")

    def test_calibration_only_cli_reuses_valid_cache_and_skips_other_models(self):
        rows = [
            {
                "article_a": f"Headline A {index}",
                "article_b": f"Headline B {index}",
                "article_a_text": f"Headline A {index}. Body text A {index}",
                "article_b_text": f"Headline B {index}. Body text B {index}",
                "same_event": index < 12,
            }
            for index in range(24)
        ]
        missing_title = rows[0]["article_a"]
        missing_body = rows[0]["article_a_text"]

        class FakeEmbeddingModel:
            max_seq_length = 32

            def __init__(self):
                self.encoded_texts = []

            def get_embedding_dimension(self):
                return 4

            def encode(self, texts, **_kwargs):
                self.encoded_texts.extend(texts)
                return np.tile(
                    np.asarray([[1.0, 0.0, 0.0, 0.0]], dtype=np.float32),
                    (len(texts), 1),
                )

        model = FakeEmbeddingModel()
        with tempfile.TemporaryDirectory() as directory:
            cache_path = Path(directory) / "qwen.sqlite3"
            output_path = Path(directory) / "calibration.json"
            with (
                patch.object(qwen_embedding, "CACHE_PATH", cache_path),
                patch.object(qwen_embedding, "MODEL_ID", "Qwen/Qwen3-Embedding-8B"),
                patch.object(qwen_embedding, "_MODEL", model),
                patch.object(
                    qwen_embedding,
                    "_MODEL_ID",
                    "Qwen/Qwen3-Embedding-8B",
                ),
                patch.object(qwen_embedding, "_MODEL_REVISION", "test-revision"),
                patch.object(qwen_embedding, "_PRECISION", "fp32"),
                patch.object(qwen_embedding, "OUTPUT_DIMENSIONS", 4),
                patch.object(qwen_embedding, "MAX_LENGTH", 32),
                patch.object(
                    qwen_embedding,
                    "configured_model_id",
                    return_value="Qwen/Qwen3-Embedding-8B",
                ),
                patch.object(
                    qwen_embedding.runtime,
                    "preferred_device",
                    return_value="cuda",
                ),
                patch.object(qwen_embedding.runtime, "log_gpu_stage"),
                patch.object(qwen_embedding.runtime, "next_batch_size", side_effect=lambda current, *_args, **_kwargs: current),
            ):
                for task, missing_text in (
                    ("event_title", missing_title),
                    ("event_article", missing_body),
                ):
                    with (
                        patch.object(
                            qwen_embedding,
                            "_MODEL_REVISION",
                            "stale-revision",
                        ),
                        patch.dict(
                            qwen_embedding.TASK_INSTRUCTIONS,
                            {task: "stale instruction"},
                        ),
                    ):
                        qwen_embedding.encode_texts([missing_text], task=task)
                    model.encoded_texts.clear()
                    valid_texts = [
                        text
                        for text in model_benchmark._embedding_pair_texts(rows, task)
                        if text != missing_text
                    ]
                    qwen_embedding.encode_texts(valid_texts, task=task)
                    model.encoded_texts.clear()

                with (
                    patch.object(sys, "argv", [
                        "model_benchmark.py",
                        "--calibration-only",
                        "--output",
                        str(output_path),
                    ]),
                    patch.object(
                        model_benchmark,
                        "load_rows",
                        return_value=rows,
                    ),
                    patch(
                        "preprocessing.qwen_reranker.rerank_pairs",
                        side_effect=AssertionError("reranker must not run"),
                    ) as rerank,
                    redirect_stdout(StringIO()),
                ):
                    model_benchmark.main()

            report = json.loads(output_path.read_text(encoding="utf-8"))
            self.assertEqual(report["mode"], "calibration_only")
            self.assertEqual(report["status"], "completed")
            self.assertEqual(
                model.encoded_texts,
                [missing_title, missing_body],
            )
            for task in ("event_title", "event_article"):
                cache_info = report["embedding_cache"][task]
                self.assertEqual(cache_info["cache_hits"], 47)
                self.assertEqual(cache_info["cache_miss_texts"], 1)
                self.assertEqual(cache_info["inference_texts"], 1)
                self.assertEqual(cache_info["identity"]["model_id"], "Qwen/Qwen3-Embedding-8B")
                self.assertEqual(cache_info["identity"]["revision"], "test-revision")
                self.assertEqual(cache_info["identity"]["task"], task)
                self.assertEqual(
                    cache_info["identity"]["instruction"],
                    qwen_embedding.TASK_INSTRUCTIONS[task],
                )
            rerank.assert_not_called()
            self.assertEqual(
                report["threshold_write"],
                {"status": "not_requested"},
            )

    def test_warm_cache_cli_freezes_thresholds_and_gates_on_independent_or_only(self):
        history = [
            {"article_a": f"old A {i}", "article_b": f"old B {i}", "same_event": i < 12}
            for i in range(24)
        ]
        reviewed = [
            {"article_a": f"new A {i}", "article_b": f"new B {i}", "same_event": i < 20}
            for i in range(28)
        ]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            external = root / "independent.json"
            report_path = root / "report.json"
            active = root / "event_similarity_calibration.json"
            active.write_text("existing production settings", encoding="utf-8")
            external.write_text(json.dumps(reviewed), encoding="utf-8")
            external_rows = model_benchmark.load_independent_rows(external, history)
            with (
                patch.dict(os.environ, {"GEOPULSE_EMBEDDING_DTYPE": "bf16"}),
                patch.object(model_benchmark.runtime, "MODEL_CACHE_DIR", root),
                patch.object(qwen_embedding, "CACHE_PATH", root / "qwen.sqlite3"),
                patch.object(qwen_embedding, "OUTPUT_DIMENSIONS", 2),
                patch.object(qwen_embedding, "_MODEL", None),
                patch.object(qwen_embedding, "_MODEL_ID", None),
                patch.object(qwen_embedding, "_MODEL_REVISION", None),
                patch.object(qwen_embedding, "_PRECISION", None),
                patch.object(qwen_embedding, "get_model", side_effect=AssertionError("cache miss")),
                patch.object(model_benchmark.runtime, "preferred_device", side_effect=AssertionError("GPU probe")),
                patch("preprocessing.qwen_reranker.rerank_pairs", side_effect=AssertionError("reranker")),
                patch.object(model_benchmark, "load_rows", return_value=history),
                patch.object(sys, "argv", [
                    "model_benchmark.py", "--calibration-only", "--limit", "24",
                    "--independent-eval", str(external), "--output", str(report_path),
                ]),
                redirect_stdout(StringIO()),
            ):
                with closing(qwen_embedding._open_cache()) as db:
                    for task in model_benchmark.CANDIDATE_TASKS:
                        identity = qwen_embedding.model_identity(task, require_cuda=True)
                        self.assertEqual(identity["precision"], "bf16")
                        for text in model_benchmark._embedding_pair_texts(history + external_rows, task):
                            vector = [1, 0]
                            if text.startswith("new B"):
                                i = int(text.rstrip(".").split()[-1])
                                # Complementary signals retrieve 19 of 20 positive pairs.
                                if not (i < 10 if task == "event_title" else 10 <= i < 19):
                                    vector = [0, 1]
                            db.execute(
                                "INSERT INTO embeddings VALUES (?, 2, ?, 0)",
                                (qwen_embedding._vector_key(identity, text),
                                 np.asarray(vector, dtype="<f4").tobytes()),
                            )
                    db.commit()
                model_benchmark.main()
                passed = json.loads(report_path.read_text(encoding="utf-8"))
                # Change only independent labels. A perfect historical holdout
                # must neither rescue an independent failure nor change selection.
                reviewed[0]["same_event"] = False
                reviewed[20]["same_event"] = True
                external.write_text(json.dumps(reviewed), encoding="utf-8")
                model_benchmark.main()
                failed = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual(passed["dataset_pairs"], 24)
            self.assertEqual(passed["candidate_policy_sweep"], failed["candidate_policy_sweep"])
            self.assertEqual(passed["qwen_reranker"]["status"], "skipped")
            independent = passed["independent_evaluation"]
            self.assertEqual(independent["pairs"], 28)
            self.assertEqual(independent["union_or"]["recall"], 0.95)
            self.assertEqual(len(independent["union_false_negative_pairs"]), 1)
            self.assertTrue(passed["candidate_threshold_summary"]["overall"]["deployment_ready"])
            for task in model_benchmark.CANDIDATE_TASKS:
                self.assertLess(independent[task]["recall"], 0.95)
                self.assertEqual(passed["embedding_cache"][task]["inference_texts"], 0)
                self.assertEqual(independent["embedding_cache"][task]["cache_hits"], 56)
                self.assertEqual(independent["embedding_cache"][task]["inference_device"], "cache_only")
            overall = failed["candidate_threshold_summary"]["overall"]
            self.assertEqual(overall["combined_union_holdout"]["recall"], 1.0)
            self.assertEqual(overall["combined_union_independent"]["recall"], 0.9)
            self.assertFalse(overall["deployment_ready"])
            self.assertIn("below required 0.9500", overall["failure_reason"])
            self.assertEqual(active.read_text(encoding="utf-8"), "existing production settings")

    def test_calibration_only_rejects_writes_before_inference(self):
        with self.assertRaisesRegex(ValueError, "--write-threshold"):
            model_benchmark.benchmark([], calibration_only=True, write_threshold=True)
        active = model_benchmark.runtime.MODEL_CACHE_DIR / "event_similarity_calibration.json"
        with self.assertRaisesRegex(ValueError, "active calibration file"):
            model_benchmark.benchmark([], calibration_only=True, output_path=active)
        with self.assertRaisesRegex(ValueError, "independent evaluation file"):
            model_benchmark.benchmark([], independent_eval="pairs.json", output_path="pairs.json")

    def test_cache_miss_without_cuda_stops_before_model_loading(self):
        rows = [
            {"article_a": f"A {i}", "article_b": f"B {i}", "same_event": i < 10}
            for i in range(20)
        ]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "result.json"
            with (
                patch.object(qwen_embedding, "CACHE_PATH", Path(directory) / "cache.db"),
                patch.object(qwen_embedding, "_MODEL", None),
                patch.object(model_benchmark.runtime, "preferred_device", return_value="cpu"),
                patch.dict(sys.modules, {"sentence_transformers": None}),
                self.assertRaisesRegex(RuntimeError, "CUDA is required"),
            ):
                model_benchmark.benchmark(rows, calibration_only=True, output_path=path)
            report = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(report["status"], "failed")
            self.assertEqual(report["threshold_write"]["status"], "not_requested")

    def test_independent_pass_is_not_vetoed_by_diagnostic_holdout(self):
        rows = [{"same_event": True}, {"same_event": False}] * 3
        scores = {
            "event_title": np.array([0.7, 0.1, 0.9, 0.2, 0.5, 0.1]),
            "event_article": np.array([0.6, 0.1, 0.4, 0.2, 0.5, 0.1]),
        }
        identities = {task: {"task": task} for task in scores}

        def encode_reviewed(external, task, *, require_cuda):
            self.assertEqual(len(external), 2)
            return np.array([0.6, 0.2]), {"identity": identities[task]}

        with patch.object(model_benchmark, "_qwen_pair_scores", side_effect=encode_reviewed):
            result = model_benchmark._candidate_results(
                rows, [0, 1], [2, 3], [4, 5], scores, identities,
                [{"same_event": True}, {"same_event": False}], calibration_only=False,
            )
        overall = result["candidate_threshold_summary"]["overall"]
        self.assertEqual(overall["combined_union_holdout"]["recall"], 0.0)
        self.assertEqual(overall["combined_union_independent"]["recall"], 1.0)
        self.assertTrue(overall["deployment_ready"])
        self.assertIsNone(overall["failure_reason"])

    def test_production_retrieval_accepts_either_signal_at_its_floor(self):
        title = np.array([[1, 0.7, 0.3], [0.7, 1, 0.5], [0.3, 0.5, 1]])
        article = np.array([[1, 0.4, 0.6], [0.4, 1, 0.5], [0.6, 0.5, 1]])
        candidates = model_benchmark.ec.find_candidate_pairs(
            title, article, [datetime(2026, 12, 26, tzinfo=timezone.utc)] * 3, 72,
            model_name=model_benchmark.QWEN_EMBEDDING_MODEL,
            candidate_thresholds={"event_title": 0.7, "event_article": 0.6},
        )
        self.assertEqual(candidates, {(0, 1), (0, 2)})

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
        miss_legacy_holdout = {"value": False}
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
            if miss_legacy_holdout["value"] and not fallback_enabled["value"]:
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
                overall = result["candidate_threshold_summary"]["overall"]
                self.assertEqual(overall["combined_union_holdout"]["recall"], 1.0)
                self.assertEqual(overall["status"], "pending_independent_evaluation")
                self.assertFalse(overall["deployment_ready"])
                self.assertEqual(
                    json.loads(successful_path.read_text(encoding="utf-8"))["status"],
                    "completed",
                )

                miss_legacy_holdout["value"] = True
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

                miss_legacy_holdout["value"] = False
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
                "pending_independent_evaluation",
            )
            self.assertEqual(
                saved_failure["threshold_write"]["status"],
                "skipped",
            )
            summary = saved_failure["candidate_threshold_summary"]
            self.assertFalse(summary["overall"]["deployment_ready"])
            self.assertLess(summary["overall"]["combined_union_holdout"]["recall"], 0.95)
            for task in ("event_title", "event_article"):
                self.assertEqual(summary[task]["status"], "pending_independent_evaluation")
                self.assertIsNotNone(summary[task]["selected_threshold"])
                self.assertIn("Independent evaluation required", summary[task]["failure_reason"])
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
