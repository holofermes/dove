"""dove: find a past Claude Code or Codex chat from a vague description."""

import argparse
import difflib
import hashlib
import http.client
import json
import os
import re
import shlex
import shutil
import sqlite3
import sys
import threading
import time
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

HOME = Path.home()
CONFIG_PATH = Path(os.environ.get("XDG_CONFIG_HOME") or HOME / ".config") / "dove" / "config.toml"
INDEX_PATH = Path(os.environ.get("XDG_CACHE_HOME") or HOME / ".cache") / "dove" / "index.sqlite"
SCHEMA_VERSION = 3
UUID_LEN = 36
CONNECT_TIMEOUT = 3
SCAN_ROWS = 2000
EXCERPT_TOKENS = 64
SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
SLOW = 8

DEFAULTS = {
    "llm": {"url": None, "model": None, "api_key_env": None, "timeout": 60, "extra_body": {}},
    "search": {"results": 3, "candidates": 30, "per_chat": 3},
}

NOISE_TAGS = (
    "system-reminder|command-name|command-message|command-args|local-command-stdout|"
    "local-command-stderr|local-command-caveat|task-notification|bash-input|bash-stdout|"
    "bash-stderr|user-prompt-submit-hook|environment_context|user_instructions|"
    "user_shell_command|codex_internal_context|turn_aborted|INSTRUCTIONS"
)
NOISE_BLOCK = re.compile(rf"<({NOISE_TAGS})\b[^>]*>.*?</\1>", re.S)
IMAGE_TAG = re.compile(r"</?image\b[^>]*>")
CWD_TAG = re.compile(r"<cwd>([^<]+)</cwd>")
WORD = re.compile(r"\w+(?:[.\-]\w+)*")

STOPWORDS = set(
    """the and but for with from that this these those was were are been have has had not
    you your our they them his her its what which where when how why who about into than then
    there here does did can could would should will just like yeah dont cant didnt wasnt isnt
    some any all also very really chat conversation talk talked find thing things stuff
    is it to of in on my me we an at by do so up or if no as be he us am oh ok""".split()
)

EXPAND_PROMPT = """You help search a full-text index of past chat messages between a developer \
and AI coding assistants. The user describes a past conversation loosely, possibly with typos. \
Return search terms that would literally appear in the messages of that conversation. Think about \
how the developer and the assistant actually wrote about it: the casual words they would type \
while working on it as much as the specific names involved, such as programs, files, commands, \
hardware and places. Include the user's key words with spelling fixed and their plain synonyms. \
Write the terms in English, whatever language the user wrote in. 8 to 15 terms, each one word or \
a two-word phrase, lowercase. Skip filler words like problem, issue, chat, conversation, find, \
thing, and skip textbook terms that would fit any conversation on the topic."""

PICK_PROMPT = """You pick which past chat messages match what the user is looking for. Each \
candidate has a number, date, project folder, chat title, who wrote it (user or assistant) and \
an excerpt. Return the numbers of up to {n} candidates that could be what the user means, from \
different chats, best first. Include near matches rather than returning fewer, since the reader \
checks each one. Return an empty list only if nothing is related."""


def die(msg):
    print(f"dove: {msg}", file=sys.stderr)
    sys.exit(1)


def warn(msg):
    status.clear()
    print(f"dove: {msg}", file=sys.stderr)


class Status:
    """A progress line that rewrites itself on a terminal. Off the terminal it stays quiet."""

    def __init__(self, live):
        self.live = live
        self.text = None
        self.slow_hint = ""
        self.started = 0.0
        self.lock = threading.Lock()
        if live:
            threading.Thread(target=self.spin, daemon=True).start()

    def step(self, text, slow_hint="", always=False):
        if not self.live:
            if always:
                warn(text)
            return
        with self.lock:
            self.text, self.slow_hint, self.started = text, slow_hint, time.monotonic()

    def clear(self):
        with self.lock:
            if self.live and self.text is not None:
                sys.stderr.write("\r\033[K")
                sys.stderr.flush()
            self.text = None

    def spin(self):
        frame = 0
        while True:
            time.sleep(0.1)
            frame += 1
            with self.lock:
                if self.text is None:
                    continue
                spent = time.monotonic() - self.started
                line = f"{SPINNER[frame % len(SPINNER)]} {self.text} {spent:.1f}s"
                if self.slow_hint and spent > SLOW:
                    line += f", {self.slow_hint}"
                width = shutil.get_terminal_size().columns - 1
                sys.stderr.write("\r\033[K" + line[:width])
                sys.stderr.flush()


status = Status(False)


# ---- config ----


def default_sources():
    claude = Path(os.environ.get("CLAUDE_CONFIG_DIR") or HOME / ".claude")
    codex = Path(os.environ.get("CODEX_HOME") or HOME / ".codex")
    return {
        "claude": [claude / "projects"],
        "codex": [codex / "sessions", codex / "archived_sessions"],
    }


