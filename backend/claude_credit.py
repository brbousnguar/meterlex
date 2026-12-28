"""The Claude API credit without an Admin key (#115).

The Console gives its costs only to an Admin API key, and an individual Console
org can't make one. What anyone can read is the balance on its billing page. So
the balance is typed here, each one is kept, and the hub follows the credit
between two of them, and after the last one, with what the agents' replies cost.

The agents' replies are OpenClaw's, billed by Anthropic itself, at API prices.
They are never the whole of it: apps call Claude too, and OpenClaw doesn't
record every call its key pays for. The apps' calls are listed beside the
agents (app_calls.py, #119) but don't move the estimate: they are counted from
the day each app was set to report them, and a rate that mixed days with and
without them would be wrong on both. So the credit spent between the balances is
compared with what the replies cost over the same time, and the spend after the
last balance is the replies' cost raised by that much. The figures are exact at
each balance and an estimate everywhere else, and the view says which is which.

A balance typed while the credit is still whole marks where its spending starts:
replies before it were paid some other way, and they count for no agent.

Balances are `balance_readings` rows, in micro-dollars: `bought` is the credit,
`used` what the balance says has gone of it. The answer has the shape of the
metered month in credits.py, so the same screen draws both.
"""
from bisect import bisect_right
from datetime import datetime, timedelta
from typing import Optional
from zoneinfo import ZoneInfo

from sqlmodel import Session, select

from credits import DAY, MIN_FOR_PROJECTION, PACE_BAND, RECENT_DAYS, _iso, month_after, month_before
from models import AppCall, BalanceReading, Setting, UsageTurn

PROVIDER = "anthropic"
MACHINE = "console"                 # where a balance is read, in place of a collector's machine
RENEWS_AT = "anthropic_renews_at"   # one renewal, naive UTC; the others are whole months from it
MICRO = 1_000_000
OLD_AFTER = 10 * DAY                # a balance this old is worth reading again
MIN_TO_COMPARE = DAY                # balances closer than this say nothing about the replies' part
MIN_REPLIES = 5 * MICRO             # and so do replies that cost less than this
MAX_FACTOR = 4.0
RETYPED = timedelta(hours=1)        # a balance typed this soon after another corrects it


class NeedsSetup(ValueError):
    """The credit or its renewal is not known yet."""


# ── what is kept ─────────────────────────────────────────────────────────────

def renewal(session: Session, now: datetime) -> Optional[datetime]:
    """The next renewal, from the one that was typed."""
    row = session.get(Setting, RENEWS_AT)
    if row is None or not row.value:
        return None
    first, n = datetime.fromisoformat(row.value), 0
    while _months(first, n) <= now:
        n += 1
    while _months(first, n - 1) > now:
        n -= 1
    return _months(first, n)


def _months(first: datetime, n: int) -> datetime:
    """`n` months from `first`, always counted from it so a 31st stays the last day of a month."""
    y, m = divmod(first.year * 12 + first.month - 1 + n, 12)
    for day in (first.day, 30, 29, 28):
        try:
            return first.replace(year=y, month=m + 1, day=day)
        except ValueError:
            continue
    raise ValueError(first)


def last_balance(session: Session) -> Optional[BalanceReading]:
    return session.exec(select(BalanceReading).where(BalanceReading.provider == PROVIDER)
                        .order_by(BalanceReading.ts.desc())).first()


def save_balance(session: Session, left: float, at: datetime, credit: Optional[float] = None,
                 renews_at: Optional[datetime] = None) -> None:
    """Keep the balance the billing page showed at `at`. The credit and its renewal
    are asked once and kept. Typed again within the hour, it takes the place of the
    one before. ValueError when the balance is more than the credit."""
    last = last_balance(session)
    whole = round(credit * MICRO) if credit is not None else last.bought if last else None
    if whole is None or (renews_at is None and session.get(Setting, RENEWS_AT) is None):
        raise NeedsSetup("the credit and its next renewal are needed with the first balance")
    used = whole - round(left * MICRO)
    if used < 0:
        raise ValueError("the balance is more than the credit")
    if renews_at is not None:
        row = session.get(Setting, RENEWS_AT) or Setting(key=RENEWS_AT)
        row.value = renews_at.isoformat(timespec="minutes")
        session.add(row)
    r = last if last and timedelta(0) <= at - last.ts < RETYPED else session.exec(select(BalanceReading).where(
        BalanceReading.provider == PROVIDER, BalanceReading.ts == at, BalanceReading.machine == MACHINE)).first()
    r = r or BalanceReading(provider=PROVIDER, machine=MACHINE)
    r.ts, r.bought, r.used = at, whole, used
    session.add(r)
    session.commit()


