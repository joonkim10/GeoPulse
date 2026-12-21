"""Offline regression tests for selecting the final Stage 3 Responses message."""

import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from analysis import location_fallback as fallback


FIXTURE = (
    Path(__file__).parent
    / "fixtures"
    / "location_stage3_response_43ed36fe5c44.json"
)
DW_URL = (
    "https://www.dw.com/en/are-serbia-and-the-eu-turning-a-new-page/a-80261129"
)


def result_row(event_id, **changes):
    row = {key: "" for key in fallback._CONTRACTS[3]}
    row.update(
        event_id=event_id,
        location_type="unknown",
        confidence=0,
        searchable=True,
    )
    row.update(changes)
    return row


def message(texts, *, role="assistant", status="completed"):
    return {
        "type": "message",
        "role": role,
        "status": status,
        "content": [
            {"type": "output_text", "text": text}
            for text in texts
        ],
    }


def search_call():
    return {
        "type": "web_search_call",
        "status": "completed",
        "action": {"sources": []},
    }


def response(output, citations=()):
    return SimpleNamespace(
        id=None,
        _request_id="offline-test",
        status="completed",
        output=output,
        citations=list(citations),
        usage=SimpleNamespace(input_tokens=100, output_tokens=100),
    )


def run_request(output, event_ids, citations=()):
    api_response = response(output, citations)
    client = SimpleNamespace(
        responses=SimpleNamespace(create=Mock(return_value=api_response))
    )
    stage = fallback.Stage(3, "xai", "grok-4.7", "medium", 3, 1, 180, 40)
    batch = [
        SimpleNamespace(data={"event_id": event_id}) for event_id in event_ids
    ]
    return fallback._request(client, stage, batch, 0)


def fixture_response(fixture):
    message_texts = {
        entry["output_index"]: entry["text"]
        for entry in fixture["message_texts"]
    }
    output = []
    for index, output_type in enumerate(fixture["output_item_types"]):
        if output_type == "message":
            output.append(message([message_texts[index]]))
        elif output_type == "web_search_call":
            output.append(search_call())
        else:
            output.append({"type": output_type})
    return response(output)