def load_config(path, explicit):
    cfg = {section: dict(values) for section, values in DEFAULTS.items()}
    cfg["sources"] = default_sources()
    if not path.exists():
        if explicit:
            die(f"no config at {path}")
        return cfg
    try:
        import tomllib
    except ImportError:
        warn(f"reading {path} needs Python 3.11 or newer, using the defaults")
        return cfg
    with path.open("rb") as f:
        try:
            user = tomllib.load(f)
        except tomllib.TOMLDecodeError as e:
            die(f"{path}: {e}")
    for section, values in user.items():
        if section == "sources":
            continue
        if section not in DEFAULTS or not isinstance(values, dict):
            die(f"{path}: unknown section [{section}]")
        for key, value in values.items():
            if key not in DEFAULTS[section]:
                die(f"{path}: unknown key {key} in [{section}]")
            cfg[section][key] = value
    if "sources" in user:
        cfg["sources"] = {}
        for name, value in user["sources"].items():
            if name not in ("claude", "codex"):
                die(f"{path}: unknown source {name}, use claude or codex")
            paths = [value] if isinstance(value, str) else value
            cfg["sources"][name] = [Path(p).expanduser() for p in paths]
    llm = cfg["llm"]
    if bool(llm["url"]) != bool(llm["model"]):
        die(f"{path}: [llm] needs both url and model")
    for key in DEFAULTS["search"]:
        if not isinstance(cfg["search"][key], int) or cfg["search"][key] < 1:
            die(f"{path}: [search] {key} must be a positive number")
    return cfg


# ---- index ----


def clean(text):
    text = IMAGE_TAG.sub("", NOISE_BLOCK.sub("", text)).strip()
    # Codex sends AGENTS.md to the model as a user message
    if text.startswith("# AGENTS.md instructions"):
        return ""
    return text


def block_text(content):
    if isinstance(content, list):
        content = "\n".join(
            p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text"
        )
    return content if isinstance(content, str) else ""


def parse_claude(raw, meta, msgs):
    # headless runs: claude -p and Agent SDK apps
    if b'"entrypoint":"sdk' in raw:
        meta["headless"] = True
        return
    if b'"type":"attachment"' in raw:
        if b'"queued_command"' in raw:
            parse_queued(json.loads(raw), meta, msgs)
        return
    if b'"type":"assistant"' in raw and b'"type":"text"' not in raw:
        return
    if b'"type":"user"' in raw and b'"type":"tool_result"' in raw:
        return
    wanted = (
        b'"type":"user"',
        b'"type":"assistant"',
        b'"type":"custom-title"',
        b'"type":"ai-title"',
    )
    if not any(w in raw for w in wanted):
        return
    rec = json.loads(raw)
    kind = rec.get("type")
    if kind == "custom-title" and rec.get("customTitle"):
        meta["title"], meta["custom_title"] = rec["customTitle"], True
        return
    if kind == "ai-title" and rec.get("aiTitle") and not meta["custom_title"]:
        meta["title"] = rec["aiTitle"]
        return
    if kind not in ("user", "assistant"):
        return
    if rec.get("isMeta") or rec.get("isSidechain") or rec.get("isCompactSummary"):
        return
    text = block_text((rec.get("message") or {}).get("content"))
    add_msg(meta, msgs, rec.get("timestamp"), kind, clean(text), rec.get("cwd"))


def parse_queued(rec, meta, msgs):
    """A prompt the user typed while the agent was still working."""
    att = rec.get("attachment") or {}
    origin = att.get("origin") or {}
    if att.get("type") != "queued_command" or att.get("commandMode") != "prompt":
        return
    if not isinstance(origin, dict) or origin.get("kind") != "human":
        return
    text = block_text(att.get("prompt"))
    ts = att.get("timestamp") or rec.get("timestamp")
    add_msg(meta, msgs, ts, "user", clean(text), rec.get("cwd"))


def parse_codex(raw, meta, msgs):
    # rollouts from before Codex 0.33 have no payload wrapper and no per-line timestamp
    if b'"payload"' not in raw:
        parse_codex_old(raw, meta, msgs)
        return
    if b'"session_meta"' in raw:
        rec = json.loads(raw)
        if rec.get("type") == "session_meta":
            payload = rec.get("payload") or {}
            meta["cwd"] = meta["cwd"] or payload.get("cwd")
            if payload.get("originator") == "codex_exec":
                meta["headless"] = True
        return
    if b'"response_item"' not in raw or b'"type":"message"' not in raw:
        return
    rec = json.loads(raw)
    if rec.get("type") != "response_item":
        return
    codex_message(rec.get("payload") or {}, rec.get("timestamp"), meta, msgs)


def parse_codex_old(raw, meta, msgs):
    if b'"type":"message"' in raw:
        item = json.loads(raw)
        codex_message(item, meta["start"], meta, msgs)
    elif meta["start"] is None and b'"timestamp"' in raw:
        rec = json.loads(raw)
        if "id" in rec and "type" not in rec:
            meta["start"] = rec.get("timestamp")


def codex_message(item, ts, meta, msgs):
    role = item.get("role")
    if item.get("type") != "message" or role not in ("user", "assistant"):
        return
    text = "\n".join(
        c.get("text", "")
        for c in item.get("content") or []
        if isinstance(c, dict) and c.get("type") in ("input_text", "output_text")
    )
    if not meta["cwd"]:
        found = CWD_TAG.search(text)
        meta["cwd"] = found.group(1).strip() if found else None
    add_msg(meta, msgs, ts, role, clean(text), None)


def add_msg(meta, msgs, ts, role, text, cwd):
    if not text or not ts:
        return
    meta["cwd"] = meta["cwd"] or cwd
    if role == "user" and not meta["first_user"]:
        meta["first_user"] = " ".join(text.split())[:100]
    msgs.append((text, ts, role))


