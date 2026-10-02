"""dove: find a past Claude Code or Codex chat from a vague description."""

import argparse
import json
import os
import re
import shlex
import sqlite3
import sys
import time
import tomllib
import urllib.error
import urllib.request
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime
from pathlib import Path

CONFIG_PATH = (
    Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "dove" / "config.toml"
)
INDEX_PATH = (
    Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "dove" / "index.sqlite"
)
SCHEMA_VERSION = 2
UUID_LEN = 36

NOISE_TAGS = (
    "system-reminder|command-name|command-message|command-args|local-command-stdout|"
    "local-command-stderr|local-command-caveat|task-notification|bash-input|bash-stdout|"
    "bash-stderr|user-prompt-submit-hook|environment_context|user_instructions|"
    "user_shell_command|codex_internal_context|turn_aborted|INSTRUCTIONS"
)
NOISE_BLOCK = re.compile(rf"<({NOISE_TAGS})\b[^>]*>.*?</\1>", re.S)
IMAGE_TAG = re.compile(r"</?image\b[^>]*>")

STOPWORDS = set(
    """the and but for with from that this these those was were are been have has had not
    you your our they them his her its what which where when how why who about into than then
    there here does did can could would should will just like yeah dont cant didnt wasnt isnt
    some any all also very really chat conversation talk talked find thing things stuff""".split()
)

EXPAND_PROMPT = """You help search a full-text index of past chat messages between a developer \
and AI coding assistants. The user describes a past conversation loosely, possibly with typos. \
Return search terms that would literally appear in the messages of that conversation. Think about \
how the developer and the assistant actually wrote about it: the casual words they would type \
while working on it as much as the specific names involved, such as programs, files, commands, \
hardware and places. Include the user's key words with \
spelling fixed and their plain synonyms. 8 to 15 terms, each one word or a two-word phrase, \
lowercase. Skip filler words like problem, issue, chat, conversation, find, thing, and skip \
textbook terms that would fit any conversation on the topic."""

PICK_PROMPT = """You pick which past chat messages match what the user is looking for. Each \
candidate has a number, date, project folder, chat title, who wrote it (user or assistant) and \
an excerpt. Return the numbers of up to {n} candidates that could be what the user means, from \
different chats, best first. Include near matches rather than returning fewer, since the reader \
checks each one. Return an empty list only if nothing is related."""


def die(msg):
    print(f"dove: {msg}", file=sys.stderr)
    sys.exit(1)


def load_config(path):
    if not path.exists():
        die(f"no config at {path}, copy config.example.toml from the dove repo there")
    with path.open("rb") as f:
        cfg = tomllib.load(f)
    for key in ("url", "model", "timeout"):
        if key not in cfg.get("llm", {}):
            die(f"{path}: [llm] {key} is required")
    for key in ("results", "candidates", "per_chat"):
        if key not in cfg.get("search", {}):
            die(f"{path}: [search] {key} is required")
    if not cfg.get("sources"):
        die(f"{path}: [sources] needs at least one of claude, codex")
    unknown = set(cfg["sources"]) - {"claude", "codex"}
    if unknown:
        die(f"{path}: unknown sources {sorted(unknown)}")
    return cfg


# ---- index ----


def clean(text):
    text = IMAGE_TAG.sub("", NOISE_BLOCK.sub("", text)).strip()
    # Codex sends AGENTS.md to the model as a user message
    if text.startswith("# AGENTS.md instructions"):
        return ""
    return text


def parse_claude(raw, meta, msgs):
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
    content = (rec.get("message") or {}).get("content")
    if isinstance(content, list):
        content = "\n".join(
            p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text"
        )
    if not isinstance(content, str):
        return
    add_msg(meta, msgs, rec.get("timestamp"), kind, clean(content), rec.get("cwd"))


