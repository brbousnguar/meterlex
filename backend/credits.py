"""Monthly credits a provider meters for itself: ElevenLabs gives characters
used of the month's limit and the time the count resets, through its own API.

The collector reads that and the daily usage stats; the hub only lays them
against the month. The month runs from the reset before to the reset ahead
(the same day and time a calendar month apart), the pace is an even month,
and the projection carries the month's own rate to the reset.

Each API key can have its own monthly cap (#99), and a capped key stops while
the account still has credits. So the month is also given by key, each laid
against its own cap the same way: the share used, the pace, and when it
reaches the cap at this month's rate.

A month's limit can hold more than the plan gives (#103): ElevenLabs carries the
credits a month left unused into the next one. Nothing in its API tells the two
apart, so the plan's own credits are worked out from the readings: a month's
limit at its start, less what the month before left unused at its last reading.
A late last reading or carried credits that expired can only make that figure
smaller, so the largest one of the last few months on the same tier is taken.
The rest of the limit is what was carried over. The plan's billing (a yearly
plan still refreshes its credits every month) is given as the API reports it.

The Claude API credit (#109) is laid out the same way: a Claude plan's monthly
credit in the Console org, used by the org's spend since the renewal, with the
renewal day set on the collector since no API says it. Two things differ. The
Console's costs land 4 to 24 hours late, so the reading says where they are
complete (`as_of`) and the pace and the rate are measured there, not at the
reading. And its keys are the Console's workspaces, each against the spend limit
set on it, which resets on the 1st of the month, UTC, whatever day the credit
renews: they are laid against that calendar month.
"""
from datetime import date, datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from sqlmodel import Session, select

from models import CreditDay, CreditKey, CreditReading

PROVIDERS = {"elevenlabs": "ElevenLabs", "anthropic": "Claude API"}
CALENDAR_KEYS = {"anthropic"}       # keys whose month is the calendar one, UTC (#109)
DAY = timedelta(days=1)
PACE_BAND = 2.0                     # points either side of the pace that read as "on pace"
STALE_AFTER = timedelta(hours=1)    # the collector reads every 15 minutes
MIN_FOR_PROJECTION = DAY            # a rate from less than a day of the month is noise
RECENT_DAYS = 7
PLAN_MONTHS = 4                     # months whose plan credits are compared (#103)
LAST_READ_GAP = DAY                 # a month's last reading this close to its end tells what it left


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z") if dt else None


def month_before(dt: datetime) -> datetime:
    """The same day and time a month earlier, on the month's last day when it is shorter."""
    y, m = (dt.year, dt.month - 1) if dt.month > 1 else (dt.year - 1, 12)
    for day in (dt.day, 30, 29, 28):
        try:
            return dt.replace(year=y, month=m, day=day)
        except ValueError:
            continue
    raise ValueError(dt)


def month_after(dt: datetime) -> datetime:
    y, m = (dt.year, dt.month + 1) if dt.month < 12 else (dt.year + 1, 1)
    for day in (dt.day, 30, 29, 28):
        try:
            return dt.replace(year=y, month=m, day=day)
        except ValueError:
            continue
    raise ValueError(dt)


def at_or(as_of: Optional[datetime], now: datetime) -> datetime:
    """Where late figures are complete, or now."""
    return min(as_of, now) if as_of else now


def plan_label(plan: Optional[str]) -> Optional[str]:
    """creator → Creator, pro → Pro."""
    return plan.replace("_", " ").capitalize() if plan else None


def _latest(session: Session, provider: str) -> Optional[CreditReading]:
    return session.exec(
        select(CreditReading).where(CreditReading.provider == provider).order_by(CreditReading.ts.desc())
    ).first()


def _days(session: Session, provider: str, first: date, last: date) -> dict:
    rows = session.exec(select(CreditDay).where(
        CreditDay.provider == provider, CreditDay.day >= first.isoformat(), CreditDay.day <= last.isoformat(),
    )).all()
    return {r.day: r.used for r in rows}


