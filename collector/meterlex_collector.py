#!/usr/bin/env python3
"""Meterlex collector: reads the AI coding tools' session logs on this machine
and sends their token counts to the Meterlex hub.

Only counts leave the machine: tool, model, time, session id, project label and
token numbers. Prompts, replies, tool output and file contents are never read
into what is sent. `run --dry-run` prints exactly what would go.

    python meterlex_collector.py setup --hub URL --key KEY [--machine NAME] [--labels full|basename|hash] [--path SOURCE=DIR]
    python meterlex_collector.py run [--dry-run] [--full] [--reattribute]
    python meterlex_collector.py loop [--every 300]
    python meterlex_collector.py status
    python meterlex_collector.py rollup [--apply]
    python meterlex_collector.py install      # launchd on macOS, a Scheduled Task on Windows, a systemd timer on Linux
    python meterlex_collector.py statusline   # Claude Code's status line: records the Claude Max quota
    python meterlex_collector.py probe        # read the Claude Max quota now, with one tiny headless call
    python meterlex_collector.py credits [--elevenlabs-env FILE] [--elevenlabs-cap NAME=CREDITS] [--openrouter-env FILE] [--openai-env FILE]
                                         # read the ElevenLabs credits and the prepaid balances now
    python meterlex_collector.py pace KEY [--cost N]
                                         # may an ElevenLabs key spend N credits now and stay under its track? exit 0 yes, 3 no

One file, standard library only, Python 3.9+: macOS's own /usr/bin/python3 runs
it, and so does `uv run meterlex_collector.py …` on Windows.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import math
import os
import platform
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Iterator, Optional
from urllib.parse import urlencode, urlparse

VERSION = "0.14.0"
BATCH = 1000               # turns per POST
SPOOL_MAX = 500_000        # unsent turns kept on disk before the oldest are dropped
HOME = Path.home()

DEFAULT_PATHS = {
    "claude_code": "~/.claude/projects",
    "codex": "~/.codex/sessions",
    "antigravity": "~/.gemini/antigravity-cli",
    "gemini_cli": "~/.gemini",
    "copilot": "~/.copilot",
    "openclaw": "~/.openclaw",
    "hermes": "~/.hermes",
    # NeMo Relay writes a Hermes run's trajectory wherever its config says, so
    # there is no default: `setup --path hermes_relay=DIR` turns it on.
    "hermes_relay": None,
}
LABELS = ("full", "basename", "hash")
FREE_CODEX_PROVIDERS = {"ollama-launch", "ollama-launch-codex-app", "ollama"}


def config_dir() -> Path:
    if os.environ.get("METERLEX_HOME"):
        return Path(os.environ["METERLEX_HOME"])
    if os.name == "nt":
        return Path(os.environ.get("APPDATA", str(HOME / "AppData" / "Roaming"))) / "meterlex"
    return HOME / ".config" / "meterlex"


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def load_config() -> dict:
    cfg = _read_json(config_dir() / "config.json", {})
    cfg.setdefault("labels", "full")
    cfg.setdefault("paths", {})
    cfg.setdefault("machine", platform.node().split(".")[0].lower())
    if os.environ.get("METERLEX_HUB"):
        cfg["hub"] = os.environ["METERLEX_HUB"]
    if os.environ.get("METERLEX_KEY"):
        cfg["key"] = os.environ["METERLEX_KEY"]
    return cfg


def source_path(cfg: dict, name: str) -> Optional[Path]:
    """Where a source's logs are, or None for a source with no default that
    this machine has not pointed anywhere."""
    path = cfg["paths"].get(name) or DEFAULT_PATHS[name]
    return Path(os.path.expanduser(path)) if path else None


# ── shared helpers ────────────────────────────────────────────────────────────

def _parse_ts(ts) -> Optional[str]:
    """ISO timestamp → naive UTC ISO string, the hub's storage format."""
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt.isoformat()


def _ms_ts(ms) -> Optional[str]:
    try:
        return datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc).replace(tzinfo=None).isoformat()
    except (TypeError, ValueError, OSError):
        return None


def _now() -> str:
    return datetime.now(timezone.utc).replace(tzinfo=None).isoformat()


def _to_int(v) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


TOKEN_FIELDS = ("input_tokens", "output_tokens", "cache_read", "cache_write", "reasoning_tokens")


def turn(source, session_id, turn_key, project, model_id, ts, inp=0, out=0, cache_read=0,
         cache_write=0, reasoning=0, total=None, origin=None, snapshot=False, alt_keys=None,
         branch=None, provider=None) -> dict:
    """One usage record, the hub's wire format. `snapshot` rows (a whole
    session's running totals) replace their previous values on the hub.
    `alt_keys` are older keys the same usage was once stored under, so the hub
    can fold those rows into this one. `provider` is who billed the reply, when
    the harness says it."""
    t = {
        "source": source, "session_id": str(session_id), "turn_key": str(turn_key),
        "project": project or "", "model_id": model_id or "unknown", "ts": ts or _now(),
        "input_tokens": inp, "output_tokens": out, "cache_read": cache_read, "cache_write": cache_write,
        "reasoning_tokens": reasoning,
        "total_tokens": total if total is not None else inp + out + cache_read + cache_write,
        "origin": origin, "snapshot": snapshot,
    }
    if branch:
        t["branch"] = branch
    if provider:
        t["provider"] = str(provider)
    if alt_keys:
        t["alt_keys"] = list(alt_keys)
    return t


def _merge_max(a: dict, b: dict) -> dict:
    """Two records of the same reply: each token count at its largest (a reply's
    numbers only grow as it streams), the earliest time, every old key."""
    m = dict(a)
    for f in TOKEN_FIELDS:
        m[f] = max(a[f], b[f])
    m["total_tokens"] = m["input_tokens"] + m["output_tokens"] + m["cache_read"] + m["cache_write"]
    m["ts"] = min(a["ts"], b["ts"])
    m["origin"] = a.get("origin") or b.get("origin")
    if b.get("branch") and not a.get("branch"):
        m["branch"] = b["branch"]
    keys = list(dict.fromkeys((a.get("alt_keys") or []) + (b.get("alt_keys") or [])))
    if keys:
        m["alt_keys"] = keys
    return m


def _lines(fp: Path, offset: int) -> Iterator[tuple[int, Optional[dict]]]:
    """Complete JSONL lines from `offset`, as (end offset, parsed or None). A
    trailing line without its newline is left for the next pass."""
    with open(fp, "rb") as fh:
        fh.seek(offset)
        while True:
            raw = fh.readline()
            if not raw or not raw.endswith((b"\n", b"\r")):
                return
            offset += len(raw)
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                yield offset, json.loads(line)
            except ValueError:
                yield offset, None


def _incremental(state: dict, key: str, fp: Path, full: bool) -> Optional[int]:
    """Where to resume reading `fp`, or None when it hasn't changed."""
    try:
        size = fp.stat().st_size
    except OSError:
        return None
    seen = state["files"].get(key)
    if full or not seen or size < seen.get("size", 0):
        return 0
    if size == seen.get("size"):
        return None
    return seen.get("offset", 0)


def _mark(state: dict, key: str, fp: Path, offset: int, **extra) -> None:
    try:
        size = fp.stat().st_size
    except OSError:
        size = offset
    state["files"][key] = {"offset": offset, "size": size, **extra}


def _snapshot_changed(state: dict, key: str, t: dict) -> bool:
    digest = hashlib.sha1(json.dumps(t, sort_keys=True).encode()).hexdigest()
    if state["snapshots"].get(key) == digest:
        return False
    state["snapshots"][key] = digest
    return True


# ── projects: a folder rolls up to its repository ─────────────────────────────

# Folders that belong to the project around them, even when they hold a git
# checkout of their own (SwiftPM and CocoaPods clone dependencies with .git).
_DEPENDENCY_DIRS = {"node_modules", ".build", "Pods", "Carthage", "DerivedData", ".venv", "venv",
                    "vendor", "site-packages", ".gradle", "target"}
_root_cache: dict = {}


def _is_absolute(path: str) -> bool:
    return path.startswith("/") or bool(re.match(r"^[A-Za-z]:[\\/]", path)) or path.startswith("\\\\")


_WORKTREE_DIR = re.compile(r"^(.+)-wt$")


def _main_checkout(git_file: Path) -> Optional[Path]:
    """A worktree's `.git` is a file naming the main checkout's git folder
    (`gitdir: /repo/.git/worktrees/x`); its work belongs to that checkout."""
    try:
        text = git_file.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    if not text.startswith("gitdir:"):
        return None
    gitdir = Path(text[len("gitdir:"):].strip())
    if not gitdir.is_absolute():
        gitdir = (git_file.parent / gitdir).resolve()
    for parent in gitdir.parents:
        if parent.name == ".git":
            return parent.parent
    return None


def _repository(path: str) -> Optional[str]:
    """The repository a folder or file belongs to, or None outside every one.

    - the nearest parent with a `.git`, cut above any dependency folder;
    - a git worktree counts toward its main checkout;
    - a worktree folder that is gone, named `<repo>-wt/<name>` (the layout
      these machines use), counts toward `<repo>` when that repository exists.
    """
    if not path or not _is_absolute(path):
        return None
    if path in _root_cache:
        return _root_cache[path]
    parts = re.split(r"[\\/]", path)
    for i, part in enumerate(parts):
        if part in _DEPENDENCY_DIRS:
            parts = parts[:i]
            break
    for i, part in enumerate(parts):
        m = _WORKTREE_DIR.match(part)
        if m and i + 1 < len(parts):
            sibling = parts[:i] + [m.group(1)]
            main = Path(os.sep.join(sibling)) if sibling[0] else Path("/" + "/".join(sibling[1:]))
            if (main / ".git").exists():
                parts = sibling
            break
    p = Path(os.sep.join(parts)) if parts[0] else Path("/" + "/".join(parts[1:]))
    root = None
    candidate = None
    for candidate in [p, *p.parents]:
        try:
            marker = candidate / ".git"
            if marker.is_dir():
                root = str(candidate)
            elif marker.is_file():
                main = _main_checkout(marker)
                root = str(main if main and (main / ".git").is_dir() else candidate)
            else:
                continue
        except OSError:
            pass
        break
    if root and candidate is not None and candidate != p:
        root = _unignored_project(candidate, p, root)
    _root_cache[path] = root
    return root


_ignore_cache: dict = {}


def _unignored_project(repo_dir: Path, p: Path, root: str) -> str:
    """A folder the repository ignores is not part of it: `~/Server` ignores
    `webapps/`, so `~/Server/webapps/time-tracker` (no repository of its own)
    is its own project, named by the folder just below the ignored one. Asks
    git; without git, the repository is kept."""
    rel = p.relative_to(repo_dir).parts
    prefixes = ["/".join(rel[:i + 1]) + "/" for i in range(len(rel))]
    key = (str(repo_dir), prefixes[-1])
    if key not in _ignore_cache:
        try:
            done = subprocess.run(["git", "-C", str(repo_dir), "check-ignore", "--stdin"],
                                  input="\n".join(prefixes), capture_output=True, text=True, timeout=10)
            ignored = {ln.strip() for ln in done.stdout.splitlines()}
        except (OSError, subprocess.SubprocessError):
            ignored = set()
        _ignore_cache[key] = ignored
    ignored = _ignore_cache[key]
    for i, prefix in enumerate(prefixes):
        if prefix in ignored:
            if i + 1 < len(rel) and _holds_repositories(repo_dir.joinpath(*rel[:i + 1])):
                return str(repo_dir.joinpath(*rel[:i + 2]))
            return root
    return root


def _holds_repositories(folder: Path) -> bool:
    """An ignored folder holding other repositories (`~/Server/webapps/`) is a
    shelf of projects; one that holds none (`dist/`, `data/`) is part of the
    repository around it."""
    key = str(folder)
    if key not in _ignore_cache:
        try:
            _ignore_cache[key] = any((c / ".git").exists() for c in folder.iterdir() if c.is_dir())
        except OSError:
            _ignore_cache[key] = False
    return _ignore_cache[key]


def project_root(path: str) -> str:
    """The project a working folder counts toward: its repository, or the
    folder itself outside every repository (or once it is gone from this
    machine, when there is nothing left to look at)."""
    return _repository(path) or path or ""


def _is_inside(child: str, parent: str) -> bool:
    return child != parent and child.startswith(parent.rstrip("\\/") + ("\\" if "\\" in parent else "/"))


_CD = re.compile(r"""^\s*cd\s+(?:"([^"]+)"|'([^']+)'|([^\s;&|]+))""")


def _touched_paths(message: dict, cwd: str) -> list:
    """Absolute paths one reply's tool calls worked on: the files it read or
    edited, the folders it searched, and a Bash `cd` target. Read locally to
    pick the project; the paths themselves are never sent."""
    found = []
    content = message.get("content")
    if not isinstance(content, list):
        return found
    for block in content:
        if not isinstance(block, dict) or block.get("type") != "tool_use":
            continue
        args = block.get("input") or {}
        if not isinstance(args, dict):
            continue
        for key in ("file_path", "notebook_path", "path"):
            v = args.get(key)
            if isinstance(v, str) and v:
                # a file is never a project: its folder is what counts
                is_file = key != "path" or Path(v).is_file()
                found.append(os.path.dirname(v) if is_file else v)
        cmd = args.get("command")
        if isinstance(cmd, str):
            m = _CD.match(cmd)
            if m:
                target = os.path.expanduser(next(g for g in m.groups() if g))
                if not _is_absolute(target) and cwd:
                    target = os.path.normpath(os.path.join(cwd, target))
                found.append(target)
    return [f for f in found if _is_absolute(f)]


def attribute(cwd: str, touched: list, focus: Optional[str]) -> tuple[str, Optional[str]]:
    """(project, new focus) for one reply.

    The project is the repository of the reply's working folder, unless the
    reply worked on files in another repository: a session started in
    ~/Server that edits ~/Server/webapps/x, or ~/Projects/y, counts toward
    that one. Files outside every repository (scratch files, ~/.claude) do
    not name a project. A reply that touches no repository stays with the
    last other one the session worked in, until it works on its own again:
    the text that explains an edit belongs to the same project as the edit."""
    base = project_root(cwd)
    repos = [r for r in (_repository(t) for t in touched) if r]
    other = [r for r in repos if r != base]
    if other:
        best = max(set(other), key=lambda r: (other.count(r), -other.index(r)))
        return best, best
    if repos:  # worked on its own repository
        return base, None
    if focus:  # touched nothing that is a project: stays with the last one
        return focus, focus
    return base, None