def scan(job):
    """Parse a session file from a byte offset up to its last complete line."""
    source, path, offset = job
    with open(path, "rb") as f:
        f.seek(offset)
        data = f.read()
    end = data.rfind(b"\n") + 1
    meta = {
        "cwd": None,
        "title": None,
        "custom_title": False,
        "first_user": None,
        "headless": False,
        "start": None,
    }
    msgs = []
    parse = parse_claude if source == "claude" else parse_codex
    for raw in data[:end].split(b"\n"):
        if raw:
            try:
                parse(raw, meta, msgs)
            except (json.JSONDecodeError, AttributeError, TypeError):
                continue
    return source, path, offset, offset + end, meta, msgs


def session_id(path):
    # both tools end the transcript file name with the session UUID
    return Path(path).stem[-UUID_LEN:]


def list_files(cfg):
    files = []
    for source, roots in cfg["sources"].items():
        for root in roots:
            if not root.is_dir():
                continue
            if source == "claude":
                files += [(source, p) for p in root.glob("*/*.jsonl")]
            else:
                files += [(source, p) for p in root.rglob("rollout-*.jsonl")]
    return files


def msg_key(ts, role, text):
    """Same message in two transcripts: a continued or forked chat copies it verbatim."""
    digest = hashlib.blake2b(f"{ts}\0{role}\0{text}".encode(), digest_size=8).digest()
    return int.from_bytes(digest, "big", signed=True)


SCHEMA = f"""
CREATE TABLE files(path TEXT PRIMARY KEY, size INT, mtime INT, offset INT);
CREATE TABLE sessions(id TEXT PRIMARY KEY, source TEXT, path TEXT, cwd TEXT, title TEXT,
    custom_title INT, first_user TEXT, first_ts TEXT, last_ts TEXT, messages INT, headless INT);
CREATE TABLE meta(id INTEGER PRIMARY KEY, session TEXT, seq INT, ts TEXT, role TEXT, key INT);
CREATE INDEX meta_session ON meta(session, seq);
CREATE INDEX meta_key ON meta(key);
CREATE TABLE links(a TEXT, b TEXT, PRIMARY KEY(a, b));
CREATE VIRTUAL TABLE msgs USING fts5(text, tokenize='porter unicode61');
CREATE VIRTUAL TABLE chats USING fts5(text, tokenize='porter unicode61');
CREATE VIRTUAL TABLE vocab USING fts5vocab(msgs, row);
PRAGMA user_version={SCHEMA_VERSION};
"""
TABLES = ("files", "sessions", "meta", "links", "msgs", "chats", "vocab")


def index_files():
    return [INDEX_PATH.with_name(INDEX_PATH.name + s) for s in ("", "-wal", "-shm")]


def connect():
    INDEX_PATH.parent.mkdir(parents=True, exist_ok=True)
    INDEX_PATH.parent.chmod(0o700)
    old = os.umask(0o077)
    try:
        db = sqlite3.connect(INDEX_PATH, timeout=600, isolation_level=None)
        db.execute("PRAGMA journal_mode=WAL")
    finally:
        os.umask(old)
    for f in index_files():
        if f.exists():
            f.chmod(0o600)
    db.execute("PRAGMA synchronous=NORMAL")
    return db


def is_corrupt(e):
    return "malformed" in str(e) or "not a database" in str(e)


def open_index(cfg, rebuild, log):
    """Open the index and bring it up to date, rebuilding it once if it is unreadable."""
    try:
        db = connect()
        return db, update(db, cfg, rebuild)
    except sqlite3.DatabaseError as e:
        if not is_corrupt(e):
            raise
        warn(f"index unreadable ({e}), rebuilding")
    for f in index_files():
        f.unlink(missing_ok=True)
    db = connect()
    return db, update(db, cfg, True)


def update(db, cfg, rebuild):
    # one writer at a time; readers keep working thanks to WAL
    db.execute("BEGIN IMMEDIATE")
    try:
        if rebuild or db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
            for t in TABLES:
                db.execute(f"DROP TABLE IF EXISTS {t}")
            for stmt in SCHEMA.split(";"):
                if stmt.strip():
                    db.execute(stmt)
        changed = refresh(db, cfg)
        db.execute("COMMIT")
    except BaseException:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise
    return changed


