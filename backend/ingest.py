"""The hub's side of ingestion.

Collectors (collector/meterlex_collector.py) read the session logs on each
machine and POST usage turns to /api/ingest; the hub never reads transcripts.
This module stores those turns without double counting, decides which tool
each one counts toward, and prices it.
"""
import asyncio
import hashlib
import logging
import re
from datetime import datetime, timezone
from typing import Optional

from sqlmodel import Session, select

from database import engine, create_db
from models import BalanceReading, CreditDay, CreditKey, CreditReading, Machine, QuotaReading, UsageTurn
import prepaid
import pricing

log = logging.getLogger("meterlex.ingest")

SOURCES = {"claude-code", "ollama", "codex", "antigravity", "gemini-cli", "copilot", "openclaw", "hermes"}
ORIGINS = {"interactive", "automated", "subagent"}
TOKEN_FIELDS = ("input_tokens", "output_tokens", "cache_read", "cache_write", "reasoning_tokens")
MAX_TURNS_PER_BATCH = 5000
PROVIDER_BY_SOURCE = {
    "claude-code": "anthropic",
    "codex": "openai",
    "antigravity": "google",
    "gemini-cli": "google",
    "ollama": "ollama",
    "copilot": "github",
}
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


_CLAUDE_DATE = re.compile(r"-\d{8}$")
_DOT_VERSION = re.compile(r"(?<=\d)\.(?=\d)")


def canonical_model(model_id: str) -> str:
    """One model, one name. Claude Code says `claude-sonnet-5-5` and
    `claude-haiku-4-5-20251001`, Copilot says `claude-sonnet-5.5` and
    `claude-haiku-4.5`: Claude ids take Anthropic's own dashed, undated form.
    Other vendors keep their spelling (`glm-5.2`, `gpt-6-luna`)."""
    m = model_id.strip()
    if m.lower().startswith("anthropic/"):
        m = m.split("/", 1)[1]
    if not m.lower().startswith("claude-"):
        return model_id
    return _CLAUDE_DATE.sub("", _DOT_VERSION.sub("-", m.lower()))


def classify_source(source: str, model_id: str) -> str:
    """Claude Code runs non-Claude models through Ollama (`ollama launch
    claude`): those count toward Ollama, not the Claude subscription.
    `<synthetic>` is Claude Code's own placeholder, never a model call."""
    if (source == "claude-code" and model_id and not model_id.startswith("claude-")
            and model_id not in {"<synthetic>", "synthetic", "unknown"}):
        return "ollama"
    return source


def label_project(project: str, labels: str) -> str:
    """Enforce a machine's label policy on the hub too, so a misconfigured
    collector can't store a full path from a basename-only machine."""
    if not project or labels == "full":
        return project
    name = re.split(r"[\\/]", project.rstrip("\\/"))[-1] or project
    if labels == "basename":
        return name
    if project.startswith("p-") and not re.search(r"[\\/]", project):
        return project  # already hashed by the collector
    return "p-" + hashlib.sha256(project.encode()).hexdigest()[:10]


def _branch_name(value) -> str:
    """`HEAD` is what Claude Code records outside a repository: no branch."""
    name = str(value or "").strip()
    return "" if name == "HEAD" else name


def label_branch(branch: str, labels: str) -> str:
    """A `hash` machine's branch names are stored hashed, like its projects."""
    if not branch or labels != "hash" or branch.startswith("b-"):
        return branch
    return "b-" + hashlib.sha256(branch.encode()).hexdigest()[:10]


def _ts(value) -> datetime:
    """Stored times are naive UTC, as collectors send them."""
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return datetime.utcnow()
    return dt if dt.tzinfo is None else dt.astimezone(timezone.utc).replace(tzinfo=None)


