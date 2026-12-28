"""The Claude API credit from typed balances and the agents' replies (#115)."""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

import claude_credit as cc
from models import BalanceReading, CreditReading, UsageTurn

UTC = ZoneInfo("UTC")
START, RESET = datetime(2026, 9, 14, 15), datetime(2026, 10, 14, 15)     # 30 days
DAY = timedelta(days=1)


def reply(session, at, agent, usd, provider="anthropic", source="openclaw"):
    n = len(session.new) + session.query(UsageTurn).count()
    session.add(UsageTurn(source=source, session_id="s", turn_key=f"r{n}", project=agent, model_id="claude-sonnet-5",
                          ts=at, provider=provider, cost_usd=usd))
    session.commit()


def balance(session, at, left, credit=None, renews_at=None):
    cc.save_balance(session, left, at, credit, renews_at)


def see(session, now):
    return cc.view(session, now, UTC)


def usd(micro):
    return round(micro / 1e6, 2)


def test_nothing_before_the_first_balance(session):
    out = see(session, START + DAY)
    assert out["reading"] is None and out["agents"] == []
    with pytest.raises(cc.NeedsSetup):
        balance(session, START + DAY, 90)                       # neither the credit nor its renewal
    with pytest.raises(cc.NeedsSetup):
        balance(session, START + DAY, 90, credit=100)           # no renewal


def test_the_renewal_is_carried_by_whole_months(session):
    balance(session, START + DAY, 90, credit=100, renews_at=datetime(2026, 1, 31, 15))
    assert cc.renewal(session, datetime(2026, 2, 1)) == datetime(2026, 2, 28, 15)
    assert cc.renewal(session, datetime(2026, 3, 1)) == datetime(2026, 3, 31, 15)      # not the 28th
    assert cc.renewal(session, datetime(2025, 12, 1)) == datetime(2025, 12, 31, 15)


def test_the_pace_at_a_balance_is_the_balance(session):
    now = START + 15 * DAY
    balance(session, now, 40, credit=100, renews_at=RESET)
    out = see(session, now)
    assert (out["used"], out["left"], out["used_pct"]) == (60_000_000, 40_000_000, 60.0)
    assert out["window"]["elapsed_pct"] == 50.0
    assert (out["pace"]["status"], out["pace"]["delta_pts"]) == ("ahead", 10.0)
    assert usd(out["per_day_to_reset"]) == 2.67                 # 40 over 15 days
    # 4 a day: ten days left
    assert out["pace"]["runs_out_at"].startswith("2026-10-09T15:00")


def test_replies_carry_it_after_the_balance_raised_by_what_they_miss(session):
    reply(session, START + 2 * DAY, "ecu", 10)
    reply(session, START + 4 * DAY, "rex", 10)
    balance(session, START + 5 * DAY, 70, credit=100, renews_at=RESET)      # 30 gone, the replies cost 20
    reply(session, START + 6 * DAY, "ecu", 4)
    out = see(session, START + 7 * DAY)
    assert usd(out["used"]) == 36.0                             # 30 + 4 x 1.5
    assert out["balance"]["raised_pct"] == 50 and usd(out["balance"]["since"]) == 6.0
    assert [(a["name"], usd(a["used"]), a["replies"]) for a in out["agents"]] == [("ecu", 14.0, 2), ("rex", 10.0, 1)]
    assert usd(out["agents_used"]) == 24.0 and usd(out["other_used"]) == 12.0
    # the days run through the balance, and add up to what is spent
    assert usd(sum(d["used"] for d in out["days"])) == 36.0
    assert usd(sum(d["used"] for d in out["days"][:3])) == 15.0             # half of the replies' cost, half of the 30


def test_too_few_replies_raise_nothing(session):
    reply(session, START + DAY, "ecu", 1)
    balance(session, START + 5 * DAY, 70, credit=100, renews_at=RESET)
    reply(session, START + 6 * DAY, "ecu", 2)
    out = see(session, START + 7 * DAY)
    assert usd(out["used"]) == 32.0 and out["balance"]["raised_pct"] == 0


def test_only_replies_the_credit_paid_count(session):
    at = START + 3 * DAY
    reply(session, at, "spark", 9, provider="claude-cli")       # on the Claude plan
    reply(session, at, "old", 9, provider=None)                 # from before the provider was kept
    reply(session, at, "site", 9, source="claude-code")
    reply(session, START - DAY, "ecu", 9)                       # the credit before
    reply(session, at, "ecu", 1)
    balance(session, START + 4 * DAY, 95, credit=100, renews_at=RESET)
    assert [a["name"] for a in see(session, START + 4 * DAY)["agents"]] == ["ecu"]


