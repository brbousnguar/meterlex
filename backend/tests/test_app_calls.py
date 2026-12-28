"""The apps' own Claude calls (#119): the CLI's usage events in, one row per call, and the credit by app."""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlmodel import Session, select

import app_calls
import claude_credit as cc
from models import AppCall, UsageTurn

URL = "/api/otel/v1/logs"
START, RESET = datetime(2026, 9, 14, 15), datetime(2026, 10, 14, 15)     # 30 days
DAY = timedelta(days=1)


def attrs(values: dict) -> list:
    """As the CLI writes them: whole numbers as intValue, text as stringValue."""
    kinds = {int: "intValue", float: "doubleValue", str: "stringValue"}
    return [{"key": k, "value": {kinds[type(v)]: v}} for k, v in values.items() if v is not None]


def call(n=1, at="2026-09-20T07:06:21.259Z", **more):
    return attrs({"user.id": "u-secret", "session.id": "s1", "event.name": "api_request", "event.timestamp": at,
                  "event.sequence": 6, "model": "claude-haiku-5-5", "input_tokens": 381, "output_tokens": 4,
                  "cache_read_tokens": 20, "cache_creation_tokens": 10, "cost_usd": 0.0000401,
                  "request_id": f"req_{n}", **more})


def export(*records, app="notes"):
    return {"resourceLogs": [{"resource": {"attributes": attrs({"service.name": app, "os.type": "linux"})},
                              "scopeLogs": [{"scope": {"name": "x"}, "logRecords": [{"attributes": r} for r in records]}]}]}


def rows(engine):
    with Session(engine) as s:
        return s.exec(select(AppCall).order_by(AppCall.id)).all()


def test_a_call_is_kept_under_its_app(client, engine):
    r = client.post(URL, json=export(call()))
    assert (r.status_code, r.json()) == (200, {})
    [row] = rows(engine)
    assert (row.app, row.model_id, row.ts) == ("notes", "claude-haiku-5-5", datetime(2026, 9, 20, 7, 6, 21, 259000))
    assert (row.input_tokens, row.output_tokens, row.cache_read, row.cache_write) == (381, 4, 20, 10)
    assert row.cost_usd == 0.0000401


def test_a_call_sent_twice_counts_once(client, engine):
    client.post(URL, json=export(call(1)))
    client.post(URL, json=export(call(1), call(2), call(2)))
    assert [r.call_id for r in rows(engine)] == ["req_1", "req_2"]


def test_only_the_calls_are_kept(client, engine):
    prompt = attrs({"event.name": "user_prompt", "prompt": "private words", "request_id": "req_9"})
    assert client.post(URL, json=export(prompt, call())).status_code == 200
    [row] = rows(engine)
    assert not {"private words", "u-secret", "s1"} & {str(v) for v in row.model_dump().values()}


def test_a_cli_that_names_no_app_is_not_one(client, engine):
    for name in ("claude-code", "", "../x", "a b"):
        assert client.post(URL, json=export(call(), app=name)).status_code == 200
    assert client.post(URL, json={"resourceLogs": [{"scopeLogs": [{"logRecords": [{"attributes": call()}]}]}]}).status_code == 200
    assert rows(engine) == []


def test_numbers_as_text_and_a_call_without_an_id(client, engine):
    client.post(URL, json=export(call(request_id=None, input_tokens="12", cost_usd="0.5"), call(request_id=None, cost_usd="NaN", **{"event.sequence": 7})))
    a, b = rows(engine)
    assert (a.call_id, a.input_tokens, a.cost_usd) == ("s1:6", 12, 0.5)
    assert (b.call_id, b.cost_usd) == ("s1:7", 0.0)


def test_what_is_not_an_export_is_refused(client, engine):
    assert client.post(URL, json={"resourceLogs": ["x"]}).status_code == 400
    assert client.post(URL, json=[]).status_code == 422
    assert client.post(URL, json={}).status_code == 200
    assert rows(engine) == []


def _spent(session, at, app, usd):
    n = session.query(AppCall).count()
    session.add(AppCall(call_id=f"c{n}", app=app, ts=at, model_id="claude-opus-5-5", cost_usd=usd))
    session.commit()


def _reply(session, at, agent, usd):
    n = session.query(UsageTurn).count()
    session.add(UsageTurn(source="openclaw", session_id="s", turn_key=f"r{n}", project=agent, model_id="claude-sonnet-5",
                          ts=at, provider="anthropic", cost_usd=usd))
    session.commit()


def test_the_credit_by_app(session):
    _reply(session, START + 2 * DAY, "ecu", 20)
    cc.save_balance(session, 70, START + 5 * DAY, 100, RESET)
    _spent(session, START - DAY, "notes", 9)                    # the credit before
    before = cc.view(session, START + 7 * DAY, ZoneInfo("UTC"))
    assert before["apps"] == [] and before["other_used"] == 10_000_000
    _spent(session, START + 6 * DAY, "notes", 1)
    _spent(session, START + 6 * DAY, "notes", 2)
    _spent(session, START + 6 * DAY, "maps", 4)
    out = cc.view(session, START + 7 * DAY, ZoneInfo("UTC"))
    assert [(a["name"], a["used"], a["replies"]) for a in out["apps"]] == [("maps", 4_000_000, 1), ("notes", 3_000_000, 2)]
    assert out["apps_used"] == 7_000_000 and out["other_used"] == 3_000_000
    assert out["apps_from"].startswith("2026-09-13")
    # the agents' list and the estimate of the credit stand as they were
    assert (out["agents"], out["used"], out["pace"]) == (before["agents"], before["used"], before["pace"])
    assert [(d["day"], d["apps"]) for d in out["days"] if d["apps"]] == [
        ("2026-09-20", [{"name": "maps", "used": 4_000_000}, {"name": "notes", "used": 3_000_000}])]
