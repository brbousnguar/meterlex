"""Metered credits: ElevenLabs readings in, the month, pace and projection out (#73)."""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlmodel import Session, select

from models import CreditDay, CreditKey, CreditReading, Machine
import credits
import ingest
import machines

PARIS = ZoneInfo("Europe/Paris")
RESET = datetime(2026, 11, 8, 10, 6)          # naive UTC
START = datetime(2026, 10, 8, 10, 6)


def _epoch(dt: datetime) -> float:
    return dt.replace(tzinfo=timezone.utc).timestamp()


def _machine(session, name="mini"):
    machines.create(session, name)
    return session.get(Machine, name)


def _reading(ts: datetime, used: int, limit: int = 100_000, reset: datetime = RESET, days=None, keys=None) -> dict:
    r = {"provider": "elevenlabs", "used": used, "limit": limit, "resets_at": _epoch(reset),
         "ts": ts.isoformat(), "plan": "creator", "days": days or []}
    if keys is not None:
        r["keys"] = keys
    return r


def test_a_reading_is_stored_once_and_its_days_take_the_latest_figure(session):
    m = _machine(session)
    ts = START + timedelta(days=3)
    first = _reading(ts, 900, days=[{"day": "2026-10-09", "used": 400}, {"day": "2026-10-10", "used": 500}])
    assert ingest.ingest_credits(session, m, [first]) == {"inserted": 1, "unchanged": 0, "rejected": 0, "days": 2}
    again = _reading(ts, 900, days=[{"day": "2026-10-10", "used": 650}])
    assert ingest.ingest_credits(session, m, [again])["unchanged"] == 1
    assert session.get(CreditDay, ("elevenlabs", "2026-10-10")).used == 650
    bad = [{**first, "provider": "other"}, {**first, "used": -1}, {**first, "days": [{"day": "10/10", "used": 1}]},
           {k: v for k, v in first.items() if k != "limit"}]
    assert ingest.ingest_credits(session, m, bad)["rejected"] == 4
    assert len(session.exec(select(CreditReading)).all()) == 1


def test_the_month_runs_from_the_reset_before_to_the_reset_ahead():
    assert credits.month_before(datetime(2026, 11, 8, 10, 6)) == datetime(2026, 10, 8, 10, 6)
    assert credits.month_before(datetime(2026, 3, 31)) == datetime(2026, 2, 28)
    assert credits.month_before(datetime(2026, 1, 15)) == datetime(2025, 12, 15)
    assert credits.month_after(datetime(2026, 1, 31)) == datetime(2026, 2, 28)


def test_pace_projection_and_the_day_the_credits_run_out(session):
    m = _machine(session)
    read = START + timedelta(days=10)
    ingest.ingest_credits(session, m, [_reading(read, 60_000, days=[{"day": "2026-10-17", "used": 7_000}])])
    v = credits.view(session, read + timedelta(minutes=5), PARIS)
    assert v["used"] == 60_000 and v["left"] == 40_000 and v["used_pct"] == 60.0 and v["plan_label"] == "Creator"
    assert v["window"]["start"] == "2026-10-08T10:06:00Z" and v["window"]["reset"] == "2026-11-08T10:06:00Z"
    p = v["pace"]
    assert p["status"] == "ahead" and p["per_day"] == 6_000
    assert p["projected_used"] == 186_000
    # 40,000 left at 6,000 a day: six days and sixteen hours after the reading
    assert p["runs_out_at"] == "2026-10-25T02:06:00Z"
    assert v["days"][0]["day"] == "2026-10-08" and v["days"][-1]["day"] == "2026-11-08" and len(v["days"]) == 32
    assert next(d for d in v["days"] if d["day"] == "2026-10-17")["used"] == 7_000
    assert v["recent_per_day"] == 1_000 and v["reading"]["stale"] is False


def test_a_slow_month_lands_under_the_limit_and_a_young_one_makes_no_projection(session):
    m = _machine(session)
    ingest.ingest_credits(session, m, [_reading(START + timedelta(hours=6), 5_000)])
    young = credits.view(session, START + timedelta(hours=6), PARIS)["pace"]
    assert young["projected_used"] is None and young["runs_out_at"] is None
    ingest.ingest_credits(session, m, [_reading(START + timedelta(days=20), 20_000)])
    p = credits.view(session, START + timedelta(days=20), PARIS)["pace"]
    assert p["status"] == "behind" and p["runs_out_at"] is None and p["projected_pct"] == 31.0