def _normalize(raw: dict, machine: Machine) -> dict:
    source = str(raw["source"])
    if source not in SOURCES:
        raise ValueError(f"unknown source {source!r}")
    model = canonical_model(str(raw.get("model_id") or "unknown"))[:200]
    t = {
        "source": classify_source(source, model),
        "session_id": str(raw["session_id"])[:200],
        "turn_key": str(raw["turn_key"])[:200],
        "model_id": model,
        "ts": _ts(raw.get("ts")),
        "project": label_project(str(raw.get("project") or ""), machine.labels)[:500],
        "origin": raw.get("origin") if raw.get("origin") in ORIGINS else None,
        "branch": label_branch(_branch_name(raw.get("branch")), machine.labels)[:200] or None,
        "provider": str(raw.get("provider") or "").strip().lower()[:60] or None,
        "snapshot": bool(raw.get("snapshot")),
        "reattribute": bool(raw.get("reattribute")),
        "alt_keys": [str(k)[:200] for k in (raw.get("alt_keys") or [])][:50],
    }
    for f in TOKEN_FIELDS:
        t[f] = max(0, int(raw.get(f) or 0))
    t["total_tokens"] = max(0, int(raw.get("total_tokens") or 0)) or (
        t["input_tokens"] + t["output_tokens"] + t["cache_read"] + t["cache_write"]
    )
    return t


def _get(session: Session, source: str, session_id: str, turn_key: str) -> Optional[UsageTurn]:
    return session.exec(select(UsageTurn).where(
        UsageTurn.source == source, UsageTurn.session_id == session_id, UsageTurn.turn_key == turn_key,
    )).first()


def _price(session: Session, row: UsageTurn, fx: float) -> None:
    usage = {
        "input": row.input_tokens, "output": row.output_tokens, "cacheRead": row.cache_read,
        "cacheWrite": row.cache_write, "reasoningTokens": row.reasoning_tokens,
    }
    row.cost_usd, row.price_source = pricing.compute_cost(
        session, PROVIDER_BY_SOURCE.get(row.source, ""), row.model_id, usage, source=row.source, at=row.ts,
    )
    row.cost_eur = round(row.cost_usd * fx, 8)
    row.fx_rate = fx


def ingest_turns(session: Session, machine: Machine, turns: list, collector: Optional[str] = None) -> dict:
    """Store one batch from a machine's collector.

    - A reply seen again keeps each token count at its largest: a Claude reply
      is logged once per part, and its numbers only grow while it streams.
    - `alt_keys` name rows the same reply was stored under before replies were
      keyed by message id (one row per logged part); those fold into one.
    - `snapshot` rows (a session's running totals) replace their values.
    """
    fx = pricing.get_fx_rate(session)
    counts = {"inserted": 0, "updated": 0, "unchanged": 0, "folded": 0, "rejected": 0}
    for raw in turns:
        try:
            t = _normalize(raw, machine)
        except (KeyError, TypeError, ValueError):
            counts["rejected"] += 1
            continue
        row = _get(session, t["source"], t["session_id"], t["turn_key"])
        if not t["snapshot"]:
            legacy = []
            for k in t["alt_keys"]:
                if k != t["turn_key"]:
                    old = _get(session, t["source"], t["session_id"], k)
                    if old is not None and old is not row and old not in legacy:
                        legacy.append(old)
            if row is None and legacy:
                row = legacy.pop(0)
                row.turn_key = t["turn_key"]
            for old in legacy:  # row is set whenever legacy is non-empty
                for f in TOKEN_FIELDS:
                    setattr(row, f, max(getattr(row, f), getattr(old, f)))
                session.delete(old)
                counts["folded"] += 1

        if row is None:
            row = UsageTurn(
                source=t["source"], session_id=t["session_id"], turn_key=t["turn_key"],
                project=t["project"], model_id=t["model_id"], ts=t["ts"], machine=machine.name,
                origin=t["origin"], branch=t["branch"], provider=t["provider"], total_tokens=t["total_tokens"],
                **{f: t[f] for f in TOKEN_FIELDS},
            )
            _price(session, row, fx)
            session.add(row)
            session.flush()
            counts["inserted"] += 1
            continue

        before = tuple(getattr(row, f) for f in TOKEN_FIELDS) + (
            row.model_id, row.project, row.machine, row.origin, row.branch, row.provider)
        if t["snapshot"]:
            for f in TOKEN_FIELDS:
                setattr(row, f, t[f])
            row.total_tokens = t["total_tokens"]
            row.model_id, row.ts, row.project = t["model_id"], t["ts"], t["project"]
        else:
            for f in TOKEN_FIELDS:
                setattr(row, f, max(getattr(row, f), t[f]))
            row.total_tokens = row.input_tokens + row.output_tokens + row.cache_read + row.cache_write
            # A reply keeps the project it was first stored under, unless the
            # collector re-reads its transcript to attribute it again.
            if t["reattribute"] and t["project"]:
                row.project = t["project"]
            else:
                row.project = row.project or t["project"]
        row.machine = machine.name
        row.origin = row.origin or t["origin"]
        # re-attribution replaces the branch too, clearing one that no longer applies
        row.branch = t["branch"] if t["reattribute"] else (row.branch or t["branch"])
        row.provider = row.provider or t["provider"]
        after = tuple(getattr(row, f) for f in TOKEN_FIELDS) + (
            row.model_id, row.project, row.machine, row.origin, row.branch, row.provider)
        if after != before:
            _price(session, row, fx)
            session.add(row)
            session.flush()
            counts["updated"] += 1
        else:
            counts["unchanged"] += 1

    machine.last_seen_at = datetime.utcnow()
    machine.last_batch = len(turns)
    machine.turns_received += counts["inserted"] + counts["updated"]
    machine.collector_version = collector or machine.collector_version
    session.add(machine)
    session.commit()
    return {"accepted": len(turns) - counts["rejected"], **counts}


