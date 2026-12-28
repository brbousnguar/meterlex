"""SQLModel schema for the Meterlex tracker."""
import os
from datetime import date, datetime
from typing import Optional
from sqlmodel import SQLModel, Field
from sqlalchemy import UniqueConstraint

# The machine the hub's own history came from, before collectors reported
# per machine (set HUB_MACHINE in .env to its collector's machine name).
HUB_MACHINE = os.getenv("HUB_MACHINE", "hub")


class UsageTurn(SQLModel, table=True):
    __tablename__ = "usage_turns"
    __table_args__ = (
        UniqueConstraint("source", "session_id", "turn_key", name="uq_turn"),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    # claude-code | ollama | codex | antigravity | gemini-cli | copilot
    source: str = Field(index=True)
    session_id: str = Field(index=True)
    # claude-code: the reply's message id (older rows: a per-line uuid);
    # codex: ISO ts; gemini-cli: message id; snapshots: "session[:model]"
    turn_key: str
    project: Optional[str] = None       # cwd, or its label (see Machine.labels)
    model_id: str = Field(index=True)
    ts: datetime = Field(index=True)
    machine: str = Field(default=HUB_MACHINE, index=True)
    origin: Optional[str] = None        # interactive | automated | subagent
    branch: Optional[str] = None        # git branch of the working folder (Claude Code), or its label
    provider: Optional[str] = None      # who billed the reply, when the harness says it (OpenClaw, #115)
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read: int = 0
    cache_write: int = 0
    reasoning_tokens: int = 0
    total_tokens: int = 0               # for agy: step_count proxy
    cost_usd: float = 0.0
    cost_eur: float = 0.0
    fx_rate: float = 0.92
    price_source: str = "free"          # openrouter | ollama | mirrored | free
    file_path: Optional[str] = None
    created_at: datetime = Field(default_factory=datetime.utcnow)


class Machine(SQLModel, table=True):
    """A machine whose collector may send usage, with its key (hashed)."""
    __tablename__ = "machines"

    name: str = Field(primary_key=True)
    key_hash: str
    labels: str = "full"                 # full | basename | hash: how its projects are stored
    created_at: datetime = Field(default_factory=datetime.utcnow)
    last_seen_at: Optional[datetime] = None
    last_batch: int = 0
    turns_received: int = 0
    collector_version: Optional[str] = None
    revoked: bool = False


class ModelPrice(SQLModel, table=True):
    __tablename__ = "model_prices"

    model_id: str = Field(primary_key=True)
    display_name: Optional[str] = None
    provider: Optional[str] = None
    prompt: float = 0.0        # USD per single token
    completion: float = 0.0
    cache_read: float = 0.0
    cache_write: float = 0.0
    reasoning: float = 0.0
    source: str = "manual"
    updated_at: datetime = Field(default_factory=datetime.utcnow)


class PricePoint(SQLModel, table=True):
    """A dated rate from Ratelex's price history, mirrored with the card.

    A turn is priced at the point in force on its day; the newest point means
    "today's rate", so the ModelPrice row wins there."""
    __tablename__ = "price_points"

    id: Optional[int] = Field(default=None, primary_key=True)
    model_id: str = Field(index=True)
    on: date
    prompt: float = 0.0        # USD per single token
    completion: float = 0.0
    cache_read: float = 0.0
    cache_write: float = 0.0


class ManualBill(SQLModel, table=True):
    """Per-month actual subscription cost for variable-rate tools (e.g. GitHub Copilot)."""
    __tablename__ = "manual_bills"

    source: str = Field(primary_key=True)    # e.g. "copilot"
    year_month: str = Field(primary_key=True) # e.g. "2026-01"
    amount_eur: float = 0.0


class ScanState(SQLModel, table=True):
    """Offsets of the in-container scanner, which collectors replaced. Kept so
    existing databases keep their schema."""
    __tablename__ = "scan_state"

    file_path: str = Field(primary_key=True)
    last_offset: int = 0
    last_scanned_at: datetime = Field(default_factory=datetime.utcnow)
    file_size: int = 0
    last_model: Optional[str] = None


class QuotaReading(SQLModel, table=True):
    """A subscription rate-limit reading, as Claude Code hands it to the status
    line: how much of a window is used and when that window resets."""
    __tablename__ = "quota_readings"
    __table_args__ = (
        UniqueConstraint("window", "ts", "machine", name="uq_quota_reading"),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    window: str = Field(index=True)     # seven_day | five_hour
    used_pct: float = 0.0               # 0-100
    resets_at: datetime                 # naive UTC
    ts: datetime = Field(index=True)    # when it was read, naive UTC
    machine: str = Field(default=HUB_MACHINE)
    # the subscription tier it was read on (e.g. default_claude_max_20x)
    plan: Optional[str] = None
    # a session's own figure moved: the truth at its time even when lower
    fresh: bool = False


class Setting(SQLModel, table=True):
    __tablename__ = "settings"

    key: str = Field(primary_key=True)
    value: str = ""


class CreditReading(SQLModel, table=True):
    """A metered plan's monthly credits as its own API reports them (ElevenLabs:
    characters used of the month's limit, and when the count resets)."""
    __tablename__ = "credit_readings"
    __table_args__ = (
        UniqueConstraint("provider", "ts", "machine", name="uq_credit_reading"),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    provider: str = Field(index=True)   # elevenlabs
    used: int = 0
    limit: int = 0
    resets_at: datetime                 # naive UTC
    ts: datetime = Field(index=True)    # when it was read, naive UTC
    machine: str = Field(default=HUB_MACHINE)
    plan: Optional[str] = None          # the provider's tier, e.g. creator
    # how the plan is billed and how often its credits refresh (#103): a yearly
    # plan can still refresh its credits every month; collectors before 0.11 send none
    billing: Optional[str] = None       # annual | monthly
    refresh: Optional[str] = None       # monthly | annual
    renews_at: Optional[datetime] = None  # the next invoice, naive UTC
    price_cents: Optional[int] = None   # what that invoice charges, tax included
    currency: Optional[str] = None      # usd
    # where the provider's figures are complete (#109): the Claude cost API lands 4 to 24 hours late
    as_of: Optional[datetime] = None    # naive UTC


class CreditDay(SQLModel, table=True):
    """Credits used on one UTC day, as the provider's usage stats give it; a
    later read of the same day replaces the earlier one."""
    __tablename__ = "credit_days"

    provider: str = Field(primary_key=True)
    day: str = Field(primary_key=True)  # YYYY-MM-DD, UTC
    used: int = 0
    updated_at: datetime = Field(default_factory=datetime.utcnow)


class CreditKey(SQLModel, table=True):
    """One API key's credits so far in the month that resets at `resets_at`, from the
    latest reading that carried them (#99), with the cap set on the collector, since
    the provider doesn't say it. A newer reading replaces the provider's rows."""
    __tablename__ = "credit_keys"

    provider: str = Field(primary_key=True)
    name: str = Field(primary_key=True)  # the key's name on the provider, never the key
    used: int = 0
    cap: Optional[int] = None
    resets_at: datetime                 # naive UTC: the month these credits belong to
    ts: datetime                        # the reading's time, naive UTC
    machine: str = Field(default=HUB_MACHINE)


class BalanceReading(SQLModel, table=True):
    """A prepaid account as its own API reports it, in micro-dollars (OpenRouter:
    credits bought and used, all time). OpenAI says neither, so its reading only
    marks when the costs were read; its spend is in `credit_days`."""
    __tablename__ = "balance_readings"
    __table_args__ = (
        UniqueConstraint("provider", "ts", "machine", name="uq_balance_reading"),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    provider: str = Field(index=True)   # openrouter, openai
    bought: Optional[int] = None        # micro-USD, all time
    used: Optional[int] = None          # micro-USD, all time
    ts: datetime = Field(index=True)    # when it was read, naive UTC
    machine: str = Field(default=HUB_MACHINE)


class AppCall(SQLModel, table=True):
    """One Claude call an app made with an API key, as the Claude Code CLI under the
    Agent SDK reports it (#119). It is kept beside the usage turns, not among them: it
    counts against the API credit only."""
    __tablename__ = "app_calls"

    id: Optional[int] = Field(default=None, primary_key=True)
    call_id: str = Field(index=True, unique=True)   # Anthropic's request id
    app: str = Field(index=True)
    ts: datetime = Field(index=True)    # naive UTC
    model_id: str
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read: int = 0
    cache_write: int = 0
    cost_usd: float = 0.0               # the CLI's own figure
