"""What the apps' own Claude calls cost, app by app (#119).

An app built on the Claude Agent SDK runs the Claude Code CLI, and the CLI can
report its usage over OpenTelemetry: one `claude_code.api_request` event per
call, with the model, the tokens and the cost. Environment variables switch it
on, so the app needs no code (README → Claude calls from your own apps).

The hub takes those events as OTLP over HTTP in JSON, and keeps the call's app,
time, model, tokens and cost. The other events, and the account and session ids
every event carries, are dropped here and never stored.

The app is the event's `service.name`. A CLI that names none says `claude-code`:
that is somebody's own Claude Code, not an app, and it is not counted.

The cost is the CLI's own figure, not the rate card's: it knows how long each
cache write was bought for, and the card has one rate for them all.
"""
import re
from datetime import datetime, timezone
from typing import Iterator, Optional

from sqlmodel import Session, select

from ingest import _ts, canonical_model
from models import AppCall

EVENT = "api_request"
APP = re.compile(r"^[a-z0-9][a-z0-9._-]{0,59}$")
UNNAMED = {"claude-code", "unknown_service"}
TOKENS = {"input_tokens": "input_tokens", "output_tokens": "output_tokens",
          "cache_read": "cache_read_tokens", "cache_write": "cache_creation_tokens"}


def _attributes(holder) -> dict:
    """OTLP's list of {key, value: {<type>Value: v}} as a plain dict."""
    out = {}
    for a in (holder or {}).get("attributes") or []:
        value = a.get("value") or {}
        out[a.get("key")] = next(iter(value.values()), None)
    return out


def _number(value) -> float:
    """OTLP writes a 64-bit integer as a string, and the CLI's versions differ."""
    try:
        n = float(value)
    except (TypeError, ValueError):
        return 0.0
    return n if 0 <= n < float("inf") else 0.0


def _when(at: dict, record: dict) -> Optional[datetime]:
    if at.get("event.timestamp"):
        return _ts(at["event.timestamp"])
    nanos = _number(record.get("timeUnixNano"))
    return datetime.fromtimestamp(nanos / 1e9, tz=timezone.utc).replace(tzinfo=None) if nanos else None


def read(payload: dict) -> Iterator[AppCall]:
    """The calls in one OTLP export."""
    for resource in payload.get("resourceLogs") or []:
        app = str(_attributes(resource.get("resource")).get("service.name") or "").strip().lower()
        if not APP.match(app) or app in UNNAMED:
            continue
        for scope in resource.get("scopeLogs") or []:
            for record in scope.get("logRecords") or []:
                at = _attributes(record)
                if at.get("event.name") != EVENT:
                    continue
                call = at.get("request_id") or at.get("client_request_id")
                if not call and at.get("session.id"):
                    call = f"{at['session.id']}:{at.get('event.sequence')}"
                ts = _when(at, record)
                if not call or ts is None:
                    continue
                yield AppCall(call_id=str(call)[:200], app=app, ts=ts,
                              model_id=canonical_model(str(at.get("model") or "unknown"))[:200],
                              cost_usd=_number(at.get("cost_usd")),
                              **{field: int(_number(at.get(name))) for field, name in TOKENS.items()})


def store(session: Session, payload: dict) -> int:
    """Keep the calls that are new; the CLI sends a batch again when an answer is lost."""
    new: dict = {c.call_id: c for c in read(payload)}
    if new:
        for known in session.exec(select(AppCall.call_id).where(AppCall.call_id.in_(list(new)))).all():
            del new[known]
        session.add_all(new.values())
        session.commit()
    return len(new)