def refresh(db, cfg):
    known = {p: (s, m, o) for p, s, m, o in db.execute("SELECT * FROM files")}
    jobs, seen = [], set()
    for source, path in list_files(cfg):
        key = str(path)
        seen.add(key)
        try:
            st = path.stat()
        except FileNotFoundError:
            continue
        old = known.get(key)
        if old and old[0] == st.st_size and old[1] == st.st_mtime_ns:
            continue
        offset = old[2] if old and st.st_size >= old[0] else 0
        if offset == 0 and old:
            forget(db, session_id(key))
        jobs.append((source, key, offset, st.st_size, st.st_mtime_ns))
    for key in set(known) - seen:
        forget(db, session_id(key))
        db.execute("DELETE FROM files WHERE path = ?", (key,))
    if not jobs:
        return 0
    if not known and len(jobs) > 20:
        status.step(
            f"building the index of {len(jobs)} chats, only the first run takes this long",
            always=True,
        )
    else:
        status.step(f"indexing {len(jobs)} chats")
    stats = {key: (size, mtime) for _, key, _, size, mtime in jobs}
    work = sorted((j[:3] for j in jobs), key=lambda j: -stats[j[1]][0])
    if len(work) > 4:
        with ProcessPoolExecutor() as pool:
            results = list(pool.map(scan, work))
    else:
        results = [scan(j) for j in work]
    next_id = db.execute("SELECT coalesce(max(id), 0) + 1 FROM meta").fetchone()[0]
    first_new = next_id
    unreadable = []
    for source, key, start, new_offset, meta, msgs in results:
        sid = session_id(key)
        size, mtime = stats[key]
        db.execute(
            "INSERT OR REPLACE INTO files VALUES (?, ?, ?, ?)", (key, size, mtime, new_offset)
        )
        row = db.execute("SELECT messages, headless FROM sessions WHERE id = ?", (sid,)).fetchone()
        if meta["headless"] or (row and row[1]):
            forget(db, sid)
            db.execute(
                "INSERT INTO sessions(id, source, path, headless) VALUES (?, ?, ?, 1)",
                (sid, source, key),
            )
            continue
        if not msgs and start == 0 and size > 50_000:
            unreadable.append(key)
        times = [ts for _, ts, _ in msgs]
        db.execute(
            """INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
            ON CONFLICT(id) DO UPDATE SET
                path = excluded.path,
                cwd = coalesce(sessions.cwd, excluded.cwd),
                title = CASE WHEN excluded.custom_title THEN excluded.title
                    WHEN sessions.custom_title THEN sessions.title
                    ELSE coalesce(excluded.title, sessions.title) END,
                custom_title = max(sessions.custom_title, excluded.custom_title),
                first_user = coalesce(sessions.first_user, excluded.first_user),
                first_ts = min(coalesce(sessions.first_ts, excluded.first_ts),
                    coalesce(excluded.first_ts, sessions.first_ts)),
                last_ts = max(coalesce(sessions.last_ts, excluded.last_ts),
                    coalesce(excluded.last_ts, sessions.last_ts)),
                messages = sessions.messages + excluded.messages""",
            (
                sid,
                source,
                key,
                meta["cwd"],
                meta["title"],
                int(meta["custom_title"]),
                meta["first_user"],
                min(times) if times else None,
                max(times) if times else None,
                len(msgs),
            ),
        )
        base = row[0] if row else 0
        ids = range(next_id, next_id + len(msgs))
        next_id += len(msgs)
        db.executemany(
            "INSERT INTO meta VALUES (?, ?, ?, ?, ?, ?)",
            [
                (i, sid, base + n, ts, role, msg_key(ts, role, text))
                for n, (i, (text, ts, role)) in enumerate(zip(ids, msgs))
            ],
        )
        db.executemany(
            "INSERT INTO msgs(rowid, text) VALUES (?, ?)",
            [(i, text) for i, (text, _, _) in zip(ids, msgs)],
        )
        index_chat(db, sid)
    db.execute(
        """INSERT OR IGNORE INTO links
        SELECT DISTINCT min(n.session, o.session), max(n.session, o.session)
        FROM meta n JOIN meta o ON o.key = n.key AND o.session != n.session
        WHERE n.id >= ?""",
        (first_new,),
    )
    if unreadable:
        warn(
            f"{len(unreadable)} transcripts had no readable messages, their format may have "
            f"changed: {unreadable[0]}"
        )
    return len(jobs)


def index_chat(db, sid):
    """Title, first message and folder of a chat, searched apart from its messages."""
    rowid, title, first_user, cwd = db.execute(
        "SELECT rowid, title, first_user, cwd FROM sessions WHERE id = ?", (sid,)
    ).fetchone()
    db.execute("DELETE FROM chats WHERE rowid = ?", (rowid,))
    folder = short_path(cwd) if cwd else ""
    text = " ".join(filter(None, (title, first_user, folder.replace("/", " "))))
    db.execute("INSERT INTO chats(rowid, text) VALUES (?, ?)", (rowid, text))


def forget(db, sid):
    db.execute("DELETE FROM msgs WHERE rowid IN (SELECT id FROM meta WHERE session = ?)", (sid,))
    db.execute("DELETE FROM meta WHERE session = ?", (sid,))
    db.execute("DELETE FROM chats WHERE rowid IN (SELECT rowid FROM sessions WHERE id = ?)", (sid,))
    db.execute("DELETE FROM sessions WHERE id = ?", (sid,))
    db.execute("DELETE FROM links WHERE a = ? OR b = ?", (sid, sid))


# ---- search ----


def raw_words(query):
    query = re.sub(r"n't\b", "nt", query.lower()).replace("'", " ")
    return [w for w in WORD.findall(query) if len(w) > 1 and w not in STOPWORDS]


def phrase(term):
    return '"' + term.replace('"', '""') + '"'


def fts_terms(phrases, groups=()):
    """Phrases match as written; each group matches when all its words are in one message."""
    parts = dict.fromkeys(phrase(t) for t in phrases if re.search(r"\w", t))
    for words in groups:
        words = [w for w in words if re.search(r"\w", w)]
        if len(words) == 1:
            parts[phrase(words[0])] = None
        elif words:
            parts["(" + " AND ".join(phrase(w) for w in words) + ")"] = None
    return list(parts)


