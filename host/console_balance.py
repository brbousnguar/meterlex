#!/usr/bin/env python3
"""Read the Claude API credit on the Console's billing page, when Meterlex is refreshed (#117).

The hub runs in a container and can't reach a browser, so it writes
data/console-read.request, and launchd starts this script when that file changes.
It asks `brb-chrome read` (a read-only Claude Code run in a Chrome that is signed in
to the Console) to open the billing page, takes the balance from the page's own text
in the run's transcript, never from what the model says about it, and sends it to
PUT /api/credits/anthropic/balance. How it went is in data/console-read.json, which
the hub shows. Nothing is clicked or typed on the Console, and nothing runs unless
the hub was asked.

    python3 host/console_balance.py            # what launchd runs
    python3 host/console_balance.py --print    # read the page now, print it, save nothing
    python3 host/console_balance.py --install  # write and load the LaunchAgent (--uninstall removes it)

Standard library only, Python 3.9 and up.
"""
import fcntl
import json
import os
import plistlib
import re
import signal
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parent.parent
DATA = Path(os.environ.get("METERLEX_DATA", ROOT / "data"))
HUB = os.environ.get("METERLEX_HUB", "http://127.0.0.1:8692")
READER = os.environ.get("METERLEX_CHROME", str(Path.home() / ".local/bin/brb-chrome"))
BROWSER = os.environ.get("METERLEX_BROWSER", "")      # a name the reader knows; empty: its default
MODEL = os.environ.get("METERLEX_READ_MODEL", "haiku")   # it only opens a page: the text is read here

REQUEST, STOP, RUN = (DATA / f"console-read.{x}" for x in ("request", "stop", "json"))
LABEL = "com.meterlex.console-balance"
PLIST = Path.home() / "Library/LaunchAgents" / f"{LABEL}.plist"
LOG = Path.home() / ".config/meterlex/console-balance.log"

BILLING = "https://platform.claude.com/spending/billing"
TIMEOUT, WAIT = 150, 45          # seconds: a run, and the wait for a browser another run holds
OLD_REQUEST = 60                 # a request nobody served for this long is dropped, not run late

PROMPT = f"""Open {BILLING} in your tab, call get_page_text on it once, then close the tab.
If the text has no line like '$12.34 of $56.78' yet, the page is still loading: call get_page_text again, three times at most.
Answer with one word: done."""


class Failed(Exception):
    """A read that didn't bring a balance: the reason's code. backend/console_read.py puts it in words."""


class Stopped(Exception):
    """Stop was pressed."""


# what brb-chrome's exit codes mean here
EXITS = {2: "claude-sign-in", 5: "busy", 6: "asleep", 7: "console-sign-in"}


# ── the page ─────────────────────────────────────────────────────────────────

_GRANT = re.compile(r"^[ \t]*(?P<name>[^\n$]+?)[ \t]*\n\s*\$(?P<left>[\d,]+\.\d\d) of \$(?P<whole>[\d,]+\.\d\d)", re.M)
_EXPIRES = re.compile(r"([A-Z][a-z]{2} \d{1,2}, \d{4}, \d{1,2}:\d\d [AP]M)\s*(?:GMT|UTC)(?:([+-])(\d{1,2})(?::?(\d\d))?)?")


def grants(text: str) -> list:
    """The promotional credits a billing page lists: name, left, whole, and when each expires (UTC)."""
    found = list(_GRANT.finditer(text))
    out = []
    for i, m in enumerate(found):
        end = found[i + 1].start() if i + 1 < len(found) else len(text)
        e = _EXPIRES.search(text, m.end(), end)       # the first date after the amounts, before the next credit
        if e is None:
            continue
        away = timedelta(hours=int(e.group(3) or 0), minutes=int(e.group(4) or 0))
        local = datetime.strptime(e.group(1), "%b %d, %Y, %I:%M %p")
        out.append({"name": m.group("name"),
                    "left": float(m.group("left").replace(",", "")),
                    "whole": float(m.group("whole").replace(",", "")),
                    "expires": local + away if e.group(2) == "-" else local - away})
    return out