def _branch(name, cwd: str) -> Optional[str]:
    """The reply's git branch, when its folder is in a repository. Claude Code
    records `HEAD` outside every repository (and on a detached checkout), which
    names nothing."""
    if not name or name == "HEAD" or not _repository(cwd):
        return None
    return name


# ── Claude Code: ~/.claude/projects/**/*.jsonl ────────────────────────────────

def _claude_origin(event: dict) -> Optional[str]:
    if event.get("isSidechain"):
        return "subagent"
    entry = event.get("entrypoint") or ""
    if entry == "cli":
        return "interactive"
    if entry.startswith("sdk"):
        return "automated"
    return None


def read_claude_code(root: Path, state: dict, full: bool) -> Iterator[dict]:
    """One record per reply. Claude Code logs each part of a reply (thinking,
    text, each tool call) as its own line carrying the whole reply's usage, so
    counting lines counts a reply two or three times; the reply's message id is
    the key, and its per-line uuids travel as alt_keys."""
    for fp in sorted(root.rglob("*.jsonl")):
        key = "cc:" + fp.relative_to(root).as_posix()
        offset = _incremental(state, key, fp, full)
        if offset is None:
            continue
        replies: dict = {}
        end = offset
        seen = {} if offset == 0 else (state["files"].get(key) or {})
        focus, start = seen.get("focus"), seen.get("start")
        for end, event in _lines(fp, offset):
            if start is None and event and event.get("cwd"):
                start = project_root(event["cwd"])  # the session's first folder
            if not event or event.get("type") != "assistant":
                continue
            msg = event.get("message") or {}
            usage = msg.get("usage")
            uuid = event.get("uuid")
            if not usage or not uuid:
                continue
            msg_id = msg.get("id")
            cwd = event.get("cwd", "")
            project, focus = attribute(cwd, _touched_paths(msg, cwd), focus)
            t = turn(
                "claude-code", event.get("sessionId") or fp.stem, msg_id or uuid, project,
                msg.get("model", "unknown"), _parse_ts(event.get("timestamp")),
                inp=_to_int(usage.get("input_tokens")), out=_to_int(usage.get("output_tokens")),
                cache_read=_to_int(usage.get("cache_read_input_tokens")),
                cache_write=_to_int(usage.get("cache_creation_input_tokens")),
                origin=_claude_origin(event), alt_keys=[uuid] if msg_id else None,
                # Claude Code records the branch of the repository the session started
                # in, whatever the working folder: it names nothing in another one
                branch=_branch(event.get("gitBranch"), cwd) if project == start else None,
            )
            k = (t["session_id"], t["turn_key"])
            if k in replies:
                merged = _merge_max(replies[k], t)
                if t["project"] != project_root(cwd):
                    merged["project"] = t["project"]  # a later part of the reply named another repo
                    merged.pop("branch", None)
                    if t.get("branch"):
                        merged["branch"] = t["branch"]
                replies[k] = merged
            else:
                replies[k] = t
        yield from replies.values()
        _mark(state, key, fp, end, focus=focus, start=start)


# ── Codex: ~/.codex/sessions/**/*.jsonl (token_count events) ──────────────────

def _codex_meta(fp: Path) -> tuple[str, str, str, str]:
    """(session_id, provider, cwd, originator) from the first session_meta."""
    try:
        with open(fp, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if e.get("type") == "session_meta":
                    p = e.get("payload") or {}
                    return (p.get("session_id") or p.get("id") or fp.stem, p.get("model_provider", "openai"),
                            p.get("cwd", ""), p.get("originator", ""))
    except OSError:
        pass
    return fp.stem, "openai", "", ""


def read_codex(root: Path, state: dict, full: bool) -> Iterator[dict]:
    for fp in sorted(root.rglob("*.jsonl")):
        key = "cx:" + fp.relative_to(root).as_posix()
        offset = _incremental(state, key, fp, full)
        if offset is None:
            continue
        session_id, provider, project, originator = _codex_meta(fp)
        is_free = provider in FREE_CODEX_PROVIDERS
        fallback = f"local/{provider}" if is_free else "gpt-5"
        # the model in effect where the last pass stopped (turn_context events
        # before `offset` aren't seen again)
        current = (state["files"].get(key) or {}).get("last_model") if offset else None
        current = current or fallback
        origin = "automated" if "exec" in originator else ("interactive" if originator else None)
        # Codex sometimes repeats a token_count event with an unchanged running
        # total; its last_token_usage would then count the same turn twice.
        last_total = (state["files"].get(key) or {}).get("last_total") if offset else None
        end = offset
        for end, event in _lines(fp, offset):
            if not event:
                continue
            if event.get("type") == "turn_context":
                current = (event.get("payload") or {}).get("model") or current
                continue
            payload = event.get("payload") or {}
            if event.get("type") != "event_msg" or payload.get("type") != "token_count":
                continue
            info = payload.get("info") or {}
            last = info.get("last_token_usage") or {}
            if not isinstance(last, dict) or not last:
                continue
            running = info.get("total_token_usage")
            if running is not None and running == last_total:
                continue
            last_total = running
            ts_str = event.get("timestamp", "")
            inp, out = _to_int(last.get("input_tokens")), _to_int(last.get("output_tokens"))
            yield turn(
                "codex", session_id, ts_str or f"offset:{end}", project, fallback if is_free else current,
                _parse_ts(ts_str), inp=inp, out=out, cache_read=_to_int(last.get("cached_input_tokens")),
                reasoning=_to_int(last.get("reasoning_output_tokens")), total=inp + out, origin=origin,
            )
        _mark(state, key, fp, end, last_model=current, last_total=last_total)


# ── Antigravity: ~/.gemini/antigravity-cli/conversations/*.db ─────────────────

_AGY_MODEL = re.compile(rb"gemini[a-z0-9\-\.]+", re.I)
_AGY_WS = re.compile(rb"file:///[^\x00-\x08\x0a-\x1f]+")


def _pv(data: bytes, pos: int) -> tuple[int, int]:
    r = shift = 0
    while pos < len(data):
        b = data[pos]
        pos += 1
        r |= (b & 0x7F) << shift
        if not b & 0x80:
            return r, pos
        shift += 7
    return r, pos


def _pf(data: bytes) -> dict:
    """Shallow protobuf parse → {field: [values]}."""
    out: dict = {}
    pos, n = 0, len(data)
    while pos < n:
        try:
            tag, pos = _pv(data, pos)
            fn, wt = tag >> 3, tag & 7
            if wt == 0:
                v, pos = _pv(data, pos)
                out.setdefault(fn, []).append(v)
            elif wt == 2:
                ln, pos = _pv(data, pos)
                out.setdefault(fn, []).append(data[pos:pos + ln])
                pos += ln
            elif wt == 1:
                pos += 8
            elif wt == 5:
                pos += 4
            else:
                break
        except Exception:
            break
    return out


def _agy_usage(payload: bytes) -> tuple[int, int]:
    """(output tokens, cumulative prompt tokens): payload → 5 → 9 → {3, 5}."""
    try:
        for f5 in _pf(payload).get(5, []):
            if isinstance(f5, bytes):
                for f9 in _pf(f5).get(9, []):
                    if isinstance(f9, bytes):
                        p = _pf(f9)
                        return (next((v for v in p.get(3, []) if isinstance(v, int)), 0),
                                next((v for v in p.get(5, []) if isinstance(v, int)), 0))
    except Exception:
        pass
    return 0, 0


def _agy_extract(db: Path) -> tuple[int, str, str, int, int]:
    """(steps, model, workspace, input tokens, output tokens) of one conversation."""
    try:
        con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
        c = con.cursor()
        steps = c.execute("SELECT COUNT(*) FROM steps").fetchone()[0]
        counts: dict = {}
        for (data,) in c.execute("SELECT data FROM gen_metadata"):
            for m in _AGY_MODEL.findall(data or b""):
                v = m.decode("utf-8", "replace")
                if v != "gemini-default":
                    counts[v] = counts.get(v, 0) + 1
        model = max(counts, key=counts.__getitem__) if counts else "gemini"
        out_total = max_in = 0
        for (payload,) in c.execute("SELECT step_payload FROM steps WHERE step_type=15"):
            if payload:
                o, i = _agy_usage(payload)
                out_total += o
                max_in = max(max_in, i)
        workspace = ""
        row = c.execute("SELECT data FROM trajectory_metadata_blob LIMIT 1").fetchone()
        if row and row[0]:
            hit = _AGY_WS.findall(row[0])
            if hit:
                workspace = hit[0].decode("utf-8", "replace").replace("file://", "")
        con.close()
        return steps, model, workspace, max_in, out_total
    except Exception:
        return 0, "gemini", "", 0, 0


def read_antigravity(root: Path, state: dict, full: bool) -> Iterator[dict]:
    conv_dir = root / "conversations"
    if not conv_dir.is_dir():
        return
    summary: dict = {}
    summary_db = root / "conversation_summaries.db"
    if summary_db.exists():
        try:
            con = sqlite3.connect(f"file:{summary_db.as_posix()}?mode=ro", uri=True)
            for cid, ws_json, lmt in con.execute(
                "SELECT conversation_id, workspace_uris, last_modified_time FROM conversation_summaries"
            ):
                project = ""
                try:
                    uris = json.loads(ws_json or "[]")
                    project = urlparse(uris[0]).path if uris else ""
                except (ValueError, IndexError):
                    pass
                summary[cid] = {"project": project, "ts": _parse_ts(lmt)}
            con.close()
        except sqlite3.Error:
            pass
    for db in sorted(conv_dir.glob("*.db")):
        cid = db.stem
        steps, model, workspace, inp, out = _agy_extract(db)
        if not steps:
            continue
        meta = summary.get(cid, {})
        ts = meta.get("ts") or datetime.fromtimestamp(db.stat().st_mtime, tz=timezone.utc).replace(tzinfo=None).isoformat()
        t = turn("antigravity", cid, "session", meta.get("project") or workspace, model, ts,
                 inp=inp, out=out, total=inp + out, snapshot=True)
        if full or _snapshot_changed(state, f"agy:{cid}", t):
            yield t


# ── Gemini CLI: ~/.gemini/tmp/<project>/chats/session-*.jsonl ────────────────

def read_gemini_cli(root: Path, state: dict, full: bool) -> Iterator[dict]:
    tmp = root / "tmp"
    if not tmp.is_dir():
        return
    # projects.json maps each project path to its tmp/ folder name
    slugs = {v: k for k, v in (_read_json(root / "projects.json", {}).get("projects") or {}).items()}
    for fp in sorted(tmp.glob("*/chats/*.jsonl")):
        project = slugs.get(fp.parent.parent.name, fp.parent.parent.name)
        key = "gm:" + fp.relative_to(tmp).as_posix()
        offset = _incremental(state, key, fp, full)
        if offset is None:
            continue
        # Gemini CLI appends a message again each time it updates it (one file
        # held 56,651 lines for 908 messages): the id is the key, the last copy wins.
        messages: dict = {}
        end = offset
        for end, msg in _lines(fp, offset):
            if not msg or msg.get("type") != "gemini" or not isinstance(msg.get("tokens"), dict):
                continue
            tok = msg["tokens"]
            cached = _to_int(tok.get("cached"))
            thoughts = _to_int(tok.get("thoughts"))
            # input counts the cached part; thoughts are billed as output
            t = turn("gemini-cli", fp.stem, msg.get("id") or f"offset:{end}", project, msg.get("model") or "gemini",
                     _parse_ts(msg.get("timestamp")), inp=max(0, _to_int(tok.get("input")) - cached),
                     out=_to_int(tok.get("output")) + thoughts, cache_read=cached, reasoning=thoughts,
                     total=_to_int(tok.get("total")) or None, origin="interactive")
            messages[t["turn_key"]] = t
        yield from messages.values()
        _mark(state, key, fp, end)


# ── Copilot CLI: ~/.copilot/session-state/<id>/events.jsonl ──────────────────

def _copilot_session(fp: Path) -> tuple[str, Optional[str], dict]:
    """(cwd, start time, the latest per-model totals) of one session."""
    cwd, started, metrics = "", None, {}
    for _, event in _lines(fp, 0):
        if not event:
            continue
        data = event.get("data") or {}
        started = started or _parse_ts(event.get("timestamp")) or _ms_ts(data.get("sessionStartTime"))
        if event.get("type") == "session.start":
            cwd = (data.get("context") or {}).get("cwd") or cwd
        if data.get("modelMetrics"):
            metrics = data["modelMetrics"]
    return cwd, started, metrics


def read_copilot(root: Path, state: dict, full: bool) -> Iterator[dict]:
    for fp in sorted((root / "session-state").glob("*/events.jsonl")):
        key = "cp:" + fp.parent.name
        if _incremental(state, key, fp, full) is None:
            continue
        cwd, started, metrics = _copilot_session(fp)
        for model, m in metrics.items():
            u = m.get("usage") or {}
            cache_read, cache_write = _to_int(u.get("cacheReadTokens")), _to_int(u.get("cacheWriteTokens"))
            # inputTokens includes both cache parts
            yield turn("copilot", fp.parent.name, f"session:{model}", cwd, model, started,
                       inp=max(0, _to_int(u.get("inputTokens")) - cache_read - cache_write),
                       out=_to_int(u.get("outputTokens")), cache_read=cache_read, cache_write=cache_write,
                       reasoning=_to_int(u.get("reasoningTokens")), snapshot=True)
        _mark(state, key, fp, 0)
    # older CLIs kept per-session totals in data.db
    legacy = root / "data.db"
    if legacy.exists():
        try:
            con = sqlite3.connect(f"file:{legacy.as_posix()}?mode=ro", uri=True)
            rows = con.execute(
                "SELECT id, created_at, updated_at, total_input_tokens, total_output_tokens, "
                "total_cached_tokens, total_reasoning_tokens FROM sessions"
            ).fetchall()
            con.close()
        except sqlite3.Error:
            rows = []
        for sid, created, updated, inp, out, cached, rsn in rows:
            inp, out, cached, rsn = map(_to_int, (inp, out, cached, rsn))
            if inp + out + cached + rsn == 0:
                continue
            t = turn("copilot", sid, "session", "", "copilot-auto", _parse_ts(created) or _parse_ts(updated),
                     inp=max(0, inp - cached), out=out, cache_read=cached, reasoning=rsn, total=inp + out,
                     snapshot=True)
            if full or _snapshot_changed(state, f"cpdb:{sid}", t):
                yield t


# ── OpenClaw agents: ~/.openclaw/agents/<id>/agent/openclaw-agent.sqlite ─────

# agent:<id>:<channel>[:<kind>:<address>] — the channel says who started the run.
OPENCLAW_AUTOMATED = {"cron", "main", "explicit", "heartbeat", "schedule"}


def _openclaw_origin(session_key: str) -> str:
    """A run started by a schedule, by another agent, or by a person in a chat.
    `main` is the agent's own session, which is where its unattended work runs."""
    parts = (session_key or "").split(":")
    channel = parts[2] if len(parts) > 2 else ""
    if channel in OPENCLAW_AUTOMATED:
        return "automated"
    if channel == "agent":
        return "subagent"
    return "interactive"


def _hosted_model(provider: str, model_id: str) -> str:
    """The rate card keys resold models by their host: `ollama/<m>:cloud`,
    `openrouter/<vendor>/<m>`. A model called by its own vendor keeps its id."""
    if not model_id:
        return "unknown"
    if provider in ("ollama", "openrouter") and not model_id.startswith(f"{provider}/"):
        return f"{provider}/{model_id}"
    return model_id


# Node's zlib reads Brotli; it gets one base64 blob per line and answers with a
# JSON list of the texts, null for a blob it could not read.
_BROTLI_JS = (
    "const z=require('zlib');let s='';process.stdin.setEncoding('utf8');"
    "process.stdin.on('data',d=>s+=d);process.stdin.on('end',()=>{"
    "const out=s.split('\\n').filter(Boolean).map(b=>{try{"
    "return z.brotliDecompressSync(Buffer.from(b,'base64')).toString('utf8')}catch(e){return null}});"
    "process.stdout.write(JSON.stringify(out))})")
BROTLI_CHUNK = 200


def node_binary() -> Optional[str]:
    """launchd runs the collector without a PATH, so look where Node lives."""
    for cand in (os.environ.get("METERLEX_NODE"), shutil.which("node"),
                 str(Path.home() / ".local" / "bin" / "node"), "/opt/homebrew/bin/node", "/usr/local/bin/node"):
        if cand and os.access(cand, os.X_OK):
            return cand
    return None


def brotli_decode(blobs: list) -> Optional[list]:
    """The texts of Brotli blobs, None for a blob that does not decode. The
    whole answer is None when Node is missing or fails."""
    if not blobs:
        return []
    node = node_binary()
    if not node:
        return None
    out: list = []
    for i in range(0, len(blobs), BROTLI_CHUNK):
        part = blobs[i:i + BROTLI_CHUNK]
        try:
            res = subprocess.run(
                [node, "-e", _BROTLI_JS], capture_output=True, text=True, encoding="utf-8", timeout=300,
                input="\n".join(base64.b64encode(bytes(b)).decode() for b in part))
            texts = json.loads(res.stdout) if res.returncode == 0 else None
        except (OSError, subprocess.SubprocessError, ValueError):
            texts = None
        if not isinstance(texts, list) or len(texts) != len(part):
            return None
        out.extend(texts)
    return out


def _openclaw_events(con: sqlite3.Connection, agent: str, since: int) -> tuple[list, Optional[int]]:
    """(created_at, event text) for each event after `since`, and the created_at
    the watermark must stay below, if any.

    OpenClaw stores its newer events Brotli-compressed in `event_payload` and
    leaves `event_json` empty (#115). An event that can't be read for want of a
    decoder (Node missing, a codec this file doesn't know) holds the watermark
    just before it, so the next run, or a fixed collector, reads it again."""
    cols = {r[1] for r in con.execute("PRAGMA table_info(trajectory_runtime_events)")}
    if {"event_payload", "event_codec"} <= cols:
        raw = con.execute("SELECT created_at, event_json, event_payload, event_codec "
                          "FROM trajectory_runtime_events WHERE created_at > ? ORDER BY created_at", (since,)).fetchall()
    else:
        raw = [(at, text, None, None) for at, text in con.execute(
            "SELECT created_at, event_json FROM trajectory_runtime_events "
            "WHERE created_at > ? ORDER BY created_at", (since,))]

    packed = [i for i, (_, text, blob, codec) in enumerate(raw) if not text and blob is not None and codec]
    br = [i for i in packed if raw[i][3] == "br"]
    texts = brotli_decode([raw[i][2] for i in br])
    decoded = dict(zip(br, texts)) if texts is not None else {}

    held = next((i for i in packed if i not in decoded), None)
    held_at = None if held is None else _to_int(raw[held][0])
    rows, broken = [], 0
    for i, (at, text, _, _) in enumerate(raw):
        if held_at is not None and _to_int(at) >= held_at:
            break
        if i in decoded:
            text = decoded[i]
            broken += text is None
        rows.append((at, text))
    if held is not None:
        why = (f"codec {raw[held][3]!r} unknown" if raw[held][3] != "br"
               else "Node not found or failed (set METERLEX_NODE)")
        print(f"openclaw {agent}: compressed events from {_ms_ts(held_at)} held back, {why}", file=sys.stderr)
    if broken:
        print(f"openclaw {agent}: {broken} compressed event(s) did not decode, skipped", file=sys.stderr)
    return rows, held_at


def read_openclaw(root: Path, state: dict, full: bool) -> Iterator[dict]:
    for db in sorted(root.glob("agents/*/agent/openclaw-agent.sqlite")):
        agent = db.parent.parent.name
        key = f"oc:{agent}"
        seen = state["files"].get(key) or {}
        # created_at is epoch milliseconds; it is the watermark, because the
        # rows live in a database that rewrites itself, not an append-only log.
        watermark = 0 if full else int(seen.get("watermark") or 0)
        try:
            con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
            rows, held = _openclaw_events(con, agent, watermark)
            con.close()
        except sqlite3.Error:
            continue
        newest = watermark
        for created_at, blob in rows:
            newest = max(newest, int(created_at or 0))
            try:
                event = json.loads(blob)
            except (TypeError, ValueError):
                continue
            if event.get("type") != "model.completed":
                continue
            usage = ((event.get("data") or {}).get("usage")) or {}
            if not usage:
                continue
            yield turn(
                "openclaw",
                event.get("sessionId") or agent,
                f'{event.get("runId") or "run"}:{event.get("seq")}',
                agent,                      # the agent is the "where" of an agent run
                _hosted_model(event.get("provider") or "", event.get("modelId") or ""),
                _parse_ts(event.get("ts")) or _ms_ts(created_at),
                inp=_to_int(usage.get("input")), out=_to_int(usage.get("output")),
                cache_read=_to_int(usage.get("cacheRead")), cache_write=_to_int(usage.get("cacheWrite")),
                total=_to_int(usage.get("total")) or None,
                origin=_openclaw_origin(event.get("sessionKey") or ""),
                provider=event.get("provider"),
            )
        if held is not None:
            newest = min(newest, held - 1)
        _mark(state, key, db, 0, watermark=newest)


# ── Hermes Agent: ~/.hermes/state.db, and NeMo Relay trajectories ────────────
#
# Hermes keeps each session's usage in its own database. A run traced by NeMo
# Relay also leaves an ATIF trajectory, and a tutorial run deletes its Hermes
# home on exit, so the trajectory can be the only record. Both name a session
# by Hermes's own id and count it per model under the same key, so a session
# found in both is stored once.

HERMES_AUTOMATED = {"cron", "api_server", "batch"}
_HERMES_SESSION = re.compile(r"^(\d{8}_\d{6}_[0-9a-f]+):")


def _hermes_origin(source: str, parent: Optional[str]) -> str:
    if parent or source == "delegate":
        return "subagent"
    return "automated" if source in HERMES_AUTOMATED else "interactive"


def _hermes_key(model: str, task: str) -> str:
    """`task` is empty for the agent's own loop; side work (titles,
    compression, vision) is named and kept apart."""
    return f"session:{model}" + (f":{task}" if task else "")


def _hermes_homes(root: Path) -> list:
    homes = [root] + sorted(p for p in (root / "profiles").glob("*") if p.is_dir() and not p.name.startswith("."))
    return [h / "state.db" for h in homes if (h / "state.db").exists()]


_HERMES_FIELDS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "reasoning_tokens")