class Stage3OutputSelectionTests(unittest.TestCase):
    def test_original_run_uses_only_final_message_after_last_search(self):
        fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
        parsed, log, _ = fallback._request(
            SimpleNamespace(
                responses=SimpleNamespace(
                    create=Mock(return_value=fixture_response(fixture))
                )
            ),
            fallback.Stage(3, "xai", "grok-4.7", "medium", 3, 1, 180, 40),
            [
                SimpleNamespace(data={"event_id": event_id})
                for event_id in fixture["expected_event_ids"]
            ],
            0,
        )

        self.assertIsNone(log["error_code"])
        self.assertEqual(log["intermediate_message_count"], 3)
        self.assertEqual(log["final_message_count"], 1)
        self.assertEqual(log["candidate_output_indices"], [25])
        self.assertEqual(log["final_candidate_output_index"], 25)
        self.assertEqual(log["adopted_output_index"], 25)
        self.assertEqual(log["search_calls"], 9)
        self.assertEqual(
            [item["output_index"] for item in log["excluded_output_items"]],
            [1, 9, 19],
        )
        self.assertTrue(
            all(
                item["reason"] == "message_before_last_web_search"
                for item in log["excluded_output_items"]
            )
        )
        self.assertEqual(
            [row["event_id"] for row in parsed],
            fixture["expected_event_ids"],
        )
        self.assertEqual(
            [row["location_type"] for row in parsed],
            ["unknown", "unknown", "city"],
        )
        self.assertEqual(parsed[2]["confidence"], 0.88)

    def test_missing_final_event_id_fails_closed(self):
        output = [
            search_call(),
            message([json.dumps({"results": [result_row("97")]})]),
        ]
        parsed, log, _ = run_request(output, ["97", "99"])

        self.assertIsNone(parsed)
        self.assertEqual(log["error_code"], "invalid_event_ids")
        self.assertEqual(log["missing_event_ids"], ["99"])
        self.assertEqual(log["adopted_output_index"], None)

    def test_duplicate_final_event_id_fails_closed(self):
        output = [
            search_call(),
            message(
                [
                    json.dumps(
                        {
                            "results": [
                                result_row("97"),
                                result_row("97"),
                            ]
                        }
                    )
                ]
            ),
        ]
        parsed, log, _ = run_request(output, ["97", "99"])

        self.assertIsNone(parsed)
        self.assertEqual(log["error_code"], "invalid_event_ids")
        self.assertEqual(log["duplicate_event_ids"], ["97"])
        self.assertEqual(log["missing_event_ids"], ["99"])

    def test_multiple_final_messages_after_last_search_are_ambiguous(self):
        output = [
            search_call(),
            message([json.dumps({"results": [result_row("97")]})]),
            message([json.dumps({"results": [result_row("99")]})]),
        ]
        parsed, log, _ = run_request(output, ["97", "99"])

        self.assertIsNone(parsed)
        self.assertEqual(log["error_code"], "ambiguous_final_messages")
        self.assertEqual(log["final_message_count"], 2)
        self.assertEqual(log["candidate_output_indices"], [1, 2])
        self.assertEqual(
            [item["reason"] for item in log["excluded_output_items"]],
            [
                "ambiguous_multiple_final_messages",
                "ambiguous_multiple_final_messages",
            ],
        )

    def test_multiple_json_blocks_inside_final_message_are_rejected(self):
        output = [
            search_call(),
            message(
                [
                    json.dumps({"results": [result_row("97")]}),
                    json.dumps({"results": [result_row("97")]}),
                ]
            ),
        ]
        parsed, log, _ = run_request(output, ["97"])

        self.assertIsNone(parsed)
        self.assertEqual(log["error_code"], "multiple_json_blocks")
        self.assertEqual(log["final_message_count"], 1)
        self.assertIsNone(log["adopted_output_index"])
        self.assertEqual(
            [item["reason"] for item in log["excluded_output_items"]],
            [
                "multiple_json_blocks_in_final_message",
                "multiple_json_blocks_in_final_message",
            ],
        )

    def test_single_final_json_after_search_is_accepted(self):
        text = json.dumps(
            {"results": [result_row("97"), result_row("99")]}
        )
        parsed, log, _ = run_request(
            [search_call(), message([text])],
            ["97", "99"],
        )

        self.assertIsNone(log["error_code"])
        self.assertEqual([row["event_id"] for row in parsed], ["97", "99"])
        self.assertEqual(log["intermediate_message_count"], 0)
        self.assertEqual(log["final_message_count"], 1)
        self.assertEqual(log["adopted_output_index"], 1)

    @patch("config.LOCATION_SEARCH_SOURCE_VALIDATION_ENABLED", True)
    def test_final_location_still_fails_without_verified_citation(self):
        row = result_row(
            "126",
            location_type="city",
            location_name="Belgrade",
            city="Belgrade",
            country="Serbia",
            country_code="RS",
            confidence=0.88,
            evidence="A meeting in Belgrade took place.",
            reason="The article locates the meeting in Belgrade.",
            searchable=True,
            source_url=DW_URL,
        )
        parsed, log, citations = run_request(
            [
                search_call(),
                message([json.dumps({"results": [row]})]),
            ],
            ["126"],
        )

        self.assertIsNone(log["error_code"])
        with self.assertRaisesRegex(ValueError, "uncited_source"):
            fallback._check(
                fallback.Stage(3, "xai", "grok-4.7", "medium", 3, 1, 180, 40),
                SimpleNamespace(data={"event_id": "126"}),
                parsed[0],
                citations,
                SimpleNamespace(fetch=Mock()),
            )


if __name__ == "__main__":
    unittest.main()