def drop_last_balance(session: Session) -> bool:
    """Take back the last balance typed; False with none to take back."""
    last = last_balance(session)
    if last is None:
        return False
    session.delete(last)
    session.commit()
    return True


# ── what the replies cost ────────────────────────────────────────────────────

class Replies:
    """The agents' replies Anthropic billed over a stretch of time, oldest first."""

    def __init__(self, session: Session, start: datetime, end: datetime):
        rows = session.exec(select(UsageTurn.ts, UsageTurn.project, UsageTurn.cost_usd).where(
            UsageTurn.source == "openclaw", UsageTurn.provider == PROVIDER,
            UsageTurn.ts >= start, UsageTurn.ts <= end).order_by(UsageTurn.ts)).all()
        self.rows = [(ts, agent or "unknown", round(cost * MICRO)) for ts, agent, cost in rows]
        self.times = [r[0] for r in self.rows]
        self.sums = [0]
        for _, _, cost in self.rows:
            self.sums.append(self.sums[-1] + cost)

    def to(self, at: datetime) -> int:
        """What they had cost by `at`."""
        return self.sums[bisect_right(self.times, at)]

    def between(self, a: datetime, b: datetime) -> int:
        return self.to(b) - self.to(a)


class Cycle:
    """The credit from one renewal to the next: its balances, and the curve through them."""

    def __init__(self, session: Session, start: datetime, end: datetime):
        self.start, self.end = start, end
        rows = session.exec(select(BalanceReading).where(
            BalanceReading.provider == PROVIDER, BalanceReading.ts >= start, BalanceReading.ts <= end,
        ).order_by(BalanceReading.ts)).all()
        # a credit is only ever spent, so a balance that says more had gone than a later one was
        # typed wrong: the later one stands
        kept: list = []
        for r in rows:
            while kept and kept[-1].used > r.used:
                kept.pop()
            kept.append(r)
        self.balances = kept
        whole = [r.ts for r in kept if r.used == 0]
        self.since = whole[-1] if whole else start      # nothing had been spent until then
        self.replies = Replies(session, self.since, end)
        self.points = [(self.since, 0)] + [(r.ts, r.used) for r in kept if r.ts > self.since]

    def factor(self) -> Optional[float]:
        """How much left the credit for each dollar the replies cost, or None with too little to tell."""
        (t0, u0), (t1, u1) = self.points[0], self.points[-1]
        cost = self.replies.between(t0, t1)
        if t1 - t0 < MIN_TO_COMPARE or cost < MIN_REPLIES:
            return None
        return min(MAX_FACTOR, (u1 - u0) / cost)

    def used_at(self, at: datetime, factor: float) -> int:
        """What had left the credit by `at`: exact at a balance, shared out by the replies'
        cost between two (by the time when there were none), the replies' raised cost after the last."""
        if at <= self.since:
            return 0
        i = bisect_right([t for t, _ in self.points], at) - 1
        t0, u0 = self.points[i]
        cost = self.replies.between(t0, at)
        if i == len(self.points) - 1:
            return u0 + round(cost * factor)
        t1, u1 = self.points[i + 1]
        whole = self.replies.between(t0, t1)
        return u0 + round((u1 - u0) * (cost / whole if whole else (at - t0) / (t1 - t0)))


# ── the view ─────────────────────────────────────────────────────────────────

def _app_rows(session: Session, start: datetime, end: datetime) -> list:
    """The apps' own calls over a stretch of time, oldest first, in the shape of Replies.rows."""
    return [(ts, app, round(cost * MICRO)) for ts, app, cost in session.exec(
        select(AppCall.ts, AppCall.app, AppCall.cost_usd)
        .where(AppCall.ts >= start, AppCall.ts <= end).order_by(AppCall.ts)).all()]


def _spenders(rows: list, now: datetime, used: int) -> list:
    """Each agent's replies, or each app's calls, in this cycle, the costliest first."""
    week = now - RECENT_DAYS * DAY
    out: dict = {}
    for ts, name, cost in rows:
        a = out.setdefault(name, {"name": name, "used": 0, "replies": 0, "week": 0, "last_at": None})
        a["used"] += cost
        a["replies"] += 1
        a["week"] += cost if ts > week else 0
        a["last_at"] = _iso(ts)
    for a in out.values():
        a["share_pct"] = round(100 * a["used"] / used, 1) if used else 0.0
    return sorted(out.values(), key=lambda a: (-a["used"], a["name"]))


