"""Refreshing the Claude API credit from the Console's billing page (#117): the hub's side, and the
script on its machine against a stand-in for brb-chrome. The figures are made up."""
import importlib.util
import json
import os
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest

import console_read as cr

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("console_balance", ROOT / "host" / "console_balance.py")
cb = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cb)

NOW = datetime(2026, 9, 20, 12)
PAGE = """Title: Billing | Claude Platform
URL: https://platform.claude.com/spending/billing

Credit balance
$7.10
Promotional credits
API credit (Ultra)
$1,062.40 of $1,100.00

Agent SDK, API, Batch API
\tOct 14, 2026, 3:53 PM GMT+2 Sep 14, 2026
Welcome gift
$5.00 of $5.00
\tSep 1, 2027, 1:00 AM GMT-4 Sep 1, 2026
"""


@pytest.fixture()
def folder(tmp_path, monkeypatch):
    monkeypatch.setattr(cr, "FOLDER", tmp_path)
    monkeypatch.setattr(cr, "BROWSER", "the laptop's Chrome")
    for name, kind in (("REQUEST", "request"), ("STOP", "stop"), ("RUN", "json")):
        monkeypatch.setattr(cb, name, tmp_path / f"console-read.{kind}")
    monkeypatch.setattr(cb, "DATA", tmp_path)
    return tmp_path


# ── the hub ──────────────────────────────────────────────────────────────────

def test_a_hub_without_a_reader_says_so(client, folder, monkeypatch):
    monkeypatch.setattr(cr, "BROWSER", "")
    assert client.get("/api/credits/anthropic/read").json()["available"] is False
    assert client.put("/api/credits/anthropic/read", json={}).status_code == 409
    assert list(folder.iterdir()) == []


def test_asking_leaves_one_request_and_a_second_press_changes_nothing(client, folder):
    assert client.get("/api/credits/anthropic/read").json()["state"] == "idle"
    first = client.put("/api/credits/anthropic/read", json={}).json()
    assert (first["state"], first["seconds"], first["browser"]) == ("asked", 0, "the laptop's Chrome")
    ask = (folder / "console-read.request").read_text()
    assert client.put("/api/credits/anthropic/read", json={}).json()["state"] == "asked"
    assert (folder / "console-read.request").read_text() == ask


def test_another_site_cannot_start_a_read(client, folder):
    r = client.put("/api/credits/anthropic/read", json={}, headers={"sec-fetch-site": "cross-site"})
    assert r.status_code == 403 and not (folder / "console-read.request").exists()


def test_the_states_of_a_read(folder):
    t = 1_000_000.0
    cr.ask(t)
    ask = json.loads((folder / "console-read.request").read_text())["id"]
    late = cr.view(t + cr.NOT_STARTED + 1)
    assert late["state"] == "failed" and "Is it installed?" in late["error"]

    run = {"id": ask, "started_at": t + 1, "usual": 12.4}
    cb.write_run(state="running", **run)
    assert {k: cr.view(t + 5)[k] for k in ("state", "seconds", "usual")} == {"state": "running", "seconds": 5, "usual": 12}
    assert cr.view(t + cr.STUCK + 1)["state"] == "failed"
    assert cr.stop(t + 6)["state"] == "stopping"

    cb.write_run(state="failed", error="asleep", ended_at=t + 9, **run)
    assert cr.view(t + 10)["error"] == "The laptop's Chrome didn't answer: it is asleep, closed, or signed out of the Claude extension."
    cb.write_run(state="failed", error="a code from a newer script", ended_at=t + 9, **run)
    assert cr.view(t + 10)["error"] == cr.OTHER

    cb.write_run(state="done", ended_at=t + 9, **run)
    assert cr.ask(t + 30)["state"] == "done"            # it has just come in
    assert cr.ask(t + 9 + cr.JUST_READ)["state"] == "asked"


def test_every_reason_the_script_gives_has_its_sentence():
    source = (ROOT / "host" / "console_balance.py").read_text()
    import re
    codes = set(cb.EXITS.values()) | {c for c in re.findall(r'"([a-z-]+)"', " ".join(re.findall(r"Failed\((.*)\)", source)))}
    assert codes - {"error"} <= set(cr.WHY) and len(codes) >= 8


def test_stop_before_the_script_started(folder):
    cr.ask()
    assert cr.stop()["state"] == "stopped"


# ── the page ─────────────────────────────────────────────────────────────────

def test_the_figures_come_from_the_page():
    api, gift = cb.grants(PAGE)
    assert api == {"name": "API credit (Ultra)", "left": 1062.4, "whole": 1100.0, "expires": datetime(2026, 10, 14, 13, 53)}
    assert gift["expires"] == datetime(2027, 9, 1, 5)
    assert cb.monthly([gift, api], NOW) is api
    assert cb.monthly([gift], NOW) is None                              # not a monthly credit
    assert cb.monthly([api], NOW + timedelta(days=30)) is None          # expired


def test_two_credits_at_a_renewal_give_the_new_one():
    old = {"name": "API credit (Ultra)", "left": 3.0, "whole": 100.0, "expires": NOW + timedelta(hours=1)}
    new = {**old, "left": 100.0, "expires": NOW + timedelta(days=31)}
    assert cb.monthly([new, old], NOW) is new