def parse_codex(raw, meta, msgs):
    if b'"session_meta"' in raw:
        rec = json.loads(raw)
        if rec.get("type") == "session_meta":
            meta["cwd"] = meta["cwd"] or (rec.get("payload") or {}).get("cwd")
        return
    if b'"response_item"' not in raw or b'"type":"message"' not in raw:
        return
    rec = json.loads(raw)
    item = rec.get("payload") or {}
    if rec.get("type") != "response_item" or item.get("type") != "message":
        return
    role = item.get("role")
    if role not in ("user", "assistant"):
        return
    text = "\n".join(
        c.get("text", "")
        for c in item.get("content") or []
        if c.get("type") in ("input_text", "output_text")
    )
    add_msg(meta, msgs, rec.get("timestamp"), role, clean(text), None)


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
    meta = {"cwd": None, "title": None, "custom_title": False, "first_user": None}
    msgs = []
    parse = parse_claude if source == "claude" else parse_codex
    for raw in data[:end].split(b"\n"):
        if raw:
            try:
                parse(raw, meta, msgs)
            except json.JSONDecodeError:
                continue
    return source, path, offset + end, meta, msgs


def session_id(path):
    # both tools end the transcript file name with the session UUID
    return Path(path).stem[-UUID_LEN:]


def list_files(cfg):
    roots = {name: Path(p).expanduser() for name, p in cfg["sources"].items()}
    for name, root in roots.items():
        if not root.is_dir():
            die(f"source {name}: {root} is not a directory")
    files = []
    if "claude" in roots:
        files += [("claude", p) for p in roots["claude"].glob("*/*.jsonl")]
    if "codex" in roots:
        files += [("codex", p) for p in roots["codex"].rglob("rollout-*.jsonl")]
    return files


def open_index(rebuild):
    INDEX_PATH.parent.mkdir(parents=True, exist_ok=True)
    if rebuild:
        INDEX_PATH.unlink(missing_ok=True)
    db = sqlite3.connect(INDEX_PATH)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=NORMAL")
    if db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
        db.executescript(
            f"""
            DROP TABLE IF EXISTS files;
            DROP TABLE IF EXISTS sessions;
            DROP TABLE IF EXISTS msgs;
            CREATE TABLE files(path TEXT PRIMARY KEY, size INT, mtime INT, offset INT);
            CREATE TABLE sessions(id TEXT PRIMARY KEY, source TEXT, cwd TEXT, title TEXT,
                custom_title INT, first_user TEXT);
            CREATE VIRTUAL TABLE msgs USING fts5(text, session UNINDEXED, ts UNINDEXED,
                role UNINDEXED, tokenize='porter unicode61');
            PRAGMA user_version={SCHEMA_VERSION};
            """
        )
    return db


def refresh(db, cfg):
    known = {p: (s, m, o) for p, s, m, o in db.execute("SELECT * FROM files")}
    jobs, seen = [], set()
    for source, path in list_files(cfg):
        key = str(path)
        seen.add(key)
        st = path.stat()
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
        db.commit()
        return 0
    stats = {key: (size, mtime) for _, key, _, size, mtime in jobs}
    work = sorted((j[:3] for j in jobs), key=lambda j: -stats[j[1]][0])
    if len(work) > 4:
        with ProcessPoolExecutor() as pool:
            results = list(pool.map(scan, work))
    else:
        results = [scan(j) for j in work]
    for source, key, new_offset, meta, msgs in results:
        sid = session_id(key)
        db.execute(
            """INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                cwd = coalesce(sessions.cwd, excluded.cwd),
                title = CASE WHEN excluded.custom_title THEN excluded.title
                    WHEN sessions.custom_title THEN sessions.title
                    ELSE coalesce(excluded.title, sessions.title) END,
                custom_title = max(sessions.custom_title, excluded.custom_title),
                first_user = coalesce(sessions.first_user, excluded.first_user)""",
            (
                sid,
                source,
                meta["cwd"],
                meta["title"],
                int(meta["custom_title"]),
                meta["first_user"],
            ),
        )
        db.executemany(
            "INSERT INTO msgs(text, session, ts, role) VALUES (?, ?, ?, ?)",
            [(text, sid, ts, role) for text, ts, role in msgs],
        )
        size, mtime = stats[key]
        db.execute(
            "INSERT OR REPLACE INTO files VALUES (?, ?, ?, ?)", (key, size, mtime, new_offset)
        )
    db.commit()
    return len(jobs)


