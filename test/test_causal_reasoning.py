import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from analysis import causal_reasoning as c
from pipeline.run_context import RunContext


def event(key, title, day):
    return {"event_id": key, "title": title, "occurred_at": f"2026-12-{day:02d}",
            "articles": [{"uuid": key, "title": title, "publisher": "News"}]}


def example():
    events = [event("a", "Export restrictions caused a shipping shortage", 1),
              event("b", "Shipping shortage forced a factory shutdown", 2),
              event("c", "Factory shutdown", 3)]
    candidate = {"event_a_id": "a", "event_b_id": "c", "intermediate_candidates": ["b"]}
    data = c.payload(candidate, {e["event_id"]: e for e in events})
    row = {"verdict": "CAUSAL", "direction": "A_TO_B", "intermediate_event_ids": ["b"],
           "explanation_ko": "수출 제한으로 부품 공급이 중단됐다.", "mechanism": "부품 부족",
           "facts": ["운송 차질"], "inferences": [], "alternative_causes": [], "common_cause": "",
           "evidence": [{"event_id": e["event_id"], "article_id": e["event_id"], "quote": e["title"],
                         "occurrence_date": "", "supports_next": e["event_id"] != "c"} for e in events]}
    return events, data, row


def test_low_overlap_and_indirect_candidates():
    events, data, row = example()
    candidates = c.discover(events, [])
    assert any(c.v.ids(x) == ("a", "c") and "b" in x["intermediate_candidates"] for x in candidates)
    assert c.valid(row, data)
    assert c.decide(row, row, data)[0] == "CONFIRMED"
    weak = {**row, "evidence": [{**item, "quote": item["quote"].split(" caused")[0]}
                                for item in row["evidence"]]}
    assert c.valid(weak, data)
    assert c.decide(weak, weak, data)[0] == "REVIEW"
    for change in ({"direction": "B_TO_A"}, {"alternative_causes": ["파업"]},
                   {"common_cause": "전쟁"}, {"intermediate_event_ids": []}):
        assert c.decide(row, {**row, **change}, data)[0] == "REVIEW"
    data["events"]["b"]["occurred_at"] = None
    assert c.decide(row, row, data)[0] == "REVIEW"
    data["events"]["b"]["occurred_at"] = "2026-12-04"
    assert c.decide(row, row, data)[0] == "REVIEW"
    row["evidence"][0]["quote"] = "invented"
    assert not c.valid(row, data)


def test_blind_verification_retry_cost_and_reuse(tmp_path, monkeypatch):
    events, _, row = example()
    ctx = RunContext("causal-test", tmp_path)
    ctx.prepare()
    ctx.write_json("event_relationship_verification_audit.json", {"run_id": ctx.run_id, "comparisons": []})
    clients = {"qwen": Mock(), "luna": Mock()}
    response = SimpleNamespace(output_text=json.dumps(row), usage=SimpleNamespace(
        input_tokens=1000, output_tokens=200, input_tokens_details=SimpleNamespace(cached_tokens=500)))
    clients["qwen"].responses.create.side_effect = [
        response, SimpleNamespace(output_text=json.dumps({"explanation_ko": "검증 이후 작성한 설명"}))
    ]
    error = RuntimeError("limit")
    error.status_code = 429
    clients["luna"].responses.create.side_effect = [error, response]
    sleep = Mock()
    monkeypatch.setattr(c.time, "sleep", sleep)
    monkeypatch.setattr(c, "discover", lambda *args: [{"event_a_id": "a", "event_b_id": "c",
                                                       "intermediate_candidates": ["b"], "priority": 1}])
    c.analyze(ctx, events, c.v.CallBudget(5), clients=clients)
    sleep.assert_called_once_with(1)
    request = clients["luna"].responses.create.call_args.kwargs
    assert request["model"] == "gpt-6-luna"
    assert request["text"]["format"]["strict"]
    assert request["input"] == clients["qwen"].responses.create.call_args_list[0].kwargs["input"]
    assert json.loads(clients["qwen"].responses.create.call_args.kwargs["input"])["verdict"] == "CONFIRMED"
    audit = ctx.read_report("event_relationship_verification_audit.json")
    edge = audit["causal_graph"]["edges"][0]
    assert edge["calls"][-2]["estimated_cost_usd"] == .000155
    assert edge["explanation_ko"] == "검증 이후 작성한 설명"
    assert edge["verdict"] == "CONFIRMED"
    c.validate_graph(audit, events)
    c.analyze(ctx, events, c.v.CallBudget(0), previous=audit, clients={})
    recent = ctx.read_report("event_relationship_verification_audit.json")
    assert recent["causal_graph"]["statistics"]["api_calls"] == 0
    edge["effect_event_id"] = "b"
    with pytest.raises(ValueError):
        c.validate_graph(audit, events)


def test_all_includes_negative_and_cost_limit_stops_retry(tmp_path, monkeypatch):
    events, _, row = example()
    ctx = RunContext("cost-test", tmp_path)
    ctx.prepare()
    ctx.write_json("event_relationship_verification_audit.json", {"run_id": ctx.run_id, "comparisons": []})
    clients = {"qwen": Mock(), "luna": Mock()}
    negative = {**row, "verdict": "NONE", "direction": "UNKNOWN", "intermediate_event_ids": []}
    clients["qwen"].responses.create.return_value = SimpleNamespace(output_text=json.dumps(negative))
    error = RuntimeError("rate limit")
    error.status_code = 429
    clients["luna"].responses.create.side_effect = error
    monkeypatch.setenv("GEOPULSE_CAUSAL_LUNA_MODE", "all")
    monkeypatch.setenv("GEOPULSE_CAUSAL_MAX_COST_USD", "0.002")
    monkeypatch.setattr(c.time, "sleep", Mock())
    with pytest.raises(RuntimeError, match="causal_cost_limit"):
        c.analyze(ctx, events, c.v.CallBudget(10), clients=clients)
    clients["luna"].responses.create.assert_called_once()
    graph = ctx.read_report("event_relationship_verification_audit.json")["causal_graph"]
    assert graph["reserved_or_spent_usd"] <= .002
    assert graph["blocked_reason"] == "causal_cost_limit"