def _keys(session: Session, provider: str, resets_at: datetime, start: datetime, reset: datetime,
          elapsed_pct: float, month_used: Optional[int], as_of: Optional[datetime] = None) -> list:
    """The month by key: the rows of this month's latest reading, most used first, each against its cap.
    With as_of, the rate is measured where the figures are complete. month_used None: the keys' sum."""
    rows = session.exec(select(CreditKey).where(
        CreditKey.provider == provider, CreditKey.resets_at == resets_at)).all()
    if month_used is None:
        month_used = sum(k.used for k in rows)
    out = []
    for k in sorted(rows, key=lambda k: (-k.used, k.name)):
        cap = k.cap or None
        used_pct = round(100 * k.used / cap, 1) if cap else None
        key = {"name": k.name, "used": k.used, "cap": cap, "used_pct": used_pct,
               "share_pct": round(100 * k.used / month_used, 1) if month_used else 0.0,
               "status": None, "projected_used": None, "projected_pct": None, "runs_out_at": None}
        if used_pct is not None:
            delta = used_pct - elapsed_pct
            key["status"] = "ahead" if delta > PACE_BAND else "behind" if delta < -PACE_BAND else "on"
        at = min(k.ts, as_of) if as_of else k.ts
        since = (at - start).total_seconds()
        if since >= MIN_FOR_PROJECTION.total_seconds():
            rate = k.used / since
            projected = k.used + rate * (reset - at).total_seconds()
            key["projected_used"] = round(projected)
            if cap:
                key["projected_pct"] = round(100 * projected / cap, 1)
                if k.used >= cap:
                    key["runs_out_at"] = _iso(at)
                elif rate > 0 and projected > cap:
                    key["runs_out_at"] = _iso(at + timedelta(seconds=(cap - k.used) / rate))
        out.append(key)
    return out


def plan_credits(session: Session, r: CreditReading) -> Optional[int]:
    """The plan's own credits a month, from the months before the reading's (see the top), or None."""
    since = r.ts - timedelta(days=31 * (PLAN_MONTHS + 2))
    rows = session.exec(select(CreditReading).where(
        CreditReading.provider == r.provider, CreditReading.ts >= since, CreditReading.ts <= r.ts,
    ).order_by(CreditReading.ts)).all()
    months: dict = {}                   # resets_at → [first reading, last reading]
    for x in rows:
        months.setdefault(x.resets_at, [x, x])[1] = x
    order = sorted(months, key=lambda k: months[k][0].ts)
    found = []
    for before, month in zip(order, order[1:]):
        last, first = months[before][1], months[month][0]
        if first.plan != r.plan or month_before(month) - last.ts > LAST_READ_GAP:
            continue
        found.append(first.limit - max(0, last.limit - last.used))
    best = max(found[-PLAN_MONTHS:], default=None)
    return best if best and 0 < best <= r.limit else None


def billing(r: CreditReading) -> Optional[dict]:
    if not (r.billing or r.refresh):
        return None
    return {"period": r.billing, "refresh": r.refresh, "renews_at": _iso(r.renews_at),
            "price_cents": r.price_cents, "currency": r.currency}