def has_hits(db, term):
    return db.execute("SELECT 1 FROM msgs WHERE msgs MATCH ? LIMIT 1", (phrase(term),)).fetchone()


def fix_typos(db, terms, log):
    """Add the closest indexed word for any word that appears nowhere.

    Common words are left out: a fix like insta -> install adds noise, not a match."""
    out = list(terms)
    common = db.execute("SELECT count(*) FROM meta").fetchone()[0] // 50
    for term in terms:
        if len(term) < 4 or not term.isalpha() or has_hits(db, term):
            continue
        rows = db.execute(
            "SELECT term FROM vocab WHERE term >= ? AND term < ? AND doc <= ?",
            (term[0], chr(ord(term[0]) + 1), common),
        )
        near = [t for (t,) in rows if abs(len(t) - len(term)) <= 2]
        close = difflib.get_close_matches(term, near, n=2, cutoff=0.8)
        if close:
            log(f"typo: {term} -> {', '.join(close)}")
            out += close
    return out


def chat_groups(db):
    """Map each chat to the newest chat it was continued or forked into."""
    parent = {}

    def find(s):
        while parent.get(s, s) != s:
            s = parent[s]
        return s

    for a, b in db.execute("SELECT a, b FROM links"):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb
    members = {}
    for s in list(parent):
        members.setdefault(find(s), []).append(s)
    newest = {}
    for root, group in members.items():
        group.append(root)
        marks = ",".join("?" * len(group))
        last = dict(db.execute(f"SELECT id, last_ts FROM sessions WHERE id IN ({marks})", group))
        top = max(group, key=lambda s: last.get(s) or "")
        for s in group:
            newest[s] = top
    return newest


def title_query(db, terms):
    """The terms that pick out a few chats by title, first message or folder."""
    total = db.execute("SELECT count(*) FROM chats").fetchone()[0]
    rare = [
        t
        for t in terms
        if db.execute("SELECT count(*) FROM chats WHERE chats MATCH ?", (t,)).fetchone()[0]
        <= max(3, total // 20)
    ]
    return " OR ".join(rare)


def search(db, terms, flt, exclude, n_chats, per_chat):
    """Chats in relevance order, chats whose title or folder also match first."""
    if not terms:
        return []
    query = " OR ".join(terms)
    groups = chat_groups(db)
    exclude = {groups.get(s, s) for s in exclude}
    where, params = ["msgs MATCH ?", "sessions.headless = 0"], [query]
    if flt.get("source"):
        where.append("sessions.source = ?")
        params.append(flt["source"])
    if flt.get("folder"):
        where.append("sessions.cwd LIKE ?")
        params.append(f"%{flt['folder']}%")
    if flt.get("since"):
        where.append("meta.ts >= ?")
        params.append(flt["since"])
    if flt.get("role"):
        where.append("meta.role = ?")
        params.append(flt["role"])
    rows = db.execute(
        f"""SELECT meta.id, meta.session FROM msgs
        JOIN meta ON meta.id = msgs.rowid JOIN sessions ON sessions.id = meta.session
        WHERE {" AND ".join(where)} ORDER BY msgs.rank LIMIT {SCAN_ROWS}""",
        params,
    ).fetchall()
    tq = title_query(db, terms)
    titled = (
        {
            s
            for (s,) in db.execute(
                "SELECT sessions.id FROM chats JOIN sessions ON sessions.rowid = chats.rowid "
                "WHERE chats MATCH ?",
                (tq,),
            )
        }
        if tq
        else set()
    )
    # a continued or forked chat shows once, through the copy that matched best
    order, owner, hits = [], {}, {}
    for mid, sid in rows:
        group = groups.get(sid, sid)
        if group in exclude:
            continue
        if group not in owner:
            order.append(group)
            owner[group], hits[group] = sid, []
        if sid == owner[group] and len(hits[group]) < per_chat:
            hits[group].append(mid)
    order.sort(key=lambda g: owner[g] not in titled)
    order = order[:n_chats]
    wanted = [mid for group in order for mid in hits[group]]
    if not wanted:
        return []
    marks = ",".join("?" * len(wanted))
    detail = {
        mid: (seq, ts, role, " ".join(snip.split()))
        for mid, seq, ts, role, snip in db.execute(
            f"""SELECT meta.id, meta.seq, meta.ts, meta.role,
                snippet(msgs, 0, '', '', '...', {EXCERPT_TOKENS})
            FROM msgs JOIN meta ON meta.id = msgs.rowid
            WHERE msgs MATCH ? AND msgs.rowid IN ({marks})""",
            [query, *wanted],
        )
    }
    chats = []
    for group in order:
        info = session_info(db, owner[group])
        info["resume_session"] = group
        info["hits"], seen = [], set()
        for mid in hits[group]:
            seq, ts, role, excerpt = detail[mid]
            if excerpt not in seen:
                seen.add(excerpt)
                info["hits"].append({"index": seq, "time": ts, "role": role, "excerpt": excerpt})
        chats.append(info)
    return chats


def session_info(db, sid):
    row = db.execute(
        """SELECT source, cwd, coalesce(title, first_user, ''), first_ts, last_ts, messages, path
        FROM sessions WHERE id = ?""",
        (sid,),
    ).fetchone()
    keys = ("source", "cwd", "title", "first", "last", "messages", "transcript")
    return {"session": sid, **dict(zip(keys, row))}


def parse_ts(ts):
    ts = re.sub(r"(\.\d{6})\d+", r"\1", ts.replace("Z", "+00:00"))
    return datetime.fromisoformat(ts)


def local_time(ts):
    return parse_ts(ts).astimezone().strftime("%Y-%m-%d %H:%M")


# ---- llm ----


class LLMError(Exception):
    pass


def post(url, body, key, timeout):
    u = urlsplit(url.rstrip("/") + "/chat/completions")
    cls = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
    conn = cls(u.hostname, u.port, timeout=CONNECT_TIMEOUT)
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    try:
        conn.connect()
        conn.sock.settimeout(timeout)
        conn.request("POST", u.path + (f"?{u.query}" if u.query else ""), json.dumps(body), headers)
        resp = conn.getresponse()
        data = resp.read()
    except (OSError, http.client.HTTPException) as e:
        raise LLMError(f"{u.hostname}: {e}") from e
    finally:
        conn.close()
    if resp.status != 200:
        raise LLMError(f"HTTP {resp.status}: {data.decode(errors='replace')[:300]}")
    return json.loads(data)


def loose_json(text):
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        found = re.search(r"\{.*\}", text, re.S)
        if not found:
            raise
        return json.loads(found.group(0))


def ask(cfg, system, user, schema):
    llm = cfg["llm"]
    key = None
    if llm["api_key_env"]:
        key = os.environ.get(llm["api_key_env"])
        if not key:
            raise LLMError(f"{llm['api_key_env']} is not set")
    messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    body = {
        "model": llm["model"],
        "messages": messages,
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "out", "schema": schema},
        },
        **llm["extra_body"],
    }
    try:
        out = post(llm["url"], body, key, llm["timeout"])
    except LLMError as e:
        if "response_format" not in str(e) and "json_schema" not in str(e):
            raise
        # endpoints without structured output get the schema in the prompt
        body.pop("response_format")
        hint = f"\n\nReply with only a JSON object matching this schema: {json.dumps(schema)}"
        body["messages"] = [{"role": "system", "content": system + hint}, messages[1]]
        out = post(llm["url"], body, key, llm["timeout"])
    choice = out["choices"][0]
    try:
        return loose_json(choice["message"].get("content") or "")
    except json.JSONDecodeError as e:
        raise LLMError(f"bad reply ({choice.get('finish_reason')}): {e}") from e


