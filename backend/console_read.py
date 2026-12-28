"""Refresh the Claude API credit from the Console's billing page (#117).

An individual Console org has no API for its balance (#115), but a Chrome signed in
to the Console shows it. The hub can't reach a browser from its container, so it
only asks: it writes console-read.request beside the database. On the host, launchd
starts host/console_balance.py when that file changes; the script reads the page,
sends the balance to PUT /api/credits/anthropic/balance and says how it goes in
console-read.json. Stop goes the same way, through console-read.stop.

Nothing is read unless someone asks, one read at a time.
"""
import json
import os
import time
import uuid
from pathlib import Path
from typing import Optional

from database import DB_PATH

FOLDER = Path(DB_PATH).parent
# What the page calls the browser, "the laptop's Chrome" for example. Empty: this hub has no
# reader (host/console_balance.py --install), and the balance is typed.
BROWSER = os.getenv("CONSOLE_READER", "").strip()

USUAL = 15              # seconds a read takes, until one has been timed
JUST_READ = 60          # a balance read less than this ago isn't read again
NOT_STARTED = 25        # launchd starts the script in a second or two; later than this, nobody is there
STUCK = 300             # longer than the script lets a read last

WHY = {
    "claude-sign-in": "The Claude sign-in that drives {browser} has ended. Run brb-chrome login in Terminal, on the hub's machine.",
    "busy": "{browser} is busy with another job. Try again in a minute.",
    "asleep": "{browser} didn't answer: it is asleep, closed, or signed out of the Claude extension.",
    "console-sign-in": "The Console asks for a sign-in. Sign in there in {browser}, then try again.",
    "no-tool": "brb-chrome is not installed on the hub's machine.",
    "slow": "The read took too long and was stopped. Try again.",
    "no-page": "The billing page didn't open in {browser}. Try again.",
    "no-credit": "The billing page opened, but it showed no monthly credit.",
    "refused": "The hub refused the balance that was read. The reader's log says why.",
    "not-started": "The reader on the hub's machine didn't start. Is it installed?",
    "stuck": "The reader stopped answering. Try again.",
}
OTHER = "The read failed on the hub's machine. The reader's log says why."


def _path(kind: str) -> Path:
    return FOLDER / f"console-read.{kind}"


def _load(kind: str) -> dict:
    try:
        doc = json.loads(_path(kind).read_text())
        return doc if isinstance(doc, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(kind: str, doc: dict) -> None:
    tmp = _path(kind + ".tmp")
    tmp.write_text(json.dumps(doc))
    tmp.replace(_path(kind))


def _sentence(code: Optional[str]) -> str:
    text = WHY.get(code or "", OTHER).format(browser=BROWSER)
    return text[:1].upper() + text[1:]


def view(now: Optional[float] = None) -> dict:
    """The last read asked for. `state`: idle, asked, running, stopping, done, failed or stopped."""
    now = time.time() if now is None else now
    out = {"available": bool(BROWSER), "browser": BROWSER, "state": "idle", "error": None, "seconds": None, "usual": USUAL}
    ask, run = _load("request"), _load("json")
    out["usual"] = round(run.get("usual") or USUAL)
    if not BROWSER or not ask.get("id"):
        return out
    age = max(0, now - ask.get("at", 0))
    stop = _load("stop").get("id") == ask["id"]
    if run.get("id") == ask["id"]:
        state, code = run.get("state", "failed"), run.get("error")
    else:
        state, code = ("stopped" if stop else "asked"), None
    if state == "running" and age > STUCK:
        state, code = "failed", "stuck"
    elif state == "asked" and age > NOT_STARTED:
        state, code = "failed", "not-started"
    elif state == "running" and stop:
        state = "stopping"
    out["state"] = state
    if state in ("asked", "running", "stopping"):
        out["seconds"] = round(age)
    if state == "failed":
        out["error"] = _sentence(code)
    return out


def ask(now: Optional[float] = None) -> dict:
    """Ask for a read, unless one is going or a balance has just come in."""
    now = time.time() if now is None else now
    last = view(now)
    if last["state"] in ("asked", "running", "stopping"):
        return last
    if last["state"] == "done" and 0 <= now - _load("json").get("ended_at", 0) < JUST_READ:
        return last
    _write("request", {"id": uuid.uuid4().hex, "at": now})
    return view(now)


def stop(now: Optional[float] = None) -> dict:
    """Stop the read that is going."""
    last = view(now)
    if last["state"] in ("asked", "running"):
        _write("stop", {"id": _load("request")["id"]})
    return view(now)