def _select(con: sqlite3.Connection, table: str, columns: tuple) -> str:
    """SELECT the columns a table has, NULL for the ones an older Hermes did
    not have yet."""
    have = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
    return "SELECT " + ", ".join(c if c in have else f"NULL AS {c}" for c in columns) + f" FROM {table}"


def _hermes_db(db: Path) -> Iterator[dict]:
    try:
        con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        sessions = {r["id"]: dict(r) for r in con.execute(_select(con, "sessions", (
            "id", "source", "parent_session_id", "started_at", "model", "billing_provider", "cwd", "git_branch",
            *_HERMES_FIELDS)))}
        usage = con.execute(_select(con, "session_model_usage", (
            "session_id", "model", "billing_provider", "task", *_HERMES_FIELDS,
        ))).fetchall() if "session_model_usage" in tables else []
        con.close()
    except sqlite3.Error:
        return
    fields = _HERMES_FIELDS
    parts: dict = {}           # (session, model, task) -> counts
    main: dict = {}            # session -> its main-loop counts already split by model
    for u in usage:
        sid = u["session_id"]
        if sid not in sessions:
            continue
        k = (sid, _hosted_model(u["billing_provider"] or "", u["model"] or ""), u["task"] or "")
        acc = parts.setdefault(k, dict.fromkeys(fields, 0))
        for f in fields:
            acc[f] += _to_int(u[f])
            if not u["task"]:
                main.setdefault(sid, dict.fromkeys(fields, 0))[f] += _to_int(u[f])
    # The session row holds the main loop's totals. Usage the per-model table
    # missed (a gateway writes absolute totals; databases older than the table
    # have none) is what remains, and goes to the session's model.
    for sid, s in sessions.items():
        split = main.get(sid, dict.fromkeys(fields, 0))
        rest = {f: max(0, _to_int(s[f]) - split[f]) for f in fields}
        if any(rest.values()):
            acc = parts.setdefault((sid, _hosted_model(s["billing_provider"] or "", s["model"] or ""), ""),
                                   dict.fromkeys(fields, 0))
            for f in fields:
                acc[f] += rest[f]
    for (sid, model, task), c in parts.items():
        if not any(c[f] for f in fields[:4]):
            continue
        s = sessions[sid]
        cwd = s["cwd"] or ""
        yield turn("hermes", sid, _hermes_key(model, task), project_root(cwd), model,
                   _ms_ts(float(s["started_at"]) * 1000) if s["started_at"] else None,
                   inp=c["input_tokens"], out=c["output_tokens"], cache_read=c["cache_read_tokens"],
                   cache_write=c["cache_write_tokens"], reasoning=c["reasoning_tokens"], snapshot=True,
                   origin=_hermes_origin(s["source"] or "", s["parent_session_id"]),
                   branch=_branch(s["git_branch"], cwd))


def read_hermes(root: Path, state: dict, full: bool) -> Iterator[dict]:
    """One snapshot per session and model, from each Hermes home's state.db
    (the default home and every profile)."""
    for db in _hermes_homes(root):
        for t in _hermes_db(db):
            if full or _snapshot_changed(state, f"hm:{t['session_id']}:{t['turn_key']}", t):
                yield t


def _relay_trajectory(data: dict) -> Optional[tuple[str, str, str]]:
    """(Hermes session id, provider, execution surface) of a Hermes ATIF
    trajectory, or None for any other file. Relay names each API request
    `<session>:<turn>:…`, which is where Hermes's own session id survives."""
    if not str(data.get("schema_version", "")).startswith("ATIF") or \
            "hermes" not in str((data.get("agent") or {}).get("name", "")).lower():
        return None
    events = ((data.get("extra") or {}).get("observed_events")) or []
    session, providers, surface = None, {}, ""
    for e in events:
        meta = e.get("metadata") or {}
        if not session:
            m = _HERMES_SESSION.match(str(meta.get("api_request_id") or meta.get("turn_id") or ""))
            session = m.group(1) if m else None
        if meta.get("hermes.provider"):
            providers[meta["hermes.provider"]] = providers.get(meta["hermes.provider"], 0) + 1
        surface = surface or meta.get("hermes.execution_surface") or ""
    provider = max(providers, key=providers.__getitem__) if providers else ""
    return session or str(data.get("session_id") or ""), provider, surface


def read_hermes_relay(root: Path, state: dict, full: bool) -> Iterator[dict]:
    """One snapshot per session and model, from the ATIF trajectories NeMo
    Relay writes for Hermes runs. The project is the repository that holds the
    run's files."""
    for fp in sorted(root.rglob("trajectory-*.json")):
        key = "hr:" + fp.relative_to(root).as_posix()
        if _incremental(state, key, fp, full) is None:
            continue
        data = _read_json(fp, {})
        found = _relay_trajectory(data) if isinstance(data, dict) else None
        _mark(state, key, fp, 0)
        if not found or not found[0]:
            continue
        session, provider, surface = found
        by_model: dict = {}
        started = None
        for step in data.get("steps") or []:
            started = started or _parse_ts(step.get("timestamp"))
            m = step.get("metrics")
            if step.get("source") != "agent" or not isinstance(m, dict):
                continue
            model = _hosted_model(provider, step.get("model_name") or (data.get("agent") or {}).get("model_name") or "")
            cached = _to_int(m.get("cached_tokens"))
            details = ((m.get("extra") or {}).get("completion_tokens_details")) or {}
            acc = by_model.setdefault(model, [0, 0, 0, 0])
            acc[0] += max(0, _to_int(m.get("prompt_tokens")) - cached)   # prompt_tokens counts the cached part
            acc[1] += _to_int(m.get("completion_tokens"))
            acc[2] += cached
            acc[3] += _to_int(details.get("reasoning_tokens")) if isinstance(details, dict) else 0
        for model, (inp, out, cache_read, reasoning) in by_model.items():
            yield turn("hermes", session, _hermes_key(model, ""), project_root(str(fp.parent)), model, started,
                       inp=inp, out=out, cache_read=cache_read, reasoning=reasoning, snapshot=True,
                       origin=_hermes_origin(surface, None))