def test_a_page_still_loading_has_no_credit():
    assert cb.grants("URL: https://platform.claude.com/spending/billing\nLoading…") == []


# ── the script, against a stand-in for brb-chrome ────────────────────────────

@pytest.fixture()
def chrome(folder, monkeypatch):
    """`chrome(exit, page=…)` stands in for brb-chrome. The page's dates are this month's."""
    sent = []
    monkeypatch.setattr(cb, "send", sent.append)
    soon = (datetime.utcnow() + timedelta(days=20)).strftime("%b %-d, %Y, %-I:%M %p")

    def make(code=0, page=PAGE.replace("Oct 14, 2026, 3:53 PM", soon), body=""):
        transcript = folder / "t.jsonl"
        transcript.write_text("not json\n" + json.dumps({"timestamp": "2026-09-20T12:00:00Z", "message": {"content": [
            {"type": "tool_result", "content": [{"type": "text", "text": page}]}]}}) + "\n")
        out = json.dumps({"ok": code == 0, "exit": code, "state": "x", "answer": "The balance is $1.00 of $2.00", "transcript": str(transcript)})
        tool = folder / "brb-chrome"
        tool.write_text(f"#!/bin/sh\n{body}\ncat <<'END'\n{out}\nEND\nexit {code}\n")
        tool.chmod(0o755)
        monkeypatch.setattr(cb, "READER", str(tool))
        return sent
    return make


def test_a_read_sends_what_the_page_said_and_not_what_the_model_said(folder, chrome):
    sent = chrome()
    cr.ask()
    assert cb.serve() == 0
    assert [(c["left"], c["whole"], c["at"]) for c in sent] == [(1062.4, 1100.0, "2026-09-20T12:00:00Z")]
    assert cr.view()["state"] == "done"
    cb.serve()                                          # launchd wakes it again: nothing new was asked
    assert len(sent) == 1


@pytest.mark.parametrize("code,why", [(2, "claude-sign-in"), (4, "error"), (5, "busy"), (6, "asleep"), (7, "console-sign-in")])
def test_a_browser_that_does_not_answer(folder, chrome, code, why):
    sent = chrome(code)
    cr.ask()
    cb.serve()
    run = json.loads((folder / "console-read.json").read_text())
    assert (run["state"], run["error"], sent) == ("failed", why, [])


def test_a_page_without_the_credit_or_no_page_at_all(folder, chrome):
    for page, why in (("URL: https://platform.claude.com/spending/billing\nNo credits", "no-credit"), ("URL: https://example.com/", "no-page")):
        sent = chrome(page=page)
        with pytest.raises(cb.Failed, match=why):
            cb.read_page()
        assert sent == []


def test_an_old_request_is_dropped(folder, chrome):
    sent = chrome()
    cr.ask()
    old = time.time() - cb.OLD_REQUEST - 1
    os.utime(folder / "console-read.request", (old, old))
    cb.serve()
    assert sent == [] and not (folder / "console-read.json").exists()


def test_a_container_whose_clock_is_behind_is_served(folder, chrome):
    sent = chrome()
    cr.ask(time.time() - 600)
    cb.serve()
    assert len(sent) == 1


def test_a_read_already_going_is_left_alone(folder, chrome):
    import fcntl
    sent = chrome()
    cr.ask()
    with open(folder / "console-read.lock", "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        cb.serve()
    assert sent == []


def test_stop_ends_the_browser_run_too(folder, chrome, monkeypatch):
    """brb-chrome's child is a session of its own: Stop has to reach it."""
    # python3 -c runs the "Claude" child as brb-chrome does, writes its pid and waits for it
    child = folder / "child"
    body = (f"/usr/bin/env python3 -c 'import subprocess,sys; p=subprocess.Popen([\"sleep\",\"60\"], start_new_session=True); "
            f"open(\"{child}\",\"w\").write(str(p.pid)); p.wait()' & wait $!")
    sent = chrome(body=f"exec {body.split(' & ')[0]}")
    cr.ask()
    t = threading.Thread(target=cb.serve)
    t.start()
    for _ in range(100):
        if child.exists() and child.read_text():
            break
        time.sleep(0.1)
    assert cr.stop()["state"] == "stopping"
    t.join(15)
    assert not t.is_alive() and cr.view()["state"] == "stopped" and sent == []
    with pytest.raises(ProcessLookupError):
        os.kill(int(child.read_text()), 0)


def test_the_balance_reaches_the_hub(client, folder, monkeypatch):
    """The body the script sends is one the hub takes."""
    soon = datetime.utcnow().replace(second=0, microsecond=0) + timedelta(days=20)
    calls = {}

    class Answer:
        def read(self):
            return b""

    def urlopen(req, timeout):
        calls["r"] = client.request(req.get_method(), req.full_url.replace(cb.HUB, ""), content=req.data)
        return Answer()

    monkeypatch.setattr(cb.urllib.request, "urlopen", urlopen)
    cb.send({"left": 62.4, "whole": 100.0, "expires": soon, "at": (datetime.utcnow() - timedelta(seconds=9)).isoformat() + "Z"})
    d = calls["r"].json()
    assert calls["r"].status_code == 200 and d["balance"]["left"] == 62_400_000 and d["limit"] == 100_000_000
    assert d["window"]["reset"].startswith(soon.isoformat(timespec="minutes"))