def expand(cfg, query):
    schema = {
        "type": "object",
        "properties": {
            "terms": {"type": "array", "items": {"type": "string"}, "minItems": 8, "maxItems": 15}
        },
        "required": ["terms"],
    }
    terms = ask(cfg, EXPAND_PROMPT, query, schema).get("terms") or []
    return [t.lower().split() for t in terms if isinstance(t, str)]


def pick(cfg, query, chats, n, budget):
    cands = []
    for chat in chats:
        for hit in chat["hits"]:
            cands.append((chat, hit))
        if len(cands) >= budget and len({c["session"] for c, _ in cands}) >= n:
            break
    lines = [
        f'[{i}] {local_time(h["time"])} {short_path(c["cwd"])} "{c["title"]}" {h["role"]}: '
        f"{h['excerpt']}"
        for i, (c, h) in enumerate(cands, 1)
    ]
    schema = {
        "type": "object",
        "properties": {"picks": {"type": "array", "maxItems": n, "items": {"type": "integer"}}},
        "required": ["picks"],
    }
    user = f"Looking for: {query}\n\nCandidates:\n" + "\n".join(lines)
    picks = ask(cfg, PICK_PROMPT.format(n=n), user, schema).get("picks") or []
    out = []
    for i in picks:
        if isinstance(i, int) and 1 <= i <= len(cands) and cands[i - 1][0] not in out:
            out.append(cands[i - 1][0])
    # nothing picked means nothing matched; otherwise the best word matches follow the picks
    return (out + [c for c in chats if c not in out])[:n] if out else []


# ---- output ----


def resume_cmd(c):
    sid = c["resume_session"]
    source = c["source"]
    tool = "claude -r" if source == "claude" else "codex resume"
    cwd = c["cwd"]
    cd = f"cd {shell_path(cwd)} && " if cwd and Path(cwd).is_dir() else ""
    return f"{cd}{tool} {sid}"


def shell_path(path):
    """A path for a printed shell command, with ~ for the home folder: shorter, and it
    keeps the user name out of screenshots. The ~/ stays unquoted so the shell expands it."""
    p = Path(path)
    if p != HOME and p.is_relative_to(HOME):
        return "~/" + shlex.quote(p.relative_to(HOME).as_posix())
    return shlex.quote(path)


def short_path(path):
    if not path:
        return "?"
    if not Path(path).is_relative_to(HOME):
        return path
    rel = Path(path).relative_to(HOME)
    return "~" if rel == Path() else f"~/{rel.as_posix()}"


def show(results):
    for i, r in enumerate(results, 1):
        hit = r["hits"][0]
        print(f"{i}  {local_time(hit['time'])}  {r['source']}  {short_path(r['cwd'])}")
        print(f"   {r['title']}")
        print(f"   {hit['excerpt'][:240]}")
        print(f"   {r['resume']}")
        if i < len(results):
            print()


def fit(text, width):
    return text if len(text) <= width else text[: max(width - 3, 0)] + "..."