def test_a_whole_credit_says_where_the_spending_starts(session):
    reply(session, START + DAY, "ecu", 20)                      # paid some other way
    balance(session, START + 3 * DAY, 100, credit=100, renews_at=RESET)
    reply(session, START + 4 * DAY, "rex", 6)
    balance(session, START + 6 * DAY, 88)
    out = see(session, START + 6 * DAY)
    assert [a["name"] for a in out["agents"]] == ["rex"]
    assert out["balance"]["raised_pct"] == 100
    assert usd(out["recent_per_day"]) == 4.0 and out["rate_days"] == 3.0    # 12 over the 3 days it was spent in
    assert [d["used"] for d in out["days"][:3]] == [0, 0, 0]


def test_a_new_cycle_starts_from_nothing_and_keeps_what_was_learnt(session):
    reply(session, START + 2 * DAY, "ecu", 20)
    balance(session, START + 20 * DAY, 70, credit=100, renews_at=RESET)     # x 1.5
    reply(session, RESET + DAY, "ecu", 2)
    out = see(session, RESET + 2 * DAY)
    assert usd(out["used"]) == 3.0 and out["window"]["start"].startswith("2026-10-14T15:00")
    assert out["balance"]["this_cycle"] is False and out["reading"]["stale"] is True
    assert usd(out["agents"][0]["used"]) == 2.0


def test_the_estimate_stops_at_the_credit(session):
    reply(session, START + DAY, "ecu", 50)
    balance(session, START + 3 * DAY, 20, credit=100, renews_at=RESET)
    reply(session, START + 4 * DAY, "ecu", 50)
    out = see(session, START + 5 * DAY)
    assert (out["used_pct"], out["left"]) == (100.0, 0)
    assert usd(sum(d["used"] for d in out["days"])) == 100.0


def test_a_balance_typed_wrong_is_corrected_by_the_next(session):
    at = START + 10 * DAY
    balance(session, at, 100, credit=100, renews_at=RESET)
    balance(session, at + timedelta(minutes=5), 60)             # within the hour: takes its place
    assert session.query(BalanceReading).count() == 1
    balance(session, at + 2 * DAY, 6)                           # 60 meant, found out the day after
    balance(session, at + 3 * DAY, 58)
    out = see(session, at + 3 * DAY)
    assert usd(out["used"]) == 42.0
    assert max(d["used"] for d in out["days"]) < 10_000_000     # the 94 left no step in the curve
    with pytest.raises(ValueError):
        balance(session, at + 4 * DAY, 101)


def test_the_api_takes_a_balance_and_takes_it_back(client):
    url = "/api/credits/anthropic/balance"
    now = datetime.utcnow()
    renews = (now + 10 * DAY).isoformat(timespec="minutes") + "Z"
    assert client.get("/api/credits?provider=anthropic").json()["reading"] is None
    assert client.put(url, json={"usd": None}).status_code == 409
    assert client.put(url, json={"usd": 80}).status_code == 409             # the credit and the renewal first
    first = {"usd": 80, "credit": 100, "renews_at": renews, "at": (now - 3 * DAY).isoformat()}
    assert client.put(url, json=first).json()["left"] == 80_000_000
    assert client.put(url, json=first).status_code == 200                   # sent twice, kept once
    out = client.put(url, json={"usd": 50}).json()
    assert (out["source"], out["left"], out["pace"]["status"]) == ("balance", 50_000_000, "behind")
    assert client.put(url, json={"usd": None}).json()["balance"]["left"] == 80_000_000
    for bad in ({}, {"usd": "x"}, {"usd": -1}, {"usd": 101}, {"usd": 5, "credit": 0}, {"usd": 5, "at": "2019-01-01"},
                {"usd": 5, "at": (now + DAY).isoformat()}, {"usd": 5, "renews_at": "soon"}):
        assert client.put(url, json=bad).status_code == 400, bad


def test_an_admin_key_takes_over(client, engine):
    from sqlmodel import Session
    now = datetime.utcnow()
    with Session(engine) as s:
        s.add(CreditReading(provider="anthropic", used=5_000_000, limit=100_000_000, resets_at=now + 5 * DAY, ts=now))
        s.commit()
    out = client.get("/api/credits?provider=anthropic").json()
    assert out["used"] == 5_000_000 and "source" not in out