READERS = (
    ("claude_code", read_claude_code),
    ("codex", read_codex),
    ("antigravity", read_antigravity),
    ("gemini_cli", read_gemini_cli),
    ("copilot", read_copilot),
    ("openclaw", read_openclaw),
    ("hermes", read_hermes),
    ("hermes_relay", read_hermes_relay),
)


# ── project labels ────────────────────────────────────────────────────────────

def label_branch(branch: str, policy: str, salt: str) -> str:
    """A branch name can say what a private project is about, so a `hash`
    machine sends it hashed too."""
    if not branch or policy != "hash":
        return branch or ""
    return "b-" + hashlib.sha256((salt + branch).encode()).hexdigest()[:10]


def label_project(path: str, policy: str, salt: str) -> str:
    """full: the path as recorded; basename: the folder name only; hash: an
    opaque stable label. Windows and POSIX separators both count."""
    if not path or policy == "full":
        return path or ""
    name = re.split(r"[\\/]", path.rstrip("\\/"))[-1] or path
    if policy == "basename":
        return name
    return "p-" + hashlib.sha256((salt + path).encode()).hexdigest()[:10]


# ── sending ───────────────────────────────────────────────────────────────────

def _hub(cfg: dict, path: str, body: Optional[dict] = None) -> dict:
    req = urllib.request.Request(
        cfg["hub"].rstrip("/") + path, data=json.dumps(body).encode() if body is not None else None,
        method="POST" if body is not None else "GET",
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {cfg['key']}",
                 "User-Agent": f"meterlex-collector/{VERSION}"},
    )
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.loads(r.read().decode("utf-8"))


def resolve_stored(project: str) -> Optional[str]:
    """The repository a stored project label belongs to, judged on this disk.

    Only a folder that still exists is resolved (and a gone `<repo>-wt/<name>`
    worktree whose repository exists): a folder that is gone might have been a
    repository of its own, so it keeps its name rather than being folded into
    the parent."""
    if not project or not _is_absolute(project):
        return None
    gone_worktree = bool(re.search(r"-wt[\\/]", project)) and not Path(project).exists()
    if not Path(project).exists() and not gone_worktree:
        return None
    repo = _repository(project)
    if gone_worktree and repo and not re.search(r"[\\/]" + re.escape(Path(repo).name) + r"-wt[\\/]", project):
        return None  # the worktree's own repository is gone too
    return repo if repo and repo != project else None


def cmd_rollup(cfg: dict, apply: bool = False) -> int:
    """Move this machine's rows stored under a folder to that folder's
    repository, for history whose transcripts are gone. Full-path labels only."""
    if not cfg.get("hub") or not cfg.get("key"):
        print("not set up: run `setup --hub URL --key KEY` first", file=sys.stderr)
        return 2
    if cfg.get("labels") != "full":
        print(f"labels are {cfg.get('labels')}: only full paths can be resolved", file=sys.stderr)
        return 2
    stored = _hub(cfg, "/api/projects/mine")["projects"]
    renames = {p: r for p in stored if (r := resolve_stored(p))}
    for old, new in sorted(renames.items()):
        print(f"  {old} -> {new}")
    print(f"{len(renames)} of {len(stored)} stored folder(s) belong to a repository")
    if not apply:
        print("report only: add --apply to move them")
        return 0
    print(json.dumps(_hub(cfg, "/api/projects/rename", {"renames": renames})))
    return 0


def post(cfg: dict, turns: list) -> dict:
    body = json.dumps({"collector": VERSION, "machine": cfg["machine"], "turns": turns}).encode()
    req = urllib.request.Request(
        cfg["hub"].rstrip("/") + "/api/ingest", data=body, method="POST",
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {cfg['key']}",
                 "User-Agent": f"meterlex-collector/{VERSION}"},
    )
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.loads(r.read().decode("utf-8"))


def _spool_path() -> Path:
    return config_dir() / "spool.jsonl"


def spool_append(turns: list) -> None:
    if not turns:
        return
    path = _spool_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        for t in turns:
            fh.write(json.dumps(t) + "\n")
        fh.flush()
        os.fsync(fh.fileno())


def spool_flush(cfg: dict) -> tuple[int, Optional[str]]:
    """Send everything spooled, a batch at a time. Returns (sent, error)."""
    path = _spool_path()
    if not path.exists():
        return 0, None
    pending = [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    if len(pending) > SPOOL_MAX:
        pending = pending[-SPOOL_MAX:]
    sent, error = 0, None
    while pending:
        batch = [json.loads(ln) for ln in pending[:BATCH]]
        try:
            post(cfg, batch)
        except urllib.error.HTTPError as exc:
            error = f"hub answered {exc.code}: {exc.read().decode('utf-8', 'replace')[:200]}"
            break
        except (urllib.error.URLError, OSError, ValueError) as exc:
            error = f"hub unreachable: {exc}"
            break
        sent += len(batch)
        pending = pending[BATCH:]
    tmp = path.with_suffix(".tmp")
    tmp.write_text("".join(ln + "\n" for ln in pending), encoding="utf-8")
    os.replace(tmp, path)
    return sent, error


# ── the Claude Max quota ──────────────────────────────────────────────────────
# Claude Code hands its status line the subscription's rate limits (documented
# as `rate_limits.<window>.used_percentage` / `.resets_at`). `statusline` keeps
# each new reading in quota.jsonl; `run` sends what it has not sent yet.

WEEK_S = 7 * 24 * 3600
QUOTA_KEEP = 256 * 1024     # bytes of sent readings kept before quota.jsonl is trimmed
SESSION_KEEP_S = 8 * 86400  # how long a session's last figure is remembered
SAME_RESET_S = 3600         # resets_at can move by seconds between readings


def _quota_path() -> Path:
    return config_dir() / "quota.jsonl"


def claude_plan() -> Optional[str]:
    """The subscription tier Claude Code is signed in on (e.g.
    default_claude_max_20x), from its own config; None when unreadable."""
    base = os.environ.get("CLAUDE_CONFIG_DIR")
    account = _read_json((Path(base) if base else Path.home()) / ".claude.json", {})
    account = account.get("oauthAccount") if isinstance(account, dict) else None
    if not isinstance(account, dict):
        return None
    tier = account.get("userRateLimitTier") or account.get("organizationRateLimitTier")
    return str(tier)[:64] if tier else None


def quota_readings(data: dict, now: float, plan: Optional[str] = None) -> list:
    """The windows in one status-line payload, as readings."""
    out = []
    limits = data.get("rate_limits") if isinstance(data, dict) else None
    for window, w in (limits or {}).items():
        if not isinstance(w, dict) or window == "spend_limit":
            continue
        try:
            used, resets = float(w["used_percentage"]), float(w["resets_at"])
        except (KeyError, TypeError, ValueError):
            continue
        r = {"window": window, "used_pct": used, "resets_at": int(resets),
             "ts": datetime.fromtimestamp(now, tz=timezone.utc).isoformat()}
        if plan:
            r["plan"] = plan
        out.append(r)
    return out


def _news(r: dict, kept, prev) -> tuple[bool, bool]:
    """(is it news, is it fresh). Every open Claude Code session repaints its
    status line with the last figure it was given, so an idle session from
    days ago still shows an old, lower one.

    A session whose own figure moved (`prev` is the figure it painted last)
    has just had an answer from Anthropic: that reading is fresh, the truth
    even when it is lower, which is how a plan change shows. A session
    repainting its own figure is not news. A session not seen before may be
    an idle one, so it is news only for a later window or a higher figure, and
    once a fresh reading is kept, only a fresh one replaces it in its window.
    A new plan is fresh news too."""
    if prev is not None:
        moved = r["used_pct"] != prev[0] or abs(r["resets_at"] - prev[1]) > SAME_RESET_S
        return moved, moved
    if not kept:
        return True, False
    pct, resets = kept[0], kept[1]
    plan = kept[2] if len(kept) > 2 else None
    was_fresh = bool(kept[3]) if len(kept) > 3 else False
    if r.get("plan") and r["plan"] != plan:
        return True, True
    if abs(r["resets_at"] - resets) > SAME_RESET_S:
        return r["resets_at"] > resets, False
    return r["used_pct"] > pct and not was_fresh, False


def record_quota(readings: list, session_id: Optional[str] = None, now: Optional[float] = None,
                 direct: bool = False) -> int:
    """Append the readings that are news for their window (see _news), and
    remember what this session painted. A `direct` reading (the probe's) is
    Anthropic's answer of this moment: always kept, always fresh."""
    now = time.time() if now is None else now
    last_path = config_dir() / "quota-last.json"
    last = _read_json(last_path, {})
    sessions = last.get("sessions") if isinstance(last.get("sessions"), dict) else {}
    mine = sessions.get(session_id, {}) if session_id else {}
    news = []
    for r in readings:
        is_news, fresh = (True, True) if direct else _news(r, last.get(r["window"]), mine.get(r["window"]))
        if is_news:
            news.append(dict(r, fresh=True) if fresh else r)
    seen = {r["window"]: [r["used_pct"], r["resets_at"]] for r in readings}
    # a repaint only refreshes the session's age, and that at most hourly
    remember = bool(session_id and seen) and (
        any(mine.get(w) != v for w, v in seen.items()) or now - mine.get("t", 0) > 3600)
    if remember:
        sessions = {k: v for k, v in sessions.items()
                    if isinstance(v, dict) and now - v.get("t", 0) < SESSION_KEEP_S}
        sessions[session_id] = dict(mine, t=int(now), **seen)
        last["sessions"] = sessions
    if news:
        config_dir().mkdir(parents=True, exist_ok=True)
        with open(_quota_path(), "a", encoding="utf-8") as fh:
            for r in news:
                fh.write(json.dumps(r) + "\n")
        for r in news:
            # ~/.claude.json can be mid-write: a reading without a plan keeps the known one
            known = last.get(r["window"]) or []
            plan = r.get("plan") or (known[2] if len(known) > 2 else None)
            last[r["window"]] = [r["used_pct"], r["resets_at"], plan, bool(r.get("fresh"))]
        last["read_at"] = int(now)
    if news or remember:
        _write_json(last_path, last)
    return len(news)


def status_text(data: dict, readings: list, now: float) -> str:
    """One short line: model · folder · week used and its pace · the 5-hour window."""
    parts = []
    model = (data.get("model") or {}).get("display_name")
    folder = (data.get("workspace") or {}).get("current_dir") or data.get("cwd")
    if model:
        parts.append(str(model))
    if folder:
        parts.append(Path(str(folder)).name or str(folder))
    by = {r["window"]: r for r in readings}
    week = by.get("seven_day")
    if week:
        elapsed = min(1.0, max(0.0, 1 - (week["resets_at"] - now) / WEEK_S)) * 100
        delta = week["used_pct"] - elapsed
        pace = ("on pace" if abs(delta) <= 2
                else f"{abs(delta):.0f} pts {'ahead' if delta > 0 else 'behind'}")
        parts.append(f"week {week['used_pct']:.0f}% · {pace}")
    if by.get("five_hour"):
        parts.append(f"5h {by['five_hour']['used_pct']:.0f}%")
    return " · ".join(parts)


def cmd_statusline(stdin=None) -> int:
    """Never fails: a status line that errors blanks Claude Code's footer."""
    now = time.time()
    try:
        data = json.loads((stdin or sys.stdin).read() or "{}")
    except (ValueError, OSError):
        data = {}
    readings = quota_readings(data, now, claude_plan() if isinstance(data, dict) and data.get("rate_limits") else None)
    session_id = data.get("session_id") if isinstance(data, dict) else None
    try:
        record_quota(readings, str(session_id) if session_id else None, now)
        # an idle session's own figure can be days old: show the newest known
        best = _read_json(config_dir() / "quota-last.json", {})
        for r in readings:
            kept = best.get(r["window"])
            if kept and abs(kept[1] - r["resets_at"]) <= SAME_RESET_S:
                fresh = len(kept) > 3 and kept[3]
                r["used_pct"] = kept[0] if fresh else max(r["used_pct"], kept[0])
    except OSError:
        pass
    print(status_text(data if isinstance(data, dict) else {}, readings, now))
    return 0


# ── the quota without a status line (#67) ─────────────────────────────────────
# The desktop app and the Agent SDK run Claude Code without a status line, so
# however much they spend, no reading arrives. A headless call reports the same
# limits in its stream-json `rate_limit_event` (`unifiedWindows.<window>`,
# utilization 0-1). `run` makes one, on Haiku with no tools, MCP servers,
# settings or transcript (about 3.6k tokens), when Claude turns from the last
# minutes came after the last reading and nothing was read for PROBE_EVERY_S.
# Only after real use, so a probe never opens a 5-hour window by itself. `"probe": false` in
# config.json turns it off on a machine signed in to another account.

PROBE_EVERY_S = 600
PROBE_RECENT_S = 900        # a turn this recent means a Claude Code session is spending
PROBE_TIMEOUT_S = 120
PROBE_ARGS = ["-p", "Reply with the single word ok.", "--model", "haiku",
              "--output-format", "stream-json", "--verbose", "--tools", "", "--strict-mcp-config",
              "--setting-sources", "", "--no-session-persistence"]
# launchd and Task Scheduler start the collector with a bare PATH
CLAUDE_DIRS = ("/opt/homebrew/bin", "/usr/local/bin", "~/.local/bin", "~/.claude/local",
               "~/.npm-global/bin", "~/AppData/Roaming/npm")


def claude_exe() -> Optional[str]:
    extra = [os.path.expanduser(d) for d in CLAUDE_DIRS]
    return shutil.which("claude", path=os.pathsep.join([os.environ.get("PATH", ""), *extra]))


def probe_readings(stream: str, now: float, plan: Optional[str] = None) -> list:
    """The windows in a headless call's rate_limit_event, as readings."""
    found = {}
    for line in stream.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict) or event.get("type") != "rate_limit_event":
            continue
        info = event.get("rate_limit_info")
        if not isinstance(info, dict):
            continue
        windows = info.get("unifiedWindows")
        if not isinstance(windows, dict) or not windows:
            windows = {info.get("rateLimitType"): info}       # older Claude Code: the binding window only
        for window, w in windows.items():
            if window not in ("five_hour", "seven_day") or not isinstance(w, dict):
                continue
            try:
                used, resets = float(w["utilization"]), float(w["resetsAt"])
            except (KeyError, TypeError, ValueError):
                continue
            found[window] = {"window": window, "used_pct": round(used * 100, 1), "resets_at": int(resets),
                             "ts": datetime.fromtimestamp(now, tz=timezone.utc).isoformat()}
            if plan:
                found[window]["plan"] = plan
    return list(found.values())