def read_key(fd, select):
    """One keypress. An arrow arrives as Esc [ A; on a busy machine or a slow link its bytes
    can trickle in, so keep reading until the sequence ends instead of guessing early."""
    key = os.read(fd, 1)
    if key != b"\x1b" or not select.select([fd], [], [], 0.2)[0]:
        return key
    key += os.read(fd, 1)
    if key[-1:] not in (b"[", b"O"):
        return key
    while select.select([fd], [], [], 0.2)[0]:
        c = os.read(fd, 1)
        key += c
        if c.isalpha() or c == b"~":
            break
    return key


def choose(results, cur):
    """Arrow keys or j and k move, Enter resumes the chat, q leaves."""
    import select
    import termios
    import tty

    fd = sys.stdin.fileno()
    drawn = 0

    def draw():
        nonlocal drawn
        width = shutil.get_terminal_size().columns - 1
        rows = []
        for i, r in enumerate(results):
            hit = r["hits"][0]
            head = fit(
                f"{i + 1}  {local_time(hit['time'])}  {r['source']}  {short_path(r['cwd'])}",
                width - 2,
            )
            title, excerpt = fit(r["title"], width - 5), fit(hit["excerpt"], width - 5)
            if i == cur:
                rows += [f"\033[1;36m› {head}\033[0m", f"     \033[1m{title}\033[0m"]
            else:
                rows += [f"  {head}", f"     {title}"]
            rows += [f"     \033[2m{excerpt}\033[0m", ""]
        rows.append("\033[2m↑↓ move  enter resume  q quit\033[0m")
        up = f"\033[{drawn}A" if drawn else ""
        sys.stdout.write(up + "".join(f"\r\033[K{row}\n" for row in rows))
        sys.stdout.flush()
        drawn = len(rows)

    old = termios.tcgetattr(fd)
    try:
        tty.setcbreak(fd)
        sys.stdout.write("\033[?25l")
        draw()
        while True:
            key = read_key(fd, select)
            if key in (b"\x1b[A", b"\x1bOA", b"k"):
                cur = (cur - 1) % len(results)
            elif key in (b"\x1b[B", b"\x1bOB", b"j"):
                cur = (cur + 1) % len(results)
            elif key.isdigit() and 1 <= int(key) <= len(results):
                cur = int(key) - 1
            elif key in (b"\r", b"\n"):
                return results[cur]
            elif key in (b"q", b"\x1b"):
                return None
            draw()
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
        sys.stdout.write("\033[?25h")
        sys.stdout.flush()


def resume(r):
    sid = r["continued_in"] or r["session"]
    argv = ["claude", "-r", sid] if r["source"] == "claude" else ["codex", "resume", sid]
    print(r["resume"], flush=True)
    if r["cwd"] and Path(r["cwd"]).is_dir():
        os.chdir(r["cwd"])
    try:
        os.execvp(argv[0], argv)
    except FileNotFoundError:
        die(f"{argv[0]} is not on the PATH")


def show_chat(db, prefix, at, context, as_json):
    ids = [
        s
        for (s,) in db.execute(
            "SELECT id FROM sessions WHERE id LIKE ? AND headless = 0 LIMIT 5",
            (prefix.replace("%", "") + "%",),
        )
    ]
    if not ids:
        die(f"no chat {prefix}")
    if len(ids) > 1:
        die(f"{prefix} matches several chats: {', '.join(ids)}")
    sid = ids[0]
    lo, hi = (at - context, at + context) if at is not None else (0, 1 << 62)
    msgs = [
        {"index": seq, "time": ts, "role": role, "text": text}
        for seq, ts, role, text in db.execute(
            """SELECT meta.seq, meta.ts, meta.role, msgs.text FROM meta
            JOIN msgs ON msgs.rowid = meta.id
            WHERE meta.session = ? AND meta.seq BETWEEN ? AND ? ORDER BY meta.seq""",
            (sid, lo, hi),
        )
    ]
    info = session_info(db, sid)
    info["resume_session"] = chat_groups(db).get(sid, sid)
    info["resume"] = resume_cmd(info)
    del info["resume_session"]
    if as_json:
        json.dump({"chat": info, "messages": msgs}, sys.stdout, indent=2, ensure_ascii=False)
        print()
        return
    print(f"{info['source']}  {short_path(info['cwd'])}  {info['title']}")
    print(f"{info['messages']} messages, {info['resume']}")
    for m in msgs:
        print(f"\n[{m['index']}] {local_time(m['time'])} {m['role']}")
        print(m["text"])


# ---- main ----


def fancy_terminal(stream):
    """A terminal that takes the picker and the progress line; not Windows yet."""
    return stream.isatty() and os.name != "nt" and os.environ.get("TERM") != "dumb"


def utf8_pipes():
    # Windows pipes default to a legacy code page that can't print chat text
    for stream in (sys.stdout, sys.stderr):
        if not stream.isatty() and (stream.encoding or "").lower() not in ("utf-8", "utf8"):
            stream.reconfigure(encoding="utf-8", errors="replace")