def test_a_reading_from_before_the_reset_gives_no_figure_for_the_new_month(session):
    m = _machine(session)
    ingest.ingest_credits(session, m, [_reading(RESET - timedelta(minutes=30), 99_000)])
    v = credits.view(session, RESET + timedelta(minutes=10), PARIS)
    assert v["window"]["reset_passed"] is True and v["window"]["start"] == "2026-11-08T10:06:00Z"
    assert v["used"] is None and v["pace"] is None and v["reading"]["stale"] is False


def test_the_api_takes_credits_beside_turns(client, engine):
    with Session(engine) as session:
        key = machines.create(session, "mini")
    now = datetime.utcnow().replace(microsecond=0)
    body = {"turns": [], "credits": [_reading(now, 1_000, reset=now + timedelta(days=12))]}
    r = client.post("/api/ingest", json=body, headers={"Authorization": f"Bearer {key}"})
    assert r.status_code == 200 and r.json()["credits"]["inserted"] == 1
    assert client.post("/api/ingest", json={"turns": [], "credits": {}},
                       headers={"Authorization": f"Bearer {key}"}).status_code == 400
    v = client.get("/api/credits").json()
    assert v["label"] == "ElevenLabs" and v["used"] == 1_000 and v["limit"] == 100_000
    assert client.get("/api/credits?provider=nope").status_code == 404


def test_no_reading_yet(client):
    assert client.get("/api/credits").json()["reading"] is None


# the month by API key (#99)
SITE = {"name": "site", "used": 50_000, "cap": 60_000}
APP = {"name": "app", "used": 10_000}
IDLE = {"name": "idle", "used": 0, "cap": 5_000}


def test_a_reading_by_key_replaces_the_keys_before_it_and_a_late_older_one_does_not(session):
    m = _machine(session)
    read = START + timedelta(days=10)
    ingest.ingest_credits(session, m, [_reading(read, 60_000, keys=[SITE, APP])])
    ingest.ingest_credits(session, m, [_reading(read + timedelta(minutes=15), 60_100, keys=[{**SITE, "used": 50_100}])])
    rows = session.exec(select(CreditKey)).all()
    assert [(k.name, k.used, k.cap) for k in rows] == [("site", 50_100, 60_000)]   # "app" went with the newer reading
    ingest.ingest_credits(session, m, [_reading(read + timedelta(minutes=5), 60_050, keys=[APP])])
    assert [k.name for k in session.exec(select(CreditKey)).all()] == ["site"]
    ingest.ingest_credits(session, m, [_reading(read + timedelta(minutes=30), 60_200)])  # an old collector: keys stay
    assert len(session.exec(select(CreditKey)).all()) == 1
    bad = [_reading(read + timedelta(hours=1), 1, keys=k) for k in
           ({"site": 1}, [{"name": "", "used": 1}], [{"name": "a\nb", "used": 1}], [{"name": "x", "used": -1}],
            [{"name": "x", "used": 1}, {"name": "x", "used": 2}], [{"name": "x", "used": 1, "cap": "lots"}])]
    assert ingest.ingest_credits(session, m, bad)["rejected"] == 6


def test_each_key_is_laid_against_its_own_cap(session):
    m = _machine(session)
    read = START + timedelta(days=10)
    ingest.ingest_credits(session, m, [_reading(read, 60_000, keys=[SITE, APP, IDLE])])
    v = credits.view(session, read + timedelta(minutes=5), PARIS)
    assert [k["name"] for k in v["keys"]] == ["site", "app", "idle"]
    site, app, idle = v["keys"]
    assert site["used_pct"] == 83.3 and site["share_pct"] == 83.3 and site["status"] == "ahead"
    # 5,000 a day: 155,000 by the reset, and the cap's last 10,000 gone two days after the reading
    assert site["projected_used"] == 155_000 and site["projected_pct"] == 258.3
    assert site["runs_out_at"] == "2026-10-20T10:06:00Z"
    assert app["cap"] is None and app["used_pct"] is None and app["status"] is None
    assert app["projected_used"] == 31_000 and app["runs_out_at"] is None
    assert idle["used_pct"] == 0.0 and idle["status"] == "behind" and idle["runs_out_at"] is None


def test_a_key_at_its_cap_is_used_up_and_keys_end_with_their_month(session):
    m = _machine(session)
    read = START + timedelta(days=10)
    ingest.ingest_credits(session, m, [_reading(read, 60_000, keys=[{**SITE, "used": 60_000}])])
    assert credits.view(session, read, PARIS)["keys"][0]["runs_out_at"] == "2026-10-18T10:06:00Z"
    assert credits.view(session, RESET + timedelta(minutes=10), PARIS)["keys"] == []


def _month(m, session, reset, limit, readings, plan="creator", **extra):
    """Readings of one month: (ts, used) pairs."""
    rows = [{**_reading(ts, used, limit=limit, reset=reset), "plan": plan, **extra} for ts, used in readings]
    assert ingest.ingest_credits(session, m, rows)["inserted"] == len(rows)