def reclassify_existing(session: Session) -> int:
    """Apply classify_source to stored rows: non-Claude models run through
    Claude Code count toward Ollama. Idempotent."""
    from sqlalchemy import text

    result = session.execute(text(
        "UPDATE OR IGNORE usage_turns SET source='ollama' "
        "WHERE source='claude-code' AND model_id NOT LIKE 'claude-%' "
        "AND model_id NOT IN ('<synthetic>', 'synthetic', 'unknown')"
    ))
    session.commit()
    return result.rowcount or 0


def machine_projects(session: Session, machine: Machine) -> list:
    """The project labels stored for one machine, for its collector to resolve."""
    return sorted(p for p in session.exec(
        select(UsageTurn.project).where(UsageTurn.machine == machine.name, UsageTurn.project.is_not(None)).distinct()
    ).all() if p)


def rename_projects(session: Session, machine: Machine, renames: dict) -> dict:
    """Apply a collector's {stored label: repository} renames to its own rows.

    Only the machine can tell a repository from a plain folder (it has the
    disk), so the hub never guesses: it moves exactly what the collector
    resolved, for that machine, with its label policy enforced."""
    folders = rows = 0
    for old, new in renames.items():
        if not isinstance(old, str) or not isinstance(new, str) or not old or not new:
            continue
        new = label_project(new, machine.labels)[:500]
        if new == old:
            continue
        matching = session.exec(select(UsageTurn).where(
            UsageTurn.machine == machine.name, UsageTurn.project == old)).all()
        if matching:
            folders += 1
        for row in matching:
            row.project = new
            session.add(row)
            rows += 1
    session.commit()
    return {"folders_moved": folders, "rows_moved": rows}