def forget(db, sid):
    db.execute("DELETE FROM msgs WHERE session = ?", (sid,))
    db.execute("DELETE FROM sessions WHERE id = ?", (sid,))


# ---- search ----


def raw_words(query):
    return [w for w in re.findall(r"\w+", query.lower()) if len(w) > 2 and w not in STOPWORDS]


def fts_query(terms):
    terms = dict.fromkeys(t.strip().lower() for t in terms if re.search(r"\w", t))
    return " OR ".join('"' + t.replace('"', '""') + '"' for t in terms)


def candidates(db, terms, cfg, exclude):
    query = fts_query(terms)
    if not query:
        return []
    rows = db.execute(
        """SELECT msgs.session, msgs.ts, msgs.role, snippet(msgs, 0, '', '', '...', 48),
            sessions.source, sessions.cwd, coalesce(sessions.title, sessions.first_user)
        FROM msgs JOIN sessions ON sessions.id = msgs.session
        WHERE msgs MATCH ? ORDER BY rank LIMIT 1000""",
        (query,),
    )
    out, per_chat, seen = [], {}, set()
    for sid, ts, role, snip, source, cwd, title in rows:
        snip = " ".join(snip.split())
        if sid in exclude or snip in seen or per_chat.get(sid, 0) >= cfg["search"]["per_chat"]:
            continue
        seen.add(snip)
        per_chat[sid] = per_chat.get(sid, 0) + 1
        out.append(
            {
                "source": source,
                "session": sid,
                "cwd": cwd,
                "title": title,
                "time": local_time(ts),
                "role": role,
                "excerpt": snip,
            }
        )
        if len(out) >= cfg["search"]["candidates"]:
            break
    return out


def local_time(ts):
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone().strftime("%Y-%m-%d %H:%M")


def ask(cfg, system, user, schema, max_tokens):
    body = {
        "model": cfg["llm"]["model"],
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "temperature": 0,
        "max_tokens": max_tokens,
        "chat_template_kwargs": {"enable_thinking": False},
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "out", "schema": schema},
        },
    }
    req = urllib.request.Request(
        cfg["llm"]["url"].rstrip("/") + "/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "Authorization": "Bearer none"},
    )
    try:
        with urllib.request.urlopen(req, timeout=cfg["llm"]["timeout"]) as resp:
            out = json.load(resp)
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"HTTP {e.code}: {e.read().decode(errors='replace')[:300]}") from e
    except (urllib.error.URLError, TimeoutError) as e:
        raise RuntimeError(str(e)) from e
    choice = out["choices"][0]
    try:
        return json.loads(choice["message"]["content"])
    except json.JSONDecodeError as e:
        raise RuntimeError(f"bad reply ({choice.get('finish_reason')}): {e}") from e


def expand(cfg, query):
    schema = {
        "type": "object",
        "properties": {
            "terms": {"type": "array", "items": {"type": "string"}, "minItems": 8, "maxItems": 15}
        },
        "required": ["terms"],
    }
    return ask(cfg, EXPAND_PROMPT, query, schema, 200)["terms"]


def pick(cfg, query, cands, n):
    lines = [
        f'[{i}] {c["time"]} {short_path(c["cwd"])} "{c["title"]}" {c["role"]}: {c["excerpt"]}'
        for i, c in enumerate(cands, 1)
    ]
    schema = {
        "type": "object",
        "properties": {"picks": {"type": "array", "maxItems": n, "items": {"type": "integer"}}},
        "required": ["picks"],
    }
    user = f"Looking for: {query}\n\nCandidates:\n" + "\n".join(lines)
    picks = ask(cfg, PICK_PROMPT.format(n=n), user, schema, 32 + 8 * n)["picks"]
    return top_chats([cands[i - 1] for i in picks if 1 <= i <= len(cands)], n)