def monthly(found: list, now: datetime) -> Optional[dict]:
    """The credit that comes with the plan: still open, and the last to expire when two overlap at a renewal.
    One that lasts longer than a month is another kind of grant."""
    live = [g for g in found if now < g["expires"] <= now + timedelta(days=32) and 0 <= g["left"] <= g["whole"]]
    named = [g for g in live if g["name"].lower().startswith("api credit")]
    return max(named or live, key=lambda g: g["expires"], default=None)


def pages(transcript: str) -> list:
    """(when, text) of each billing page the run read, from its transcript."""
    out = []
    with open(transcript, encoding="utf-8") as fh:
        for line in fh:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            content = (event.get("message") or {}).get("content")
            for x in content if isinstance(content, list) else []:
                if not isinstance(x, dict) or x.get("type") != "tool_result":
                    continue
                body = x.get("content")
                if isinstance(body, list):
                    body = "\n".join(y.get("text", "") for y in body if isinstance(y, dict) and y.get("type") == "text")
                if re.search(r"^URL: https://platform\.claude\.com/\S*billing", body or "", re.M):
                    out.append((event.get("timestamp"), body))
    return out


# ── the browser run ──────────────────────────────────────────────────────────

def _end(proc: subprocess.Popen) -> None:
    """Stop a read. brb-chrome runs Claude in a session of its own, so killing brb-chrome alone would leave
    Claude working: its children go first, and it then ends by itself and frees the browser."""
    def kids() -> list:
        out = subprocess.run(["/usr/bin/pgrep", "-P", str(proc.pid)], capture_output=True, text=True).stdout
        return [int(pid) for pid in out.split()]

    if not kids():
        proc.terminate()                    # it was waiting for the browser
    for _ in range(20):
        for pid in kids():
            try:
                os.killpg(pid, signal.SIGTERM)
            except ProcessLookupError:      # not a group of its own, or gone
                try:
                    os.kill(pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
        try:
            proc.wait(0.5)
            return
        except subprocess.TimeoutExpired:
            pass
    proc.kill()
    proc.wait()


def read_page(stopped=lambda: False) -> dict:
    """The monthly credit on the billing page now: left, whole, expires and `at`. Failed or Stopped otherwise."""
    cmd = [READER, "read", "--json", "--budget", "1", "--timeout", str(TIMEOUT), "--wait", str(WAIT), "--model", MODEL]
    if BROWSER:
        cmd += ["--browser", BROWSER]
    try:
        proc = subprocess.Popen(cmd + ["--", PROMPT], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, text=True)
    except OSError:
        raise Failed("no-tool")
    end = time.monotonic() + TIMEOUT + WAIT + 30
    out = None
    while out is None:
        try:
            out = proc.communicate(timeout=0.5)[0]
        except subprocess.TimeoutExpired:
            if stopped():
                _end(proc)
                raise Stopped()
            if time.monotonic() > end:
                _end(proc)
                raise Failed("slow")
    try:
        doc = json.loads(out)
    except ValueError:
        doc = {}
    if not doc.get("ok"):
        code = doc.get("exit") or proc.returncode
        print(f"console-balance: {READER} ended with {code} {doc.get('state', '')}", file=sys.stderr)
        raise Failed(EXITS.get(code, "error"))
    now = datetime.now(timezone.utc)
    read = pages(doc["transcript"]) if doc.get("transcript") else []
    for at, text in reversed(read):
        credit = monthly(grants(text), now.replace(tzinfo=None))
        if credit:
            return {**credit, "at": at or now.isoformat()}
    raise Failed("no-credit" if read else "no-page")


# ── the hub ──────────────────────────────────────────────────────────────────

def send(credit: dict) -> None:
    body = {"usd": credit["left"], "credit": credit["whole"], "at": credit["at"],
            "renews_at": credit["expires"].isoformat() + "Z"}
    req = urllib.request.Request(f"{HUB}/api/credits/anthropic/balance", data=json.dumps(body).encode(), method="PUT",
                                 headers={"content-type": "application/json"})
    try:
        urllib.request.urlopen(req, timeout=60).read()
    except OSError as e:                    # an HTTPError is one too: it carries the hub's reason
        print(f"console-balance: the hub said {e} {e.read()[:300] if hasattr(e, 'read') else ''}", file=sys.stderr)
        raise Failed("refused")


def write_run(**state) -> None:
    tmp = RUN.with_suffix(".tmp")
    tmp.write_text(json.dumps(state))
    tmp.replace(RUN)


def load(path: Path) -> dict:
    try:
        doc = json.loads(path.read_text())
        return doc if isinstance(doc, dict) else {}
    except (OSError, ValueError):
        return {}


def one(ask: str, usual: Optional[float]) -> None:
    """Serve one request and say how it went."""
    t0 = time.time()
    run = {"id": ask, "started_at": t0, "usual": usual}
    stopped = lambda: load(STOP).get("id") == ask
    write_run(state="running", **run)
    try:
        if stopped():
            raise Stopped()
        send(read_page(stopped))
        took = time.time() - t0
        run["usual"] = round((usual + took) / 2 if usual else took, 1)
        end = {"state": "done"}
    except Stopped:
        end = {"state": "stopped"}
    except Failed as e:
        end = {"state": "failed", "error": str(e)}
    except Exception as e:                  # the page must never wait for a read that died
        print(f"console-balance: {type(e).__name__}: {e}", file=sys.stderr)
        end = {"state": "failed", "error": "error"}
    write_run(ended_at=time.time(), **end, **run)
    print(datetime.now().isoformat(timespec="seconds"), end["state"], end.get("error", ""), flush=True)


def serve() -> int:
    """Serve the request in data/, if it wasn't served yet, and one made while it was being served."""
    with open(DATA / "console-read.lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0                        # a read is going, and it looks again before it leaves
        while True:
            ask, last = load(REQUEST), load(RUN)
            if not ask.get("id") or ask["id"] == last.get("id"):
                return 0
            # the file's own time, this machine's: the container's clock can be behind after a sleep
            if time.time() - REQUEST.stat().st_mtime > OLD_REQUEST:
                return 0
            one(ask["id"], last.get("usual"))


# ── launchd ──────────────────────────────────────────────────────────────────

def install() -> int:
    keep = {k: os.environ[k] for k in ("METERLEX_DATA", "METERLEX_HUB", "METERLEX_CHROME", "METERLEX_BROWSER",
                                       "METERLEX_READ_MODEL") if k in os.environ}
    LOG.parent.mkdir(parents=True, exist_ok=True)
    PLIST.parent.mkdir(parents=True, exist_ok=True)
    with open(PLIST, "wb") as fh:
        plistlib.dump({
            "Label": LABEL,
            "ProgramArguments": ["/usr/bin/python3", str(Path(__file__).resolve())],
            "WatchPaths": [str(REQUEST)],
            "ThrottleInterval": 1,
            "EnvironmentVariables": {"HOME": str(Path.home()), **keep,
                                     "PATH": f"{Path.home()}/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"},
            "StandardOutPath": str(LOG), "StandardErrorPath": str(LOG),
        }, fh)
    domain = f"gui/{os.getuid()}"
    subprocess.run(["launchctl", "bootout", f"{domain}/{LABEL}"], capture_output=True)
    done = subprocess.run(["launchctl", "bootstrap", domain, str(PLIST)], capture_output=True, text=True)
    print(f"{LABEL} watches {REQUEST}" if done.returncode == 0 else done.stderr.strip())
    return done.returncode


def uninstall() -> int:
    subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}"], capture_output=True)
    PLIST.unlink(missing_ok=True)
    print(f"{LABEL} removed")
    return 0


def main(argv: list) -> int:
    if argv == ["--install"]:
        return install()
    if argv == ["--uninstall"]:
        return uninstall()
    if argv == ["--print"]:
        try:
            print(json.dumps(read_page(), default=str))
            return 0
        except Failed as e:
            print(e, file=sys.stderr)
            return 1
    if argv:
        print(__doc__.strip(), file=sys.stderr)
        return 2
    return serve()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