def dedupe_legacy(session: Session, apply: bool = False) -> dict:
    """Fold old Claude Code rows that were stored once per logged part of a
    reply (keyed by per-line uuid) into one row per reply.

    Rows whose transcript is still on disk are folded exactly when a collector
    re-sends them (by message id and alt_keys). This handles the rest: in one
    session, consecutive uuid-keyed rows of one model with identical input and
    cache counts, within five minutes, are one reply (a new request always
    carries a different cache count as the context grows). The group keeps its
    largest output count.
    """
    rows = session.exec(select(UsageTurn).where(
        UsageTurn.source.in_(("claude-code", "ollama"))
    ).order_by(UsageTurn.session_id, UsageTurn.model_id, UsageTurn.ts)).all()
    groups, current, prev = [], [], None
    for r in rows:
        if not _UUID.match(r.turn_key):
            continue
        key = (r.session_id, r.model_id, r.input_tokens, r.cache_read, r.cache_write)
        if prev is not None and key == prev[0] and (r.ts - prev[1]).total_seconds() <= 300:
            current.append(r)
        else:
            if len(current) > 1:
                groups.append(current)
            current = [r]
        prev = (key, r.ts)
    if len(current) > 1:
        groups.append(current)

    removed = sum(len(g) - 1 for g in groups)
    tokens_before = sum(r.total_tokens for g in groups for r in g)
    tokens_after = sum(max(r.output_tokens for r in g) + g[0].input_tokens + g[0].cache_read + g[0].cache_write
                       for g in groups)
    if apply:
        fx = pricing.get_fx_rate(session)
        for g in groups:
            keep = g[0]
            keep.output_tokens = max(r.output_tokens for r in g)
            keep.total_tokens = keep.input_tokens + keep.output_tokens + keep.cache_read + keep.cache_write
            _price(session, keep, fx)
            session.add(keep)
            for r in g[1:]:
                session.delete(r)
        session.commit()
    return {"replies": len(groups), "rows_removed": removed, "tokens_before": tokens_before,
            "tokens_after": tokens_after, "applied": apply}


async def price_loop():
    """Pull the shared rate card at startup and reprice history when it
    changed; the weekly cron calls /api/prices/mirror-pull for later changes."""
    create_db()
    with Session(engine) as session:
        result = await pricing.mirror_pull_prices(session)
    if result.get("changed"):
        n = await asyncio.to_thread(recompute_costs)
        log.info("repriced %d turns from the mirrored rate card", n)


def recompute_costs() -> int:
    """Reprice every stored turn from the current rate card, each at the rate of its day."""
    with Session(engine) as session:
        fx = pricing.get_fx_rate(session)
        n, last_id = 0, 0
        while True:
            # One page at a time: loading all the turns at once ran the Docker
            # VM out of memory and crash-looped the backend at every boot.
            page = session.exec(select(UsageTurn).where(UsageTurn.id > last_id)
                                .order_by(UsageTurn.id).limit(1000)).all()
            if not page:
                return n
            last_id = page[-1].id
            for t in page:
                _price(session, t, fx)
                session.add(t)
            n += len(page)
            session.commit()
            session.expunge_all()


_WINDOW = re.compile(r"^[a-z0-9_]{1,40}$")
_PLAN = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
MAX_QUOTA_PER_BATCH = 5000


def ingest_quota(session: Session, machine: Machine, readings: list) -> dict:
    """Store rate-limit readings; one seen before (same window, time, machine) is skipped."""
    counts = {"inserted": 0, "unchanged": 0, "rejected": 0}
    for raw in readings:
        try:
            window = str(raw["window"])
            if not _WINDOW.match(window):
                raise ValueError(window)
            used = float(raw["used_pct"])
            if not 0 <= used <= 1000:
                raise ValueError(used)
            resets = datetime.fromtimestamp(float(raw["resets_at"]), tz=timezone.utc).replace(tzinfo=None)
            ts = _ts(raw["ts"])
            plan = raw.get("plan")
            if plan is not None and not _PLAN.match(str(plan)):
                raise ValueError(plan)
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            counts["rejected"] += 1
            continue
        seen = session.exec(select(QuotaReading).where(
            QuotaReading.window == window, QuotaReading.ts == ts, QuotaReading.machine == machine.name,
        )).first()
        if seen is not None:
            counts["unchanged"] += 1
            continue
        session.add(QuotaReading(window=window, used_pct=used, resets_at=resets, ts=ts, machine=machine.name,
                                 plan=str(plan) if plan else None, fresh=raw.get("fresh") is True))
        session.flush()
        counts["inserted"] += 1
    session.commit()
    return counts


