#!/usr/bin/env python3
"""swrm — the swarmboard CLI: a CLI-first kanban board for multiple agents
working at once, with a live change feed.

Single-file, stdlib-only. State lives in one SQLite database (WAL mode), so
any number of agents/processes can read and write concurrently. Every mutation
is appended to an `events` table in the same transaction; `swrm watch`
streams that feed live.

Board location: --db PATH, else $KANBAN_DB, else ./.kanban/kanban.db
Actor identity: --actor NAME, else $KANBAN_ACTOR, else $USER, else "unknown"
Remote mode: --url URL or $KANBAN_URL (leader-follower via `swrm serve`)
"""

import argparse
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSION = __version__ = "0.2.0"  # single source of truth; pyproject reads this attr

STATUSES = ["todo", "ready", "doing", "done", "blocked", "archived"]
ACTIVE_STATUSES = ["todo", "ready", "doing", "blocked"]
DEFAULT_CLAIM_TTL = int(os.environ.get("KANBAN_CLAIM_TTL", "900"))  # seconds

# Per-label colors (see `swrm label color <name> <color>`).
LABEL_COLORS = {
    "red": "\033[31m",
    "green": "\033[32m",
    "yellow": "\033[33m",
    "blue": "\033[34m",
    "magenta": "\033[35m",
    "cyan": "\033[36m",
    "white": "\033[37m",
    "default": "",
}

# ------------------------------------------------------------------ connectors
# Default board -> Linear status mapping (override per connector with
# `swrm connector add linear --map <boardstatus>=<linear state>`).
DEFAULT_STATUS_MAP = {
    "todo": "Todo",
    "ready": "Todo",
    "doing": "In Progress",
    "blocked": "In Review",
    "done": "Done",
}
CONNECTOR_TYPES = ["linear"]
CONNECTOR_ACTOR_PREFIX = "connector:"
DEFAULT_LINEAR_API = "https://api.linear.app/graphql"
EPOCH_ISO = "1970-01-01T00:00:00.000Z"
# Events that trigger a push (status changes use the status name as action).
PUSH_ACTIONS = {"created", "edited", "assigned"} | {s for s in ACTIVE_STATUSES} | {"done"}


SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id               TEXT PRIMARY KEY,
    title            TEXT NOT NULL,
    body             TEXT NOT NULL DEFAULT '',
    status           TEXT NOT NULL DEFAULT 'todo',
    priority         INTEGER NOT NULL DEFAULT 0,
    assignee         TEXT NOT NULL DEFAULT '',
    labels           TEXT NOT NULL DEFAULT '',
    result           TEXT NOT NULL DEFAULT '',
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL,
    claimed_by       TEXT NOT NULL DEFAULT '',
    claimed_at       TEXT NOT NULL DEFAULT '',
    claim_expires_at TEXT NOT NULL DEFAULT '',
    external_ref     TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS links (
    parent_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    child_id  TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
    PRIMARY KEY (parent_id, child_id)
);
CREATE TABLE IF NOT EXISTS events (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    ts      TEXT NOT NULL,
    actor   TEXT NOT NULL,
    action  TEXT NOT NULL,
    task_id TEXT,
    details TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS label_colors (
    name  TEXT PRIMARY KEY,
    color TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS connector_state (
    connector TEXT NOT NULL,
    key       TEXT NOT NULL,
    value     TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (connector, key)
);
CREATE INDEX IF NOT EXISTS idx_tasks_status   ON tasks(status);
CREATE INDEX IF NOT EXISTS idx_tasks_assignee ON tasks(assignee);
CREATE INDEX IF NOT EXISTS idx_links_child    ON links(child_id);
CREATE INDEX IF NOT EXISTS idx_events_id      ON events(id);
"""


# ---------------------------------------------------------------- helpers

def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def resolve_db(args):
    """Resolution order: --db > -b/--board > $KANBAN_DB > ./.kanban/kanban.db (if it
    exists) > the active board from the registry; final fallback is the cwd default."""
    if getattr(args, "db", None):
        return os.path.abspath(args.db)
    board = getattr(args, "board", None)
    if board:
        reg = load_registry()
        if board not in reg["boards"]:
            die(f"unknown board: {board}; add it with `swrm boards add {board} <path>`", 2)
        return os.path.abspath(reg["boards"][board])
    envdb = os.environ.get("KANBAN_DB")
    if envdb:
        return os.path.abspath(envdb)
    cwd_default = os.path.abspath(os.path.join(".kanban", "kanban.db"))
    if os.path.exists(cwd_default):
        return cwd_default
    reg = load_registry()
    if reg["active"]:
        return os.path.abspath(reg["boards"][reg["active"]])
    return cwd_default


def board_label(args):
    """Human-friendly board identity for titles: explicit flag, else the same
    rule as resolve_db (name for registry boards, path otherwise)."""
    board = getattr(args, "board", None)
    if board:
        return board
    if getattr(args, "db", None) or os.environ.get("KANBAN_DB"):
        return resolve_db(args)
    reg = load_registry()
    cwd_default = os.path.abspath(os.path.join(".kanban", "kanban.db"))
    if os.path.exists(cwd_default):
        return cwd_default
    if reg["active"]:
        return reg["active"]
    return cwd_default


def resolve_actor(args):
    return args.actor or os.environ.get("KANBAN_ACTOR") or os.environ.get("USER") or "unknown"


def swrm_home():
    """Directory holding the board registry (override with $SWRM_HOME, mainly for tests)."""
    return os.environ.get("SWRM_HOME") or os.path.expanduser("~/.swarmboard")


def registry_path():
    return os.path.join(swrm_home(), "boards.json")


def load_registry():
    try:
        with open(registry_path()) as f:
            reg = json.load(f)
        if not isinstance(reg, dict) or not isinstance(reg.get("boards"), dict):
            raise ValueError("bad registry")
    except Exception:
        return {"active": None, "boards": {}}
    reg.setdefault("active", None)
    reg.setdefault("boards", {})
    return reg


def save_registry(reg):
    d = swrm_home()
    os.makedirs(d, exist_ok=True)
    with open(registry_path(), "w") as f:
        json.dump(reg, f, indent=2)



# ---------------------------------------------------------------- onboarding

DOCS_URL = "https://nergy101.github.io/swarmboard/"


def _brand_line():
    return f"swarmboard {VERSION} - One board. The whole swarm."


def _box(lines):
    width = max([len(l) for l in lines] + [72])
    edge = "+" + "-" * (width + 2) + "+"
    body = "\n".join("| " + l.ljust(width) + " |" for l in lines)
    return edge + "\n" + body + "\n" + edge


HUMAN_STEPS = [
    ("swrm init", "create the board database"),
    ('swrm add "first task"', "add a card"),
    ("swrm ls / swrm board", "see the cards"),
    ("swrm dash", "live board in the terminal (q to quit)"),
    ("swrm help", "show this guide any time"),
]
AGENT_STEPS = [
    ("swrm claim --any", "atomically claim the best ready card"),
    ('swrm complete <id> --summary "..."', "mark done (children auto-promote)"),
    ("swrm link <id> --parent <pid>", "declare task dependencies"),
    ("swrm watch --json", "live change feed for scripts"),
    ("--json on every command", "machine-readable output; --actor names you"),
    ("swrm serve + $KANBAN_URL", "leader-follower mode across PCs"),
]
GUIDE = _box([_brand_line(), ""]
             + ["For humans:"]
             + [f"  {cmd:<37} {d}" for cmd, d in HUMAN_STEPS]
             + ["", "For agents:"]
             + [f"  {cmd:<37} {d}" for cmd, d in AGENT_STEPS]
             + ["", "Docs: " + DOCS_URL,
                "Full command reference: swrm --help (or the Commands page in the docs)"])


def onboarded_path():
    """Marker file: the welcome guide shows once per user (per $SWRM_HOME)."""
    return os.path.join(swrm_home(), "onboarded")


def is_onboarded():
    return os.path.exists(onboarded_path())


def mark_onboarded():
    try:
        os.makedirs(swrm_home(), exist_ok=True)
        with open(onboarded_path(), "w") as f:
            f.write(now_iso() + "\n")
    except OSError:
        pass  # onboarding is cosmetic; never fail a command over it


def print_guide():
    print(GUIDE)


def maybe_show_welcome(args, interactive_only=False):
    """Show the welcome guide once per user. Never in --json mode; with
    interactive_only, also require a TTY (so piped/`--once` dash output stays
    machine-friendly) and leave the marker untouched for later."""
    if getattr(args, "json", False) or is_onboarded():
        return
    if interactive_only and not sys.stdout.isatty():
        return
    print("")
    print_guide()
    mark_onboarded()

# ------------------------------------------------------------- connectors (NER-331)


class ConnectorError(Exception):
    pass


def connectors_paths(args):
    """(config, secrets) paths, both next to the resolved board database.
    Tokens live in connectors.secrets.json (mode 600), never in the board db."""
    d = os.path.dirname(os.path.abspath(resolve_db(args)))
    return (os.path.join(d, "connectors.json"),
            os.path.join(d, "connectors.secrets.json"))


def load_connectors(args):
    path, _ = connectors_paths(args)
    try:
        with open(path) as f:
            doc = json.load(f)
        if not isinstance(doc, dict) or not isinstance(doc.get("connectors"), dict):
            raise ValueError("bad connectors config")
        return doc
    except FileNotFoundError:
        return {"connectors": {}}
    except (OSError, ValueError, json.JSONDecodeError) as e:
        die(f"cannot read {path}: {e}", 1)


def save_connectors(args, doc):
    path, _ = connectors_paths(args)
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    with open(path, "w") as f:
        json.dump(doc, f, indent=2)
    try:
        os.chmod(path, 0o644)
    except OSError:
        pass


def load_secrets(args):
    _, path = connectors_paths(args)
    try:
        with open(path) as f:
            doc = json.load(f)
        return doc if isinstance(doc, dict) else {}
    except (FileNotFoundError, OSError, ValueError, json.JSONDecodeError):
        return {}


def save_secret(args, name, token):
    _, path = connectors_paths(args)
    secrets = load_secrets(args)
    secrets[name] = {"token": token}
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(secrets, f, indent=2)
    os.chmod(path, 0o600)


def resolve_connector_token(args, name, ctype):
    env = {"linear": "SWRM_LINEAR_TOKEN"}.get(ctype)
    sec = load_secrets(args).get(name, {})
    token = sec.get("token") or (os.environ.get(env) if env else None)
    if not token:
        hint = f" or set ${env}" if env else ""
        die(f"connector '{name}' has no token; run `swrm connector auth {name} --token <token>`{hint}", 2)
    return token


def get_state(con, connector, key, default=None):
    r = con.execute("SELECT value FROM connector_state WHERE connector=? AND key=?",
                    (connector, key)).fetchone()
    return r["value"] if r else default


def set_state(con, connector, key, value):
    con.execute("INSERT INTO connector_state (connector, key, value) VALUES (?,?,?) "
                "ON CONFLICT(connector, key) DO UPDATE SET value=excluded.value",
                (connector, key, str(value)))


def _linear_gql(cfg, token, query, variables=None, _attempt=0):
    """One Linear GraphQL call (stdlib urllib); exponential backoff on
    429/5xx/network errors, honoring Retry-After."""
    api = cfg.get("api_base") or DEFAULT_LINEAR_API
    payload = json.dumps({"query": query, "variables": variables or {}}).encode()
    req = urllib.request.Request(api, data=payload, method="POST")
    req.add_header("Authorization", token)
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            body = json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        if e.code in (429, 500, 502, 503) and _attempt < 3:
            try:
                wait = float(e.headers.get("Retry-After"))
            except (TypeError, ValueError):
                wait = 0.5 * (2 ** _attempt)
            time.sleep(min(wait, 30.0))
            return _linear_gql(cfg, token, query, variables, _attempt + 1)
        raise ConnectorError(f"Linear API HTTP {e.code}: {e.read().decode(errors='replace')[:300]}") from e
    except urllib.error.URLError as e:
        if _attempt < 3:
            time.sleep(min(0.5 * (2 ** _attempt), 30.0))
            return _linear_gql(cfg, token, query, variables, _attempt + 1)
        raise ConnectorError(f"Linear API unreachable: {e}") from e
    if body.get("errors"):
        msgs = "; ".join(str(e.get("message")) for e in body["errors"])
        raise ConnectorError(f"Linear API error: {msgs[:400]}")
    return body.get("data") or {}


def _linear_team_id(cfg, token):
    value = cfg.get("team")
    if not value:
        return None
    data = _linear_gql(cfg, token, "query { teams(first: 100) { nodes { id key name } } }")
    nodes = ((data.get("teams") or {}).get("nodes")) or []
    for n in nodes:
        if value in (n.get("id"), n.get("key"), n.get("name")):
            return n["id"]
    known = ", ".join(sorted(str(n.get("key")) for n in nodes))
    raise ConnectorError(f"no Linear team matches {value!r} (known teams: {known})")


def _linear_project_id(cfg, token):
    value = cfg.get("project")
    if not value:
        return None
    data = _linear_gql(cfg, token, "query { projects(first: 100) { nodes { id name } } }")
    nodes = ((data.get("projects") or {}).get("nodes")) or []
    for n in nodes:
        if value in (n.get("id"), n.get("name")):
            return n["id"]
    raise ConnectorError(f"no Linear project matches {value!r}")


def _linear_states(cfg, token, team_id):
    if not team_id:
        return {}
    data = _linear_gql(cfg, token,
                      "query($id: String!) { team(id: $id) { states { nodes { id name } } } }",
                      {"id": team_id})
    nodes = (((data.get("team") or {}).get("states")) or {}).get("nodes") or []
    return {n["name"]: n["id"] for n in nodes}


def _reverse_status_map(status_map):
    rev = {}
    for local, external in status_map.items():
        rev.setdefault(external, local)
    return rev


def _linear_push_task(con, name, cfg, token, task, states, team_id, project_id):
    """Mirror the CURRENT task state to Linear (idempotent). Creates the issue
    when the task has no external_ref yet."""
    ref = task["external_ref"]
    if ref:
        inp = {"title": task["title"], "description": task["body"]}
        state_id = states.get(cfg["status_map"].get(task["status"]))
        if state_id:
            inp["stateId"] = state_id
        data = _linear_gql(cfg, token,
                           "mutation($id: String!, $input: IssueUpdateInput!) "
                           "{ issueUpdate(id: $id, input: $input) { success issue { id } } }",
                           {"id": ref, "input": inp})
        ok = (data.get("issueUpdate") or {}).get("success")
        if not ok:
            raise ConnectorError(f"issueUpdate failed for {ref}")
        return "updated"
    if not team_id:
        raise ConnectorError("task without external_ref: creating Linear issues needs a team "
                             "(`swrm connector add ... --key team=<key|name|id>`)")
    inp = {"teamId": team_id, "title": task["title"], "description": task["body"]}
    if project_id:
        inp["projectId"] = project_id
    data = _linear_gql(cfg, token,
                       "mutation($input: IssueCreateInput!) "
                       "{ issueCreate(input: $input) { success issue { id identifier } } }",
                       {"input": inp})
    payload = data.get("issueCreate") or {}
    issue = payload.get("issue") or {}
    if not payload.get("success") or not issue.get("id"):
        raise ConnectorError("issueCreate failed")
    con.execute("UPDATE tasks SET external_ref=? WHERE id=?", (issue["id"], task["id"]))
    emit(con, CONNECTOR_ACTOR_PREFIX + name, "external-linked", task["id"],
         ref=issue["id"], identifier=issue.get("identifier", ""))
    return "created"


def _linear_pull(con, name, cfg, token, states, team_id, project_id, full=False):
    """Apply Linear issues changed since the pull cursor to the board.
    Last-write-wins with a per-issue marker so one change syncs exactly once."""
    cursor = get_state(con, name, "pull_cursor") or ""
    if full or not cursor:
        cursor = EPOCH_ISO
    filt = {"updatedAt": {"gte": cursor}}
    if team_id:
        filt["team"] = {"id": {"eq": team_id}}
    if project_id:
        filt["project"] = {"id": {"eq": project_id}}
    rev = _reverse_status_map(cfg["status_map"])
    pull_new = str(cfg.get("pull_new", "false")).lower() in ("1", "true", "yes", "on")
    actor = CONNECTOR_ACTOR_PREFIX + name
    created = updated = skipped = 0
    newest = cursor
    after = None
    while True:
        data = _linear_gql(cfg, token,
                           "query($after: String, $filter: IssueFilter!) "
                           "{ issues(first: 100, after: $after, filter: $filter) "
                           "{ nodes { id identifier title description updatedAt state { name } } "
                           "pageInfo { hasNextPage endCursor } } }",
                           {"after": after, "filter": filt})
        conn_issues = ((data.get("issues") or {}).get("nodes")) or []
        for issue in conn_issues:
            i_id = issue["id"]
            i_updated = issue.get("updatedAt") or ""
            if i_updated > newest:
                newest = i_updated
            marker = get_state(con, name, f"issue_ts:{i_id}")
            if marker == i_updated:
                continue  # already applied; nothing to do
            state_name = (issue.get("state") or {}).get("name")
            local_status = rev.get(state_name or "")
            r = con.execute("SELECT * FROM tasks WHERE external_ref=?", (i_id,)).fetchone()
            if r is None:
                if not pull_new or local_status is None:
                    skipped += 1
                    continue
                tid = new_id()
                con.execute(
                    "INSERT INTO tasks (id, title, body, status, priority, assignee, labels,"
                    " result, created_at, updated_at, claimed_by, claimed_at,"
                    " claim_expires_at, external_ref) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (tid, issue.get("title") or "(titelloos)", issue.get("description") or "",
                     local_status, 0, "", "", "", now_iso(), now_iso(), "", "", "", i_id))
                emit(con, actor, "created", tid, source=name, issue=issue.get("identifier"),
                     status=local_status)
                created += 1
            else:
                if local_status is None:
                    local_status = r["status"]  # unmapped Linear state: leave the board alone
                title = issue.get("title") or ""
                body = issue.get("description") or ""
                if r["title"] == title and r["body"] == body and r["status"] == local_status:
                    set_state(con, name, f"issue_ts:{i_id}", i_updated)
                    continue  # no visible change; only advance the marker
                con.execute("UPDATE tasks SET title=?, body=?, status=?, updated_at=? WHERE id=?",
                            (title, body, local_status, now_iso(), r["id"]))
                if local_status != r["status"]:
                    emit(con, actor, local_status, r["id"], prev=r["status"], source=name,
                         issue=issue.get("identifier"), reason="linear sync")
                else:
                    emit(con, actor, "synced", r["id"], source=name, issue=issue.get("identifier"),
                         title=title)
                updated += 1
            set_state(con, name, f"issue_ts:{i_id}", i_updated)
        page = (data.get("issues") or {}).get("pageInfo") or {}
        if page.get("hasNextPage") and page.get("endCursor"):
            after = page["endCursor"]
        else:
            break
    set_state(con, name, "pull_cursor", newest)
    return {"created": created, "updated": updated, "skipped": skipped}


def _connector_full_reset(con, name):
    """--full: forget cursors and per-issue markers so the next cycle
    resyncs everything from scratch."""
    con.execute("DELETE FROM connector_state WHERE connector=?", (name,))


def _sync_connector(con, args, name, conn, token, full=False):
    """One sync cycle: push board events -> Linear, then pull Linear -> board.
    Cursors in connector_state make every cycle resumable and idempotent."""
    cfg = dict(conn.get("config") or {})
    cfg["status_map"] = dict(conn.get("status_map") or DEFAULT_STATUS_MAP)
    if full:
        _connector_full_reset(con, name)
    team_id = _linear_team_id(cfg, token)
    project_id = _linear_project_id(cfg, token)
    states = _linear_states(cfg, token, team_id) if team_id else {}
    summary = {"connector": name, "pushed": 0, "created_issues": 0, "updated_issues": 0,
               "pulled_created": 0, "pulled_updated": 0, "pull_skipped": 0}

    cursor = int(get_state(con, name, "push_cursor", "0") or 0)
    rows = con.execute("SELECT id, actor, action, task_id FROM events WHERE id > ? ORDER BY id",
                       (cursor,)).fetchall()
    max_id = rows[-1]["id"] if rows else cursor
    # push candidates: tasks whose relevant events changed since the cursor
    candidates = {}
    for r in rows:
        if (r["task_id"] and not r["actor"].startswith(CONNECTOR_ACTOR_PREFIX)
                and r["action"] in PUSH_ACTIONS):
            candidates.setdefault(r["task_id"], r["id"])
    for tid in sorted(candidates, key=lambda t: candidates[t]):
        t = con.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
        if t is None or t["status"] == "archived":
            continue
        try:
            result = _linear_push_task(con, name, cfg, token, dict(t), states, team_id, project_id)
        except ConnectorError:
            # resumable: leave the cursor at the event that failed
            set_state(con, name, "push_cursor", str(candidates[tid] - 1))
            raise
        summary["pushed"] += 1
        summary["created_issues" if result == "created" else "updated_issues"] += 1
    if rows:
        set_state(con, name, "push_cursor", str(max_id))

    pull = _linear_pull(con, name, cfg, token, states, team_id, project_id, full=full)
    summary["pulled_created"] = pull["created"]
    summary["pulled_updated"] = pull["updated"]
    summary["pull_skipped"] = pull["skipped"]
    summary["synced_at"] = now_iso()
    set_state(con, name, "last_sync_at", now_iso())
    set_state(con, name, "last_pushed", summary["pushed"])
    set_state(con, name, "last_pulled", pull["created"] + pull["updated"])
    set_state(con, name, "last_error", "")
    return summary



def connect(path, create=True):
    if create:
        d = os.path.dirname(path)
        if d:
            os.makedirs(d, exist_ok=True)
    con = sqlite3.connect(path, timeout=15, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=15000")
    con.execute("PRAGMA foreign_keys=ON")
    con.execute("PRAGMA synchronous=NORMAL")
    if create:
        con.executescript(SCHEMA)
        # migration for boards created before connectors existed (NER-331)
        cols = {r[1] for r in con.execute("PRAGMA table_info(tasks)")}
        if "external_ref" not in cols:
            con.execute("ALTER TABLE tasks ADD COLUMN external_ref TEXT NOT NULL DEFAULT ''")
    return con


def emit(con, actor, action, task_id=None, **details):
    con.execute(
        "INSERT INTO events (ts, actor, action, task_id, details) VALUES (?,?,?,?,?)",
        (now_iso(), actor, action, task_id, json.dumps(details, ensure_ascii=False)),
    )


def new_id():
    return "t_" + uuid.uuid4().hex[:8]


def row_to_task(r):
    d = dict(r)
    d["labels"] = [x for x in d["labels"].split(",") if x]
    return d


def get_task(con, task_id):
    r = con.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not r:
        die(f"no such task: {task_id}", 1)
    return row_to_task(r)


def parent_statuses(con, child_id):
    rows = con.execute(
        "SELECT p.id, p.status FROM links l JOIN tasks p ON p.id = l.parent_id WHERE l.child_id=?",
        (child_id,),
    ).fetchall()
    return [(r["id"], r["status"]) for r in rows]


def all_parents_done(con, child_id):
    return all(s == "done" for _, s in parent_statuses(con, child_id))


def promote_children(con, actor, parent_id):
    """Promote todo children of parent_id whose parents are all done."""
    kids = con.execute("SELECT child_id FROM links WHERE parent_id=?", (parent_id,)).fetchall()
    for k in kids:
        cid = k["child_id"]
        t = con.execute("SELECT status FROM tasks WHERE id=?", (cid,)).fetchone()
        if t and t["status"] == "todo" and all_parents_done(con, cid):
            con.execute(
                "UPDATE tasks SET status='ready', updated_at=? WHERE id=?", (now_iso(), cid)
            )
            emit(con, actor, "promoted", cid, reason=f"all parents done (incl. {parent_id})")


def recheck_promotion(con, actor, child_id):
    t = con.execute("SELECT status FROM tasks WHERE id=?", (child_id,)).fetchone()
    if t and t["status"] == "todo" and all_parents_done(con, child_id):
        con.execute("UPDATE tasks SET status='ready', updated_at=? WHERE id=?", (now_iso(), child_id))
        emit(con, actor, "promoted", child_id, reason="all parents done")


def touch(con, task_id):
    con.execute("UPDATE tasks SET updated_at=? WHERE id=?", (now_iso(), task_id))


def get_label_colors(con):
    """Per-board label colors as {label: ansi_code_or_empty}."""
    try:
        rows = con.execute("SELECT name, color FROM label_colors").fetchall()
    except sqlite3.OperationalError:
        return {}
    return {r["name"]: LABEL_COLORS.get(r["color"], "") for r in rows}


def colorize_label(label, colors=None, raw=False):
    """A '#label' token, ANSI-colored when a color is set (unless NO_COLOR)."""
    code = (colors or {}).get(label, "")
    if code and not raw and not os.environ.get("NO_COLOR") and sys.stdout.isatty():
        return f"{code}#{label}{RESET}"
    return f"#{label}"


def die(msg, code=1):
    print(f"swrm: error: {msg}", file=sys.stderr)
    sys.exit(code)


def out(args, human, data):
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(human)


# ---------------------------------------------------------------- commands

def cmd_init(args):
    path = resolve_db(args)
    con = connect(path)
    con.close()
    out(args, f"initialized board at {path}", {"db": path})
    maybe_show_welcome(args)


def cmd_help(args):
    """`swrm help`: the quick-start guide (always shown, marker untouched)."""
    print("")
    print_guide()



def cmd_boards(args):
    """`swrm boards` lists the registry; add/rename/rm manage it (databases are
    never created or deleted by the registry, only referenced)."""
    reg = load_registry()
    action = args.action
    if action in (None, "ls", "list"):
        rows = [{"name": n, "path": p, "active": n == reg["active"]}
                for n, p in sorted(reg["boards"].items())]
        if args.json:
            out(args, "", {"active": reg["active"], "boards": rows})
            return
        if not rows:
            print("(no registered boards; add one with `swrm boards add <name> <path>`)")
            return
        for r in rows:
            mark = "->" if r["active"] else "  "
            print(f"{mark} {r['name']:<24} {r['path']}")
        return
    if action == "add":
        if not args.name or not args.path_or_new:
            die("usage: swrm boards add <name> <path/to/board.db>", 2)
        if args.name in reg["boards"]:
            die(f"board name taken: {args.name}", 1)
        path = os.path.abspath(args.path_or_new)
        reg["boards"][args.name] = path
        save_registry(reg)
        out(args, f"registered board '{args.name}' -> {path}",
            {"name": args.name, "path": path})
        return
    if action == "rename":
        if not args.name or not args.path_or_new:
            die("usage: swrm boards rename <old> <new>", 2)
        if args.name not in reg["boards"]:
            die(f"unknown board: {args.name}", 1)
        if args.path_or_new in reg["boards"]:
            die(f"board name taken: {args.path_or_new}", 1)
        reg["boards"][args.path_or_new] = reg["boards"].pop(args.name)
        if reg["active"] == args.name:
            reg["active"] = args.path_or_new
        save_registry(reg)
        out(args, f"renamed board '{args.name}' -> '{args.path_or_new}'",
            {"name": args.path_or_new, "previous": args.name,
             "path": reg["boards"][args.path_or_new]})
        return
    if action == "rm":
        if not args.name:
            die("usage: swrm boards rm <name>", 2)
        if args.name not in reg["boards"]:
            die(f"unknown board: {args.name}", 1)
        del reg["boards"][args.name]
        if reg["active"] == args.name:
            reg["active"] = None
        save_registry(reg)
        out(args, f"unregistered board '{args.name}' (database left untouched)",
            {"removed": args.name})


def cmd_switch(args):
    reg = load_registry()
    if args.name not in reg["boards"]:
        known = ", ".join(sorted(reg["boards"])) or "(none)"
        die(f"unknown board: {args.name}; known boards: {known}", 1)
    reg["active"] = args.name
    save_registry(reg)
    path = os.path.abspath(reg["boards"][args.name])
    out(args, f"switched to board '{args.name}' ({path})",
        {"active": args.name, "path": path})


def cmd_connector(args):
    """`swrm connector add|ls|rm|auth|sync|pause|resume|status` (NER-331)."""
    a = args.connector_cmd
    doc = load_connectors(args)
    conns = doc["connectors"]

    if a == "ls":
        rows = [{"name": n, "type": c.get("type"), "paused": bool(c.get("paused")),
                 "team": (c.get("config") or {}).get("team"),
                 "project": (c.get("config") or {}).get("project")}
                for n, c in sorted(conns.items())]
        if args.json:
            out(args, "", {"connectors": rows})
            return
        if not rows:
            print("(no connectors; add one with `swrm connector add linear --key team=<key>`)")
            return
        for r in rows:
            state = "paused" if r["paused"] else "active"
            print(f"{r['name']:<18} {str(r['type']):<10} {state:<8} "
                  f"team={r['team'] or '-':<20} project={r['project'] or '-'}")
        return

    if a == "add":
        ctype = args.type
        name = args.name or ctype
        if name in conns:
            die(f"connector name taken: {name}", 1)
        config, status_map = {}, dict(DEFAULT_STATUS_MAP)
        for kv in args.key or []:
            if "=" not in kv:
                die(f"--key expects <k>=<v>, got {kv!r}", 2)
            k, v = kv.split("=", 1)
            if k not in ("team", "project", "pull_new", "api_base"):
                die(f"unknown key {k!r} (valid: team, project, pull_new, api_base)", 2)
            config[k] = v
        for kv in args.map or []:
            if "=" not in kv:
                die(f"--map expects <boardstatus>=<linearstatus>, got {kv!r}", 2)
            k, v = kv.split("=", 1)
            if k not in ("todo", "ready", "doing", "blocked", "done"):
                die(f"--map left side must be one of todo/ready/doing/blocked/done, got {k!r}", 2)
            status_map[k] = v
        conns[name] = {"type": ctype, "paused": False, "config": config,
                       "status_map": status_map}
        save_connectors(args, doc)
        out(args, f"added {ctype} connector '{name}'",
            {"name": name, "type": ctype, "config": config, "status_map": status_map})
        return

    if a == "rm":
        if args.name not in conns:
            die(f"unknown connector: {args.name}", 1)
        del conns[args.name]
        save_connectors(args, doc)
        con = connect(resolve_db(args))
        con.execute("DELETE FROM connector_state WHERE connector=?", (args.name,))
        con.close()
        out(args, f"removed connector '{args.name}' (sync state cleared)", {"removed": args.name})
        return

    if a == "auth":
        if args.name not in conns:
            die(f"unknown connector: {args.name}", 1)
        token = args.token
        if not token and args.token_file:
            try:
                with open(os.path.expanduser(args.token_file)) as f:
                    token = f.read().strip()
            except OSError as e:
                die(f"cannot read token file: {e}", 1)
        if not token:
            die("provide --token <token> or --token-file <path>", 2)
        save_secret(args, args.name, token)
        out(args, f"stored token for connector '{args.name}' in connectors.secrets.json (mode 600)",
            {"connector": args.name})
        return

    if a in ("pause", "resume"):
        if args.name not in conns:
            die(f"unknown connector: {args.name}", 1)
        conns[args.name]["paused"] = (a == "pause")
        save_connectors(args, doc)
        out(args, f"connector '{args.name}' {a}d", {"connector": args.name, "paused": a == "pause"})
        return

    if a == "sync":
        if args.name:
            if args.name not in conns:
                die(f"unknown connector: {args.name}", 1)
            names = [args.name]
        else:
            names = sorted(n for n, c in conns.items() if not c.get("paused"))
            if not names:
                die("no unpaused connectors to sync", 1)
        con = connect(resolve_db(args))
        results = []
        try:
            for n in names:
                c = conns[n]
                if c.get("paused") and not args.name:
                    continue
                if c.get("paused") and args.name:
                    con.close()
                    die(f"connector '{n}' is paused; resume it first (`swrm connector resume {n}`)", 1)
                token = resolve_connector_token(args, n, c.get("type"))
                try:
                    s = _sync_connector(con, args, n, c, token, full=args.full)
                except ConnectorError as e:
                    set_state(con, n, "last_error", str(e))
                    results.append({"connector": n, "error": str(e)})
                    continue
                results.append(s)
        finally:
            con.close()
        errs = [r for r in results if r.get("error")]
        if args.json:
            out(args, "", {"synced": results})
        else:
            for r in results:
                if r.get("error"):
                    print(f"{r['connector']}: SYNC FAILED: {r['error']}")
                else:
                    print(f"{r['connector']}: pushed {r['pushed']} (created {r['created_issues']}, "
                          f"updated {r['updated_issues']}), pulled {r['pulled_created']} created / "
                          f"{r['pulled_updated']} updated / {r['pull_skipped']} skipped")
        if errs:
            sys.exit(1)
        return

    if a == "status":
        con = connect(resolve_db(args))
        names = [args.name] if args.name else sorted(conns)
        if args.name and args.name not in conns:
            die(f"unknown connector: {args.name}", 1)
        data = []
        for n in names:
            c = conns[n]
            data.append({
                "name": n, "type": c.get("type"), "paused": bool(c.get("paused")),
                "team": (c.get("config") or {}).get("team"),
                "project": (c.get("config") or {}).get("project"),
                "status_map": c.get("status_map") or DEFAULT_STATUS_MAP,
                "last_sync": get_state(con, n, "last_sync_at") or "",
                "last_pushed": get_state(con, n, "last_pushed") or "",
                "last_pulled": get_state(con, n, "last_pulled") or "",
                "last_error": get_state(con, n, "last_error") or "",
                "push_cursor": get_state(con, n, "push_cursor") or "",
                "pull_cursor": get_state(con, n, "pull_cursor") or "",
            })
        con.close()
        if args.json:
            out(args, "", {"connectors": data})
            return
        for d in data:
            state = "paused" if d["paused"] else "active"
            print(f"{d['name']:<18} {str(d['type']):<10} {state:<8} last sync: {d['last_sync'] or 'never'}")
            if d["last_error"]:
                print(f"    last error: {d['last_error']}")
            print(f"    cursors: push={d['push_cursor'] or '-'} pull={d['pull_cursor'] or '-'}")
        return


# ------------------------------------------------------------------ self-update
# `swrm update` (NER-329): the PyPI project is `swarmboard`, the command is
# `swrm`, the Homebrew formula (own tap) is `swrm`. Both names are overridable
# for tests: $SWRM_PYPI_INDEX, $SWRM_INSTALL_VIA, $SWRM_BREW_FORMULA.
PYPI_PROJECT = "swarmboard"
BREW_FORMULA = os.environ.get("SWRM_BREW_FORMULA", "swrm")


def _detect_install_method():
    """How did swrm get here? pipx / brew / git checkout / loose script."""
    override = os.environ.get("SWRM_INSTALL_VIA")
    if override in ("pipx", "brew", "git", "script"):
        return override
    real = os.path.realpath(os.path.abspath(sys.argv[0]))
    parts = {p.lower() for p in real.split(os.sep)}
    if "pipx" in parts:
        return "pipx"
    if "cellar" in parts:
        return "brew"
    if os.path.isdir(os.path.join(os.path.dirname(real), ".git")):
        return "git"
    return "script"


def _pypi_latest():
    index = os.environ.get("SWRM_PYPI_INDEX", "https://pypi.org/pypi").rstrip("/")
    with urllib.request.urlopen(f"{index}/{PYPI_PROJECT}/json", timeout=15) as r:
        return (json.loads(r.read().decode()).get("info") or {}).get("version")


def cmd_update(args):
    """`swrm update`: check PyPI and self-update the right way for however
    swrm was installed (pipx / Homebrew / git checkout / loose script)."""
    try:
        latest = _pypi_latest()
    except (urllib.error.URLError, OSError, ValueError) as e:
        die(f"cannot reach the package index: {e}", 1)
    if not latest:
        die("package index returned no version", 1)
    via = _detect_install_method()
    current = __version__
    data = {"current": current, "latest": latest, "via": via}
    if latest == current:
        out(args, f"swrm {current} is up to date (latest release: {latest})", data)
        return
    target = f"swrm {current} -> {latest} (installed via {via})"
    if args.dry_run:
        if via == "pipx":
            data["would_run"] = f"pipx upgrade {PYPI_PROJECT}"
        elif via == "brew":
            data["would_run"] = f"brew upgrade {BREW_FORMULA}"
        elif via == "git":
            data["would_run"] = "git pull --ff-only"
        else:
            data["would_run"] = None
        out(args, f"would update: {target}" +
            (f" [{data['would_run']}]" if data["would_run"] else
             " [manual download]"), data)
        return
    if via == "pipx":
        cmds = ["pipx", "upgrade", PYPI_PROJECT]
    elif via == "brew":
        cmds = ["brew", "upgrade", BREW_FORMULA]
    elif via == "git":
        cmds = ["git", "pull", "--ff-only"]
    else:
        print(f"swrm {current} is a loose script; update it manually:")
        print(f"  curl -LO https://github.com/Nergy101/swarmboard/raw/main/swrm && chmod +x swrm")
        print(f"(or switch to pipx: `pipx install {PYPI_PROJECT}`)")
        sys.exit(1)
    if not args.yes and sys.stdin.isatty():
        answer = input(f"update {target}? [y/N] ").strip().lower()
        if answer not in ("y", "yes", "j", "ja"):
            out(args, "aborted", data)
            sys.exit(1)
    cwd = os.path.dirname(os.path.realpath(os.path.abspath(sys.argv[0]))) if via == "git" else None
    proc = subprocess.run(cmds, cwd=cwd)
    if proc.returncode != 0:
        die(f"update command failed: {' '.join(cmds)}", 1)
    out(args, f"updated {target} ({' '.join(cmds)})", data)


def cmd_add(args):
    con = connect(resolve_db(args))
    actor = resolve_actor(args)
    parents = args.parent or []
    con.execute("BEGIN IMMEDIATE")
    try:
        for p in parents:
            get_task(con, p)
        tid = new_id()
        ts = now_iso()
        if args.status:
            status = args.status
        elif parents and not all(s == "done" for p in parents for s in [con.execute("SELECT status FROM tasks WHERE id=?", (p,)).fetchone()["status"]]):
            status = "todo"
        else:
            status = "ready"
        labels = ",".join(args.label or [])
        con.execute(
            "INSERT INTO tasks (id, title, body, status, priority, assignee, labels, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (tid, args.title, args.body or "", status, args.priority, args.assignee or "", labels, ts, ts),
        )
        for p in parents:
            con.execute("INSERT INTO links (parent_id, child_id) VALUES (?,?)", (p, tid))
        emit(con, actor, "created", tid, title=args.title, status=status,
             assignee=args.assignee or "", priority=args.priority, parents=parents)
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    task = get_task(con, tid)
    con.close()
    out(args, f"created {tid} [{status}] {args.title}", task)


def _filter_query(args):
    q = "SELECT * FROM tasks WHERE status != 'archived'"
    params = []
    if args.status:
        q += " AND status=?"
        params.append(args.status)
    if args.assignee:
        q += " AND assignee=?"
        params.append(args.assignee)
    for lb in (getattr(args, "label", None) or []):
        q += " AND (',' || labels || ',') LIKE ?"
        params.append(f"%,{lb},%")
    q += " ORDER BY priority DESC, created_at ASC"
    return q, params


def cmd_ls(args):
    con = connect(resolve_db(args))
    q, params = _filter_query(args)
    rows = [row_to_task(r) for r in con.execute(q, params).fetchall()]
    colors = get_label_colors(con)
    con.close()
    if args.json:
        out(args, "", rows)
        return
    if not rows:
        print("(no tasks)")
        return
    for t in rows:
        labels = "".join(" " + colorize_label(lb, colors) for lb in t["labels"])
        claim = f" claimed-by:{t['claimed_by']}" if t["status"] == "doing" else ""
        assignee = f" @{t['assignee']}" if t["assignee"] else ""
        print(f"{t['id']}  [{t['status']:<7}] P{t['priority']}  {t['title']}{assignee}{claim}{labels}")


def cmd_board(args):
    con = connect(resolve_db(args))
    if args.status or args.assignee or args.label:
        q, params = _filter_query(args)
        rows = con.execute(q, params).fetchall()
    else:
        rows = con.execute(
            "SELECT * FROM tasks WHERE status != 'archived' ORDER BY priority DESC, created_at ASC"
        ).fetchall()
    colors = get_label_colors(con)
    con.close()
    tasks = [row_to_task(r) for r in rows]
    if args.json:
        out(args, "", {s: [t for t in tasks if t["status"] == s] for s in STATUSES if s != "archived"})
        return
    for s in ["todo", "ready", "doing", "blocked", "done"]:
        col = [t for t in tasks if t["status"] == s]
        print(f"== {s} ({len(col)}) " + "=" * max(0, 50 - len(s)))
        for t in col:
            assignee = f" @{t['assignee']}" if t["assignee"] else ""
            claim = f" (claimed by {t['claimed_by']})" if t["status"] == "doing" else ""
            labels = "".join(" " + colorize_label(lb, colors) for lb in t["labels"])
            print(f"  {t['id']}  P{t['priority']}  {t['title']}{assignee}{claim}{labels}")
        if not col:
            print("  (empty)")


def cmd_show(args):
    con = connect(resolve_db(args))
    t = get_task(con, args.id)
    parents = [r["parent_id"] for r in con.execute("SELECT parent_id FROM links WHERE child_id=?", (args.id,))]
    children = [r["child_id"] for r in con.execute("SELECT child_id FROM links WHERE parent_id=?", (args.id,))]
    events = [
        dict(r) for r in con.execute(
            "SELECT id, ts, actor, action, details FROM events WHERE task_id=? ORDER BY id", (args.id,)
        )
    ]
    con.close()
    t["parents"] = parents
    t["children"] = children
    t["history"] = events
    if args.json:
        out(args, "", t)
        return
    print(f"{t['id']}  [{t['status']}]  P{t['priority']}  {t['title']}")
    if t["assignee"]:
        print(f"  assignee: {t['assignee']}")
    if t["labels"]:
        print(f"  labels:   {', '.join(t['labels'])}")
    if t["status"] == "doing":
        print(f"  claimed:  by {t['claimed_by']} at {t['claimed_at']} (expires {t['claim_expires_at']})")
    if t["result"]:
        print(f"  result:   {t['result']}")
    if t["body"]:
        print(f"  body:\n    " + t["body"].replace("\n", "\n    "))
    if parents:
        print(f"  parents:  {', '.join(parents)}")
    if children:
        print(f"  children: {', '.join(children)}")
    print(f"  created {t['created_at']}  updated {t['updated_at']}")
    if events:
        print("  history:")
        for e in events:
            print(f"    #{e['id']} {e['ts']} {e['actor']} {e['action']} {e['details']}")


def _set_status(args, task_id, status, result=None, result_key="result"):
    con = connect(resolve_db(args))
    actor = resolve_actor(args)
    con.execute("BEGIN IMMEDIATE")
    try:
        t = get_task(con, task_id)
        old = t["status"]
        res = result if result is not None else t["result"]
        con.execute(
            "UPDATE tasks SET status=?, result=?, updated_at=?, claimed_by='', claimed_at='', claim_expires_at=? WHERE id=?",
            (status, res, now_iso(), "", task_id),
        )
        emit(con, actor, status, task_id, prev=old, **({result_key: res} if res else {}))
        if status == "done":
            promote_children(con, actor, task_id)
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    t = get_task(con, task_id)
    con.close()
    return t


def cmd_move(args):
    if args.status not in STATUSES:
        die(f"status must be one of: {', '.join(STATUSES)}", 2)
    t = _set_status(args, args.id, args.status)
    out(args, f"{t['id']} -> {t['status']}", t)


def cmd_complete(args):
    t = _set_status(args, args.id, "done", result=args.summary or "", result_key="summary")
    out(args, f"{t['id']} done", t)


def cmd_block(args):
    t = _set_status(args, args.id, "blocked", result=args.reason or "", result_key="reason")
    out(args, f"{t['id']} blocked", t)


def cmd_unblock(args):
    t = _set_status(args, args.id, "ready")
    out(args, f"{t['id']} -> ready", t)


def cmd_claim(args):
    con = connect(resolve_db(args))
    actor = resolve_actor(args)
    ttl = args.ttl if args.ttl is not None else DEFAULT_CLAIM_TTL
    con.execute("BEGIN IMMEDIATE")
    try:
        if args.any:
            q = "SELECT id FROM tasks WHERE status='ready'"
            params = []
            if args.assignee:
                q += " AND assignee=?"
                params.append(args.assignee)
            q += " ORDER BY priority DESC, created_at ASC LIMIT 1"
            r = con.execute(q, params).fetchone()
            if not r:
                con.execute("ROLLBACK")
                con.close()
                die("no claimable ready task" + (f" for assignee '{args.assignee}'" if args.assignee else ""), 1)
            task_id = r["id"]
        else:
            task_id = args.id
            get_task(con, task_id)
        exp = (datetime.now(timezone.utc) + timedelta(seconds=ttl)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        cur = con.execute(
            "UPDATE tasks SET status='doing', claimed_by=?, claimed_at=?, claim_expires_at=?, updated_at=?"
            " WHERE id=? AND status='ready'",
            (actor, now_iso(), exp, now_iso(), task_id),
        )
        if cur.rowcount == 0:
            con.execute("ROLLBACK")
            con.close()
            die(f"{task_id} is not in 'ready' (already claimed or moved)", 1)
        emit(con, actor, "claimed", task_id, ttl_seconds=ttl, expires=exp)
        con.execute("COMMIT")
    except Exception:
        try:
            con.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    t = get_task(con, task_id)
    con.close()
    out(args, f"claimed {t['id']} by {actor} (expires {t['claim_expires_at']})", t)


def cmd_release(args):
    con = connect(resolve_db(args))
    actor = resolve_actor(args)
    con.execute("BEGIN IMMEDIATE")
    try:
        t = get_task(con, args.id)
        if t["status"] != "doing":
            con.execute("ROLLBACK")
            con.close()
            die(f"{args.id} is not claimed (status={t['status']})", 1)
        if t["claimed_by"] != actor and not args.force:
            con.execute("ROLLBACK")
            con.close()
            die(f"{args.id} is claimed by {t['claimed_by']}, not you ({actor}); use --force", 1)
        con.execute(
            "UPDATE tasks SET status='ready', claimed_by='', claimed_at='', claim_expires_at='', updated_at=? WHERE id=?",
            (now_iso(), args.id),
        )
        emit(con, actor, "released", args.id, prev_claim=t["claimed_by"])
        con.execute("COMMIT")
    except Exception:
        try:
            con.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    t = get_task(con, args.id)
    con.close()
    out(args, f"released {t['id']} -> ready", t)


def cmd_reclaim(args):
    """Release expired claims (or one specific task with --force)."""
    con = connect(resolve_db(args))
    actor = resolve_actor(args)
    con.execute("BEGIN IMMEDIATE")
    try:
        now = now_iso()
        if args.id:
            t = get_task(con, args.id)
            if t["status"] != "doing":
                con.execute("ROLLBACK")
                con.close()
                die(f"{args.id} is not claimed (status={t['status']})", 1)
            if not args.force and t["claim_expires_at"] >= now:
                con.execute("ROLLBACK")
                con.close()
                die(f"{args.id} claim not expired yet (expires {t['claim_expires_at']}); use --force", 1)
            ids = [(args.id, t["claimed_by"])]
        else:
            rows = con.execute(
                "SELECT id, claimed_by FROM tasks WHERE status='doing' AND claim_expires_at < ?", (now,)
            ).fetchall()
            ids = [(r["id"], r["claimed_by"]) for r in rows]
        for tid, owner in ids:
            con.execute(
                "UPDATE tasks SET status='ready', claimed_by='', claimed_at='', claim_expires_at='', updated_at=? WHERE id=?",
                (now_iso(), tid),
            )
            emit(con, actor, "reclaimed", tid, prev_claim=owner, reason="claim expired" if not args.force else "forced")
        con.execute("COMMIT")
    except Exception:
        try:
            con.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    con.close()
    if args.json:
        out(args, "", [{"id": i, "prev_claim": o} for i, o in ids])
    else:
        for i, o in ids:
            print(f"reclaimed {i} (was claimed by {o}) -> ready")
        if not ids:
            print("(no expired claims)")


def cmd_assign(args):
    con = connect(resolve_db(args))
    actor = resolve_actor(args)
    con.execute("BEGIN IMMEDIATE")
    try:
        t = get_task(con, args.id)
        con.execute("UPDATE tasks SET assignee=?, updated_at=? WHERE id=?", (args.assignee, now_iso(), args.id))
        emit(con, actor, "assigned", args.id, assignee=args.assignee, prev=t["assignee"])
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    t = get_task(con, args.id)
    con.close()
    out(args, f"{t['id']} assigned to {args.assignee or '(none)'}", t)


def cmd_edit(args):
    con = connect(resolve_db(args))
    actor = resolve_actor(args)
    con.execute("BEGIN IMMEDIATE")
    try:
        t = get_task(con, args.id)
        title = args.title if args.title is not None else t["title"]
        body = args.body if args.body is not None else t["body"]
        priority = args.priority if args.priority is not None else t["priority"]
        labels = ",".join(args.label) if args.label is not None else ",".join(t["labels"])
        con.execute(
            "UPDATE tasks SET title=?, body=?, priority=?, labels=?, updated_at=? WHERE id=?",
            (title, body, priority, labels, now_iso(), args.id),
        )
        emit(con, actor, "edited", args.id, title=title)
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    t = get_task(con, args.id)
    con.close()
    out(args, f"edited {t['id']}", t)


def cmd_label(args):
    """`swrm label add/rm/rm-all` per card, `swrm label ls/color` board-wide."""
    con = connect(resolve_db(args))
    actor = resolve_actor(args)

    if args.action == "ls":
        counts = {}
        for r in con.execute("SELECT labels FROM tasks WHERE status != 'archived'").fetchall():
            for lb in [x for x in r["labels"].split(",") if x]:
                counts[lb] = counts.get(lb, 0) + 1
        try:
            names = {r["name"]: r["color"] for r in
                     con.execute("SELECT name, color FROM label_colors").fetchall()}
        except sqlite3.OperationalError:
            names = {}
        rows = [{"label": lb, "count": n, "color": names.get(lb, "")}
                for lb, n in sorted(counts.items())]
        con.close()
        if args.json:
            out(args, "", rows)
            return
        if not rows:
            print("(no labels in use)")
            return
        for r in rows:
            print(f"{r['label']:<24} {r['count']:>3} card(s)   {r['color'] or '(no color)'}")
        return

    if args.action == "color":
        # accepts both `swrm label color <name> <color>` and `... --color <color>`
        name, color = args.id, args.label
        if args.color is not None:
            color = args.color
        if not name:
            die("usage: swrm label color <label> [<color>]  (color: "
                + ", ".join(LABEL_COLORS) + "; empty clears)", 2)
        color = color or ""
        if color and color not in LABEL_COLORS:
            die(f"color must be one of: {', '.join(LABEL_COLORS)} (or '' to clear)", 2)
        con.execute("BEGIN IMMEDIATE")
        try:
            con.execute(
                "INSERT INTO label_colors (name, color) VALUES (?,?)"
                " ON CONFLICT(name) DO UPDATE SET color=excluded.color",
                (name, color),
            )
            emit(con, actor, "label-color", None, label=name, color=color)
            con.execute("COMMIT")
        except Exception:
            con.execute("ROLLBACK")
            raise
        con.close()
        out(args, f"label '{name}' color -> {color or '(none)'}",
            {"label": name, "color": color})
        return

    # add / rm / rm-all operate on one card
    con.execute("BEGIN IMMEDIATE")
    try:
        t = get_task(con, args.id)
        cur = list(t["labels"])
        if args.action == "add":
            wanted = [lb for lb in ([args.label] + list(args.more_labels or [])) if lb]
            if not wanted:
                die("no labels given", 2)
            dupes = [lb for lb in wanted if lb in cur]
            if dupes:
                con.execute("ROLLBACK")
                con.close()
                die(f"already on {t['id']}: {', '.join(dupes)}", 1)
            labels = cur + wanted
            emit(con, actor, "labeled", t["id"], labels=list(wanted))
            msg = f"labeled {t['id']} with {', '.join(wanted)}"
        elif args.action == "rm":
            wanted = [lb for lb in ([args.label] + list(args.more_labels or [])) if lb]
            if not wanted:
                die("no labels given", 2)
            missing = [lb for lb in wanted if lb not in cur]
            if missing:
                con.execute("ROLLBACK")
                con.close()
                die(f"not on {t['id']}: {', '.join(missing)}", 1)
            labels = [lb for lb in cur if lb not in wanted]
            emit(con, actor, "unlabeled", t["id"], labels=list(wanted))
            msg = f"removed {', '.join(wanted)} from {t['id']}"
        elif args.action == "rm-all":
            labels = []
            if cur:
                emit(con, actor, "unlabeled", t["id"], labels=list(cur))
            msg = f"cleared {len(cur)} label(s) from {t['id']}"
        else:
            con.execute("ROLLBACK")
            con.close()
            die(f"unknown label action: {args.action}", 2)
        con.execute("UPDATE tasks SET labels=?, updated_at=? WHERE id=?",
                    (",".join(labels), now_iso(), t["id"]))
        con.execute("COMMIT")
    except Exception:
        try:
            con.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    t = get_task(con, args.id)
    con.close()
    out(args, msg, t)


def cmd_link(args):
    con = connect(resolve_db(args))
    actor = resolve_actor(args)
    con.execute("BEGIN IMMEDIATE")
    try:
        get_task(con, args.parent)
        child = get_task(con, args.child)
        if args.parent == args.child:
            con.execute("ROLLBACK")
            con.close()
            die("cannot link a task to itself", 2)
        con.execute("INSERT OR IGNORE INTO links (parent_id, child_id) VALUES (?,?)", (args.parent, args.child))
        emit(con, actor, "linked", args.child, parent=args.parent)
        # A child with unfinished parents must not be runnable.
        if child["status"] in ("ready", "doing") and not all_parents_done(con, args.child):
            con.execute("UPDATE tasks SET status='todo', updated_at=? WHERE id=?", (now_iso(), args.child))
            emit(con, actor, "demoted", args.child, reason=f"parent {args.parent} not done")
        con.execute("COMMIT")
    except Exception:
        try:
            con.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    con.close()
    out(args, f"linked {args.parent} -> {args.child}", {"parent": args.parent, "child": args.child})


def cmd_unlink(args):
    con = connect(resolve_db(args))
    actor = resolve_actor(args)
    con.execute("BEGIN IMMEDIATE")
    try:
        cur = con.execute("DELETE FROM links WHERE parent_id=? AND child_id=?", (args.parent, args.child))
        if cur.rowcount == 0:
            con.execute("ROLLBACK")
            con.close()
            die(f"no link {args.parent} -> {args.child}", 1)
        emit(con, actor, "unlinked", args.child, parent=args.parent)
        recheck_promotion(con, actor, args.child)
        con.execute("COMMIT")
    except Exception:
        try:
            con.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    con.close()
    out(args, f"unlinked {args.parent} -> {args.child}", {"parent": args.parent, "child": args.child})


def cmd_comment(args):
    con = connect(resolve_db(args))
    actor = resolve_actor(args)
    con.execute("BEGIN IMMEDIATE")
    try:
        get_task(con, args.id)
        emit(con, actor, "commented", args.id, text=args.text)
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    con.close()
    out(args, f"comment added to {args.id}", {"task_id": args.id, "text": args.text})


def cmd_rm(args):
    if args.all and args.id:
        die("use either an id/status or --all, not both", 2)
    if not args.all and not args.id:
        die("rm needs a task id, a status name (e.g. 'swrm rm done'), or --all", 2)
    if args.id in STATUSES and args.id == "archived":
        die("archived cards are already hidden from the board; use 'swrm prune' to delete them", 2)

    con = connect(resolve_db(args))
    actor = resolve_actor(args)
    con.execute("BEGIN IMMEDIATE")
    try:
        if args.all:
            rows = con.execute("SELECT * FROM tasks WHERE status != 'archived'").fetchall()
            target = "all"
        elif args.id in STATUSES:
            rows = con.execute("SELECT * FROM tasks WHERE status=?", (args.id,)).fetchall()
            target = args.id
        else:
            rows = [get_task(con, args.id)]
            target = args.id
        ids = []
        for t in rows:
            con.execute("UPDATE tasks SET status='archived', updated_at=? WHERE id=?", (now_iso(), t["id"]))
            emit(con, actor, "archived", t["id"], prev=t["status"])
            ids.append(t["id"])
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    con.close()
    if len(ids) == 1 and target == ids[0]:
        out(args, f"archived {ids[0]}", {"id": ids[0]})
    else:
        out(args, f"archived {len(ids)} cards ({target})", {"archived": ids, "count": len(ids)})


def cmd_prune(args):
    """Permanently delete archived cards, their links, and their events."""
    con = connect(resolve_db(args))
    actor = resolve_actor(args)
    con.execute("BEGIN IMMEDIATE")
    try:
        ids = [r["id"] for r in con.execute("SELECT id FROM tasks WHERE status='archived'").fetchall()]
        if args.dry_run:
            con.execute("ROLLBACK")
        else:
            for tid in ids:
                con.execute("DELETE FROM links WHERE parent_id=? OR child_id=?", (tid, tid))
                con.execute("DELETE FROM events WHERE task_id=?", (tid,))
                con.execute("DELETE FROM tasks WHERE id=?", (tid,))
            emit(con, actor, "pruned", None, count=len(ids), ids=ids)
            con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    con.close()
    verb = "would prune" if args.dry_run else "pruned"
    out(args, f"{verb} {len(ids)} archived cards", {"count": len(ids), "ids": ids, "dry_run": args.dry_run})


def cmd_events(args):
    con = connect(resolve_db(args))
    q = "SELECT id, ts, actor, action, task_id, details FROM events"
    params = []
    if args.task:
        q += " WHERE task_id=?"
        params.append(args.task)
    q += " ORDER BY id DESC LIMIT ?"
    params.append(args.limit)
    rows = [dict(r) for r in con.execute(q, params).fetchall()]
    con.close()
    rows.reverse()
    if args.json:
        out(args, "", rows)
        return
    for e in rows:
        print(f"#{e['id']:<6} {e['ts']}  {e['actor']:<12} {e['action']:<10} {e['task_id'] or '-':<10} {e['details']}")


def cmd_watch(args):
    """Stream the change feed live. Ctrl-C to stop."""
    con = connect(resolve_db(args))
    last = args.since
    if last is None:
        r = con.execute("SELECT COALESCE(MAX(id), 0) AS m FROM events").fetchone()
        last = r["m"]
    label_ids = None
    labels = args.label or []
    if labels:
        conds, params = [], []
        for lb in labels:
            conds.append("(',' || labels || ',') LIKE ?")
            params.append(f"%,{lb},%")
        label_ids = {r["id"] for r in con.execute(
            "SELECT id FROM tasks WHERE status != 'archived' AND " + " AND ".join(conds), params).fetchall()}
    if not args.json:
        flt = f" (filtered: {', '.join(labels)})" if labels else ""
        print(f"watching {board_label(args)} (feed from event #{last + 1}){flt}; Ctrl-C to stop", file=sys.stderr)
    try:
        while True:
            rows = con.execute(
                "SELECT id, ts, actor, action, task_id, details FROM events WHERE id > ? ORDER BY id",
                (last,),
            ).fetchall()
            for r in rows:
                last = r["id"]
                if label_ids is not None and r["task_id"] not in label_ids:
                    continue
                if args.json:
                    print(json.dumps(dict(r), ensure_ascii=False), flush=True)
                else:
                    print(f"#{r['id']:<6} {r['ts']}  {r['actor']:<12} {r['action']:<10} {r['task_id'] or '-':<10} {r['details']}", flush=True)
            time.sleep(args.interval)
    except KeyboardInterrupt:
        pass
    finally:
        con.close()


# ---------------------------------------------------------------- dashboard

STATUS_COLORS = {
    "todo": "\033[33m",    # yellow
    "ready": "\033[32m",   # green
    "doing": "\033[36m",   # cyan
    "blocked": "\033[31m", # red
    "done": "\033[2m",     # dim
}
RESET = "\033[0m"


def _truncate(s, w):
    if w <= 3:
        return s[:w]
    return s if len(s) <= w else s[: w - 3] + "..."


def _fmt_remaining(expires_iso):
    try:
        exp = datetime.fromisoformat(expires_iso.replace("Z", "+00:00"))
        secs = int((exp - datetime.now(timezone.utc)).total_seconds())
    except Exception:
        return "?"
    if secs < 0:
        return "EXPIRED"
    m, s = divmod(secs, 60)
    return f"{m}m{s:02d}s" if m else f"{s}s"


CARD_H = 4  # each board cell is a bordered card: top border, title, meta, bottom border


def _task_card(t, col_w, label_colors=None):
    """Content lines of a card (without the border): human-readable title first,
    then a dim meta line with id/priority/worker/labels."""
    inner = col_w - 2
    meta = f"{t['id']} P{t['priority']}"
    if t["status"] == "doing" and t["claimed_by"]:
        meta += f" [{t['claimed_by']} {_fmt_remaining(t['claim_expires_at'])}]"
    elif t["assignee"]:
        meta += f" @{t['assignee']}"
    # Plain (uncolored) in the curses dash: ANSI codes would corrupt the
    # addnstr() width math there. The plain frame below colorizes labels.
    for lb in t["labels"]:
        meta += " " + (colorize_label(lb, label_colors) if label_colors is not None else f"#{lb}")
    return [_truncate(t["title"], inner), _truncate(meta, inner)]


def _board_columns(width):
    cols = ["todo", "ready", "doing", "blocked"]
    if width >= 100:
        cols.append("done")
    n = len(cols)
    col_w = max(16, (width - (n - 1)) // n)
    return cols, col_w


def _column_tasks(tasks, cols):
    col_tasks = {}
    for s in cols:
        ts = [t for t in tasks if t["status"] == s]
        if s == "done":
            ts = sorted(ts, key=lambda t: t["updated_at"], reverse=True)
        col_tasks[s] = ts
    return col_tasks


def render_frame(tasks, events, title, feed_lines, label_colors=None):
    width, height = shutil.get_terminal_size((100, 30))
    width = max(60, width)
    no_color = bool(os.environ.get("NO_COLOR"))
    C = STATUS_COLORS if not no_color else {k: "" for k in STATUS_COLORS}
    R = "" if no_color else RESET

    counts = {s: sum(1 for t in tasks if t["status"] == s) for s in STATUSES}

    lines = []
    lines.append(_truncate(f" KANBAN {title}   {now_iso()}", width))
    counts_str = "  ".join(f"{C[s]}{s}:{counts.get(s, 0)}{R}" for s in ["todo", "ready", "doing", "blocked", "done"])
    lines.append(counts_str)
    lines.append("-" * width)

    cols, col_w = _board_columns(width)
    col_tasks = _column_tasks(tasks, cols)

    # 7 chrome lines (title, counts, dash, header, dash, dash, FEED label) must
    # fit inside the terminal together with the cards and the feed, otherwise
    # the frame overflows and the top lines (incl. column headers) scroll off.
    slots = max(1, (height - 7 - len(events)) // CARD_H)
    header_cells = [C[s] + _truncate(f"{s.upper()} ({counts.get(s, 0)})", col_w).ljust(col_w) + R for s in cols]
    lines.append(" ".join(header_cells))
    lines.append(" ".join("-" * col_w for _ in cols))
    dim = "\033[2m" if not no_color else ""
    for i in range(slots):
        for li in range(CARD_H):
            cells = []
            for s in cols:
                ts = col_tasks[s]
                if i < len(ts):
                    card = _task_card(ts[i], col_w, label_colors)
                    if li == 0:
                        cells.append(C[s] + "┌" + "─" * (col_w - 2) + "┐" + R)
                    elif li == CARD_H - 1:
                        cells.append(C[s] + "└" + "─" * (col_w - 2) + "┘" + R)
                    else:
                        txt = "│" + card[li - 1].ljust(col_w - 2) + "│"
                        cells.append(dim + txt + R if li == CARD_H - 2 else txt)
                else:
                    cells.append(" " * col_w)
            lines.append(" ".join(cells).rstrip())

    lines.append("-" * width)
    lines.append(" FEED (latest events)")
    for e in events:
        ts = e["ts"][11:19] if len(e["ts"]) >= 19 else e["ts"]
        line = f"#{e['id']} {ts} {e['actor']} {e['action']} {e['task_id'] or '-'} {e['details']}"
        lines.append(_truncate(line, width))
    return "\n".join(lines)


def _wrap_lines(text, width):
    import textwrap
    out = []
    for para in text.split("\n"):
        out.extend(textwrap.wrap(para, width) or [""])
    return out


def _modal_lines(t, det):
    lines = [f"{t['id']}  [{t['status']}]  P{t['priority']}  {t['title']}", ""]
    if t.get("assignee"):
        lines.append(f"assignee:  {t['assignee']}")
    if t.get("labels"):
        lines.append(f"labels:    {', '.join(t['labels'])}")
    if t["status"] == "doing" and t.get("claimed_by"):
        lines.append(f"claimed:   by {t['claimed_by']} at {t['claimed_at']} "
                     f"(expires {t['claim_expires_at']}, {_fmt_remaining(t['claim_expires_at'])} left)")
    if t.get("result"):
        lines.append(f"result:    {t['result']}")
    lines.append(f"created:   {t['created_at']}")
    lines.append(f"updated:   {t['updated_at']}")
    if det:
        if det.get("parents"):
            lines.append(f"parents:   {', '.join(det['parents'])}")
        if det.get("children"):
            lines.append(f"children:  {', '.join(det['children'])}")
    if t.get("body"):
        lines.append("")
        lines.append("body:")
        lines.extend("  " + l for l in _wrap_lines(t["body"], 64))
    if det and det.get("history"):
        lines.append("")
        lines.append("history:")
        for e in det["history"]:
            ts = e["ts"][11:19] if len(e["ts"]) >= 19 else e["ts"]
            lines.append(f"  #{e['id']} {ts} {e['actor']} {e['action']} {e['details']}")
    return lines


def _box(win, y, x, h, w, attr=0):
    """Draw a bordered box on a curses window using ACS line chars."""
    import curses
    win.addch(y, x, curses.ACS_ULCORNER, attr)
    win.addch(y, x + w - 1, curses.ACS_URCORNER, attr)
    win.addch(y + h - 1, x, curses.ACS_LLCORNER, attr)
    win.addch(y + h - 1, x + w - 1, curses.ACS_LRCORNER, attr)
    for k in range(1, w - 1):
        win.addch(y, x + k, curses.ACS_HLINE, attr)
        win.addch(y + h - 1, x + k, curses.ACS_HLINE, attr)
    for k in range(1, h - 1):
        win.addch(y + k, x, curses.ACS_VLINE, attr)
        win.addch(y + k, x + w - 1, curses.ACS_VLINE, attr)


def _draw_modal(stdscr, t, det, attrs, off):
    """Draw the centered detail popup directly on stdscr (no subwindow — a
    subwindow's refresh makes curses.getmouse() fail with ERR). The main loop
    redraws the whole board each frame anyway. Returns (scroll offset, rect)."""
    import curses
    h, w = stdscr.getmaxyx()
    content = _modal_lines(t, det)
    mw = min(76, max(44, w - 4))
    mh = max(8, min(h - 2, len(content) + 4))
    win_y, win_x = (h - mh) // 2, (w - mw) // 2
    maxvis = mh - 3
    off = min(off, max(0, len(content) - maxvis))
    _box(stdscr, win_y, win_x, mh, mw, attrs.get(t["status"], 0))
    stdscr.addnstr(win_y, win_x + 2, f" {t['id']} ", mw - 4, attrs.get(t["status"], 0) | curses.A_BOLD)
    for i in range(maxvis):
        if off + i < len(content):
            stdscr.addnstr(win_y + 1 + i, win_x + 2, content[off + i][: mw - 4], mw - 4)
    if len(content) > maxvis:
        stdscr.addnstr(win_y + mh - 1, win_x + 2,
                       f" {off + 1}-{min(off + maxvis, len(content))}/{len(content)}  up/down scroll, q close ", mw - 4, curses.A_DIM)
    return off, (win_x, win_y, mw, mh)


def _copy_to_clipboard(text):
    """Best-effort copy of text to the system clipboard. Returns True on success."""
    if sys.platform == "darwin":
        candidates = [["pbcopy"]]
    elif os.name == "nt":
        candidates = [["clip"]]
    else:
        candidates = [["wl-copy"], ["xclip", "-selection", "clipboard"],
                      ["xsel", "--clipboard", "--input"]]
    for cmd in candidates:
        if shutil.which(cmd[0]):
            try:
                subprocess.run(cmd, input=text.encode(), check=True, timeout=5)
                return True
            except Exception:
                continue
    return False


def _curses_dash(snap, title, args, detail=None):
    """Full-screen dashboard TUI: column headers and feed stay pinned. Move the
    cursor with arrows or hjkl, open a card's detail modal with Enter or a mouse
    click, Ctrl-C or c copies the selected card's task id to the clipboard,
    q quits. Falls back to the plain frame loop if curses is unavailable."""
    os.environ.setdefault("ESCDELAY", "25")  # snappy arrow-key parsing
    import curses

    def main(stdscr):
        curses.curs_set(0)
        curses.raw()  # disable ISIG so Ctrl-C reaches getch() as 3 instead of SIGINT
        curses.mousemask(curses.ALL_MOUSE_EVENTS)
        stdscr.timeout(max(100, int(args.interval * 1000)))
        if not os.environ.get("NO_COLOR") and curses.has_colors():
            curses.start_color()
            curses.use_default_colors()
            color_map = {"todo": curses.COLOR_YELLOW, "ready": curses.COLOR_GREEN,
                         "doing": curses.COLOR_CYAN, "blocked": curses.COLOR_RED}
            attrs = {"done": curses.A_DIM}
            for i, (s, c) in enumerate(color_map.items(), start=1):
                curses.init_pair(i, c, -1)
                attrs[s] = curses.color_pair(i)
        else:
            attrs = {s: 0 for s in STATUS_COLORS}

        sel_col = 0
        sel_row = 0
        offset = 0
        modal = None   # {"t": task, "det": detail-dict} while a card popup is open
        moff = 0       # popup scroll offset
        mrect = None   # popup rect (x, y, w, h)
        flash_msg = None    # transient footer confirmation (e.g. "copied t_...")
        flash_until = 0.0   # time.time() until which flash_msg stays visible
        while True:
            tasks, events = snap()
            if flash_msg and time.time() >= flash_until:
                flash_msg = None
            h, w = stdscr.getmaxyx()
            w = max(60, w)
            feed_n = min(args.feed, max(0, h - 12))
            top = 5                                   # title, counts, dash, header, dash
            bot = h - 2 - feed_n                      # dash, FEED label, feed lines
            slots = max(1, (bot - top) // CARD_H)     # visible mini-cards per column

            counts = {s: sum(1 for t in tasks if t["status"] == s) for s in STATUSES}
            cols, col_w = _board_columns(w)
            col_tasks = _column_tasks(tasks, cols)

            max_len = max((len(ts) for ts in col_tasks.values()), default=0)
            sel_col = min(sel_col, len(cols) - 1)
            sel_row = min(sel_row, max(0, max_len - 1))
            if sel_row < offset:
                offset = sel_row
            if sel_row >= offset + slots:
                offset = sel_row - slots + 1

            def pick(mx, my):
                """Map a screen click to a card, or None."""
                if top <= my < bot:
                    ci = min(len(cols) - 1, mx // (col_w + 1))
                    r = offset + (my - top) // CARD_H
                    ts = col_tasks[cols[ci]]
                    if r < len(ts):
                        return ts[r]
                return None

            def open_modal(t):
                nonlocal modal, moff
                modal = {"t": t, "det": detail(t["id"]) if detail else None}
                moff = 0

            def close_modal():
                nonlocal modal
                modal = None

            stdscr.erase()
            stdscr.addnstr(0, 0, _truncate(f" KANBAN {title}   {now_iso()}", w), w - 1)
            x = 1
            for s in ["todo", "ready", "doing", "blocked", "done"]:
                txt = f"{s}:{counts.get(s, 0)}  "
                stdscr.addnstr(1, x, txt, w - 1 - x, attrs.get(s, 0))
                x += len(txt)
            stdscr.addnstr(2, 0, "-" * (w - 1), w - 1)
            x = 0
            for s in cols:
                stdscr.addnstr(3, x, _truncate(f"{s.upper()} ({counts.get(s, 0)})", col_w), col_w, attrs.get(s, 0))
                x += col_w + 1
            x = 0
            for _ in cols:
                stdscr.addnstr(4, x, "-" * col_w, col_w)
                x += col_w + 1
            for i in range(slots):
                for li in range(CARD_H):
                    x = 0
                    for ci, s in enumerate(cols):
                        ts = col_tasks[s]
                        j = offset + i
                        y = top + i * CARD_H + li
                        sel = ci == sel_col and j == sel_row and j < len(ts)
                        if j < len(ts):
                            card = _task_card(ts[j], col_w)
                            if sel:
                                attr = curses.A_REVERSE
                            elif li in (0, CARD_H - 1):
                                attr = attrs.get(s, 0)
                            elif li == CARD_H - 2:
                                attr = curses.A_DIM
                            else:
                                attr = 0
                            if li == 0:
                                stdscr.addch(y, x, curses.ACS_ULCORNER, attr)
                                for k in range(1, col_w - 1):
                                    stdscr.addch(y, x + k, curses.ACS_HLINE, attr)
                                stdscr.addch(y, x + col_w - 1, curses.ACS_URCORNER, attr)
                            elif li == CARD_H - 1:
                                stdscr.addch(y, x, curses.ACS_LLCORNER, attr)
                                for k in range(1, col_w - 1):
                                    stdscr.addch(y, x + k, curses.ACS_HLINE, attr)
                                stdscr.addch(y, x + col_w - 1, curses.ACS_LRCORNER, attr)
                            else:
                                stdscr.addch(y, x, curses.ACS_VLINE, attr)
                                # ljust so the padding cells get the attr too — otherwise
                                # a selected card shows a black hole where there's no text
                                stdscr.addnstr(y, x + 1, card[li - 1].ljust(col_w - 2), col_w - 2, attr)
                                stdscr.addch(y, x + col_w - 1, curses.ACS_VLINE, attr)
                        x += col_w + 1
            stdscr.addnstr(bot, 0, "-" * (w - 1), w - 1)
            if flash_msg:
                footer = f" {flash_msg}   [arrows/hjkl: move · enter/click: details · c/ctrl-c: copy id · q: quit]"
                stdscr.addnstr(bot + 1, 0, _truncate(footer, w - 1), w - 1, curses.A_BOLD)
            else:
                footer = " FEED (latest events)   [enter/click: card details · click another card: switch · arrows/hjkl: move · c/ctrl-c: copy id · q: quit]"
                stdscr.addnstr(bot + 1, 0, _truncate(footer, w - 1), w - 1)
            for i, e in enumerate(events[:feed_n]):
                ts = e["ts"][11:19] if len(e["ts"]) >= 19 else e["ts"]
                line = f"#{e['id']} {ts} {e['actor']} {e['action']} {e['task_id'] or '-'} {e['details']}"
                stdscr.addnstr(bot + 2 + i, 0, _truncate(line, w - 1), w - 1)
            if modal is not None:
                moff, mrect = _draw_modal(stdscr, modal["t"], modal["det"], attrs, moff)
            stdscr.refresh()

            ch = stdscr.getch()
            if modal is not None:
                # popup open: q/Esc/Enter closes, up/down scroll it, a click
                # outside it closes it — or switches to the clicked card
                if ch in (ord("q"), 27, 10, 13, curses.KEY_ENTER):
                    close_modal()
                elif ch in (3, ord("c")):  # Ctrl-C / c: copy the open card's id
                    tid = modal["t"]["id"]
                    flash_msg = (f"copied {tid} to clipboard" if _copy_to_clipboard(tid)
                                 else "no clipboard tool found (pbcopy/xclip/xsel/wl-copy)")
                    flash_until = time.time() + 3
                elif ch in (curses.KEY_UP, ord("k")):
                    moff = max(0, moff - 1)
                elif ch in (curses.KEY_DOWN, ord("j")):
                    moff += 1
                elif ch == curses.KEY_MOUSE and mrect:
                    try:
                        _, mx, my, _, bstate = curses.getmouse()
                    except curses.error:
                        continue
                    if bstate & (curses.BUTTON1_CLICKED | curses.BUTTON1_PRESSED):
                        wx, wy, ww, wh = mrect
                        if wx <= mx < wx + ww and wy <= my < wy + wh:
                            pass  # click inside the popup: ignore
                        else:
                            t = pick(mx, my)
                            if t is not None:
                                sel_col = min(len(cols) - 1, mx // (col_w + 1))
                                sel_row = offset + (my - top) // CARD_H
                                open_modal(t)   # switch the popup to the clicked card
                            else:
                                close_modal()    # clicked outside any card: close
                elif ch == curses.KEY_RESIZE:
                    pass
                continue
            if ch == ord("q"):  # q quits
                break
            if ch in (3, ord("c")):  # Ctrl-C / c: copy the selected card's task id
                ts = col_tasks[cols[sel_col]]
                if sel_row < len(ts):
                    tid = ts[sel_row]["id"]
                    flash_msg = (f"copied {tid} to clipboard" if _copy_to_clipboard(tid)
                                 else "no clipboard tool found (pbcopy/xclip/xsel/wl-copy)")
                    flash_until = time.time() + 3
            elif ch in (curses.KEY_UP, ord("k")):
                sel_row = max(0, sel_row - 1)
            elif ch in (curses.KEY_DOWN, ord("j")):
                sel_row += 1
            elif ch in (curses.KEY_LEFT, ord("h")):
                sel_col = max(0, sel_col - 1)
            elif ch in (curses.KEY_RIGHT, ord("l")):
                sel_col = min(len(cols) - 1, sel_col + 1)
            elif ch in (10, 13, curses.KEY_ENTER):
                ts = col_tasks[cols[sel_col]]
                if sel_row < len(ts):
                    open_modal(ts[sel_row])
            elif ch == curses.KEY_MOUSE:
                try:
                    _, mx, my, _, bstate = curses.getmouse()
                except curses.error:
                    continue
                if bstate & (curses.BUTTON1_CLICKED | curses.BUTTON1_PRESSED):
                    t = pick(mx, my)
                    if t is not None:
                        sel_col = min(len(cols) - 1, mx // (col_w + 1))
                        sel_row = offset + (my - top) // CARD_H
                        open_modal(t)
            elif ch == curses.KEY_RESIZE:
                pass  # redrawn on next loop iteration

    curses.wrapper(main)


def cmd_dash(args):
    path = resolve_db(args)
    title = board_label(args)
    maybe_show_welcome(args, interactive_only=True)
    con = connect(path)
    labels = args.label or []

    def snap():
        tasks = [row_to_task(r) for r in con.execute(
            "SELECT * FROM tasks WHERE status != 'archived' ORDER BY priority DESC, created_at ASC"
        ).fetchall()]
        for lb in labels:
            tasks = [t for t in tasks if lb in t["labels"]]
        events = [dict(r) for r in con.execute(
            "SELECT id, ts, actor, action, task_id, details FROM events ORDER BY id DESC LIMIT ?",
            (args.feed,),
        ).fetchall()]
        events.reverse()
        return tasks, events

    def colors():
        return get_label_colors(con)

    def detail(tid):
        r = con.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
        if not r:
            return None
        t = dict(row_to_task(r))
        t["parents"] = [x["parent_id"] for x in con.execute("SELECT parent_id FROM links WHERE child_id=?", (tid,))]
        t["children"] = [x["child_id"] for x in con.execute("SELECT child_id FROM links WHERE parent_id=?", (tid,))]
        t["history"] = [dict(x) for x in con.execute(
            "SELECT id, ts, actor, action, details FROM events WHERE task_id=? ORDER BY id", (tid,))]
        return t

    is_tty = sys.stdout.isatty()
    follow = args.follow or (is_tty and not args.once)
    if not follow:
        tasks, events = snap()
        print(render_frame(tasks, events, title, args.feed, colors()))
        con.close()
        return
    if is_tty:
        try:
            _curses_dash(snap, path, args, detail)
        except Exception:
            pass  # curses unavailable/broken — fall back to the plain frame loop
        else:
            con.close()
            return
    out = sys.stdout
    if is_tty:
        out.write("\033[?1049h\033[?25l")  # alternate screen, hide cursor
        out.flush()
    try:
        while True:
            tasks, events = snap()
            frame = render_frame(tasks, events, title, args.feed, colors())
            if is_tty:
                out.write("\033[H\033[2J" + frame + "\n")
            else:
                out.write(f"\n---------- frame {now_iso()} ----------\n" + frame + "\n")
            out.flush()
            time.sleep(args.interval)
    except KeyboardInterrupt:
        pass
    finally:
        if is_tty:
            out.write("\033[?25h\033[?1049l\n")
            out.flush()
        con.close()


# ---------------------------------------------------------------- leader-follower (HTTP)
#
# Leader:  swrm serve --host 0.0.0.0 --port 8765     (owns the SQLite db)
# Follower: export KANBAN_URL=http://leader:8765       (CLI talks HTTP instead of SQLite)
#
# The server runs the exact same command functions in-process, so all atomicity
# guarantees hold on the leader. Followers are thin clients; watch/dash long-poll
# GET /events?since=N.

def _cmd_namespace(name):
    """Build the argparse namespace (with func) for a subcommand without parsing argv."""
    p = build_parser()
    choices = p._subparsers._group_actions[0].choices
    sp = choices.get(name)
    if sp is None:
        return None
    ns = argparse.Namespace(cmd=name)
    for k, v in sp._defaults.items():
        setattr(ns, k, v)
    return ns


def run_cmd_on_server(name, payload, db_path):
    if name in ("watch", "dash", "dashboard", "live", "serve"):
        return 2, "", f"'{name}' is client-side only; use GET /events or GET /snapshot"
    ns = _cmd_namespace(name)
    if ns is None:
        return 2, "", f"unknown command: {name}"
    for k, v in payload.items():
        if k in ("func", "cmd", "url"):
            continue
        setattr(ns, k, v)
    ns.db = db_path  # the leader owns the database; ignore any client --db
    buf, err = io.StringIO(), io.StringIO()
    old_out, old_err = sys.stdout, sys.stderr
    sys.stdout, sys.stderr = buf, err
    code = 0
    try:
        ns.func(ns)
    except SystemExit as e:
        code = e.code if isinstance(e.code, int) else 1
    finally:
        sys.stdout, sys.stderr = old_out, old_err
    return code, buf.getvalue(), err.getvalue()


def _events_since(db_path, since, timeout, max_only=0):
    if max_only:
        con = connect(db_path, create=False)
        rows = [dict(r) for r in con.execute(
            "SELECT id, ts, actor, action, task_id, details FROM events ORDER BY id DESC LIMIT ?",
            (max_only,),
        )]
        con.close()
        rows.reverse()
        return rows
    deadline = time.time() + timeout
    while True:
        con = connect(db_path, create=False)
        rows = [dict(r) for r in con.execute(
            "SELECT id, ts, actor, action, task_id, details FROM events WHERE id > ? ORDER BY id",
            (since,),
        )]
        con.close()
        if rows or time.time() >= deadline:
            return rows
        time.sleep(0.2)


def _snapshot(db_path, feed_lines):
    con = connect(db_path, create=False)
    tasks = [row_to_task(r) for r in con.execute(
        "SELECT * FROM tasks WHERE status != 'archived' ORDER BY priority DESC, created_at ASC"
    ).fetchall()]
    events = [dict(r) for r in con.execute(
        "SELECT id, ts, actor, action, task_id, details FROM events ORDER BY id DESC LIMIT ?",
        (feed_lines,),
    ).fetchall()]
    label_colors = get_label_colors(con)
    con.close()
    events.reverse()
    return {"tasks": tasks, "events": events, "labels": label_colors, "db": db_path, "now": now_iso()}


class KanbanHandler(BaseHTTPRequestHandler):
    db_path = None
    passkey = None  # when set, every request must carry X-Swrm-Passkey

    def log_message(self, *a):
        pass

    def _send_json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self):
        if not KanbanHandler.passkey:
            return True
        return self.headers.get("X-Swrm-Passkey") == KanbanHandler.passkey

    def do_GET(self):
        if not self._authorized():
            self._send_json({"error": "unauthorized: bad or missing passkey"}, 401)
            return
        u = urllib.parse.urlparse(self.path)
        q = urllib.parse.parse_qs(u.query)
        if u.path == "/health":
            self._send_json({"ok": True, "db": self.db_path})
        elif u.path == "/events":
            since = int(q.get("since", ["0"])[0])
            timeout = min(float(q.get("timeout", ["25"])[0]), 60.0)
            max_only = int(q.get("max", ["0"])[0])
            self._send_json({"events": _events_since(self.db_path, since, timeout, max_only)})
        elif u.path == "/snapshot":
            feed = int(q.get("feed", ["8"])[0])
            self._send_json(_snapshot(self.db_path, feed))
        else:
            self._send_json({"error": "not found"}, 404)

    def do_POST(self):
        if not self._authorized():
            self._send_json({"error": "unauthorized: bad or missing passkey"}, 401)
            return
        if self.path.startswith("/cmd/"):
            name = urllib.parse.unquote(self.path[len("/cmd/"):])
            length = int(self.headers.get("Content-Length", 0))
            try:
                payload = json.loads(self.rfile.read(length) or b"{}")
            except json.JSONDecodeError:
                self._send_json({"code": 2, "stdout": "", "stderr": "bad json body"}, 400)
                return
            try:
                code, out, err = run_cmd_on_server(name, payload, self.db_path)
            except Exception as e:
                import traceback
                code, out, err = 1, "", traceback.format_exc()
            self._send_json({"code": code, "stdout": out, "stderr": err})
        else:
            self._send_json({"error": "not found"}, 404)


def cmd_serve(args):
    path = resolve_db(args)
    connect(path)  # ensure schema exists
    KanbanHandler.db_path = path
    KanbanHandler.passkey = args.passkey or os.environ.get("KANBAN_PASSKEY") or None
    srv = ThreadingHTTPServer((args.host, args.port), KanbanHandler)
    board = f" (board '{args.board}')" if getattr(args, "board", None) else ""
    print(f"swarmboard leader serving {path}{board}")
    print(f"  http://{args.host}:{args.port}  (Ctrl-C to stop)")
    print(f"  passkey: {'set' if KanbanHandler.passkey else 'NOT set (open API, trusted networks only)'}")
    print(f"followers: export KANBAN_URL=http://<this-host>:{args.port}" +
          (" KANBAN_PASSKEY=<same-secret>" if KanbanHandler.passkey else ""))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


# ---------------------------------------------------------------- remote client

def _passkey(args):
    return getattr(args, "passkey", None) or os.environ.get("KANBAN_PASSKEY")


def _remote_get(url, path, passkey=None, timeout=70):
    headers = {"X-Swrm-Passkey": passkey} if passkey else {}
    req = urllib.request.Request(url.rstrip("/") + path, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def remote_post(url, args):
    payload = {k: v for k, v in vars(args).items() if k != "func"}
    headers = {"Content-Type": "application/json"}
    pk = _passkey(args)
    if pk:
        headers["X-Swrm-Passkey"] = pk
    req = urllib.request.Request(
        url.rstrip("/") + "/cmd/" + urllib.parse.quote(args.cmd),
        data=json.dumps(payload).encode(),
        headers=headers,
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            res = json.loads(r.read())
    except urllib.error.HTTPError as e:
        if e.code == 401:
            die("unauthorized: leader requires a passkey (set --passkey or $KANBAN_PASSKEY)", 1)
        raise
    if res.get("stdout"):
        sys.stdout.write(res["stdout"])
    if res.get("stderr"):
        sys.stderr.write(res["stderr"])
    sys.exit(res.get("code", 0))


def _print_event(e, as_json):
    if as_json:
        print(json.dumps(e, ensure_ascii=False), flush=True)
    else:
        print(f"#{e['id']:<6} {e['ts']}  {e['actor']:<12} {e['action']:<10} {e['task_id'] or '-':<10} {e['details']}", flush=True)


def remote_watch(args, url):
    since = args.since
    if since is None:
        latest = _remote_get(url, "/events?since=0&max=1&timeout=0", _passkey(args))["events"]
        since = latest[-1]["id"] if latest else 0
    if not args.json:
        print(f"watching {url} (feed from event #{since + 1}); Ctrl-C to stop", file=sys.stderr)
    try:
        while True:
            evs = _remote_get(url, f"/events?since={since}&timeout=25", _passkey(args))["events"]
            for e in evs:
                since = e["id"]
                _print_event(e, args.json)
            time.sleep(args.interval)
    except KeyboardInterrupt:
        pass


def remote_dash(args, url):
    is_tty = sys.stdout.isatty()
    follow = args.follow or (is_tty and not args.once)

    def snap():
        s = _remote_get(url, f"/snapshot?feed={args.feed}", _passkey(args))
        snap.labels = s.get("labels") or {}
        return s["tasks"], s["events"]

    def colors():
        return getattr(snap, "labels", {})

    def detail(tid):
        headers = {"Content-Type": "application/json"}
        pk = _passkey(args)
        if pk:
            headers["X-Swrm-Passkey"] = pk
        req = urllib.request.Request(
            url.rstrip("/") + "/cmd/show",
            data=json.dumps({"id": tid, "json": True}).encode(),
            headers=headers,
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                res = json.loads(r.read())
            return json.loads(res["stdout"]) if res.get("stdout") else None
        except Exception:
            return None

    if not follow:
        tasks, events = snap()
        print(render_frame(tasks, events, url, args.feed, colors()))
        return
    if is_tty:
        try:
            _curses_dash(snap, url, args, detail)
        except Exception:
            pass  # curses unavailable/broken — fall back to the plain frame loop
        else:
            return
    out = sys.stdout
    if is_tty:
        out.write("\033[?1049h\033[?25l")
        out.flush()
    try:
        while True:
            tasks, events = snap()
            frame = render_frame(tasks, events, url, args.feed, colors())
            if is_tty:
                out.write("\033[H\033[2J" + frame + "\n")
            else:
                out.write(f"\n---------- frame {now_iso()} ----------\n" + frame + "\n")
            out.flush()
            time.sleep(args.interval)
    except KeyboardInterrupt:
        pass
    finally:
        if is_tty:
            out.write("\033[?25h\033[?1049l\n")
            out.flush()


# ---------------------------------------------------------------- parser

def build_parser():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--db", help="path to board database (default: $KANBAN_DB or ./.kanban/kanban.db)")
    common.add_argument("-b", "--board", help="board name from the registry (~/.swarmboard/boards.json); see `swrm boards`")
    common.add_argument("--actor", help="actor name recorded in the feed (default: $KANBAN_ACTOR or $USER)")
    common.add_argument("--json", action="store_true", help="machine-readable JSON output")
    common.add_argument("--url", help="leader URL (default: $KANBAN_URL); when set, commands run remotely over HTTP")
    common.add_argument("--passkey", help="shared secret for leader-follower mode (default: $KANBAN_PASSKEY); sent as X-Swrm-Passkey header")

    p = argparse.ArgumentParser(
        prog="swrm",
        description="CLI-first kanban board for multiple agents, with a live change feed.",
    )
    p.add_argument("--version", action="version", version=f"swrm {__version__}",
                   help="print the swrm version and exit")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", parents=[common], help="create the board database").set_defaults(func=cmd_init)
    sub.add_parser("help", parents=[common],
                   help="quick-start guide and where to go next").set_defaults(func=cmd_help)

    bo = sub.add_parser("boards", parents=[common],
                        help="list registered boards, or add/rename/rm entries")
    bo.add_argument("action", nargs="?", choices=["add", "rename", "rm", "ls", "list"],
                    help="omit (or 'ls') to list all registered boards")
    bo.add_argument("name", nargs="?", help="board name")
    bo.add_argument("path_or_new", nargs="?", help="board db path (add), or new name (rename)")
    bo.set_defaults(func=cmd_boards)

    swp = sub.add_parser("switch", parents=[common], help="make a registered board the active one")
    swp.add_argument("name", help="board name from the registry")
    swp.set_defaults(func=cmd_switch)

    c = sub.add_parser("connector", help="configure and sync external connectors (Linear first)")
    csub = c.add_subparsers(dest="connector_cmd", metavar="<action>", required=True)
    cp = csub.add_parser("ls", parents=[common], help="list configured connectors")
    cp.set_defaults(func=cmd_connector, connector_cmd="ls")
    cp = csub.add_parser("add", parents=[common], help="add a connector")
    cp.add_argument("type", choices=CONNECTOR_TYPES, help="connector type")
    cp.add_argument("name", nargs="?", help="connector name (defaults to the type)")
    cp.add_argument("--key", action="append", default=[], metavar="K=V",
                   help="config key, repeatable: team, project, pull_new, api_base")
    cp.add_argument("--map", action="append", default=[], metavar="BOARD=EXTERNAL",
                   help="board status -> external status name, repeatable")
    cp.set_defaults(func=cmd_connector, connector_cmd="add")
    cp = csub.add_parser("rm", parents=[common], help="remove a connector and its sync state")
    cp.add_argument("name", help="connector name")
    cp.set_defaults(func=cmd_connector, connector_cmd="rm")
    cp = csub.add_parser("auth", parents=[common],
                        help="store an API token (in connectors.secrets.json, never in the board db)")
    cp.add_argument("name", help="connector name")
    cp.add_argument("--token", help="the API token (omit to read from --token-file)")
    cp.add_argument("--token-file", help="read the token from this file")
    cp.set_defaults(func=cmd_connector, connector_cmd="auth")
    cp = csub.add_parser("sync", parents=[common],
                        help="run one sync cycle: push board events, then pull external changes")
    cp.add_argument("name", nargs="?", help="connector name (default: all unpaused connectors)")
    cp.add_argument("--full", action="store_true",
                   help="ignore cursors and resync everything (idempotent)")
    cp.set_defaults(func=cmd_connector, connector_cmd="sync")
    cp = csub.add_parser("pause", parents=[common], help="pause a connector")
    cp.add_argument("name", help="connector name")
    cp.set_defaults(func=cmd_connector, connector_cmd="pause")
    cp = csub.add_parser("resume", parents=[common], help="resume a paused connector")
    cp.add_argument("name", help="connector name")
    cp.set_defaults(func=cmd_connector, connector_cmd="resume")
    cp = csub.add_parser("status", parents=[common],
                        help="show cursors, last sync and errors")
    cp.add_argument("name", nargs="?", help="connector name (default: all)")
    cp.set_defaults(func=cmd_connector, connector_cmd="status")

    a = sub.add_parser("add", parents=[common], help="create a task")
    a.add_argument("title")
    a.add_argument("--body", default="")
    a.add_argument("--assignee", default="")
    a.add_argument("--priority", type=int, default=0)
    a.add_argument("--label", action="append", help="repeatable")
    a.add_argument("--parent", action="append", help="parent task id; repeatable. Child starts in 'todo' until all parents are done")
    a.add_argument("--status", choices=STATUSES, help="override initial status")
    a.set_defaults(func=cmd_add)

    l = sub.add_parser("ls", parents=[common], help="list tasks")
    l.add_argument("--status", choices=STATUSES)
    l.add_argument("--assignee")
    l.add_argument("--label", action="append", help="label filter; repeatable (AND)")
    l.set_defaults(func=cmd_ls)

    b = sub.add_parser("board", parents=[common], help="column view of the board")
    b.add_argument("--status", choices=STATUSES)
    b.add_argument("--assignee")
    b.add_argument("--label", action="append", help="label filter; repeatable (AND)")
    b.set_defaults(func=cmd_board)

    s = sub.add_parser("show", parents=[common], help="task detail + history")
    s.add_argument("id")
    s.set_defaults(func=cmd_show)

    m = sub.add_parser("move", parents=[common], help="set status directly")
    m.add_argument("id")
    m.add_argument("status", choices=STATUSES)
    m.set_defaults(func=cmd_move)

    c = sub.add_parser("claim", parents=[common], help="claim a ready task (atomic)")
    c.add_argument("id", nargs="?", help="task id; omit with --any to claim best ready task")
    c.add_argument("--any", action="store_true", help="claim highest-priority ready task")
    c.add_argument("--assignee", help="with --any: only tasks assigned to this agent")
    c.add_argument("--ttl", type=int, help=f"claim TTL in seconds (default {DEFAULT_CLAIM_TTL})")
    c.set_defaults(func=cmd_claim)

    r = sub.add_parser("release", parents=[common], help="release your claim back to ready")
    r.add_argument("id")
    r.add_argument("--force", action="store_true", help="release someone else's claim")
    r.set_defaults(func=cmd_release)

    rc = sub.add_parser("reclaim", parents=[common], help="release expired claims back to ready")
    rc.add_argument("id", nargs="?", help="specific task to reclaim")
    rc.add_argument("--force", action="store_true", help="reclaim even if not expired")
    rc.set_defaults(func=cmd_reclaim)

    cp = sub.add_parser("complete", parents=[common], help="mark done; promotes children whose parents are all done")
    cp.add_argument("id")
    cp.add_argument("--summary", default="")
    cp.set_defaults(func=cmd_complete)

    b = sub.add_parser("block", parents=[common], help="mark blocked with a reason")
    b.add_argument("id")
    b.add_argument("--reason", default="")
    b.set_defaults(func=cmd_block)

    u = sub.add_parser("unblock", parents=[common], help="move blocked task back to ready")
    u.add_argument("id")
    u.set_defaults(func=cmd_unblock)

    asg = sub.add_parser("assign", parents=[common], help="set assignee")
    asg.add_argument("id")
    asg.add_argument("assignee")
    asg.set_defaults(func=cmd_assign)

    e = sub.add_parser("edit", parents=[common], help="edit title/body/priority/labels")
    e.add_argument("id")
    e.add_argument("--title")
    e.add_argument("--body")
    e.add_argument("--priority", type=int)
    e.add_argument("--label", action="append")
    e.set_defaults(func=cmd_edit)

    lb = sub.add_parser("label", parents=[common],
                        help="manage labels on a card (add/rm/rm-all) or board-wide (ls/color)")
    lb.add_argument("action", choices=["add", "rm", "rm-all", "ls", "color"])
    lb.add_argument("id", nargs="?", help="task id (add/rm/rm-all), or label name (color)")
    lb.add_argument("label", nargs="?", help="label name (add/rm), or color name (color)")
    lb.add_argument("more_labels", nargs="*", help="additional labels (add/rm)")
    lb.add_argument("--color", help=f"color name (color action): {', '.join(LABEL_COLORS)}")
    lb.set_defaults(func=cmd_label)

    ln = sub.add_parser("link", parents=[common], help="link parent -> child (child waits for parent)")
    ln.add_argument("parent")
    ln.add_argument("child")
    ln.set_defaults(func=cmd_link)

    ul = sub.add_parser("unlink", parents=[common], help="remove a parent -> child link")
    ul.add_argument("parent")
    ul.add_argument("child")
    ul.set_defaults(func=cmd_unlink)

    cm = sub.add_parser("comment", parents=[common], help="add a note to a task's history")
    cm.add_argument("id")
    cm.add_argument("text")
    cm.set_defaults(func=cmd_comment)

    rm = sub.add_parser("rm", parents=[common], help="archive a task, a whole status ('rm done'), or everything ('rm --all')")
    rm.add_argument("id", nargs="?", help="task id, or a status name (todo/ready/doing/done/blocked) to archive all cards in it")
    rm.add_argument("--all", action="store_true", help="archive all non-archived cards")
    rm.set_defaults(func=cmd_rm)

    pr = sub.add_parser("prune", parents=[common], help="permanently delete archived cards, their links and their events")
    pr.add_argument("--dry-run", action="store_true", help="show what would be deleted without deleting")
    pr.set_defaults(func=cmd_prune)

    ev = sub.add_parser("events", parents=[common], help="dump the change feed")
    ev.add_argument("--task", help="only events for this task")
    ev.add_argument("--limit", type=int, default=50)
    ev.set_defaults(func=cmd_events)

    w = sub.add_parser("watch", parents=[common], help="stream the change feed live (Ctrl-C to stop)")
    w.add_argument("--since", type=int, help="event id to start after (default: latest)")
    w.add_argument("--interval", type=float, default=0.2, help="poll interval seconds (default 0.2)")
    w.add_argument("--label", action="append", help="only events for tasks with this label; repeatable (AND)")
    w.set_defaults(func=cmd_watch)

    d = sub.add_parser("dash", aliases=["dashboard", "live"], parents=[common],
                       help="live-updating board view in the terminal (Ctrl-C to stop)")
    d.add_argument("--interval", type=float, default=0.5, help="refresh seconds (default 0.5)")
    d.add_argument("--once", action="store_true", help="render one snapshot and exit (default when piped)")
    d.add_argument("--follow", action="store_true", help="keep streaming frames even when not a TTY")
    d.add_argument("--feed", type=int, default=8, help="feed lines to show at the bottom (default 8)")
    d.add_argument("--label", action="append", help="only cards with this label; repeatable (AND)")
    d.set_defaults(func=cmd_dash)

    sv = sub.add_parser("serve", parents=[common],
                        help="run the leader server: other PCs connect via KANBAN_URL (leader-follower mode)")
    sv.add_argument("--host", default="127.0.0.1", help="bind address (default 127.0.0.1; use 0.0.0.0 for LAN)")
    sv.add_argument("--port", type=int, default=8765, help="port (default 8765)")
    sv.set_defaults(func=cmd_serve)  # --passkey comes from the common parser

    u = sub.add_parser("update", help="check PyPI and self-update (pipx, Homebrew or git checkout)")
    u.add_argument("--dry-run", action="store_true", help="only show what would happen")
    u.add_argument("--yes", action="store_true", help="skip the confirmation prompt")
    u.add_argument("--json", action="store_true", help="machine-readable output")
    u.set_defaults(func=cmd_update)

    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    url = getattr(args, "url", None) or os.environ.get("KANBAN_URL")
    if url and args.cmd not in ("serve", "update", "help"):
        if args.cmd == "watch":
            remote_watch(args, url)
            return
        if args.cmd in ("dash", "dashboard", "live"):
            remote_dash(args, url)
            return
        remote_post(url, args)
        return
    try:
        args.func(args)
    except sqlite3.OperationalError as e:
        die(f"database busy or locked: {e}", 1)


if __name__ == "__main__":
    main()