def top_chats(cands, n):
    out, chats = [], set()
    for c in cands:
        if c["session"] not in chats:
            chats.add(c["session"])
            out.append(dict(c))
        if len(out) >= n:
            break
    return out


def resume_cmd(c):
    tool = "claude -r" if c["source"] == "claude" else "codex resume"
    cd = f"cd {shlex.quote(c['cwd'])} && " if c["cwd"] else ""
    return f"{cd}{tool} {c['session']}"


def short_path(path):
    if not path:
        return "?"
    home = Path.home()
    if not Path(path).is_relative_to(home):
        return path
    rel = Path(path).relative_to(home)
    return "~" if rel == Path() else f"~/{rel}"


def show(results):
    for i, r in enumerate(results, 1):
        print(f"{i}  {r['time']}  {r['source']}  {short_path(r['cwd'])}")
        print(f"   {r['title']}")
        print(f"   {r['excerpt'][:240]}")
        print(f"   {r['resume']}")
        if i < len(results):
            print()


def main():
    ap = argparse.ArgumentParser(
        prog="dove", description="Find a past Claude Code or Codex chat from a vague description."
    )
    ap.add_argument("query", nargs="*", help="what you remember, any words")
    ap.add_argument("-n", "--results", type=int, help="number of chats to return")
    ap.add_argument("-k", "--keyword", action="store_true", help="plain word search, no LLM")
    ap.add_argument("--json", action="store_true", help="print results as JSON")
    ap.add_argument("-v", "--verbose", action="store_true", help="print terms and timings")
    ap.add_argument("--rebuild", action="store_true", help="rebuild the index from scratch")
    ap.add_argument("--config", type=Path, default=CONFIG_PATH, help=f"default {CONFIG_PATH}")
    args = ap.parse_args()
    cfg = load_config(args.config)
    query = " ".join(args.query).strip()
    if not query and not args.rebuild:
        ap.error("say what you remember")
    n = args.results or cfg["search"]["results"]

    def log(msg):
        if args.verbose:
            print(f"dove: {msg}", file=sys.stderr)

    t0 = time.monotonic()
    db = open_index(args.rebuild)
    changed = refresh(db, cfg)
    log(f"index: {changed} files updated in {time.monotonic() - t0:.2f}s")
    if not query:
        return

    # Claude Code sets this in its shell, so a chat never finds itself
    exclude = (
        {os.environ["CLAUDE_CODE_SESSION_ID"]} if "CLAUDE_CODE_SESSION_ID" in os.environ else set()
    )
    words = raw_words(query) or re.findall(r"\w+", query.lower())
    use_llm = not args.keyword
    terms = words
    if use_llm:
        t = time.monotonic()
        try:
            terms = words + expand(cfg, query)
            log(f"terms ({time.monotonic() - t:.2f}s): {', '.join(dict.fromkeys(terms))}")
        except RuntimeError as e:
            print(f"dove: LLM unavailable, word search only: {e}", file=sys.stderr)
            use_llm = False
    t = time.monotonic()
    cands = candidates(db, terms, cfg, exclude)
    log(f"search ({time.monotonic() - t:.3f}s): {len(cands)} candidates")
    results = []
    if cands and use_llm:
        t = time.monotonic()
        try:
            results = pick(cfg, query, cands, n)
            log(f"pick ({time.monotonic() - t:.2f}s)")
        except RuntimeError as e:
            print(f"dove: LLM unavailable, word search only: {e}", file=sys.stderr)
            use_llm = False
    if not use_llm:
        results = top_chats(cands, n)
    results.sort(key=lambda r: r["time"], reverse=True)
    for r in results:
        r["resume"] = resume_cmd(r)
    log(f"total {time.monotonic() - t0:.2f}s")
    if args.json:
        json.dump(results, sys.stdout, indent=2, ensure_ascii=False)
        print()
    elif results:
        show(results)
    else:
        print("nothing found", file=sys.stderr)
        sys.exit(1)