CREDIT_PROVIDERS = {"elevenlabs", "anthropic"}
_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MAX_CREDITS_PER_BATCH = 50
MAX_CREDIT_DAYS = 400
MAX_CREDIT_KEYS = 50
_KEY_NAME = re.compile(r"^[^\x00-\x1f\x7f]{1,64}$")
_PERIODS = {"monthly", "annual"}    # a plan's billing and its credits' refresh (#103)
_CURRENCY = re.compile(r"^[a-z]{3}$")
MAX_USAGE_HOURS = 48     # the usage hours of a reading's day (#89)


def _count(value) -> int:
    n = int(value)
    if not 0 <= n <= 10**12:
        raise ValueError(n)
    return n


def ingest_credits(session: Session, machine: Machine, readings: list) -> dict:
    """Store credit readings (one seen before, same provider, time and machine,
    is skipped) and their daily figures (the latest read of a day wins)."""
    counts = {"inserted": 0, "unchanged": 0, "rejected": 0, "days": 0}
    now = datetime.utcnow()
    for raw in readings:
        try:
            provider = str(raw["provider"])
            if provider not in CREDIT_PROVIDERS:
                raise ValueError(provider)
            used, limit = _count(raw["used"]), _count(raw["limit"])
            resets = datetime.fromtimestamp(float(raw["resets_at"]), tz=timezone.utc).replace(tzinfo=None)
            ts = datetime.fromisoformat(str(raw["ts"]).replace("Z", "+00:00"))
            ts = ts if ts.tzinfo is None else ts.astimezone(timezone.utc).replace(tzinfo=None)
            plan = raw.get("plan")
            if plan is not None and not _PLAN.match(str(plan)):
                raise ValueError(plan)
            days = raw.get("days") or []
            if not isinstance(days, list) or len(days) > MAX_CREDIT_DAYS:
                raise ValueError("days")
            days = [(str(d["day"]), _count(d["used"])) for d in days]
            if any(not _DAY.match(day) for day, _ in days):
                raise ValueError("day")
            keys = raw.get("keys")              # the month by API key (#99); collectors before 0.10 send none
            if keys is not None:
                if not isinstance(keys, list) or len(keys) > MAX_CREDIT_KEYS:
                    raise ValueError("keys")
                # a key may reset on its own day (#109: a Console workspace's limit resets on the 1st, UTC)
                keys = [(str(k["name"]), _count(k["used"]), None if k.get("cap") is None else _count(k["cap"]),
                         resets if k.get("resets_at") is None else _epoch(k["resets_at"])) for k in keys]
                if any(not _KEY_NAME.match(k[0]) for k in keys) or len({k[0] for k in keys}) < len(keys):
                    raise ValueError("key name")
            billing, refresh = raw.get("billing"), raw.get("refresh")   # collectors before 0.11 send none
            if any(v is not None and v not in _PERIODS for v in (billing, refresh)):
                raise ValueError("period")
            renews = raw.get("renews_at")
            if renews is not None:
                renews = datetime.fromtimestamp(float(renews), tz=timezone.utc).replace(tzinfo=None)
            price = None if raw.get("price_cents") is None else _count(raw["price_cents"])
            currency = raw.get("currency")
            if currency is not None and not _CURRENCY.match(str(currency)):
                raise ValueError("currency")
            as_of = None if raw.get("as_of") is None else _utc(raw["as_of"])   # #109: costs land late
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            counts["rejected"] += 1
            continue
        for day, n in days:
            row = session.get(CreditDay, (provider, day))
            if row is None:
                session.add(CreditDay(provider=provider, day=day, used=n, updated_at=now))
            elif row.used != n:
                row.used, row.updated_at = n, now
                session.add(row)
            counts["days"] += 1
        if keys is not None:
            stored = session.exec(select(CreditKey).where(CreditKey.provider == provider)).all()
            if all(k.ts <= ts for k in stored):     # an older reading sent late leaves the newer figures
                for k in stored:
                    session.delete(k)
                session.flush()
                for name, n, cap, key_resets in keys:
                    session.add(CreditKey(provider=provider, name=name, used=n, cap=cap, resets_at=key_resets, ts=ts,
                                          machine=machine.name))
        seen = session.exec(select(CreditReading).where(
            CreditReading.provider == provider, CreditReading.ts == ts, CreditReading.machine == machine.name,
        )).first()
        if seen is not None:
            counts["unchanged"] += 1
            continue
        session.add(CreditReading(provider=provider, used=used, limit=limit, resets_at=resets, ts=ts,
                                  machine=machine.name, plan=str(plan) if plan else None,
                                  billing=billing, refresh=refresh, renews_at=renews, price_cents=price,
                                  currency=str(currency) if currency else None, as_of=as_of))
        session.flush()
        counts["inserted"] += 1
    session.commit()
    return counts