def view(session: Session, now: datetime, tz: ZoneInfo) -> dict:
    out = {"now": _iso(now), "tz": str(tz), "provider": PROVIDER, "label": "Claude API",
           "source": "balance", "reading": None, "keys": [], "agents": []}
    last, reset = last_balance(session), renewal(session, now)
    if last is None or reset is None:
        return out
    start = month_before(reset)
    limit = last.bought
    span = (reset - start).total_seconds()
    cycle = Cycle(session, start, now)
    own = cycle.factor()
    factor = own or Cycle(session, month_before(start), start).factor() or 1.0

    used = min(limit, cycle.used_at(now, factor))
    here = cycle.balances[-1] if cycle.balances else None       # the last balance of this cycle
    left = limit - used
    elapsed_pct = round(100 * min(1.0, (now - start).total_seconds() / span), 1)
    used_pct = round(100 * used / limit, 1) if limit else None
    days_left = round((reset - now).total_seconds() / 86400, 2)
    measured = sum(cost for _, _, cost in cycle.replies.rows)
    apps = _app_rows(session, cycle.since, now)
    by_apps = sum(cost for _, _, cost in apps)
    first_call = session.exec(select(AppCall.ts).order_by(AppCall.ts)).first()
    out.update({
        "plan": None, "plan_label": None, "billing": None, "split": None,
        "reading": {"at": _iso(last.ts), "machine": last.machine, "stale": now - last.ts > OLD_AFTER,
                    "as_of": _iso(now)},        # the estimate runs to now
        "window": {"start": _iso(start), "reset": _iso(reset), "elapsed_pct": elapsed_pct,
                   "days_left": days_left, "reset_passed": False},
        "used": used, "limit": limit, "left": left, "used_pct": used_pct,
        "balance": {
            "at": _iso(last.ts), "left": last.bought - last.used, "this_cycle": here is not None,
            # what the estimate added after the last balance, and what it raised the replies' cost by
            "since": used - (here.used if here else 0), "raised_pct": round(100 * (factor - 1)),
            "counts_from": _iso(cycle.since),
        },
        "agents": _spenders(cycle.replies.rows, now, used),
        "agents_used": measured,
        "apps": _spenders(apps, now, used),
        "apps_used": by_apps,
        "apps_from": _iso(first_call) if first_call else None,     # what they spent before is in other_used
        "other_used": max(0, used - measured - by_apps),
        "agents_to": _iso(cycle.replies.times[-1]) if cycle.replies.times else None,
    })

    # the rate is the last seven days', or less when the credit's spending is younger: what the agents
    # cost moves with how they are set, so a dear first week says little about the next two
    week = max(cycle.since, now - RECENT_DAYS * DAY)
    over = now - week
    rate = (used - min(limit, cycle.used_at(week, factor))) / over.total_seconds() if over >= MIN_FOR_PROJECTION else None
    out["recent_per_day"] = None if rate is None else round(rate * 86400)
    out["rate_days"] = None if rate is None else round(over / DAY, 1)
    pace = None
    if used_pct is not None:
        delta = round(used_pct - elapsed_pct, 1)
        pace = {"delta_pts": delta, "at_pct": elapsed_pct, "projected_used": None, "projected_pct": None,
                "runs_out_at": None, "per_day": None,
                "status": "ahead" if delta > PACE_BAND else "behind" if delta < -PACE_BAND else "on"}
        if rate is not None:
            projected = used + rate * (reset - now).total_seconds()
            pace.update({"per_day": round(rate * 86400), "projected_used": round(projected),
                         "projected_pct": round(100 * projected / limit, 1)})
            if used >= limit:
                pace["runs_out_at"] = _iso(now)
            elif rate > 0 and projected > limit:
                pace["runs_out_at"] = _iso(now + timedelta(seconds=(limit - used) / rate))
    out["pace"] = pace
    out["per_day_to_reset"] = round(left / days_left) if days_left >= 1 else None

    # the curve by UTC day, and beside it what the agents' replies and the apps' calls cost that day, who by
    by_day: dict = {}
    for kind, rows in (("agents", cycle.replies.rows), ("apps", apps)):
        for ts, name, cost in rows:
            day = by_day.setdefault((ts.date(), kind), {})
            day[name] = day.get(name, 0) + cost
    days, d, today = [], start.date(), now.date()
    final = (reset - timedelta(seconds=1)).date()
    before = 0
    while d <= final:
        ends = datetime.combine(d, datetime.min.time()) + DAY
        upto = min(limit, cycle.used_at(min(ends, now), factor)) if d <= today else before
        days.append({"day": d.isoformat(), "used": upto - before, "current": d == today, "future": d > today,
                     **{kind: [{"name": n, "used": c} for n, c in
                               sorted(by_day.get((d, kind), {}).items(), key=lambda x: (-x[1], x[0]))]
                        for kind in ("agents", "apps")}})
        before = upto
        d += DAY
    out["days"] = days
    return out