def test_the_plan_billing_is_stored_and_given_back(session):
    m = _machine(session)
    read = START + timedelta(days=2)
    yearly = {"billing": "annual", "refresh": "monthly", "renews_at": _epoch(datetime(2027, 11, 27, 13, 47)),
              "price_cents": 26400, "currency": "usd"}
    assert ingest.ingest_credits(session, m, [{**_reading(read, 10), **yearly}])["inserted"] == 1
    b = credits.view(session, read, PARIS)["billing"]
    assert b == {"period": "annual", "refresh": "monthly", "renews_at": "2027-11-27T13:47:00Z",
                 "price_cents": 26400, "currency": "usd"}
    bad = [{**_reading(read + timedelta(minutes=i + 1), 10), **change} for i, change in enumerate(
        [{"billing": "weekly"}, {"refresh": "daily"}, {"currency": "USD"}, {"price_cents": -1}])]
    assert ingest.ingest_credits(session, m, bad)["rejected"] == 4
    assert credits.view(session, read, PARIS)["billing"]["period"] == "annual"


def test_an_old_reading_has_no_billing_and_a_first_month_no_split(session):
    m = _machine(session)
    read = START + timedelta(days=2)
    ingest.ingest_credits(session, m, [_reading(read, 10)])
    v = credits.view(session, read, PARIS)
    assert v["billing"] is None and v["split"] is None


def test_the_month_splits_into_the_plans_credits_and_what_was_carried_over(session):
    """The 2026-11-27 move to a yearly plan, as the readings saw it."""
    m = _machine(session)
    oct_reset, nov_reset, dec_reset = datetime(2026, 11, 8, 10, 6), datetime(2026, 12, 8, 10, 6), \
        datetime(2026, 12, 27, 13, 47)
    _month(m, session, oct_reset, 127_544, [(datetime(2026, 10, 25), 90_000), (datetime(2026, 11, 8, 10), 126_805)])
    _month(m, session, nov_reset, 121_739, [(datetime(2026, 11, 8, 10, 15), 0), (datetime(2026, 11, 27, 13, 39), 32_143)])
    now = datetime(2026, 12, 2, 14, 41)
    _month(m, session, dec_reset, 210_596, [(datetime(2026, 11, 27, 13, 54), 0), (now, 10_941)])
    v = credits.view(session, now, PARIS)
    assert v["split"] == {"plan": 121_000, "carried": 89_596, "plan_used_pct": 9.0}
    assert v["used_pct"] == 5.2                       # the big figure stays against all the month's credits

    # a month whose last reading came days before its end tells nothing; carried credits that
    # expired make a month's figure smaller, so the largest one stands
    later = datetime(2027, 1, 27, 13, 47)
    _month(m, session, later, 160_000, [(datetime(2026, 12, 27, 14), 0), (datetime(2026, 12, 28), 500)])
    v = credits.view(session, datetime(2026, 12, 28), PARIS)
    assert v["split"]["plan"] == 121_000 and v["split"]["carried"] == 39_000


def test_a_split_needs_the_same_tier_and_a_last_reading_near_the_end(session):
    m = _machine(session)
    nov_reset, dec_reset = datetime(2026, 12, 8, 10, 6), datetime(2027, 1, 8, 10, 6)
    _month(m, session, nov_reset, 121_739, [(datetime(2026, 11, 8, 10, 15), 0), (datetime(2026, 12, 1), 30_000)])
    _month(m, session, dec_reset, 200_000, [(datetime(2026, 12, 8, 10, 20), 0)])
    assert credits.view(session, datetime(2026, 12, 8, 11), PARIS)["split"] is None    # read a week early
    _month(m, session, dec_reset, 200_000, [(datetime(2026, 12, 8, 10, 30), 10)], plan="pro")
    assert credits.view(session, datetime(2026, 12, 8, 11), PARIS)["split"] is None


# the Claude API credit (#109): spend since the renewal against the credit, costs that land late,
# and the Console's workspaces against their limits over the calendar month
API_RENEWS = datetime(2027, 1, 14)
API_NOW = datetime(2026, 12, 19, 15, 30)
API_ASOF = datetime(2026, 12, 19, 9, 0)