# Prepaid accounts (#77), in micro-dollars. OpenRouter reports what was bought
# and used, all time: the rise in `used` since the reading before goes to the
# reading's UTC day. OpenAI reports its costs by UTC day, which replace the
# day's figure as ElevenLabs' do.
BALANCE_PROVIDERS = {"openrouter", "openai"}
MAX_BALANCES_PER_BATCH = 50


def _micro(value) -> Optional[int]:
    return None if value is None else _count(value)


def ingest_balances(session: Session, machine: Machine, readings: list) -> dict:
    counts = {"inserted": 0, "unchanged": 0, "rejected": 0, "days": 0}
    now = datetime.utcnow()
    for raw in readings:
        try:
            provider = str(raw["provider"])
            if provider not in BALANCE_PROVIDERS:
                raise ValueError(provider)
            bought, used = _micro(raw.get("bought")), _micro(raw.get("used"))
            ts = _utc(raw["ts"])
            days = raw.get("days") or []
            if not isinstance(days, list) or len(days) > MAX_CREDIT_DAYS:
                raise ValueError("days")
            days = [(str(d["day"]), _count(d["spent"])) for d in days]
            if any(not _DAY.match(day) for day, _ in days):
                raise ValueError("day")
            hours = raw.get("hours") or []
            if not isinstance(hours, list) or len(hours) > MAX_USAGE_HOURS or (hours and provider != "openai"):
                raise ValueError("hours")
            hours = [(_utc(h["start"]), _count(h["weight"])) for h in hours]
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            counts["rejected"] += 1
            continue
        if hours:
            prepaid.take_hours(session, hours, min(ts, now))     # settled or not as of when they were read
        seen = session.exec(select(BalanceReading).where(
            BalanceReading.provider == provider, BalanceReading.ts == ts, BalanceReading.machine == machine.name,
        )).first()
        if seen is not None:
            counts["unchanged"] += 1
            continue
        for day, n in days:
            _set_day(session, provider, day, n, now)
            counts["days"] += 1
        if used is not None:
            before = session.exec(select(BalanceReading).where(
                BalanceReading.provider == provider, BalanceReading.used.is_not(None),
            ).order_by(BalanceReading.ts.desc())).first()
            # only a reading newer than the last one moves a day: a late one would count twice
            if before is not None and before.ts < ts and used > before.used:
                day = ts.date().isoformat()
                row = session.get(CreditDay, (provider, day))
                _set_day(session, provider, day, (row.used if row else 0) + used - before.used, now)
        session.add(BalanceReading(provider=provider, bought=bought, used=used, ts=ts, machine=machine.name))
        session.flush()
        counts["inserted"] += 1
    session.commit()
    wanted = prepaid.hours_wanted(session)
    if wanted:
        counts["openai_hours"] = wanted       # the collector sends that day's usage hours next time
    return counts


def _epoch(value) -> datetime:
    """An epoch in seconds as naive UTC."""
    return datetime.fromtimestamp(float(value), tz=timezone.utc).replace(tzinfo=None)


def _utc(value) -> datetime:
    """An ISO time as naive UTC."""
    t = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return t if t.tzinfo is None else t.astimezone(timezone.utc).replace(tzinfo=None)


def _set_day(session: Session, provider: str, day: str, n: int, now: datetime) -> None:
    row = session.get(CreditDay, (provider, day))
    if row is None:
        session.add(CreditDay(provider=provider, day=day, used=n, updated_at=now))
    elif row.used != n:
        row.used, row.updated_at = n, now
        session.add(row)
    session.flush()