def probe_quota(now: Optional[float] = None) -> tuple[int, Optional[str]]:
    """One headless call; its readings are kept. (readings kept, error)."""
    exe = claude_exe()
    if not exe:
        return 0, "claude not found"
    try:
        done = subprocess.run([exe, *PROBE_ARGS], capture_output=True, text=True, timeout=PROBE_TIMEOUT_S,
                              stdin=subprocess.DEVNULL, cwd=str(HOME))
    except (OSError, subprocess.SubprocessError) as exc:
        return 0, f"claude did not answer ({exc.__class__.__name__})"
    now = time.time() if now is None else now
    readings = probe_readings(done.stdout or "", now, claude_plan())
    if not readings:
        return 0, f"no rate_limit_event (exit {done.returncode})"
    return record_quota(readings, now=now, direct=True), None


def _epoch(ts) -> float:
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()


def probe_due(cfg: dict, state: dict, turns: list, now: float) -> bool:
    if cfg.get("probe") is False:
        return False
    spent = [_epoch(t.get("ts")) for t in turns
             if t.get("source") == "claude-code" and str(t.get("model_id", "")).startswith("claude-")]
    # the latest spend, kept across runs: a burst that ends within PROBE_EVERY_S
    # of a probe brings its last turns in a run too early to probe, and the next
    # run finds nothing new, so its tail would wait for the next session (#83)
    state["spent_at"] = max([state.get("spent_at", 0), *spent])
    if now - state["spent_at"] > PROBE_RECENT_S:
        return False
    read_at = max(_read_json(config_dir() / "quota-last.json", {}).get("read_at", 0), state.get("probed_at", 0))
    return state["spent_at"] > read_at and now - read_at >= PROBE_EVERY_S


def cmd_probe() -> int:
    kept, error = probe_quota()
    if error:
        print(f"quota probe: {error}", file=sys.stderr)
        return 1
    last = _read_json(config_dir() / "quota-last.json", {})
    print(", ".join(f"{w} {last[w][0]:.0f}%" for w in ("seven_day", "five_hour") if isinstance(last.get(w), list))
          + f" · {kept} reading(s) kept; the next `run` sends them")
    return 0


def quota_flush(cfg: dict, state: dict) -> tuple[int, Optional[str]]:
    """Send the readings past state['quota_offset']; trim the file once it grows."""
    path = _quota_path()
    if not path.exists():
        return 0, None
    offset = int(state.get("quota_offset", 0))
    size = path.stat().st_size
    if offset > size:
        offset = 0
    with open(path, "rb") as fh:
        fh.seek(offset)
        chunk = fh.read()
    end = chunk.rfind(b"\n") + 1      # a line still being written waits for the next run
    readings = []
    for line in chunk[:end].splitlines():
        try:
            readings.append(json.loads(line))
        except ValueError:
            continue
    if readings:
        body = {"collector": VERSION, "machine": cfg["machine"], "turns": [], "quota": readings}
        try:
            _hub(cfg, "/api/ingest", body)
        except urllib.error.HTTPError as exc:
            return 0, f"hub answered {exc.code} to the quota readings"
        except (urllib.error.URLError, OSError, ValueError) as exc:
            return 0, f"hub unreachable for the quota readings: {exc}"
    offset += end
    if offset > QUOTA_KEEP:
        with open(path, "rb") as fh:
            fh.seek(offset)
            rest = fh.read()
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(rest)
        os.replace(tmp, path)
        offset = 0
    state["quota_offset"] = offset
    return len(readings), None


# ── metered credits ───────────────────────────────────────────────────────────
# ElevenLabs meters its plans in credits (characters) a month and reports them
# through its own API. With a key, ELEVENLABS_API_KEY or an env file holding it
# (config.json "elevenlabs_env", set with `credits --elevenlabs-env FILE`), `run`
# reads the month's count and the daily usage stats at most every
# CREDITS_EVERY_S and sends them as `credits`. The key only goes to ElevenLabs.
#
# Each API key can have its own monthly cap, so a reading also carries the
# month's use by key (#99): the same usage stats, cumulative from the month's
# start, broken down by key name. ElevenLabs doesn't say a key's cap, so the
# caps are the ones set here (config.json "elevenlabs_caps", with
# `credits --elevenlabs-cap NAME=CREDITS`). Only key names go to the hub.

CREDITS_EVERY_S = 900
CREDITS_DAYS = 40           # daily figures sent with each reading: the month and a little before it
ELEVENLABS = "https://api.elevenlabs.io"


def elevenlabs_key(cfg: dict) -> Optional[str]:
    return env_key(cfg, "ELEVENLABS_API_KEY", "elevenlabs_env")


def env_key(cfg: dict, var: str, cfg_key: str) -> Optional[str]:
    """A key from the environment, or from the env file config.json names under cfg_key."""
    if os.environ.get(var, "").strip():
        return os.environ[var].strip()
    env = cfg.get(cfg_key)
    if not env:
        return None
    try:
        text = Path(os.path.expanduser(env)).read_text(encoding="utf-8")
    except OSError:
        return None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("export "):
            line = line[len("export "):]
        name, sep, value = line.partition("=")
        if sep and name.strip() == var:
            return value.strip().strip("\"'") or None
    return None