def _api(ts=API_NOW, used=40_000_000, as_of=API_ASOF, keys=None, limit=200_000_000):
    r = {"provider": "anthropic", "used": used, "limit": limit, "resets_at": _epoch(API_RENEWS),
         "ts": ts.isoformat() + "Z", "days": [{"day": "2026-12-14", "used": 9_000_000},
                                               {"day": "2026-12-18", "used": 11_000_000}],
         "keys": keys if keys is not None else [
             {"name": "agents", "used": 60_000_000, "cap": 160_000_000, "resets_at": _epoch(datetime(2027, 1, 1))},
             {"name": "apps", "used": 3_000_000, "cap": 30_000_000, "resets_at": _epoch(datetime(2027, 1, 1))},
             {"name": "Default", "used": 1_000_000, "resets_at": _epoch(datetime(2027, 1, 1))}]}
    if as_of:
        r["as_of"] = as_of.isoformat() + "Z"
    return r


def test_the_api_credit_runs_from_the_renewal_and_is_paced_where_its_costs_are_complete(session):
    m = _machine(session)
    assert ingest.ingest_credits(session, m, [_api()])["inserted"] == 1
    v = credits.view(session, API_NOW, PARIS, "anthropic")
    assert v["label"] == "Claude API" and v["reading"]["as_of"] == "2026-12-19T09:00:00Z"
    assert v["window"]["start"] == "2026-12-14T00:00:00Z" and v["window"]["reset"] == "2027-01-14T00:00:00Z"
    assert v["used"] == 40_000_000 and v["left"] == 160_000_000 and v["used_pct"] == 20.0
    # 5 days 9 hours of a 31-day cycle are covered by the costs: 17.3 %; now is at 18.2 %
    assert v["pace"]["at_pct"] == 17.3 and v["window"]["elapsed_pct"] == 18.2
    assert v["pace"]["delta_pts"] == 2.7 and v["pace"]["status"] == "ahead"
    assert v["pace"]["per_day"] == round(40_000_000 / (5.375 * 86_400) * 86_400)
    assert v["pace"]["runs_out_at"] is not None and v["pace"]["projected_pct"] > 100
    assert [d["day"] for d in v["days"]][:1] == ["2026-12-14"] and len(v["days"]) == 31
    assert v["split"] is None


def test_the_api_workspaces_are_laid_against_their_limits_over_the_calendar_month(session):
    m = _machine(session)
    ingest.ingest_credits(session, m, [_api()])
    v = credits.view(session, API_NOW, PARIS, "anthropic")
    assert v["keys_window"] == {"start": "2026-12-01T00:00:00Z", "reset": "2027-01-01T00:00:00Z", "elapsed_pct": 59.3}
    by = {k["name"]: k for k in v["keys"]}
    assert [k["name"] for k in v["keys"]] == ["agents", "apps", "Default"]
    assert by["agents"]["used_pct"] == 37.5 and by["agents"]["status"] == "behind"
    assert by["agents"]["share_pct"] == round(100 * 60 / 64, 1)       # of the workspaces' month, not the credit's
    assert by["Default"]["cap"] is None and by["Default"]["used_pct"] is None
    # the next month, before a reading carries it: no workspace figures
    assert credits.view(session, datetime(2027, 1, 1, 0, 30), PARIS, "anthropic")["keys"] == []


def test_the_api_credit_without_a_credit_set_has_spend_but_no_share(session):
    m = _machine(session)
    ingest.ingest_credits(session, m, [_api(limit=0, keys=[])])
    v = credits.view(session, API_NOW, PARIS, "anthropic")
    assert v["used"] == 40_000_000 and v["left"] is None and v["used_pct"] is None and v["pace"] is None


def test_a_reading_without_as_of_is_paced_at_the_reading_and_a_bad_as_of_is_refused(session):
    m = _machine(session)
    assert ingest.ingest_credits(session, m, [_api(as_of=None)])["inserted"] == 1
    v = credits.view(session, API_NOW, PARIS, "anthropic")
    assert v["reading"]["as_of"] is None and v["pace"]["at_pct"] == v["window"]["elapsed_pct"]
    bad = _api(ts=API_NOW + timedelta(minutes=15))
    bad["as_of"] = "yesterday"
    assert ingest.ingest_credits(session, m, [bad])["rejected"] == 1


def test_the_api_takes_the_claude_api_credit(client, engine):
    with Session(engine) as session:
        key = machines.create(session, "mini")
    now = datetime.utcnow().replace(microsecond=0)
    reading = _api(ts=now, as_of=now - timedelta(hours=6), keys=[])
    reading["resets_at"] = _epoch(now + timedelta(days=10))
    r = client.post("/api/ingest", json={"turns": [], "credits": [reading]}, headers={"Authorization": f"Bearer {key}"})
    assert r.status_code == 200 and r.json()["credits"]["inserted"] == 1
    v = client.get("/api/credits?provider=anthropic").json()
    assert v["label"] == "Claude API" and v["used"] == 40_000_000 and v["limit"] == 200_000_000
    assert client.get("/api/credits").json()["reading"] is None           # ElevenLabs keeps its own