def main():
    utf8_pipes()
    ap = argparse.ArgumentParser(
        prog="dove",
        description="Find a past Claude Code or Codex chat from a vague description.",
    )
    ap.add_argument("query", nargs="*", help="what you remember, any words")
    ap.add_argument("-n", "--results", type=int, help="number of chats to return")
    ap.add_argument(
        "-k",
        "--keyword",
        action="store_true",
        help="word search without the LLM: each argument is a search term, quote a phrase",
    )
    ap.add_argument("--json", action="store_true", help="print results as JSON")
    ap.add_argument(
        "--in", dest="folder", metavar="FOLDER", help="only chats whose folder has this"
    )
    ap.add_argument("--since", metavar="DATE", help="only messages from DATE on, as YYYY-MM-DD")
    ap.add_argument("--source", choices=("claude", "codex"), help="only chats of one tool")
    ap.add_argument("--role", choices=("user", "assistant"), help="only messages of one side")
    ap.add_argument("--show", metavar="CHAT", help="print the messages of a chat (id or prefix)")
    ap.add_argument("--at", type=int, metavar="N", help="with --show, center on message N")
    ap.add_argument(
        "-C", "--context", type=int, default=3, metavar="N", help="with --at, messages around it"
    )
    ap.add_argument("-v", "--verbose", action="store_true", help="print terms and timings")
    ap.add_argument("--rebuild", action="store_true", help="rebuild the index from scratch")
    ap.add_argument("--config", type=Path, help=f"default {CONFIG_PATH}")
    args = ap.parse_args()
    global status
    status = Status(fancy_terminal(sys.stderr) and not args.verbose)
    cfg = load_config(args.config or CONFIG_PATH, args.config is not None)
    query = " ".join(args.query).strip()
    if not query and not args.rebuild and not args.show:
        ap.error("say what you remember")
    n = args.results or cfg["search"]["results"]
    if n < 1:
        ap.error("-n must be at least 1")
    if args.since:
        try:
            datetime.fromisoformat(args.since)
        except ValueError:
            ap.error("--since needs a date like 2026-09-30")
    if not any(root.is_dir() for roots in cfg["sources"].values() for root in roots):
        paths = ", ".join(str(r) for roots in cfg["sources"].values() for r in roots)
        die(f"no Claude Code or Codex chats found in {paths}")

    def log(msg):
        if args.verbose:
            print(f"dove: {msg}", file=sys.stderr)

    t0 = time.monotonic()
    try:
        db, changed = open_index(cfg, args.rebuild, log)
    except sqlite3.OperationalError as e:
        if "fts5" in str(e):
            die("this Python's sqlite3 has no FTS5 support")
        raise
    log(f"index: {changed} files updated in {time.monotonic() - t0:.2f}s")
    if args.show:
        show_chat(db, args.show, args.at, args.context, args.json)
        return
    if not query:
        return

    # Claude Code and Codex set these in their shells, so a chat never finds itself
    exclude = {os.environ.get(v) for v in ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID")} - {None}
    flt = {"source": args.source, "folder": args.folder, "since": args.since, "role": args.role}
    per_chat = cfg["search"]["per_chat"]
    use_llm = not args.keyword and bool(cfg["llm"]["url"])
    if not args.keyword and not use_llm:
        warn("no LLM set up, word search only")
    if args.keyword:
        phrases = [a.strip().lower() for a in args.query if a.strip()]
        phrases = [t for t in phrases if t not in STOPWORDS] or phrases
    else:
        phrases = fix_typos(db, raw_words(query) or WORD.findall(query.lower()), log)
    groups = []
    slow_hint = "the server may be loading the model"
    if use_llm:
        t = time.monotonic()
        status.step(f"asking {cfg['llm']['model']} for search words", slow_hint)
        try:
            groups = expand(cfg, query)
        except LLMError as e:
            warn(f"LLM unavailable, word search only: {e}")
            use_llm = False
        log(f"expand ({time.monotonic() - t:.2f}s)")
    log(f"terms: {', '.join(dict.fromkeys(phrases + [' '.join(g) for g in groups]))}")
    t = time.monotonic()
    status.step("searching")
    budget = cfg["search"]["candidates"]
    chats = search(
        db, fts_terms(phrases, groups), flt, exclude, max(n, budget) if use_llm else n, per_chat
    )
    log(f"search ({time.monotonic() - t:.3f}s): {len(chats)} chats")
    if chats and use_llm:
        t = time.monotonic()
        status.step(f"asking {cfg['llm']['model']} to pick the chats", slow_hint)
        try:
            chats = pick(cfg, query, chats, n, budget)
            log(f"pick ({time.monotonic() - t:.2f}s)")
        except LLMError as e:
            warn(f"LLM unavailable, word search only: {e}")
    results = []
    for rank, c in enumerate(chats[:n], 1):
        newest = c.pop("resume_session")
        results.append(
            {
                "rank": rank,
                **c,
                "continued_in": newest if newest != c["session"] else None,
                "resume": resume_cmd({**c, "resume_session": newest}),
            }
        )
    log(f"total {time.monotonic() - t0:.2f}s")
    status.clear()
    interactive = fancy_terminal(sys.stdin) and fancy_terminal(sys.stdout)
    if args.json:
        json.dump(results, sys.stdout, indent=2, ensure_ascii=False)
        print()
    elif not results:
        print("nothing found", file=sys.stderr)
        sys.exit(1)
    elif interactive:
        chosen = choose(results, 0)
        if chosen:
            resume(chosen)
    else:
        show(results)


def run():
    try:
        main()
    except KeyboardInterrupt:
        status.clear()
        sys.exit(130)


if __name__ == "__main__":
    run()
