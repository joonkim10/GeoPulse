"""Offline coverage for the importance gate. All model results are test doubles."""

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from analysis import local_llm, news_importance_verifier as verifier
import main as pipeline_main
from preprocessing import calibrate_news_filter as calibration
from preprocessing import qwen_embedding, semantic_filter as sf


class ImportanceCalibrationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "semantic_filter_calibration.json"
        self.enterContext(patch.dict(os.environ, GEOPULSE_SEMANTIC_CALIBRATION_PATH=str(self.path)))
        self.enterContext(patch.object(sf.runtime, "preferred_device", return_value="cuda"))
        self.logs = self.enterContext(redirect_stdout(io.StringIO()))
        self.query = qwen_embedding.model_identity("importance_query")
        self.document = qwen_embedding.model_identity("importance_document", prompt_role="Document")
        self.payload = {
            "schema_version": 1, "identity": self.query, "document_identity": self.document,
            "deployment_ready": True,
            "thresholds": {
                "pass_prob": 0.9, "drop_prob": -1.0, "min_margin": 0.05,
                "floor": -1.0, "min_peak": 0.0, "min_title_words": 0,
            },
        }
        self.rows = [
            {"article": {"uuid": str(i), "title": f"Example article {i}"},
             "important": i % 2 == 0, "label_source": "human_reviewed"}
            for i in range(60)
        ]

    def test_unsafe_calibration_fails_closed_with_explanation(self):
        self.assertIsNone(sf.load_calibration())
        self.assertIn("status=missing", self.logs.getvalue())
        for data, diagnostic in (
            ("{", "JSONDecodeError"),
            ("[]", "invalid_format"),
            (json.dumps(dict(self.payload, deployment_ready=False)), "not_deployment_ready"),
            (json.dumps(dict(self.payload, identity=dict(self.query, revision="other"))), "identity_mismatch"),
            (json.dumps(dict(self.payload, document_identity=self.query)), "document_identity_mismatch"),
            (json.dumps(dict(self.payload, thresholds={})), "invalid_thresholds"),
        ):
            with self.subTest(diagnostic=diagnostic):
                self.path.write_text(data)
                self.assertIsNone(sf.load_calibration())
                self.assertIn("status=" + diagnostic, self.logs.getvalue().splitlines()[-1])
        for bad in (True, float("nan"), float("inf"), -1, 1.01, "0.9"):
            thresholds = dict(self.payload["thresholds"], pass_prob=bad)
            self.path.write_text(json.dumps(dict(self.payload, thresholds=thresholds)))
            self.assertIsNone(sf.load_calibration())

    def test_only_matching_calibration_can_release_a_high_score_from_review(self):
        score = dict(
            has_title=True, title_words=6, kw_hit=False, semantic_score=0.8,
            max_any_score=0.8, category="politics", secondary_category="economy",
            best_relevant_category="politics", semantic_margin=0.2, category_margin=0.1,
            relevance_prob=0.99, peak=0.1, irrelevant_score=0.6, irrelevant_category="sports",
            category_scores={}, irrelevant_scores={},
        )
        articles = [{"title": "Example story"}]
        with patch.object(sf, "score_articles", return_value=[score]):
            result = sf.analyze_news(articles, show_all=False)
            self.assertFalse(result["review"][0]["importance_calibrated"])
            self.assertFalse(result["passed"] or result["dropped"])
            self.path.write_text(json.dumps(self.payload))
            result = sf.analyze_news(articles, show_all=False)
            self.assertTrue(result["passed"][0]["importance_calibrated"])
            self.assertEqual(result["passed"][0]["status"], "passed")
            invalid = dict(self.payload, identity=dict(self.query, task="event_title"))
            result = sf.analyze_news(articles, calibration=invalid, show_all=False)
            self.assertEqual(len(result["review"]), 1)

    def test_dataset_validation_precedes_inference(self):
        ai = [dict(row, label_source="ai_reviewed") for row in self.rows]
        with patch.object(sf, "score_articles") as score:
            for rows in (
                ai, self.rows[:10], self.rows + [self.rows[0]],
                [dict(r, important=True) for r in self.rows],
                [dict(r, important="false") for r in self.rows],
            ):
                with self.assertRaises(ValueError):
                    calibration.calibrate(rows)
            source = self.root / "ai.json"
            source.write_text(json.dumps(ai))
            with patch("sys.argv", ["calibrate", str(source), "--check-only"]):
                with self.assertRaises(SystemExit) as caught:
                    calibration.main()
            self.assertEqual(caught.exception.code, 1)
            self.assertFalse(json.loads(self.logs.getvalue())["ready_for_calibration"])
            self.assertFalse(self.path.exists())
            score.assert_not_called()

    def test_metrics_include_f1_for_non_perfect_predictions(self):
        labels = calibration.np.asarray([True, True, False, False])
        predicted = calibration.np.asarray([True, False, True, False])
        metrics = calibration._metrics(labels, predicted)
        self.assertEqual(
            (metrics["precision"], metrics["recall"], metrics["f1"]),
            (0.5, 0.5, 0.5),
        )

    def test_holdout_failure_keeps_current_thresholds_and_event_path_is_protected(self):
        source = self.root / "labels.json"
        source.write_text(json.dumps(self.rows))
        self.path.write_text("previous")
        event = self.root / "event_similarity_calibration.json"
        event.write_text("event")
        scores = []
        for index, row in enumerate(self.rows):
            positive = row["important"] != calibration._holdout(row["article"], index, 0.2)
            scores.append({"relevance_prob": float(positive), "semantic_margin": float(positive)})
        with (
            patch.object(sf, "score_articles", return_value=scores) as score,
            redirect_stderr(io.StringIO()),
        ):
            for path in (self.path, event, source):
                with patch("sys.argv", ["calibrate", str(source), "--output", str(path)]):
                    with self.assertRaises(SystemExit):
                        calibration.main()
        self.assertEqual(score.call_count, 1)
        self.assertEqual(self.path.read_text(), "previous")
        self.assertEqual(event.read_text(), "event")
        self.assertEqual(json.loads(source.read_text()), self.rows)

    def test_verified_labels_write_separate_matching_calibration(self):
        source = self.root / "labels.json"
        source.write_text(json.dumps(self.rows))
        scores = [
            {"relevance_prob": float(r["important"]), "semantic_margin": float(r["important"])}
            for r in self.rows
        ]
        with patch.object(sf, "score_articles", return_value=scores), patch("sys.argv", ["calibrate", str(source)]):
            calibration.main()
        result = sf.load_calibration()
        self.assertTrue(result["deployment_ready"])
        self.assertEqual(result["train_metrics"]["f1"], 1.0)
        self.assertEqual(result["holdout_metrics"]["precision"], 1.0)
        self.assertEqual(result["holdout_metrics"]["recall"], 1.0)
        self.assertEqual(result["holdout_metrics"]["f1"], 1.0)
        self.assertEqual(result["identity"], self.query)
        self.assertEqual(result["document_identity"], self.document)
        self.assertFalse(calibration._meets_precision({"true_positive": 89999, "predicted_pass": 100000}, 0.9))


class LocalReviewTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(redirect_stdout(io.StringIO()))
        self.enterContext(patch.dict(
            os.environ, GEOPULSE_IMPORTANCE_MAX_CALLS="40", GEOPULSE_IMPORTANCE_BATCH_SIZE="4",
            GEOPULSE_IMPORTANCE_MAX_BATCH_SIZE="8", GEOPULSE_IMPORTANCE_RETRIES="1",
        ))
        self.enterContext(patch.object(local_llm, "configured", return_value=True))
        self.enterContext(patch.object(verifier.runtime, "next_batch_size", return_value=4))
        self.enterContext(patch.object(verifier.time, "sleep"))
        self.real_chat = local_llm.chat_json
        self.chat = self.enterContext(patch.object(local_llm, "chat_json"))
        self.response = SimpleNamespace(usage=SimpleNamespace(input_tokens=600, output_tokens=15))

    def items(self, count):
        return {
            "passed": [{"uuid": "pass"}], "dropped": [{"uuid": "drop"}],
            "review": [{"uuid": str(i), "status": "review"} for i in range(count)],
        }

    def test_207_reviews_repeated_empty_outputs_are_not_verdicts(self):
        self.chat.return_value = ({"results": []}, self.response)
        original = self.items(207)
        updated, audit = verifier.verify_uncertain(original, run_id="test")
        self.assertEqual(updated, original)
        self.assertEqual(audit["status"], "failed")
        self.assertEqual((audit["api_calls"], audit["retries"]), (40, 20))
        self.assertEqual(len(audit["failed_batches"]), 20)
        self.assertEqual((audit["input_tokens"], audit["output_tokens"]), (24000, 600))
        self.assertEqual(audit["processed_count"], 0)
        self.assertEqual(audit["uncertain_count"], 0)
        self.assertEqual(audit["unprocessed_count"], 207)
        self.assertEqual(audit["not_attempted_count"], 127)
        self.assertTrue(all(x["verdict"] is None for x in audit["decisions"]))
        self.assertIn("result_count_mismatch", audit["attempt_errors"][0]["code"])
        self.assertFalse(self.chat.call_args.kwargs["allow_cloud_fallback"])
        schema = self.chat.call_args.args[2]["properties"]["results"]
        self.assertEqual((schema["minItems"], schema["maxItems"]), (4, 4))
        ids = [row["article_id"] for row in json.loads(self.chat.call_args.args[1])]
        self.assertEqual(schema["items"]["properties"]["article_id"]["enum"], ids)

    def test_malformed_batches_never_release_an_article(self):
        row = {"article_id": "0", "verdict": "IMPORTANT", "reason": "Evidence"}
        for other in (
            row, dict(row, article_id="unknown"), dict(row, article_id="1", reason=" "),
            dict(row, article_id="1", verdict="PASS"), dict(row, article_id="1", extra="field"),
        ):
            self.chat.return_value = ({"results": [row, other]}, self.response)
            original = self.items(2)
            updated, audit = verifier.verify_uncertain(original)
            self.assertEqual(updated, original)
            self.assertEqual(audit["processed_count"], 0)

    def test_invalid_json_and_truncation_include_usage_without_model_text(self):
        for output, finish, code in (
            ("private invalid JSON", "stop", "invalid_json"),
            ("", "stop", "empty_output"),
            ("partial", "length", "truncated_output"),
        ):
            response = SimpleNamespace(
                output_text=output, usage=self.response.usage, geopulse_finish_reason=finish,
                status="incomplete" if finish == "length" else "completed",
            )
            with patch.object(local_llm, "_Responses") as responses:
                responses.return_value.create.return_value = response
                with self.assertRaises(local_llm.StructuredOutputError) as caught:
                    self.real_chat("classify", "[]", verifier.SCHEMA, allow_cloud_fallback=False)
            self.assertEqual(str(caught.exception), code)
            self.assertEqual(caught.exception.usage.output_tokens, 15)

    def test_shuffled_retry_and_budget_limit_distinguish_uncertain_from_unprocessed(self):
        rows = [
            {"article_id": str(i), "verdict": verdict, "reason": f"reason {i}"}
            for i, verdict in enumerate(("IMPORTANT", "NOT_IMPORTANT", "UNCERTAIN", "IMPORTANT"))
        ]
        self.chat.side_effect = [
            local_llm.StructuredOutputError("invalid_json", self.response),
            ({"results": rows[::-1]}, self.response),
        ]
        with patch.dict(os.environ, GEOPULSE_IMPORTANCE_MAX_CALLS="2"):
            updated, audit = verifier.verify_uncertain(self.items(5))
        self.assertEqual([x["uuid"] for x in updated["passed"]], ["pass", "0", "3"])
        self.assertEqual([x["uuid"] for x in updated["dropped"]], ["drop", "1"])
        self.assertEqual([x["uuid"] for x in updated["review"]], ["2", "4"])
        self.assertEqual(updated["review"][0]["importance_validation"]["verdict"], "UNCERTAIN")
        self.assertNotIn("importance_validation", updated["review"][1])
        self.assertEqual(audit["status"], "partial")
        self.assertEqual(audit["reason"], "call_limit")
        self.assertEqual((audit["uncertain_count"], audit["unprocessed_count"]), (1, 1))
        self.assertEqual(audit["output_tokens"], 30)
        self.assertEqual(audit["attempt_errors"][0]["code"], "invalid_json")
        self.assertIn("invalid_json", self.chat.call_args.args[0])
        self.assertFalse(audit["failed_batches"])

    def test_no_calls_or_all_uncertain_never_means_approved(self):
        original = self.items(1)
        with patch.dict(os.environ, GEOPULSE_IMPORTANCE_MAX_CALLS="0"):
            updated, audit = verifier.verify_uncertain(original)
        self.chat.assert_not_called()
        self.assertEqual(updated, original)
        self.assertEqual(audit["unprocessed_count"], 1)
        self.chat.return_value = (
            {"results": [{"article_id": "0", "verdict": "UNCERTAIN", "reason": "No evidence"}]},
            self.response,
        )
        updated, audit = verifier.verify_uncertain(original)
        self.chat.assert_called_once()
        self.assertEqual(audit["uncertain_count"], 1)
        self.assertEqual(audit["unprocessed_count"], 0)
        self.assertEqual(len(updated["review"]), 1)
        self.assertEqual(updated["passed"], original["passed"])

    def test_direct_classification_maps_schema_verdicts_to_pipeline_statuses(self):
        articles = [
            {"uuid": "important", "title": "Major policy decision"},
            {"uuid": "not-important", "title": "Routine lifestyle story"},
            {"uuid": "uncertain", "title": "Insufficient article details"},
        ]
        rows = [
            {"article_id": "important", "verdict": "IMPORTANT", "reason": "Major policy event"},
            {"article_id": "not-important", "verdict": "NOT_IMPORTANT", "reason": "Routine item"},
            {"article_id": "uncertain", "verdict": "UNCERTAIN", "reason": "Details are missing"},
        ]
        self.chat.return_value = ({"results": rows}, self.response)

        updated, audit = verifier.classify_articles(articles, run_id="direct-run")

        self.assertEqual([row["uuid"] for row in updated["passed"]], ["important"])
        self.assertEqual([row["uuid"] for row in updated["dropped"]], ["not-important"])
        self.assertEqual([row["uuid"] for row in updated["review"]], ["uncertain"])
        self.assertEqual(updated["review"][0]["importance_validation"]["verdict"], "UNCERTAIN")
        self.assertEqual(audit["importance_mode"], "direct_llm")
        self.assertEqual(audit["stage"], "news_importance_classification")
        self.assertEqual(audit["processed_count"], 3)
        self.assertFalse(self.chat.call_args.kwargs["allow_cloud_fallback"])
        self.assertEqual(self.chat.call_args.kwargs["name"], "news_importance_classification")

    def test_direct_classification_requires_qwen_27b_model_identity(self):
        with patch.object(local_llm, "model_id", return_value="other/local-model"):
            with self.assertRaisesRegex(ValueError, "requires Qwen/Qwen3.5-27B-GPTQ-Int4"):
                verifier.classify_articles([{"uuid": "article", "title": "Article"}])
        self.chat.assert_not_called()