def view(session: Session, now: datetime, tz: ZoneInfo, provider: str = "elevenlabs") -> dict:
    out = {"now": _iso(now), "tz": str(tz), "provider": provider, "label": PROVIDERS[provider],
           "reading": None, "keys": []}
    r = _latest(session, provider)
    if r is None:
        return out
    reset = r.resets_at
    passed = reset <= now                       # the count reset since the last reading
    while reset <= now:
        reset = month_after(reset)
    start = month_before(reset)
    span = (reset - start).total_seconds()
    elapsed_pct = round(100 * min(1.0, (now - start).total_seconds() / span), 1)
    days_left = round((reset - now).total_seconds() / 86400, 2)

    used = None if passed else r.used
    limit = r.limit
    used_pct = round(100 * used / limit, 1) if used is not None and limit else None
    left = max(0, limit - used) if used is not None and limit else None
    out.update({
        "plan": r.plan, "plan_label": plan_label(r.plan),
        "reading": {"at": _iso(r.ts), "machine": r.machine, "stale": now - r.ts > STALE_AFTER,
                    "as_of": _iso(r.as_of)},
        "window": {"start": _iso(start), "reset": _iso(reset), "elapsed_pct": elapsed_pct,
                   "days_left": days_left, "reset_passed": passed},
        "used": used, "limit": limit, "left": left, "used_pct": used_pct,
        "billing": billing(r), "split": None,
    })
    plan = None if passed else plan_credits(session, r)
    if plan:
        out["split"] = {"plan": plan, "carried": limit - plan,
                        "plan_used_pct": round(100 * used / plan, 1) if used is not None else None}

    # the pace is an even month; the rate is the month's own, from the reset to the reading, or to
    # where the figures are complete when they land late (#109): the pace is then taken there too
    pace = None
    at = min(r.ts, r.as_of) if r.as_of else r.ts
    since = (at - start).total_seconds()
    at_pct = elapsed_pct if r.as_of is None else round(100 * min(1.0, max(0.0, since / span)), 1)
    if used is not None and limit:
        pace = {"delta_pts": round(used_pct - at_pct, 1), "at_pct": at_pct, "projected_used": None,
                "projected_pct": None, "runs_out_at": None, "per_day": None}
        pace["status"] = ("ahead" if pace["delta_pts"] > PACE_BAND
                          else "behind" if pace["delta_pts"] < -PACE_BAND else "on")
        if since >= MIN_FOR_PROJECTION.total_seconds():
            rate = used / since                 # credits a second
            pace["per_day"] = round(rate * 86400)
            projected = used + rate * (reset - at).total_seconds()
            pace["projected_used"] = round(projected)
            pace["projected_pct"] = round(100 * projected / limit, 1)
            if used >= limit:
                pace["runs_out_at"] = _iso(at)
            elif rate > 0 and projected > limit:
                pace["runs_out_at"] = _iso(at + timedelta(seconds=(limit - used) / rate))
    out["pace"] = pace
    if provider in CALENDAR_KEYS:
        # the keys' own month, the calendar one: from the 1st, UTC, to the next
        k_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        k_reset = month_after(k_start)
        k_pct = round(100 * (at_or(r.as_of, now) - k_start).total_seconds() / (k_reset - k_start).total_seconds(), 1)
        k_pct = min(100.0, max(0.0, k_pct))
        out["keys_window"] = {"start": _iso(k_start), "reset": _iso(k_reset), "elapsed_pct": k_pct}
        out["keys"] = _keys(session, provider, k_reset, k_start, k_reset, k_pct, None, r.as_of)
    else:
        out["keys"] = [] if passed else _keys(session, provider, r.resets_at, start, reset, elapsed_pct, used or 0)
    out["per_day_to_reset"] = round(left / days_left) if left is not None and days_left >= 1 else None

    # credits by UTC day, the way the provider counts them, from the reset's day to the reset ahead
    first, last = start.date(), (reset - timedelta(seconds=1)).date()
    by_day = _days(session, provider, first - timedelta(days=RECENT_DAYS), last)
    today = now.date()
    days, d = [], first
    while d <= last:
        days.append({"day": d.isoformat(), "used": by_day.get(d.isoformat(), 0),
                     "current": d == today, "future": d > today})
        d += DAY
    out["days"] = days
    done = [today - timedelta(days=i) for i in range(1, RECENT_DAYS + 1)]
    out["recent_per_day"] = round(sum(by_day.get(x.isoformat(), 0) for x in done) / RECENT_DAYS)
    return out