def _elevenlabs(key: str, path: str) -> dict:
    req = urllib.request.Request(ELEVENLABS + path, headers={
        "xi-api-key": key, "Accept": "application/json", "User-Agent": f"meterlex-collector/{VERSION}"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


def month_before(ts: int) -> int:
    """The same day and time a month before a UTC epoch, on the month's last day when it is shorter:
    the start of the month that resets at ts."""
    dt = datetime.fromtimestamp(ts, tz=timezone.utc)
    y, m = (dt.year, dt.month - 1) if dt.month > 1 else (dt.year - 1, 12)
    for day in (dt.day, 30, 29, 28):
        try:
            return int(dt.replace(year=y, month=m, day=day).timestamp())
        except ValueError:
            continue
    raise ValueError(ts)


def key_usage(stats: dict, caps: dict) -> list:
    """The month's credits by key name, from cumulative stats broken down by key, with the caps set here.
    A key with a cap and no use yet is listed at 0."""
    used = {}
    usage = stats.get("usage") if isinstance(stats.get("usage"), dict) else {}
    for name, series in usage.items():
        if not isinstance(series, list) or not series:
            continue
        try:
            used[str(name)[:64]] = int(float(series[-1]))
        except (TypeError, ValueError, OverflowError):
            continue
    keys = []
    for name in sorted(set(used) | set(caps), key=lambda n: (-used.get(n, 0), n)):
        if not used.get(name) and name not in caps:
            continue
        k = {"name": name, "used": used.get(name, 0)}
        if caps.get(name):
            k["cap"] = int(caps[name])
        keys.append(k)
    return keys


PERIODS = {"monthly_period": "monthly", "annual_period": "annual"}


def plan_billing(sub: dict) -> dict:
    """How the plan is billed and how often its credits refresh (#103): a yearly
    plan can still refresh every month. The next invoice gives the price (tax
    included) and the renewal. Whatever the subscription doesn't say is left out."""
    out = {}
    for field, name in (("billing_period", "billing"), ("character_refresh_period", "refresh")):
        if sub.get(field) in PERIODS:
            out[name] = PERIODS[sub[field]]
    invoice = sub.get("next_invoice") if isinstance(sub.get("next_invoice"), dict) else {}
    for field, name in (("next_payment_attempt_unix", "renews_at"), ("amount_due_cents", "price_cents")):
        try:
            n = int(invoice[field])
        except (KeyError, TypeError, ValueError):
            continue
        if n >= 0:
            out[name] = n
    currency = str(sub.get("currency") or "").lower()
    if len(currency) == 3 and currency.isalpha() and currency.isascii():
        out["currency"] = currency
    return out


def credit_reading(sub: dict, stats: dict, now: float, keys: Optional[list] = None) -> Optional[dict]:
    """The subscription's count and the daily stats, as one reading."""
    try:
        used, limit = int(sub["character_count"]), int(sub["character_limit"])
        resets = int(sub["next_character_count_reset_unix"])
    except (KeyError, TypeError, ValueError):
        return None
    days = []
    usage = stats.get("usage") if isinstance(stats.get("usage"), dict) else {}
    for i, ms in enumerate(stats.get("time") or []):
        try:
            day = datetime.fromtimestamp(float(ms) / 1000, tz=timezone.utc).date().isoformat()
            n = sum(int(float(v[i])) for v in usage.values() if isinstance(v, list) and i < len(v))
        except (TypeError, ValueError, OverflowError, OSError):
            continue
        days.append({"day": day, "used": n})
    reading = {"provider": "elevenlabs", "used": used, "limit": limit, "resets_at": resets,
               "ts": datetime.fromtimestamp(now, tz=timezone.utc).isoformat(), "days": days}
    if sub.get("tier"):
        reading["plan"] = str(sub["tier"])
    reading.update(plan_billing(sub))
    if keys is not None:
        reading["keys"] = keys
    return reading


def read_credits(cfg: dict, now: float) -> tuple[Optional[dict], Optional[str]]:
    """(reading, error); (None, None) when no key is set."""
    key = elevenlabs_key(cfg)
    if not key:
        return None, None
    end = int(now * 1000)
    start = end - CREDITS_DAYS * 86_400_000
    try:
        sub = _elevenlabs(key, "/v1/user/subscription")
        stats = _elevenlabs(key, f"/v1/usage/character-stats?start_unix={start}&end_unix={end}"
                                 "&aggregation_interval=day")
    except urllib.error.HTTPError as exc:
        return None, f"ElevenLabs answered {exc.code}"
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return None, f"ElevenLabs unreachable ({exc.__class__.__name__})"
    keys = None
    try:   # the month by key is extra: the reading goes without it when it can't be read
        start = month_before(int(sub["next_character_count_reset_unix"])) * 1000
        by_key = _elevenlabs(key, f"/v1/usage/character-stats?start_unix={start}&end_unix={end}"
                                  "&aggregation_interval=cumulative&breakdown_type=all_api_keys")
        keys = key_usage(by_key, cfg.get("elevenlabs_caps") or {})
    except (KeyError, TypeError, ValueError, OverflowError, OSError, urllib.error.URLError):
        pass
    reading = credit_reading(sub, stats, now, keys)
    return (reading, None) if reading else (None, "ElevenLabs sent no character count")


def credits_flush(cfg: dict, state: dict, now: float) -> tuple[int, Optional[str]]:
    """Read and send the credits when due. (sent, hub error); an ElevenLabs
    error is kept in state['credits_error'] and tried again next run."""
    if not elevenlabs_key(cfg) or now - state.get("credits_at", 0) < CREDITS_EVERY_S:
        return 0, None
    reading, state["credits_error"] = read_credits(cfg, now)
    if state["credits_error"]:
        print(f"credits: {state['credits_error']}", file=sys.stderr)
        return 0, None
    body = {"collector": VERSION, "machine": cfg["machine"], "turns": [], "credits": [reading]}
    try:
        _hub(cfg, "/api/ingest", body)
    except urllib.error.HTTPError as exc:
        return 0, f"hub answered {exc.code} to the credits"
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return 0, f"hub unreachable for the credits: {exc}"
    state["credits_at"] = int(now)
    state["credits_last"] = {k: reading[k] for k in ("provider", "used", "limit", "resets_at", "ts")}
    return 1, None


def _credits_text(r: dict) -> str:
    reset = datetime.fromtimestamp(r["resets_at"], tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    share = f" ({100 * r['used'] / r['limit']:.0f}%)" if r.get("limit") else ""
    return f"{r['provider']} {r['used']:,} of {r['limit']:,} credits{share}, resets {reset}"


def cmd_credits(args) -> int:
    cfg = load_config()
    changed = False
    for cfg_key in ("elevenlabs_env", "openrouter_env", "openai_env", "anthropic_env"):
        value = getattr(args, cfg_key)
        if value is None:
            continue
        if value:
            cfg[cfg_key] = value
        else:
            cfg.pop(cfg_key, None)
        changed = True
    for spec in args.elevenlabs_cap or []:
        name, sep, value = spec.partition("=")
        name = name.strip()
        if not sep or not name or (value.strip() and not value.strip().isdigit()):
            print(f"--elevenlabs-cap wants NAME=CREDITS (NAME= clears it), not {spec!r}", file=sys.stderr)
            return 2
        caps = dict(cfg.get("elevenlabs_caps") or {})
        if value.strip():
            caps[name] = int(value)
        else:
            caps.pop(name, None)
        cfg["elevenlabs_caps"] = caps
        changed = True
    if args.anthropic_ask:
        if save_anthropic_key(cfg):
            return 2
        changed = True
    if args.anthropic_credit is not None:
        if args.anthropic_credit < 0:
            print("--anthropic-credit wants the credit in USD, 0 or more", file=sys.stderr)
            return 2
        cfg["anthropic_credit"] = args.anthropic_credit
        changed = True
    if args.anthropic_renews is not None:
        if not 1 <= args.anthropic_renews <= 28:
            print("--anthropic-renews wants the day of the month the credit renews, 1 to 28", file=sys.stderr)
            return 2
        cfg["anthropic_renews"] = args.anthropic_renews
        changed = True
    for spec in args.anthropic_cap or []:
        name, sep, value = spec.partition("=")
        name, value = name.strip(), value.strip()
        try:
            usd = float(value) if value else None
        except ValueError:
            usd = -1.0
        if not sep or not name or (usd is not None and (usd <= 0 or usd != usd)):
            print(f"--anthropic-cap wants WORKSPACE=USD (WORKSPACE= clears it), not {spec!r}", file=sys.stderr)
            return 2
        caps = dict(cfg.get("anthropic_caps") or {})
        if usd is None:
            caps.pop(name, None)
        else:
            caps[name] = usd
        cfg["anthropic_caps"] = caps
        changed = True
    if changed:
        _write_json(config_dir() / "config.json", cfg)
    now, failed, read = time.time(), False, 0
    reading, error = read_credits(cfg, now)
    if error:
        print(f"credits: {error}", file=sys.stderr)
        failed = True
    elif reading is not None:
        print(_credits_text(reading) + f" · {len(reading['days'])} day(s) of stats")
        for k in reading.get("keys", []):
            print(f"  {k['name']}: {k['used']:,}" + (f" of its {k['cap']:,} cap" if k.get("cap") else "") + " this month")
        read += 1
    for provider, key in balance_keys(cfg).items():
        reading, error = read_balance(provider, key, now)
        if error:
            print(f"balances: {error}", file=sys.stderr)
            failed = True
        elif reading:
            print(_balance_text(reading))
            read += 1
    reading, error = read_anthropic(cfg, now)
    if error:
        print(f"credits: {error}", file=sys.stderr)
        failed = True
    elif reading is not None:
        print(_anthropic_text(reading))
        for k in reading["keys"]:
            print(f"  {k['name']}: ${k['used'] / MICRO:,.2f}"
                  + (f" of its ${k['cap'] / MICRO:,.2f} limit" if k.get("cap") else "") + " this month")
        if not reading["limit"]:
            print("  no credit set: `credits --anthropic-credit USD --anthropic-renews DAY`")
        read += 1
    if not read and not failed:
        print("no key: `credits --elevenlabs-env FILE`, `--openrouter-env FILE`, `--openai-env FILE` or `--anthropic-ask` "
              "(env files holding ELEVENLABS_API_KEY=…, OPENROUTER_API_KEY=…, OPENAI_ADMIN_KEY=…, ANTHROPIC_ADMIN_KEY=…)",
              file=sys.stderr)
        return 2
    if read:
        print("`run` sends them every 15 minutes")
    return 1 if failed else 0


# ── pace gate ─────────────────────────────────────────────────────────────────
# Every ElevenLabs spend keeps the month under its track (#105): the cap times
# the share of the month gone, the NOW tick on the Credits page. `pace` reads the
# month live and says whether a planned spend keeps both the key (its cap in
# config.json "elevenlabs_caps") and the account (the month's limit, carry-over
# included) at or under their tracks. The tools that spend credits run it first
# and stop when it says no. It fails closed: no reading, or no cap for the key,
# means no spend. ELEVENLABS_PACE_OK=1 lets one spend through, only with Brahim's OK.

PACE_OVERRIDE = "ELEVENLABS_PACE_OK"
PACE_OVER = 3


def track_reaches(need: float, cap: float, start: int, end: int) -> Optional[int]:
    """When a track (cap × share of the month gone) reaches need, as an epoch; None after the month's end."""
    if cap <= 0:
        return None
    t = start + need / cap * (end - start)
    return int(math.ceil(t)) if t <= end else None


def pace_check(reading: dict, caps: dict, key: str, cost: int, now: float) -> dict:
    """The verdict on spending cost credits on key now. Each line (the key, then the account) has
    used, cap, track and ok; one over its track says when it fits again: later this month, or in the
    next one, which starts at zero and is taken to be as long as this one. `fits` None = never (the
    cost alone passes the cap)."""
    end = int(reading["resets_at"])
    start = month_before(end)
    span = end - start
    share = min(1.0, max(0.0, (now - start) / span))
    used_by_key = {k["name"]: int(k["used"]) for k in reading.get("keys") or []}
    lines = []
    for name, used, cap in ((key, used_by_key.get(key, 0), int(caps[key])),
                            ("account", int(reading["used"]), int(reading["limit"]))):
        track = cap * share
        line = {"name": name, "used": used, "cap": cap, "track": int(track), "ok": used + cost <= track}
        if not line["ok"]:
            when = track_reaches(used + cost, cap, start, end)
            if when is None and cost <= cap:
                when = end + int(math.ceil(cost / cap * span))
            line["fits"] = when
        lines.append(line)
    over = [ln for ln in lines if not ln["ok"]]
    fits = None if any(ln["fits"] is None for ln in over) else max((ln["fits"] for ln in over), default=int(now))
    return {"ok": not over, "share": share, "start": start, "resets_at": end, "cost": cost,
            "lines": lines, "fits": fits}


def _when(ts: int) -> str:
    dt = datetime.fromtimestamp(ts)
    return f"{dt:%a} {dt.day} {dt:%b %H:%M}"


def pace_text(v: dict) -> str:
    out = [f"ElevenLabs pace: {100 * v['share']:.0f}% of the month gone "
           f"({_when(v['start'])} to {_when(v['resets_at'])}), {v['cost']:,} credits planned"]
    for ln in v["lines"]:
        label = f"key {ln['name']}" if ln["name"] != "account" else "account"
        text = (f"  {label}: {ln['used']:,} used + {v['cost']:,} = {ln['used'] + v['cost']:,}, "
                f"track {ln['track']:,} of {ln['cap']:,}")
        if ln["ok"]:
            text += ", under it"
        elif ln["fits"] is None:
            text += ", over it, and the cost alone passes the cap: split the spend"
        else:
            text += (f", over by {ln['used'] + v['cost'] - ln['track']:,}; fits from {_when(ln['fits'])}"
                     + (" (after the reset)" if ln["fits"] > v["resets_at"] else ""))
        out.append(text)
    if v["ok"]:
        out.append("yes: the key and the account stay under their track after this spend")
    elif v["fits"] is None:
        out.append("no: this spend can never fit under a cap; make it smaller")
    else:
        out.append(f"no: wait until {_when(v['fits'])}, when the key and the account are both under their track "
                   f"again ({PACE_OVERRIDE}=1 lets one spend through, only with Brahim's OK)")
    return "\n".join(out)


def cmd_pace(args) -> int:
    cfg = load_config()
    override = os.environ.get(PACE_OVERRIDE) == "1"
    let_through = f"let through: {PACE_OVERRIDE}=1 (Brahim's OK)"
    if args.cost < 0:
        print("--cost is a number of credits, 0 or more", file=sys.stderr)
        return 2
    caps = cfg.get("elevenlabs_caps") or {}
    if not caps.get(args.key):
        print(f"pace: no cap set for the key {args.key!r}, so its track is unknown: "
              f"`credits --elevenlabs-cap {args.key}=CREDITS` (the cap set on ElevenLabs)", file=sys.stderr)
        return 0 if override else 2
    now = time.time()
    reading, error = read_credits(cfg, now)
    if reading is None or reading.get("keys") is None:
        why = error or ("no ElevenLabs key: `credits --elevenlabs-env FILE`" if reading is None
                        else "ElevenLabs gave no month by key")
        print(f"pace: can't read the month ({why}), so no spend", file=sys.stderr)
        if override:
            print(let_through)
            return 0
        return 1
    verdict = pace_check(reading, caps, args.key, args.cost, now)
    print(pace_text(verdict))
    if not verdict["ok"] and override:
        print(let_through)
        return 0
    return 0 if verdict["ok"] else PACE_OVER


# ── prepaid balances ──────────────────────────────────────────────────────────
# OpenRouter and the OpenAI platform are paid ahead (#77). OpenRouter's
# /api/v1/credits gives what was bought and used, all time, with any of its API
# keys (OPENROUTER_API_KEY, or an env file: config.json "openrouter_env"). OpenAI
# has no balance API: its costs API gives the spend by UTC day, and only to an
# admin key (OPENAI_ADMIN_KEY, or "openai_env"); the hub keeps the balance read
# on the billing page. `run` reads both at most every CREDITS_EVERY_S and sends
# them as `balances`, in micro-dollars. Each key only goes to its own provider.
# The costs API runs hours behind, so the hub can name a day (`openai_hours` in
# its reply) whose usage by the hour it needs to split around the balance read
# that day (#89); the next reading carries those hours.

BALANCES = {   # provider: (variable, config.json key, name)
    "openrouter": ("OPENROUTER_API_KEY", "openrouter_env", "OpenRouter"),
    "openai": ("OPENAI_ADMIN_KEY", "openai_env", "OpenAI"),
}
OPENROUTER = "https://openrouter.ai"
OPENAI = "https://api.openai.com"
MICRO = 1_000_000


def _get_json(url: str, key: str) -> dict:
    req = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {key}", "Accept": "application/json",
        "User-Agent": f"meterlex-collector/{VERSION}"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


def openrouter_reading(body: dict, now: float) -> Optional[dict]:
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    try:
        bought, used = float(data["total_credits"]), float(data["total_usage"])
    except (KeyError, TypeError, ValueError):
        return None
    return {"provider": "openrouter", "bought": round(bought * MICRO), "used": round(used * MICRO),
            "ts": datetime.fromtimestamp(now, tz=timezone.utc).isoformat()}


def openai_days(pages: list) -> list:
    """The costs API's daily buckets as [{day, spent}], every day it returned, empty ones too."""
    days = {}
    for page in pages:
        for bucket in page.get("data") or []:
            try:
                day = datetime.fromtimestamp(int(bucket["start_time"]), tz=timezone.utc).date().isoformat()
                spent = sum(float(r["amount"]["value"]) for r in bucket.get("results") or []
                            if str((r.get("amount") or {}).get("currency", "usd")).lower() == "usd")
            except (KeyError, TypeError, ValueError, OverflowError, OSError):
                continue
            days[day] = days.get(day, 0) + round(spent * MICRO)
    return [{"day": d, "spent": n} for d, n in sorted(days.items())]


def openai_hours(body: dict) -> list:
    """The usage API's hourly buckets as [{start, weight}], weight = input + output tokens."""
    hours = []
    for bucket in body.get("data") or []:
        try:
            start = datetime.fromtimestamp(int(bucket["start_time"]), tz=timezone.utc).isoformat()
            weight = sum(int(r.get("input_tokens") or 0) + int(r.get("output_tokens") or 0)
                         for r in bucket.get("results") or [])
        except (KeyError, TypeError, ValueError, OverflowError, OSError):
            continue
        hours.append({"start": start, "weight": weight})
    return hours


def read_usage_hours(key: str, day: str) -> Optional[list]:
    """A UTC day's usage by the hour, or None when it can't be read (the reading still goes)."""
    try:
        start = int(datetime.fromisoformat(day).replace(tzinfo=timezone.utc).timestamp())
        url = (f"{OPENAI}/v1/organization/usage/completions?start_time={start}"
               f"&end_time={start + 86_400}&bucket_width=1h&limit=24")
        return openai_hours(_get_json(url, key))
    except (urllib.error.URLError, OSError, ValueError) as exc:
        print(f"balances: OpenAI usage hours for {day} unread ({exc.__class__.__name__})", file=sys.stderr)
        return None


def read_balance(provider: str, key: str, now: float,
                 hours_day: Optional[str] = None) -> tuple[Optional[dict], Optional[str]]:
    name = BALANCES[provider][2]
    try:
        if provider == "openrouter":
            reading = openrouter_reading(_get_json(OPENROUTER + "/api/v1/credits", key), now)
            return (reading, None) if reading else (None, "OpenRouter sent no credits")
        start = int(now // 86_400 - CREDITS_DAYS) * 86_400          # a UTC midnight, the days before this month
        pages, page = [], None
        for _ in range(5):
            url = f"{OPENAI}/v1/organization/costs?start_time={start}&bucket_width=1d&limit={CREDITS_DAYS + 1}"
            body = _get_json(url + (f"&page={page}" if page else ""), key)
            pages.append(body)
            page = body.get("next_page") if body.get("has_more") else None
            if not page:
                break
        reading = {"provider": "openai", "ts": datetime.fromtimestamp(now, tz=timezone.utc).isoformat(),
                   "days": openai_days(pages)}
        hours = read_usage_hours(key, hours_day) if hours_day else None
        if hours:
            reading["hours"] = hours
        return reading, None
    except urllib.error.HTTPError as exc:
        hint = " (the costs API needs an admin key)" if provider == "openai" and exc.code in (401, 403) else ""
        return None, f"{name} answered {exc.code}{hint}"
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return None, f"{name} unreachable ({exc.__class__.__name__})"


def balance_keys(cfg: dict) -> dict:
    """{provider: key} for the providers with a key on this machine."""
    out = {}
    for provider, (var, cfg_key, _) in BALANCES.items():
        key = env_key(cfg, var, cfg_key)
        if key:
            out[provider] = key
    return out


def balances_flush(cfg: dict, state: dict, now: float) -> tuple[int, Optional[str]]:
    """Read and send the balances that are due. (sent, hub error); a provider's
    error is kept in state['balances'][provider]['error'] and tried again next run."""
    mine = state.setdefault("balances", {})
    readings = []
    for provider, key in balance_keys(cfg).items():
        st = mine.setdefault(provider, {})
        if now - st.get("at", 0) < CREDITS_EVERY_S:
            continue
        reading, st["error"] = read_balance(provider, key, now, st.get("hours_day"))
        if st["error"]:
            print(f"balances: {st['error']}", file=sys.stderr)
        elif reading:
            readings.append(reading)
    if not readings:
        return 0, None
    body = {"collector": VERSION, "machine": cfg["machine"], "turns": [], "balances": readings}
    try:
        reply = _hub(cfg, "/api/ingest", body)
    except urllib.error.HTTPError as exc:
        return 0, f"hub answered {exc.code} to the balances"
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return 0, f"hub unreachable for the balances: {exc}"
    for r in readings:
        mine[r["provider"]].update({"at": int(now), "last": _balance_text(r), "read": r["ts"]})
    if "openai" in mine:
        mine["openai"]["hours_day"] = ((reply or {}).get("balances") or {}).get("openai_hours")
    return len(readings), None


def _balance_text(r: dict) -> str:
    if r["provider"] == "openrouter":
        return f"openrouter ${(r['bought'] - r['used']) / MICRO:,.2f} left of ${r['bought'] / MICRO:,.2f} bought"
    days = r.get("days") or []
    month = datetime.fromisoformat(r["ts"]).strftime("%Y-%m")
    spent = sum(d["spent"] for d in days if d["day"].startswith(month)) / MICRO
    return f"openai ${spent:,.2f} spent this month, {len(days)} day(s) of costs"


# ── Claude API credit ─────────────────────────────────────────────────────────
# A Claude plan comes with a monthly Claude API credit in the Console org (#109):
# granted on the plan's renewal day, gone on the next. The Console's Usage and
# Cost Analytics API gives the org's spend by UTC day and workspace, before
# credits, and only to an Admin API key or a key scoped to the organization, not
# to a workspace (ANTHROPIC_ADMIN_KEY, or the env file config.json names under
# "anthropic_env"; `credits --anthropic-ask` checks one and saves it, #111).
# It says nothing of the credit or of a workspace's spend limit, so both are set
# here: `credits --anthropic-credit USD --anthropic-renews DAY` and
# `--anthropic-cap WORKSPACE=USD`. `run` reads at most every CREDITS_EVERY_S and
# sends a credits reading, provider "anthropic", in micro-dollars: the spend
# since the renewal against the credit, the spend by day, and each workspace's
# calendar month against its limit (Console limits reset on the 1st, UTC). The
# data lands 4 to 24 hours late; `as_of` says up to when it is complete.

ANTHROPIC = "https://api.anthropic.com"
ANTHROPIC_VERSION = "2026-10-21"
ANTHROPIC_BETA = "analytics-usage-cost-2026-08-24"
ANTHROPIC_DAYS = 30         # full UTC days read before today: a request spans at most 31
ANTHROPIC_KEY_FILE = "~/.config/anthropic/admin.env"
ANTHROPIC_PAGES = 10
ANTHROPIC_KEYS = ("the cost API wants an Admin API key, or an API key whose scope is the organization, "
                  "not a workspace; an individual Console org refuses the second (403 or 404) and has no Admin "
                  "keys until it is converted to a team organization")


def anthropic_key(cfg: dict) -> Optional[str]:
    return env_key(cfg, "ANTHROPIC_ADMIN_KEY", "anthropic_env")


def _anthropic(key: str, path: str, params: list, beta: bool = False) -> dict:
    headers = {"x-api-key": key, "anthropic-version": ANTHROPIC_VERSION, "Accept": "application/json",
               "User-Agent": f"meterlex-collector/{VERSION}"}
    if beta:
        headers["anthropic-beta"] = ANTHROPIC_BETA
    req = urllib.request.Request(f"{ANTHROPIC}{path}?{urlencode(params)}", headers=headers)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


def _utc_iso(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _month_day(year: int, month: int, day: int) -> int:
    """00:00 UTC on that day of the month, as an epoch."""
    return int(datetime(year, month, day, tzinfo=timezone.utc).timestamp())


def credit_cycle(now: float, renews: int) -> tuple[int, int]:
    """The credit's cycle around now, (start, end) as UTC epochs: from the last `renews`th of a month
    at 00:00 UTC to the next. `renews` is 1 to 28, so every month has the day."""
    dt = datetime.fromtimestamp(now, tz=timezone.utc)
    y, m = dt.year, dt.month
    if _month_day(y, m, renews) > now:
        y, m = (y, m - 1) if m > 1 else (y - 1, 12)
    ny, nm = (y, m + 1) if m < 12 else (y + 1, 1)
    return _month_day(y, m, renews), _month_day(ny, nm, renews)


def cents_to_micro(amount) -> int:
    """A cost API amount, a decimal string in cents ("41280.000000" is $412.80), as micro-dollars."""
    return int((Decimal(str(amount)) * 10_000).to_integral_value())


def cost_rows(pages: list) -> tuple[dict, Optional[str]]:
    """{(UTC day, workspace id): micro-dollars} from cost pages grouped by workspace, and where the
    data is complete (the latest data_refreshed_at). A row without a USD amount is left out."""
    spent, refreshed = {}, None
    for page in pages:
        if page.get("data_refreshed_at"):
            refreshed = max(refreshed or "", str(page["data_refreshed_at"]))
        for row in page.get("data") or []:
            try:
                cost = row.get("cost") or {}
                if str(cost.get("currency", "USD")).upper() != "USD":
                    continue
                day = str(row["starting_at"])[:10]
                workspace = str((row.get("group") or {}).get("workspace_id") or "")
                n = cents_to_micro(cost["amount"])
            except (KeyError, TypeError, ValueError, ArithmeticError):
                continue
            spent[(day, workspace)] = spent.get((day, workspace), 0) + n
    return spent, refreshed


def anthropic_reading(spent: dict, names: dict, refreshed: Optional[str], now: float, cfg: dict) -> dict:
    """The credit's cycle, the days and the workspaces' month, as one credits reading."""
    renews = int(cfg.get("anthropic_renews") or 1)
    start, end = credit_cycle(now, renews)
    cycle_from = datetime.fromtimestamp(start, tz=timezone.utc).date().isoformat()
    dt = datetime.fromtimestamp(now, tz=timezone.utc)
    month_from = dt.date().replace(day=1).isoformat()
    next_month = _month_day(dt.year + (dt.month == 12), dt.month % 12 + 1, 1)
    by_day, by_workspace = {}, {}
    for (day, workspace), n in spent.items():
        by_day[day] = by_day.get(day, 0) + n
        if day >= month_from:
            by_workspace[workspace] = by_workspace.get(workspace, 0) + n
    caps = {str(k): v for k, v in (cfg.get("anthropic_caps") or {}).items()}
    keys, seen = [], set()
    for wid in sorted(set(by_workspace) | set(names)):
        name = (names.get(wid) or wid or "no workspace")[:64]
        if name in seen:                         # two workspaces of one name: the id keeps them apart
            name = wid[:64]
        used, cap = by_workspace.get(wid, 0), caps.get(name)
        if not used and not cap:
            continue
        seen.add(name)
        k = {"name": name, "used": used, "resets_at": next_month}
        if cap:
            k["cap"] = round(float(cap) * MICRO)
        keys.append(k)
    keys.sort(key=lambda k: (-k["used"], k["name"]))
    reading = {"provider": "anthropic", "used": sum(n for d, n in by_day.items() if d >= cycle_from),
               "limit": round(float(cfg.get("anthropic_credit") or 0) * MICRO), "resets_at": end,
               "ts": datetime.fromtimestamp(now, tz=timezone.utc).isoformat(),
               "days": [{"day": d, "used": n} for d, n in sorted(by_day.items())], "keys": keys}
    if refreshed:
        reading["as_of"] = refreshed
    return reading


def _cost_pages(key: str, params: list) -> list:
    pages, page = [], None
    for _ in range(ANTHROPIC_PAGES):
        body = _anthropic(key, "/v1/organizations/analytics/cost", params + ([("page", page)] if page else []), beta=True)
        pages.append(body)
        page = body.get("next_page") if body.get("has_more") else None
        if not page:
            break
    return pages


def workspace_names(key: str) -> dict:
    """{workspace id: name}, the default workspace included; {} when it can't be read (ids then stand in)."""
    names, after = {}, None
    try:
        for _ in range(5):
            body = _anthropic(key, "/v1/organizations/workspaces",
                              [("include_default", "true"), ("limit", "100")] + ([("after_id", after)] if after else []))
            for w in body.get("data") or []:
                if w.get("id"):
                    names[str(w["id"])] = str(w.get("name") or w["id"])
            after = body.get("last_id") if body.get("has_more") else None
            if not after:
                break
    except (urllib.error.URLError, OSError, ValueError) as exc:
        print(f"credits: Anthropic workspace names unread ({exc.__class__.__name__})", file=sys.stderr)
    return names


def read_anthropic(cfg: dict, now: float) -> tuple[Optional[dict], Optional[str]]:
    """(reading, error); (None, None) when no key is set. The last ANTHROPIC_DAYS full UTC days by day,
    then today so far in one row a workspace (a 1d bucket would stop at today's midnight)."""
    key = anthropic_key(cfg)
    if not key:
        return None, None
    today = int(now // 86_400) * 86_400
    hour = int(now // 3_600) * 3_600
    by = [("group_by[]", "workspace_id"), ("limit", "1000")]
    try:
        pages = _cost_pages(key, [("starting_at", _utc_iso(today - ANTHROPIC_DAYS * 86_400)),
                                  ("ending_at", _utc_iso(today)), ("time_bucket_width", "1d")] + by)
        if hour > today:
            pages += _cost_pages(key, [("starting_at", _utc_iso(today)), ("ending_at", _utc_iso(hour))] + by)
    except urllib.error.HTTPError as exc:
        hint = f" ({ANTHROPIC_KEYS})" if exc.code in (401, 403) else ""
        return None, f"Anthropic answered {exc.code}{hint}"
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return None, f"Anthropic unreachable ({exc.__class__.__name__})"
    spent, refreshed = cost_rows(pages)
    return anthropic_reading(spent, workspace_names(key), refreshed, now, cfg), None


def anthropic_flush(cfg: dict, state: dict, now: float) -> tuple[int, Optional[str]]:
    """Read and send the Claude API credit when due. (sent, hub error); an Anthropic error is kept
    in state['anthropic']['error'] and tried again next run."""
    st = state.setdefault("anthropic", {})
    if not anthropic_key(cfg) or now - st.get("at", 0) < CREDITS_EVERY_S:
        return 0, None
    reading, st["error"] = read_anthropic(cfg, now)
    if st["error"]:
        print(f"credits: {st['error']}", file=sys.stderr)
        return 0, None
    body = {"collector": VERSION, "machine": cfg["machine"], "turns": [], "credits": [reading]}
    try:
        _hub(cfg, "/api/ingest", body)
    except urllib.error.HTTPError as exc:
        return 0, f"hub answered {exc.code} to the Claude API credit"
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return 0, f"hub unreachable for the Claude API credit: {exc}"
    st.update({"at": int(now), "last": _anthropic_text(reading), "read": reading["ts"]})
    return 1, None


def _anthropic_text(r: dict) -> str:
    left = f", ${(r['limit'] - r['used']) / MICRO:,.2f} left of ${r['limit'] / MICRO:,.2f}" if r["limit"] else ""
    renews = datetime.fromtimestamp(r["resets_at"], tz=timezone.utc).strftime("%Y-%m-%d")
    return (f"anthropic ${r['used'] / MICRO:,.2f} spent since the renewal{left}, renews {renews}, "
            f"{len(r['keys'])} workspace(s), costs in up to {r.get('as_of') or 'unknown'}")


def check_anthropic_key(key: str, now: float) -> Optional[str]:
    """None when the cost API answers this key, else why not: Anthropic's own words for a refusal."""
    today = int(now // 86_400) * 86_400
    try:
        _anthropic(key, "/v1/organizations/analytics/cost",
                   [("starting_at", _utc_iso(today - 86_400)), ("ending_at", _utc_iso(today)),
                    ("time_bucket_width", "1d")], beta=True)
    except urllib.error.HTTPError as exc:
        try:
            message = str(json.loads(exc.read().decode("utf-8"))["error"]["message"])[:200]
        except (AttributeError, KeyError, TypeError, ValueError, OSError):
            message = ""
        return f"Anthropic answered {exc.code}" + (f": {message}" if message else "")
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return f"Anthropic unreachable ({exc.__class__.__name__}), so the key is unchecked"
    return None


def save_anthropic_key(cfg: dict) -> int:
    """Take a Console key by hidden paste, try it on the cost API, and only when Anthropic answers it
    write it to ANTHROPIC_KEY_FILE (600) and point config.json at it."""
    import getpass
    key = getpass.getpass("Claude Console key, Admin or scoped to the organization (sk-ant-…, hidden): ").strip()
    if not key.startswith("sk-ant-"):
        print("not a Claude Console key: those start with sk-ant-", file=sys.stderr)
        return 2
    refused = check_anthropic_key(key, time.time())
    if refused:
        print(f"not saved. {refused}", file=sys.stderr)
        print(f"({ANTHROPIC_KEYS}. Settings → Admin keys, or API keys → Create key → Scope)", file=sys.stderr)
        return 2
    path = Path(os.path.expanduser(ANTHROPIC_KEY_FILE))
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(f"ANTHROPIC_ADMIN_KEY={key}\n")
    os.chmod(path, 0o600)
    cfg["anthropic_env"] = str(path)
    print(f"Anthropic answers this key; saved in {path} (600)")
    return 0


# ── commands ──────────────────────────────────────────────────────────────────

def collect(cfg: dict, state: dict, full: bool, reattribute: bool = False) -> tuple[list, dict]:
    turns, counts = [], {}
    for name, reader in READERS:
        path = source_path(cfg, name)
        if path is None or not path.exists():
            continue
        try:
            found = list(reader(path, state, full))
        except Exception as exc:  # one broken source must not stop the others
            print(f"  {name}: skipped ({exc})", file=sys.stderr)
            continue
        counts[name] = len(found)
        turns.extend(found)
    for t in turns:
        t["project"] = label_project(t["project"], cfg["labels"], cfg.get("salt", ""))
        if t.get("branch"):
            t["branch"] = label_branch(t["branch"], cfg["labels"], cfg.get("salt", ""))
        if reattribute:
            t["reattribute"] = True
    return turns, counts


def cmd_run(cfg: dict, dry_run: bool = False, full: bool = False, reattribute: bool = False) -> int:
    state_path = config_dir() / "state.json"
    state = _read_json(state_path, {})
    state.setdefault("files", {})
    state.setdefault("snapshots", {})
    turns, counts = collect(cfg, state, full or reattribute, reattribute)
    print(f"{cfg['machine']}: {len(turns)} new turn(s) " + ", ".join(f"{k} {v}" for k, v in counts.items()))
    if dry_run:
        print("dry run: nothing sent, nothing saved. The first records as they would be sent:")
        for t in turns[:3]:
            print(json.dumps(t, indent=1))
        return 0
    if not cfg.get("hub") or not cfg.get("key"):
        print("not set up: run `setup --hub URL --key KEY` first", file=sys.stderr)
        return 2
    spool_append(turns)          # safe on disk before the offsets move on
    state["last_run"] = _now()
    _write_json(state_path, state)
    sent, error = spool_flush(cfg)
    now = time.time()
    if probe_due(cfg, state, turns, now):
        state["probed_at"] = int(now)     # also after a failure: one try per PROBE_EVERY_S
        _, state["probe_error"] = probe_quota()
        if state["probe_error"]:
            print(f"quota probe: {state['probe_error']}", file=sys.stderr)
    quota_sent, quota_error = quota_flush(cfg, state)
    credits_sent, credits_error = credits_flush(cfg, state, now)
    balances_sent, balances_error = balances_flush(cfg, state, now)
    api_sent, api_error = anthropic_flush(cfg, state, now)
    error = error or quota_error or credits_error or balances_error or api_error
    state["last_sent"], state["last_error"] = sent, error
    _write_json(state_path, state)
    print(f"sent {sent}" + (f", {quota_sent} quota reading(s)" if quota_sent else "")
          + (", the credits" if credits_sent else "")
          + (", the Claude API credit" if api_sent else "")
          + (f", {balances_sent} balance(s)" if balances_sent else "")
          + (f"; kept the rest for the next run ({error})" if error else ""))
    return 1 if error else 0


def cmd_setup(args) -> int:
    cfg = load_config()
    if args.labels not in LABELS:
        print(f"--labels must be one of {', '.join(LABELS)}", file=sys.stderr)
        return 2
    for item in args.path or []:
        name, sep, folder = item.partition("=")
        if not sep or name not in DEFAULT_PATHS:
            print(f"--path takes SOURCE=DIR, SOURCE one of {', '.join(DEFAULT_PATHS)}", file=sys.stderr)
            return 2
        if folder:
            cfg["paths"][name] = folder
        else:
            cfg["paths"].pop(name, None)      # SOURCE= puts it back to its default
    cfg.update(hub=args.hub.rstrip("/"), key=args.key, labels=args.labels)
    if args.machine:
        cfg["machine"] = args.machine
    cfg.setdefault("salt", secrets.token_hex(8))
    _write_json(config_dir() / "config.json", cfg)
    try:
        os.chmod(config_dir() / "config.json", 0o600)
    except OSError:
        pass
    print(f"saved {config_dir() / 'config.json'}: machine {cfg['machine']}, labels {cfg['labels']}, hub {cfg['hub']}")
    return 0


def cmd_status(cfg: dict) -> int:
    state = _read_json(config_dir() / "state.json", {})
    spooled = sum(1 for _ in open(_spool_path(), encoding="utf-8")) if _spool_path().exists() else 0
    print(f"meterlex collector {VERSION}")
    print(f"  config   {config_dir() / 'config.json'}")
    print(f"  machine  {cfg.get('machine')}  labels {cfg.get('labels')}  hub {cfg.get('hub', '(not set)')}")
    print(f"  key      {'set' if cfg.get('key') else '(not set)'}")
    for name, _ in READERS:
        p = source_path(cfg, name)
        if p is None:
            print(f"  {name:<12} (not set: setup --path {name}=DIR)")
        else:
            print(f"  {name:<12} {p} {'' if p.exists() else '(absent)'}")
    print(f"  files tracked {len(state.get('files', {}))}, waiting to send {spooled}")
    last_quota = _read_json(config_dir() / "quota-last.json", {})
    print(f"  quota    " + (", ".join(f"{w} {v[0]:.0f}%" for w, v in last_quota.items()
                                      if w in ("five_hour", "seven_day") and isinstance(v, list))
                            or "no reading yet (statusLine → `statusline`, or `probe`)"))
    if last_quota.get("read_at"):
        print(f"  read     {datetime.fromtimestamp(last_quota['read_at'], tz=timezone.utc).isoformat()}")
    print(f"  probe    " + ("off (config.json)" if cfg.get("probe") is False else
                            f"{claude_exe() or 'claude not found'}, last {state.get('probed_at', 'never')}"
                            + (f", error {state['probe_error']}" if state.get("probe_error") else "")))
    source = ("ELEVENLABS_API_KEY" if os.environ.get("ELEVENLABS_API_KEY", "").strip()
              else cfg.get("elevenlabs_env"))
    last = state.get("credits_last")
    caps = cfg.get("elevenlabs_caps") or {}
    print(f"  credits  " + (f"elevenlabs, key from {source}" + (", key not found" if not elevenlabs_key(cfg) else "")
                            + (f", caps {', '.join(f'{n} {c:,}' for n, c in sorted(caps.items()))}" if caps else "")
                            + (f", last {_credits_text(last)} read {last['ts']}" if last else ", not read yet")
                            + (f", error {state['credits_error']}" if state.get("credits_error") else "")
                            if source else "off (`credits --elevenlabs-env FILE`)"))
    keys = balance_keys(cfg)
    for provider, (var, cfg_key, _) in BALANCES.items():
        st = (state.get("balances") or {}).get(provider, {})
        where = var if os.environ.get(var, "").strip() else cfg.get(cfg_key)
        print(f"  {provider:<9}" + (f"key from {where}" + ("" if provider in keys else ", key not found")
                                    + (f", last {st['last']} read {st['read']}" if st.get("last") else ", not read yet")
                                    + (f", error {st['error']}" if st.get("error") else "")
                                    if where else f"off (`credits --{cfg_key.replace('_', '-')} FILE`)"))
    st = state.get("anthropic") or {}
    where = "ANTHROPIC_ADMIN_KEY" if os.environ.get("ANTHROPIC_ADMIN_KEY", "").strip() else cfg.get("anthropic_env")
    caps = cfg.get("anthropic_caps") or {}
    print("  anthropic " + (f"key from {where}" + ("" if anthropic_key(cfg) else ", key not found")
                           + (f", credit ${cfg['anthropic_credit']:,.2f} renewing on the {cfg.get('anthropic_renews', 1)}"
                              if cfg.get("anthropic_credit") else ", no credit set")
                           + (f", limits {', '.join(f'{n} ${c:,.0f}' for n, c in sorted(caps.items()))}" if caps else "")
                           + (f", last {st['last']} read {st['read']}" if st.get("last") else ", not read yet")
                           + (f", error {st['error']}" if st.get("error") else "")
                           if where else "off (`credits --anthropic-ask`)"))
    print(f"  last run {state.get('last_run', 'never')}, sent {state.get('last_sent', 0)}, "
          f"error {state.get('last_error') or 'none'}")
    return 0


def cmd_install(every: int) -> int:
    script = str(Path(__file__).resolve())
    python = sys.executable
    log = config_dir() / "collector.log"
    config_dir().mkdir(parents=True, exist_ok=True)
    if sys.platform == "darwin":
        label = "com.meterlex.collector"
        plist = HOME / "Library" / "LaunchAgents" / f"{label}.plist"
        plist.write_text(f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>{label}</string>
  <key>ProgramArguments</key><array><string>{python}</string><string>{script}</string><string>run</string></array>
  <key>StartInterval</key><integer>{every}</integer>
  <key>RunAtLoad</key><true/>
  <key>StandardOutPath</key><string>{log}</string>
  <key>StandardErrorPath</key><string>{log}</string>
</dict></plist>
""", encoding="utf-8")
        uid = os.getuid()
        subprocess.run(["launchctl", "bootout", f"gui/{uid}/{label}"], capture_output=True)
        done = subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(plist)], capture_output=True, text=True)
        print(f"launchd agent {label}: every {every} s, log {log}" + (f" ({done.stderr.strip()})" if done.returncode else ""))
        return done.returncode
    if os.name == "nt":
        pythonw = Path(python).with_name("pythonw.exe")
        exe = str(pythonw if pythonw.exists() else python)  # pythonw: no console window every 5 minutes
        minutes = max(1, every // 60)
        done = subprocess.run(
            ["schtasks", "/Create", "/F", "/SC", "MINUTE", "/MO", str(minutes), "/TN", "Meterlex collector",
             "/TR", f'"{exe}" "{script}" run'], capture_output=True, text=True,
        )
        print(done.stdout.strip() or done.stderr.strip())
        return done.returncode
    if sys.platform.startswith("linux") and shutil.which("systemctl"):
        return _install_systemd(python, script, log, every)
    print(f"add to crontab: */{max(1, every // 60)} * * * * {python} {script} run >> {log} 2>&1")
    return 0


def _install_systemd(python: str, script: str, log: Path, every: int) -> int:
    """A user service and its timer. A user's timers stop at logout unless
    the account lingers, which only root can switch on."""
    units = HOME / ".config" / "systemd" / "user"
    units.mkdir(parents=True, exist_ok=True)
    (units / "meterlex-collector.service").write_text(f"""[Unit]
Description=Meterlex collector: send this machine's AI token counts to the hub

[Service]
Type=oneshot
ExecStart={python} {script} run
StandardOutput=append:{log}
StandardError=append:{log}
""", encoding="utf-8")
    (units / "meterlex-collector.timer").write_text(f"""[Unit]
Description=Run the Meterlex collector every {every} s

[Timer]
OnBootSec=60
OnUnitActiveSec={every}
Persistent=true

[Install]
WantedBy=timers.target
""", encoding="utf-8")
    for cmd in (["daemon-reload"], ["enable", "--now", "meterlex-collector.timer"]):
        done = subprocess.run(["systemctl", "--user", *cmd], capture_output=True, text=True)
        if done.returncode:
            print(f"systemctl --user {' '.join(cmd)}: {done.stderr.strip()}", file=sys.stderr)
            return done.returncode
    print(f"systemd timer meterlex-collector.timer: every {every} s, log {log}")
    user = os.environ.get("USER", "")
    linger = subprocess.run(["loginctl", "show-user", user, "-p", "Linger", "--value"], capture_output=True, text=True)
    if linger.stdout.strip() != "yes":
        print(f"it stops when you log out; to keep it running: sudo loginctl enable-linger {user}")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Send this machine's AI token counts to the Meterlex hub.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("setup", help="save the hub URL, this machine's key and its project labels")
    s.add_argument("--hub", required=True)
    s.add_argument("--key", required=True)
    s.add_argument("--machine")
    s.add_argument("--labels", default="full", help="full | basename | hash")
    s.add_argument("--path", action="append", metavar="SOURCE=DIR",
                   help="read a source from DIR (repeatable; SOURCE= restores the default)")
    r = sub.add_parser("run", help="one pass: read new usage and send it")
    r.add_argument("--dry-run", action="store_true", help="show what would be sent; send and save nothing")
    r.add_argument("--full", action="store_true", help="re-read every file from the start")
    r.add_argument("--reattribute", action="store_true",
                   help="re-read every file and replace the project and branch the hub stored for each reply")
    lp = sub.add_parser("loop", help="run every --every seconds")
    lp.add_argument("--every", type=int, default=300)
    sub.add_parser("status", help="configuration, sources and the last run")
    ru = sub.add_parser("rollup", help="move this machine's stored folders to their repositories (history)")
    ru.add_argument("--apply", action="store_true", help="change the hub (default: report only)")
    i = sub.add_parser("install", help="run automatically: launchd on macOS, a Scheduled Task on Windows, "
                                       "a systemd user timer on Linux")
    i.add_argument("--every", type=int, default=300)
    sub.add_parser("statusline", help="Claude Code's status line: record the Claude Max quota, print one line")
    sub.add_parser("probe", help="read the Claude Max quota now with one tiny headless Claude call; `run` sends it")
    c = sub.add_parser("credits", help="read the ElevenLabs credits, the OpenRouter and OpenAI balances and the "
                                       "Claude API credit now; `run` sends them every 15 minutes")
    c.add_argument("--elevenlabs-env", metavar="FILE",
                   help="an env file holding ELEVENLABS_API_KEY=… (saved in config.json; an empty value clears it)")
    c.add_argument("--elevenlabs-cap", metavar="NAME=CREDITS", action="append",
                   help="an API key's monthly credit cap, as set on ElevenLabs, which its API doesn't report "
                        "(repeatable; saved in config.json; NAME= clears it)")
    c.add_argument("--openrouter-env", metavar="FILE",
                   help="an env file holding OPENROUTER_API_KEY=… (saved in config.json; an empty value clears it)")
    c.add_argument("--openai-env", metavar="FILE",
                   help="an env file holding OPENAI_ADMIN_KEY=…, an OpenAI admin key (saved in config.json; "
                        "an empty value clears it)")
    c.add_argument("--anthropic-env", metavar="FILE",
                   help="an env file holding ANTHROPIC_ADMIN_KEY=…, a Claude Console Admin API key or a key scoped to "
                        "the organization (saved in config.json; an empty value clears it)")
    c.add_argument("--anthropic-ask", action="store_true",
                   help=f"paste a Claude Console Admin API key or a key scoped to the organization, hidden; once "
                        f"Anthropic answers it, it goes to {ANTHROPIC_KEY_FILE} (600)")
    c.add_argument("--anthropic-credit", metavar="USD", type=float,
                   help="the monthly Claude API credit, in USD, which the cost API doesn't report (0: none)")
    c.add_argument("--anthropic-renews", metavar="DAY", type=int,
                   help="the day of the month the Claude API credit renews, at 00:00 UTC (1 to 28)")
    c.add_argument("--anthropic-cap", metavar="WORKSPACE=USD", action="append",
                   help="a Console workspace's monthly spend limit, as set in the Console, which its API doesn't "
                        "report (repeatable; saved in config.json; WORKSPACE= clears it)")
    pc = sub.add_parser("pace", help="may an ElevenLabs key spend N credits now and stay under its track "
                                     "(the cap times the share of the month gone)? exit 0 yes, 3 no")
    pc.add_argument("key", help="the API key's name on ElevenLabs, e.g. edu-videos")
    pc.add_argument("--cost", type=int, default=0, help="the credits the spend is planned to use (default 0)")
    args = ap.parse_args(argv)

    if args.cmd == "statusline":
        return cmd_statusline()
    if args.cmd == "probe":
        return cmd_probe()
    if args.cmd == "credits":
        return cmd_credits(args)
    if args.cmd == "pace":
        return cmd_pace(args)

    if args.cmd == "setup":
        return cmd_setup(args)
    cfg = load_config()
    if args.cmd == "run":
        return cmd_run(cfg, dry_run=args.dry_run, full=args.full, reattribute=args.reattribute)
    if args.cmd == "status":
        return cmd_status(cfg)
    if args.cmd == "rollup":
        return cmd_rollup(cfg, apply=args.apply)
    if args.cmd == "install":
        return cmd_install(args.every)
    while True:
        cmd_run(cfg)
        time.sleep(max(30, args.every))


if __name__ == "__main__":
    sys.exit(main())