class DirectImportancePipelineTests(unittest.TestCase):
    def test_direct_mode_skips_importance_embeddings_but_keeps_event_embeddings(self):
        articles = [
            {"uuid": "pass", "title": "Important article"},
            {"uuid": "review", "title": "Uncertain article"},
            {"uuid": "drop", "title": "Unimportant article"},
        ]
        results = {
            "passed": [{
                **articles[0], "status": "passed",
                "importance_validation": {"verdict": "IMPORTANT"},
            }],
            "review": [{
                **articles[1], "status": "review",
                "importance_validation": {"verdict": "UNCERTAIN"},
            }],
            "dropped": [{
                **articles[2], "status": "dropped",
                "importance_validation": {"verdict": "NOT_IMPORTANT"},
            }],
        }
        audit = {"status": "completed", "decisions": []}
        call_order = []

        class Context:
            run_id = "direct-run"
            data_dir = Path("/tmp")
            run_dir = Path("/tmp")

            def __init__(self):
                self.written = {}

            def write_json(self, filename, payload):
                self.written[filename] = payload

        context = Context()
        report = {"counts": {"rejected": 0, "pending_review": 1}, "decisions": []}
        with (
            patch.dict(os.environ, GEOPULSE_SEMANTIC_CALIBRATION_PATH="/missing/no-calibration.json"),
            patch.object(verifier, "classify_articles", return_value=(results, audit)) as classify,
            patch.object(sf, "analyze_news") as semantic_filter,
            patch.object(qwen_embedding, "precompute_event_embeddings",
                         side_effect=lambda rows: call_order.append(("event_embeddings", rows))),
            patch.object(qwen_embedding, "release_model"),
            patch("preprocessing.local_model_runtime.sleep_local_inference_server",
                  side_effect=lambda: call_order.append(("sleep_vllm", None))),
            patch("preprocessing.review_triage.select_approved_review_articles",
                  return_value=([], report)),
            patch("collectors.news.save_news"),
        ):
            candidates = pipeline_main._filter_articles(
                articles, context, importance_mode="direct_llm"
            )

        classify.assert_called_once_with(
            articles,
            run_id="direct-run",
            importance_mode="direct_llm",
            stage="news_importance_classification",
        )
        semantic_filter.assert_not_called()
        self.assertEqual([row["uuid"] for row in candidates], ["pass"])
        self.assertEqual(call_order[0], ("sleep_vllm", None))
        self.assertEqual(
            [row["uuid"] for row in call_order[1][1]],
            ["pass", "review"],
        )
        self.assertEqual(context.written["news_importance_audit.json"]["importance_mode"], "direct_llm")
