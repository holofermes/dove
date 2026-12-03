"""dove: find a past Claude Code, Codex, pi or Antigravity CLI chat from a vague description."""

import argparse
import contextlib
import difflib
import hashlib
import http.client
import itertools
import json
import os
import re
import shlex
import shutil
import signal
import sqlite3
import sys
import threading
import time
import tomllib
import unicodedata
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import unquote, urlsplit

HOME = Path.home()
CONFIG_PATH = Path(os.environ.get("XDG_CONFIG_HOME") or HOME / ".config") / "dove" / "config.toml"
INDEX_PATH = Path(os.environ.get("XDG_CACHE_HOME") or HOME / ".cache") / "dove" / "index.sqlite"
SCHEMA_VERSION = 6
SOURCES = ("claude", "codex", "pi", "agy")
UUID_LEN = 36
HISTORY = "history.jsonl"
SLASH_COMMAND = re.compile(r"/[\w:-]+(\s|$)")
CONNECT_TIMEOUT = 3
SCAN_ROWS = 2000
EXCERPT_TOKENS = 64
SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
SLOW = 8  # seconds before the progress line says why it may be slow
LOCK_WAIT = 5  # seconds a search waits for another dove's update before going on
BUILD_WAIT = 600  # seconds a first build or a rebuild waits for another dove's update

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
WRAPPER_TAG = re.compile(r"</?(image|pasted_content)\b[^>]*>")
PASTED = re.compile(r"\[Pasted text #(\d+)[^\]]*\]")
CWD_TAG = re.compile(r"<cwd>([^<]+)</cwd>")
INTERRUPTED = re.compile(r"\[Request interrupted by user[^\]]*\]")
PI_SKILL = re.compile(r'\A<skill name="[^"]*" location="[^"]*">\n.*?\n</skill>', re.S)
PBTXT_STRING = re.compile(rb'(\w+):\s*"((?:[^"\\]|\\.)*)"', re.S)
PBTXT_ESCAPE = re.compile(
    rb"\\(?:([0-7]{1,3})|x([0-9a-fA-F]{1,2})|u([0-9a-fA-F]{4})|U(000[0-9a-fA-F]{5}|0010[0-9a-fA-F]{4})|(.))",
    re.S,
)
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

JSON_HELP = """--json prints a list of chats, best first, each with: rank, session, source, cwd,
title, first and last (UTC), message_count, transcript (null when the file is gone),
deleted (true when the chat can't be resumed), hits, continued_in (the newer chat that
continues it, which resume opens, else null) and resume (the command that reopens the
chat; for a deleted one, the dove --show command that prints what dove kept). hits are
the matching messages, or with no words the last one typed, each with: chat (the chat
or subagent that holds it, for --show), index (for --at), time, role (user, assistant
or subagent) and excerpt.

--show --json prints {chat, messages, subagents}. chat has the fields of a result
except rank, hits and continued_in, plus subagent_of for a subagent. messages are
{index, time, role, text}; subagents are {chat, title, message_count}, and with words
a subagent that has them also lists its messages."""


def version():
    """The version in pyproject.toml when run from the source folder, else the installed one."""
    pyproject = Path(__file__).resolve().parents[2] / "pyproject.toml"
    try:
        with pyproject.open("rb") as f:
            project = tomllib.load(f)["project"]
        if project.get("name") == "dove-cli":
            return project["version"]
    except (OSError, KeyError, tomllib.TOMLDecodeError):
        pass
    from importlib.metadata import PackageNotFoundError
    from importlib.metadata import version as installed

    try:
        return installed("dove-cli")
    except PackageNotFoundError:
        return "unknown"


def die(msg):
    status.clear()
    print(f"dove: {msg}", file=sys.stderr)
    sys.exit(1)


def warn(msg):
    status.clear()
    print(f"dove: {msg}", file=sys.stderr)


class Status:
    """A progress line that rewrites itself on a terminal. Off the terminal only the steps
    marked always are printed, and none when quiet."""

    def __init__(self, live, quiet=False):
        self.live = live
        self.quiet = quiet
        self.text = None
        self.slow_hint = ""
        self.started = 0.0
        self.lock = threading.Lock()
        if live:
            threading.Thread(target=self.spin, daemon=True).start()

    def step(self, text, slow_hint="", always=False):
        if not self.live:
            if always and not self.quiet:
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
        # Ctrl-C belongs to the main thread, which blocks it while workers start
        if hasattr(signal, "pthread_sigmask"):
            signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT})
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
    pi = Path(os.environ.get("PI_CODING_AGENT_DIR") or HOME / ".pi" / "agent").expanduser()
    pi_sessions = os.environ.get("PI_CODING_AGENT_SESSION_DIR")
    agy = HOME / ".gemini" / "antigravity-cli"
    return {
        "claude": [real(claude / "projects")],
        "codex": [real(codex / "sessions"), real(codex / "archived_sessions")],
        "pi": [real(Path(pi_sessions).expanduser() if pi_sessions else pi / "sessions")],
        "agy": [real(agy / "conversations")],
    }


def real(path):
    """The path with symlinks resolved, so a profile reached through a link is read once."""
    try:
        return path.resolve()
    except (OSError, RuntimeError):
        return path


def is_dir(path):
    # a folder that can't be read counts as missing
    try:
        return path.is_dir()
    except OSError:
        return False


def is_file(path):
    try:
        return path.is_file()
    except OSError:
        return False


def history_files(cfg):
    """The prompt histories next to the chat folders: every prompt typed, with its chat id,
    kept after the chat's transcript is gone."""
    found = {}
    for source, roots in cfg["sources"].items():
        # pi keeps no prompt history
        if source == "pi":
            continue
        for root in roots:
            path = root.parent / HISTORY
            if is_file(path):
                found[path] = source
    return found


def check_config(path, cfg):
    llm = cfg["llm"]
    for key in ("url", "model", "api_key_env"):
        if llm[key] is not None and not isinstance(llm[key], str):
            die(f"{path}: [llm] {key} must be a string")
    if llm["url"]:
        u = urlsplit(llm["url"])
        try:
            port = u.port
        except ValueError:
            port = -1
        if u.scheme not in ("http", "https") or not u.hostname or port == -1:
            die(f"{path}: [llm] url must look like http://localhost:8080/v1, not {llm['url']!r}")
    timeout = llm["timeout"]
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
        die(f"{path}: [llm] timeout must be a number of seconds")
    if not isinstance(llm["extra_body"], dict):
        die(f"{path}: [llm] extra_body must be a table")
    if bool(llm["url"]) != bool(llm["model"]):
        die(f"{path}: [llm] needs both url and model")
    for key in DEFAULTS["search"]:
        value = cfg["search"][key]
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            die(f"{path}: [search] {key} must be a positive number")


def load_config(path, explicit):
    cfg = {section: dict(values) for section, values in DEFAULTS.items()}
    cfg["sources"] = default_sources()
    if not path.exists():
        if explicit:
            die(f"no config at {path}")
        return cfg
    try:
        with path.open("rb") as f:
            user = tomllib.load(f)
    except OSError as e:
        die(f"can't read {path}: {e.strerror}")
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
        if not isinstance(user["sources"], dict):
            die(f"{path}: sources must be a [sources] section")
        cfg["sources"] = {}
        for name, value in user["sources"].items():
            if name not in SOURCES:
                die(f"{path}: unknown source {name}, use claude, codex, pi or agy")
            paths = [value] if isinstance(value, str) else value
            if not isinstance(paths, list) or not all(isinstance(p, str) for p in paths):
                die(f"{path}: [sources] {name} must be a folder or a list of folders")
            try:
                cfg["sources"][name] = [real(Path(p).expanduser()) for p in paths]
            except RuntimeError as e:
                die(f"{path}: [sources] {name}: {e}")
            for folder in cfg["sources"][name]:
                if not folder.is_absolute():
                    die(f"{path}: [sources] {name} needs full paths, like ~/.claude/projects")
        if not any(cfg["sources"].values()):
            die(f"{path}: [sources] lists no folders")
    check_config(path, cfg)
    return cfg


# ---- index ----


def clean(text):
    text = WRAPPER_TAG.sub("", NOISE_BLOCK.sub("", text)).strip()
    # Codex sends AGENTS.md to the model as a user message
    if text.startswith("# AGENTS.md instructions"):
        return ""
    return text


def block_text(content):
    if isinstance(content, list):
        content = "\n".join(
            p["text"]
            for p in content
            if isinstance(p, dict) and p.get("type") == "text" and isinstance(p.get("text"), str)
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
        meta["title"], meta["custom_title"] = string(rec["customTitle"]), True
        return
    if kind == "ai-title" and rec.get("aiTitle") and not meta["custom_title"]:
        meta["title"] = string(rec["aiTitle"])
        return
    if kind not in ("user", "assistant"):
        return
    if rec.get("isMeta") or rec.get("isCompactSummary"):
        return
    # a subagent's own transcript is all sidechain; in a main chat, sidechains are noise
    if rec.get("isSidechain") and not meta["parent"]:
        return
    role = "subagent" if meta["parent"] else kind
    text = clean(block_text((rec.get("message") or {}).get("content")))
    # Claude Code's own line for an Esc press, stored as a user message
    if INTERRUPTED.fullmatch(text):
        return
    add_msg(meta, msgs, rec.get("timestamp"), role, text, rec.get("cwd"))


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
            meta["cwd"] = meta["cwd"] or string(payload.get("cwd"))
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
        c["text"]
        for c in item.get("content") or []
        if isinstance(c, dict)
        and c.get("type") in ("input_text", "output_text")
        and isinstance(c.get("text"), str)
    )
    if not meta["cwd"]:
        found = CWD_TAG.search(text)
        meta["cwd"] = string(found.group(1).strip()) if found else None
    add_msg(meta, msgs, ts, role, clean(text), None)


def parse_pi(raw, meta, msgs):
    if b'"role":"assistant"' in raw and b'"type":"text"' not in raw:
        return
    wanted = (b'"type":"session', b'"role":"user"', b'"role":"assistant"')
    if not any(w in raw for w in wanted):
        return
    rec = json.loads(raw)
    kind = rec.get("type")
    if kind == "session":
        meta["cwd"] = meta["cwd"] or string(rec.get("cwd"))
        return
    # the name given with /name or --name
    if kind == "session_info" and rec.get("name"):
        meta["title"], meta["custom_title"] = string(rec["name"]), True
        return
    if kind != "message":
        return
    msg = rec.get("message") or {}
    role = msg.get("role")
    if role not in ("user", "assistant"):
        return
    text = block_text(msg.get("content"))
    if role == "user":
        # /skill:name puts the skill's file before what was typed
        text = PI_SKILL.sub("", text)
    add_msg(meta, msgs, rec.get("timestamp"), role, clean(text), None)


# agy keeps a chat in a sqlite file, with one protobuf message for the chat and one for each
# step of it. The numbers are from the message definitions inside the agy binary, 1.5.22
AGY_USER, AGY_ASSISTANT = 14, 15  # the step_type of a typed message and of a model turn
AGY_FORMAT = 0  # the step_format these numbers hold for
AGY_HEADLESS = 2  # the interaction mode of agy -p
AGY_CHAT = {"created": (2,), "parent": (5,), "folder": (7,), "mode": (25,)}
AGY_SUBAGENT = {"title": (8, 2), "prompt": (8, 3)}
AGY_STEP = {"time": (5, 1), AGY_USER: (19, 2), AGY_ASSISTANT: (20, 1)}


def pb_varint(buf, pos):
    value = shift = 0
    while True:
        byte = buf[pos]
        pos += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, pos
        shift += 7


def pb_fields(buf):
    """The fields of a protobuf message as (number, value): a whole number as it is, text
    or a message as bytes, a fixed-width number as None."""
    pos = 0
    while pos < len(buf):
        key, pos = pb_varint(buf, pos)
        kind = key & 7
        if kind == 0:
            value, pos = pb_varint(buf, pos)
        elif kind == 2:
            size, pos = pb_varint(buf, pos)
            value, pos = buf[pos : pos + size], pos + size
        elif kind in (1, 5):
            value, pos = None, pos + (8 if kind == 1 else 4)
        else:
            raise ValueError("not a protobuf message")
        if pos > len(buf):
            raise ValueError("protobuf message cut short")
        yield key >> 3, value


def pb_get(buf, path):
    """The first value at a path of field numbers, or None."""
    for number in path:
        if not isinstance(buf, bytes):
            return None
        buf = next((value for n, value in pb_fields(buf) if n == number), None)
    return buf


def pb_text(buf, path):
    value = pb_get(buf, path)
    return value.decode("utf-8", "replace") if isinstance(value, bytes) else None


def pb_time(buf, path):
    """A protobuf Timestamp, seconds and nanoseconds, as the UTC text the index keeps."""
    seconds, nanos = pb_get(buf, (*path, 1)), pb_get(buf, (*path, 2))
    if not isinstance(seconds, int):
        return None
    return utc_text(seconds + (nanos if isinstance(nanos, int) else 0) / 1e9)


def uri_folder(uri):
    """The folder a file:// URI names; None for any other kind."""
    parts = urlsplit(uri or "")
    path = unquote(parts.path)
    if parts.scheme != "file" or not path:
        return None
    # file:///C:/Users/me on Windows
    if re.match(r"/[A-Za-z]:", path):
        path = path[1:]
    return str(Path(path))


def agy_title_file(path):
    """agy keeps a chat's title apart from the chat, in annotations/<id>.pbtxt"""
    path = Path(path)
    return path.parent.parent / "annotations" / f"{path.stem}.pbtxt"


def agy_title(path):
    try:
        raw = agy_title_file(path).read_bytes()
    except OSError:
        return None

    def plain(m):
        octal, hexa, short, long, char = m.groups()
        if octal or hexa:
            return bytes([int(octal, 8) & 0xFF if octal else int(hexa, 16)])
        if short or long:
            return chr(int(short or long, 16)).encode("utf-8", "replace")
        return {b"n": b"\n", b"r": b"\r", b"t": b"\t"}.get(char, char)

    for key, value in PBTXT_STRING.findall(raw):
        if key == b"title":
            return PBTXT_ESCAPE.sub(plain, value).decode("utf-8", "replace") or None
    return None


def open_agy(path):
    """The chat's sqlite file, opened without writing next to it. With steps waiting in its
    -wal file agy is at work and has the files a reader needs. With none the main file
    holds it all and is read as it is: a plain read-only open would leave a -shm file."""
    uri = Path(path).resolve().as_uri()
    modes = ("mode=ro", "immutable=1") if file_size(f"{path}-wal") else ("immutable=1",)
    for mode in modes:
        try:
            db = sqlite3.connect(f"{uri}?{mode}", uri=True, timeout=1)
            db.execute("SELECT count(*) FROM sqlite_master").fetchone()
            return db
        except sqlite3.Error as e:
            error = e
    raise error


def scan_agy(path):
    """Read an agy chat whole. Its steps can change after they are written, so the next
    read starts over instead of going on from where this one stopped."""
    meta, msgs = new_meta(), []
    unread = "agy", path, 0, 0, None, None
    try:
        db = open_agy(path)
    except (sqlite3.Error, OSError):
        # unreadable now; with no record of it, the next run tries again
        return unread
    try:
        chat = db.execute("SELECT data FROM trajectory_metadata_blob WHERE id = 'main'").fetchone()
        steps = db.execute(
            "SELECT step_type, step_format, step_payload FROM steps "
            "WHERE step_type IN (?, ?) ORDER BY idx",
            (AGY_USER, AGY_ASSISTANT),
        ).fetchall()
    except sqlite3.Error as e:
        if "no such" not in str(e):
            return unread
        # a table or column is gone: a layout dove doesn't know
        meta["unreadable"] = True
        return "agy", path, 0, 0, meta, msgs
    finally:
        db.close()
    chat = chat[0] if chat and isinstance(chat[0], bytes) else b""
    try:
        meta["parent"] = pb_text(chat, AGY_CHAT["parent"]) or None
        meta["cwd"] = uri_folder(pb_text(chat, AGY_CHAT["folder"]))
        meta["headless"] = pb_get(chat, AGY_CHAT["mode"]) == AGY_HEADLESS
        if meta["parent"]:
            # a subagent's task is in its chat record, not in a step
            meta["title"] = pb_text(chat, AGY_SUBAGENT["title"]) or None
            prompt = pb_text(chat, AGY_SUBAGENT["prompt"]) or ""
            add_msg(meta, msgs, pb_time(chat, AGY_CHAT["created"]), "subagent", clean(prompt), None)
        else:
            meta["title"] = agy_title(path)
    except (ValueError, IndexError, OverflowError, OSError):
        meta["unreadable"] = True
        return "agy", path, 0, 0, meta, []
    typed = 0
    for kind, fmt, payload in steps:
        typed += kind == AGY_USER
        if fmt != AGY_FORMAT or not isinstance(payload, bytes):
            continue
        try:
            ts = pb_time(payload, AGY_STEP["time"])
            text = pb_text(payload, AGY_STEP[kind]) or ""
        except (ValueError, IndexError, OverflowError, OSError):
            continue
        role = "user" if kind == AGY_USER else "assistant"
        add_msg(meta, msgs, ts, "subagent" if meta["parent"] else role, clean(text), None)
    # typed messages that all came out empty: the layout changed
    meta["unreadable"] = bool(typed) and not msgs
    return "agy", path, 0, 0, meta, msgs


def string(value):
    """A field as text: anything but a string counts as missing, and lone surrogates, which
    some transcripts carry, become ? since sqlite can't store them."""
    if not isinstance(value, str):
        return None
    return value.encode("utf-8", "replace").decode("utf-8")


def add_msg(meta, msgs, ts, role, text, cwd):
    text, ts, cwd = string(text), string(ts), string(cwd)
    if not text or not ts:
        return
    try:
        parse_ts(ts)
    except ValueError:
        return
    meta["cwd"] = meta["cwd"] or cwd
    if role == "user" and not meta["first_user"]:
        meta["first_user"] = " ".join(text.split())[:100]
    msgs.append((text, ts, role))


def parse_history(source, path, raw, prompts):
    """One line of a prompt history: Claude Code's and agy's have the folder, Codex's only
    the chat."""
    rec = json.loads(raw)
    if source == "claude":
        sid, text, cwd = rec.get("sessionId"), rec.get("display"), rec.get("project")
        ts = rec.get("timestamp", 0) / 1000
        if isinstance(text, str):
            text = unpaste(path, text, rec.get("pastedContents") or {})
    elif source == "agy":
        if rec.get("type") == "slash_command":
            return
        sid, text, cwd = rec.get("conversationId"), rec.get("display"), rec.get("workspace")
        ts = rec.get("timestamp", 0) / 1000
    else:
        sid, text, cwd, ts = rec.get("session_id"), rec.get("text"), None, rec.get("ts", 0)
    if not isinstance(sid, str) or not isinstance(text, str) or SLASH_COMMAND.match(text):
        return
    text = clean(text)
    if text and ts:
        prompts.append((sid, text, utc_text(ts), cwd))


def utc_text(seconds):
    """Seconds since 1970 as the UTC text the index keeps."""
    iso = datetime.fromtimestamp(seconds, UTC).isoformat(timespec="milliseconds")
    return iso.replace("+00:00", "Z")


def unpaste(path, text, pasted):
    """Put pasted text back in place of its [Pasted text #N] stand-in; long pastes live in
    the paste cache by hash."""

    def content(m):
        item = pasted.get(m.group(1)) or {}
        if isinstance(item.get("content"), str):
            return item["content"]
        if isinstance(item.get("contentHash"), str):
            cached = Path(path).parent / "paste-cache" / f"{item['contentHash']}.txt"
            try:
                return cached.read_text(errors="replace")
            except OSError:
                pass
        return m.group(0)

    return PASTED.sub(content, text)


def subagent_parent(path):
    """The chat a subagent ran in: <chat>/subagents/[workflows/<run>/]agent-<id>.jsonl"""
    parts = Path(path).parts
    if "subagents" not in parts:
        return None
    return parts[len(parts) - 1 - parts[::-1].index("subagents") - 1]


def is_history(path):
    return Path(path).name == HISTORY


def new_meta():
    return {
        "cwd": None,
        "title": None,
        "custom_title": False,
        "first_user": None,
        "headless": False,
        "start": None,
        "parent": None,
        "unreadable": False,
    }


def scan(job):
    """Parse a session file from a byte offset up to its last complete line."""
    source, path, offset = job
    if source == "agy" and not is_history(path):
        return scan_agy(path)
    try:
        with open(path, "rb") as f:
            f.seek(offset)
            data = f.read()
    except OSError:
        # unreadable now; with no record of it, the next run tries again
        return source, path, offset, offset, None, None
    end = data.rfind(b"\n") + 1
    meta = new_meta()
    meta["parent"] = subagent_parent(path) if source == "claude" else None
    if meta["parent"]:
        try:
            info = json.loads(Path(path).with_suffix(".meta.json").read_text())
            meta["title"] = string(info.get("description")) or None
        except (OSError, ValueError, AttributeError):
            pass
    msgs = []
    for raw in data[:end].split(b"\n"):
        if raw:
            try:
                if is_history(path):
                    parse_history(source, path, raw, msgs)
                elif source == "claude":
                    parse_claude(raw, meta, msgs)
                elif source == "pi":
                    parse_pi(raw, meta, msgs)
                else:
                    parse_codex(raw, meta, msgs)
            except (ValueError, AttributeError, TypeError, OverflowError, OSError):
                continue
    return source, path, offset, offset + end, meta, msgs


def session_id(source, path):
    stem = Path(path).stem
    # pi names the file <time>_<id>, and --session-id lets the user pick the id
    if source == "pi":
        return stem.partition("_")[2] or stem
    # Claude Code and Codex end the file name with the session UUID; a subagent's is agent-<id>
    return stem[-UUID_LEN:]


def list_files(cfg):
    files = []
    for source, roots in cfg["sources"].items():
        for root in roots:
            if not is_dir(root):
                continue
            if source == "claude":
                files += [(source, p) for p in root.glob("*/*.jsonl")]
                files += [(source, p) for p in root.glob("*/*/subagents/**/agent-*.jsonl")]
            elif source == "pi":
                # a folder per project, except in a session folder given to pi
                files += [(source, p) for p in root.glob("*.jsonl")]
                files += [(source, p) for p in root.glob("*/*.jsonl")]
            elif source == "agy":
                files += [(source, p) for p in root.glob("*.db")]
            else:
                files += [(source, p) for p in root.rglob("rollout-*.jsonl")]
    files += [(source, p) for p, source in history_files(cfg).items()]
    # a folder listed twice is read once
    return list(dict.fromkeys(files))


def scope(cfg):
    """The folders and prompt histories of this config: results come only from these, so
    another profile's chats or a folder left out of the config stay out."""
    roots = [root for roots in cfg["sources"].values() for root in roots]
    folders = sorted({str(root).rstrip(os.sep) + os.sep for root in roots})
    return folders, sorted({str(root.parent / HISTORY) for root in roots})


def msg_key(ts, role, text):
    """Same message in two transcripts: a continued or forked chat copies it verbatim."""
    digest = hashlib.blake2b(f"{ts}\0{role}\0{text}".encode(), digest_size=8).digest()
    return int.from_bytes(digest, "big", signed=True)


SCHEMA = f"""
CREATE TABLE files(path TEXT PRIMARY KEY, size INT, mtime INT, offset INT);
CREATE TABLE copies(session TEXT, path TEXT, PRIMARY KEY(session, path));
CREATE INDEX copies_path ON copies(path);
CREATE TABLE sessions(id TEXT PRIMARY KEY, source TEXT, path TEXT, cwd TEXT, title TEXT,
    custom_title INT, first_user TEXT, first_ts TEXT, last_ts TEXT, messages INT, headless INT,
    parent TEXT);
CREATE INDEX sessions_path ON sessions(path);
CREATE INDEX sessions_parent ON sessions(parent);
CREATE TABLE meta(id INTEGER PRIMARY KEY, session TEXT, seq INT, ts TEXT, role TEXT, key INT);
CREATE INDEX meta_session ON meta(session, seq);
CREATE INDEX meta_key ON meta(key);
CREATE TABLE links(a TEXT, b TEXT, PRIMARY KEY(a, b));
CREATE VIRTUAL TABLE msgs USING fts5(text, tokenize='porter unicode61');
CREATE VIRTUAL TABLE chats USING fts5(text, tokenize='porter unicode61');
CREATE VIRTUAL TABLE vocab USING fts5vocab(msgs, row);
PRAGMA user_version={SCHEMA_VERSION};
"""
TABLES = ("files", "copies", "sessions", "meta", "links", "msgs", "chats", "vocab")


def index_files():
    return [INDEX_PATH.with_name(INDEX_PATH.name + s) for s in ("", "-wal", "-shm")]


def connect(wait):
    INDEX_PATH.parent.mkdir(parents=True, exist_ok=True)
    INDEX_PATH.parent.chmod(0o700)
    old = os.umask(0o077)
    try:
        db = sqlite3.connect(INDEX_PATH, timeout=wait, isolation_level=None)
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


def is_readonly(e):
    return any(s in str(e) for s in ("readonly", "unable to open", "disk I/O", "is full"))


def is_locked(e):
    return "locked" in str(e)


def open_index(cfg, rebuild):
    """Open the index and bring it up to date, rebuilding it once if it is unreadable."""
    wait = LOCK_WAIT
    while True:
        try:
            return wait_and_update(cfg, rebuild, wait)
        except OSError as e:
            reason = e.strerror or str(e)
        except sqlite3.DatabaseError as e:
            if is_locked(e) and wait == BUILD_WAIT:
                die("the index is still locked by another dove; try again when it finishes")
            if is_locked(e):
                # a search goes on with the index as it is; a first build or a rebuild waits
                found = None if rebuild else stale("another dove is updating it")
                if found:
                    return found
                status.step("waiting for another dove to finish updating the index", always=True)
                wait = BUILD_WAIT
                continue
            if is_corrupt(e):
                warn(f"index unreadable ({e}), rebuilding")
                for f in index_files():
                    f.unlink(missing_ok=True)
                return wait_and_update(cfg, True, BUILD_WAIT)
            if not is_readonly(e):
                raise
            reason = str(e)
        found = None if rebuild else stale(reason)
        if found:
            return found
        die(f"can't write the index in {INDEX_PATH.parent}: {reason}")


def wait_and_update(cfg, rebuild, seconds):
    """Bring the index up to date, waiting up to seconds for another dove's update. The wait
    goes in one-second steps: Ctrl-C can't get through sqlite's own wait."""
    deadline = time.monotonic() + seconds
    while True:
        db = None
        try:
            db = connect(1)
            return db, update(db, cfg, rebuild)
        except sqlite3.OperationalError as e:
            if db:
                db.close()
            if not is_locked(e) or time.monotonic() >= deadline:
                raise


def read_only():
    """The index opened for reading, or None when it is missing or from another version."""
    try:
        if not INDEX_PATH.exists():
            return None
    except OSError:
        return None
    uri = INDEX_PATH.resolve().as_uri()
    # read-only WAL needs the -shm file; immutable reads the main file as it is
    for mode in ("mode=ro", "immutable=1"):
        try:
            db = sqlite3.connect(f"{uri}?{mode}", uri=True)
            if db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
                db.close()
                return None
            db.execute("SELECT count(*) FROM sessions").fetchone()
            return db
        except sqlite3.DatabaseError:
            continue
    return None


def stale(reason):
    """Search the index as it is when it can't be written, as in an agent's sandbox."""
    db = read_only()
    if not db:
        return None
    try:
        updated = max(f.stat().st_mtime for f in index_files() if f.exists())
        last = datetime.fromtimestamp(updated).strftime("%Y-%m-%d %H:%M")
    except OSError:
        last = "its last update"
    warn(f"can't update the index in {INDEX_PATH.parent} ({reason}), searching it as of {last}")
    return db, 0


def update(db, cfg, rebuild):
    # one writer at a time; readers keep working thanks to WAL
    db.execute("BEGIN IMMEDIATE")
    try:
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            die(f"the index in {INDEX_PATH.parent} is from a newer dove, update this one")
        if version != SCHEMA_VERSION:
            for t in TABLES:
                db.execute(f"DROP TABLE IF EXISTS {t}")
            for stmt in SCHEMA.split(";"):
                if stmt.strip():
                    db.execute(stmt)
        elif rebuild:
            # chats whose transcripts are gone, and those of other profiles, stay: this run
            # can't read them again
            status.step("clearing the index for the rebuild")
            folders, histories = scope(cfg)
            paths = [
                path
                for (path,) in db.execute("SELECT path FROM files").fetchall()
                if (path in histories or any(path.startswith(f) for f in folders))
                and Path(path).exists()
            ]
            # a history may have been trimmed: read it again, keeping the prompts already stored
            for path in filter(is_history, paths):
                db.execute("DELETE FROM files WHERE path = ?", (path,))
            forget_paths(db, [p for p in paths if not is_history(p)])
        changed = refresh(db, cfg, rebuild)
        db.execute("COMMIT")
    except BaseException:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise
    return changed


@contextlib.contextmanager
def sigint_held():
    if not hasattr(signal, "pthread_sigmask"):
        yield
        return
    old = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT})
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, old)


def refresh(db, cfg, rebuild):
    known = {
        p: (s, m, o) for p, s, m, o in db.execute("SELECT path, size, mtime, offset FROM files")
    }
    jobs, listed = [], {}
    for source, path in list_files(cfg):
        key = str(path)
        listed[key] = source
        try:
            size, mtime = file_state(source, key)
        except OSError:
            continue
        old = known.get(key)
        if old and old[0] == size and old[1] == mtime:
            continue
        offset = old[2] if old and size >= old[0] else 0
        # a history cut down keeps its chats; store_history skips what it already has. An agy
        # chat is read whole and takes the place of what is stored once it has been read
        if offset == 0 and old and not is_history(key) and source != "agy":
            forget_path(db, key)
        jobs.append((source, key, offset, size, mtime))
    # the chats of files gone from disk or left out of this config stay, as a deleted chat
    # lives only here. A chat stored from a copy that is now gone is read again from another
    queued = {job[1] for job in jobs}
    others = db.execute(
        "SELECT c.path, s.path FROM copies c JOIN sessions s ON s.id = c.session "
        "WHERE c.path != s.path"
    ).fetchall()
    for key, holder in others:
        if key not in listed or key in queued or is_history(key) or file_size(holder) is not None:
            continue
        try:
            size, mtime = file_state(listed[key], key)
        except OSError:
            continue
        jobs.append((listed[key], key, 0, size, mtime))
        queued.add(key)
    if not jobs:
        return 0
    if rebuild and len(jobs) > 20:
        status.step(f"reading all {len(jobs)} chats again", always=True)
    elif not known and len(jobs) > 20:
        status.step(
            f"building the index of {len(jobs)} chats, only the first run takes this long",
            always=True,
        )
    else:
        status.step(f"indexing {len(jobs)} chats")
    stats = {key: (size, mtime) for _, key, _, size, mtime in jobs}
    work = sorted((j[:3] for j in jobs), key=lambda j: -stats[j[1]][0])
    if len(work) > 4:
        # Ctrl-C goes to the whole process group. The workers ignore it, and this process
        # blocks it while they start so none gets it before it can ignore it
        pool = None
        try:
            with sigint_held():
                pool = ProcessPoolExecutor(
                    initializer=signal.signal, initargs=(signal.SIGINT, signal.SIG_IGN)
                )
                pending = pool.map(scan, work)
            results = list(pending)
        except BrokenProcessPool:
            # a worker died, likely short of memory: read them here, one at a time
            pool.shutdown(wait=False, cancel_futures=True)
            results = [scan(j) for j in work]
        except BaseException:
            if pool:
                pool.shutdown(wait=False, cancel_futures=True)
            raise
        pool.shutdown()
    else:
        results = [scan(j) for j in work]
    # transcripts first: a prompt history only fills in chats whose transcript is gone
    results.sort(key=lambda r: is_history(r[1]))
    first_new = db.execute("SELECT coalesce(max(id), 0) + 1 FROM meta").fetchone()[0]
    ids = itertools.count(first_new)
    unreadable, failed = [], []
    for source, key, start, new_offset, meta, msgs in results:
        if msgs is None:
            continue
        # one transcript that can't be stored leaves the rest of the update standing
        db.execute("SAVEPOINT file")
        try:
            size, mtime = stats[key]
            db.execute(
                "INSERT OR REPLACE INTO files VALUES (?, ?, ?, ?)", (key, size, mtime, new_offset)
            )
            if is_history(key):
                store_history(db, source, key, msgs, ids)
            elif meta["unreadable"]:
                # what is stored of the chat stays
                unreadable.append(key)
            else:
                store_transcript(db, source, key, start, size, meta, msgs, ids)
            if (
                not msgs
                and start == 0
                and size > 50_000
                and source != "agy"
                and not (meta["parent"] or meta["headless"])
            ):
                unreadable.append(key)
            db.execute("RELEASE file")
        except (sqlite3.Error, ValueError, TypeError) as e:
            # a full disk or a lost transaction ends the update; the caller decides what next
            if not db.in_transaction or is_readonly(e):
                raise
            db.execute("ROLLBACK TO file")
            db.execute("RELEASE file")
            failed.append((key, e))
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
    if failed:
        key, e = failed[0]
        warn(
            f"{len(failed)} transcripts could not be indexed, the next run tries again: {key}: {e}"
        )
    return len(jobs)


def store_transcript(db, source, key, start, size, meta, msgs, ids):
    sid = session_id(source, key)
    db.execute("INSERT OR IGNORE INTO copies VALUES (?, ?)", (sid, key))
    row = db.execute(
        "SELECT messages, headless, path FROM sessions WHERE id = ?", (sid,)
    ).fetchone()
    if row and is_history(row[2]):
        # the transcript replaces the prompts kept from a history
        forget(db, sid)
        row = None
    elif row and row[2] != key:
        held, same = file_size(row[2]), same_file(row[2], key)
        if held is not None and not same and size <= held:
            # the same chat in two folders, as in a backup or a copied profile: the larger
            # copy is the one stored. This one is read whole whenever it changes, to see
            # whether it has grown past the other
            db.execute("UPDATE files SET offset = 0 WHERE path = ?", (key,))
            return
        if start:
            # only the new part of this copy is at hand: read it whole next time
            db.execute("DELETE FROM files WHERE path = ?", (key,))
            return
        # this copy takes over from one that is gone, smaller, or this same file under
        # another name; a file that moved, as when Codex archives a chat, is gone
        if held is None or same:
            db.execute("DELETE FROM files WHERE path = ?", (row[2],))
        else:
            db.execute("UPDATE files SET offset = 0 WHERE path = ?", (row[2],))
        forget(db, sid)
        row = None
    elif row and source == "agy":
        # read whole, it takes the place of what is stored
        forget(db, sid)
        row = None
    if meta["headless"] or (row and row[1]):
        forget(db, sid)
        db.execute(
            "INSERT INTO sessions(id, source, path, headless) VALUES (?, ?, ?, 1)",
            (sid, source, key),
        )
        return
    store(db, sid, source, key, meta, msgs, row[0] if row else 0, ids)


def file_size(path):
    try:
        return Path(path).stat().st_size
    except OSError:
        return None


def file_state(source, path):
    """Size and change time of a chat's file, to tell when to read it again. An agy chat
    has its newest steps in a -wal file until agy folds them in, and its title in a file of
    its own, so those count too."""
    st = Path(path).stat()
    size, mtime = st.st_size, st.st_mtime_ns
    if source == "agy" and not is_history(path):
        for extra in (Path(f"{path}-wal"), agy_title_file(path)):
            try:
                st = extra.stat()
            except OSError:
                continue
            size, mtime = size + st.st_size, max(mtime, st.st_mtime_ns)
    return size, mtime


def same_file(a, b):
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def store(db, sid, source, key, meta, msgs, base, ids):
    times = [ts for _, ts, _ in msgs]
    db.execute(
        """INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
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
            messages = sessions.messages + excluded.messages,
            parent = coalesce(sessions.parent, excluded.parent)""",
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
            meta["parent"],
        ),
    )
    rows = [(next(ids), base + n, text, ts, role) for n, (text, ts, role) in enumerate(msgs)]
    db.executemany(
        "INSERT INTO meta VALUES (?, ?, ?, ?, ?, ?)",
        [(i, sid, seq, ts, role, msg_key(ts, role, text)) for i, seq, text, ts, role in rows],
    )
    db.executemany("INSERT INTO msgs(rowid, text) VALUES (?, ?)", [(r[0], r[2]) for r in rows])
    if not meta["parent"]:
        index_chat(db, sid)


def store_history(db, source, key, prompts, ids):
    """Prompts of chats dove has no transcript of: deleted before dove saw them."""
    by_chat = {}
    for sid, text, ts, cwd in prompts:
        by_chat.setdefault(sid, []).append((text, ts, cwd))
    for sid, lines in by_chat.items():
        db.execute("INSERT OR IGNORE INTO copies VALUES (?, ?)", (sid, key))
        row = db.execute("SELECT messages, path FROM sessions WHERE id = ?", (sid,)).fetchone()
        if row and row[1] != key:
            continue
        meta = {"cwd": None, "title": None, "custom_title": False, "first_user": None}
        meta["parent"], msgs = None, []
        for text, ts, cwd in lines:
            add_msg(meta, msgs, ts, "user", text, cwd)
        if row:
            # a history cut down from the front is read again: keep what is already here
            have = {k for (k,) in db.execute("SELECT key FROM meta WHERE session = ?", (sid,))}
            msgs = [m for m in msgs if msg_key(m[1], m[2], m[0]) not in have]
            if not msgs:
                continue
        store(db, sid, source, key, meta, msgs, row[0] if row else 0, ids)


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


def forget_paths(db, paths):
    """Drop the chats of many files at once, and the files, as a rebuild does."""
    db.execute("CREATE TEMP TABLE IF NOT EXISTS dropped(path TEXT PRIMARY KEY)")
    db.execute("DELETE FROM dropped")
    db.executemany("INSERT OR IGNORE INTO dropped VALUES (?)", [(p,) for p in paths])
    chats = "SELECT id FROM sessions WHERE path IN dropped"
    db.execute(f"DELETE FROM msgs WHERE rowid IN (SELECT id FROM meta WHERE session IN ({chats}))")
    db.execute(
        "DELETE FROM chats WHERE rowid IN (SELECT rowid FROM sessions WHERE path IN dropped)"
    )
    db.execute(f"DELETE FROM links WHERE a IN ({chats}) OR b IN ({chats})")
    db.execute(f"DELETE FROM meta WHERE session IN ({chats})")
    db.execute("DELETE FROM sessions WHERE path IN dropped")
    db.execute("DELETE FROM files WHERE path IN dropped")
    db.execute("DELETE FROM copies WHERE path IN dropped")


def forget_path(db, path):
    for (sid,) in db.execute("SELECT id FROM sessions WHERE path = ?", (path,)).fetchall():
        forget(db, sid)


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

    Common words are left out, as a fix to one would match too many chats."""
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


class Lineage:
    """Which chat continues which. A chat continued or resumed into a new one has all of its
    messages copied there; a fork copies only those from before the fork, and unrelated chats
    can share a stray message, so only a chat that holds every message of another continues
    it. A subagent goes with the chat it ran in."""

    def __init__(self, db):
        shared = db.execute(
            """SELECT l.a, l.b, count(DISTINCT n.key) FROM links l
            JOIN sessions sa ON sa.id = l.a AND sa.parent IS NULL
            JOIN sessions sb ON sb.id = l.b AND sb.parent IS NULL
            JOIN meta n ON n.session = l.a JOIN meta o ON o.session = l.b AND o.key = n.key
            GROUP BY l.a, l.b"""
        ).fetchall()
        chats = list({c for a, b, _ in shared for c in (a, b)})
        marks = ",".join("?" * len(chats))
        size = dict(
            db.execute(
                f"SELECT session, count(DISTINCT key) FROM meta WHERE session IN ({marks}) "
                "GROUP BY session",
                chats,
            )
        )
        # held[x]: the chats that hold every message of x
        self.held = {}
        for a, b, n in shared:
            if n == size.get(a):
                self.held.setdefault(a, set()).add(b)
            if n == size.get(b):
                self.held.setdefault(b, set()).add(a)
        self.parent = dict(db.execute("SELECT id, parent FROM sessions WHERE parent IS NOT NULL"))
        self.last = dict(db.execute("SELECT id, coalesce(last_ts, '') FROM sessions"))

    def main(self, sid):
        return self.parent.get(sid, sid)

    def head(self, sid):
        """The newest chat that continues this one, or the chat itself."""
        sid = self.main(sid)
        return max([sid, *self.held.get(sid, ())], key=lambda c: (self.last.get(c, ""), c))

    def later(self, sid):
        """The chats that continue this one, newest first."""
        return sorted(
            self.held.get(self.main(sid), ()), key=lambda c: (self.last.get(c, ""), c), reverse=True
        )

    def within(self, sids):
        """These chats, the ones they continue, and their subagents: a search from inside a
        chat leaves them out, as their messages are already in it. Forks of the same chat
        stay in."""
        mains = {self.main(s) for s in sids}
        mains |= {c for c, holders in self.held.items() if holders & mains}
        return mains | {sub for sub, chat in self.parent.items() if chat in mains}


def main_chat(db, sid):
    """The chat itself, or for a subagent the chat it ran in."""
    row = db.execute(
        "SELECT p.id FROM sessions s JOIN sessions p ON p.id = s.parent WHERE s.id = ?", (sid,)
    ).fetchone()
    return row[0] if row else sid


def like_literal(text):
    """The text for LIKE ? ESCAPE '\\', with % and _ matched as they are."""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def filters(flt, ts_column):
    where, params = ["sessions.headless = 0"], []
    folders, histories = flt["scope"]
    tests = ["substr(copies.path, 1, ?) = ?"] * len(folders)
    tests.append(f"copies.path IN ({','.join('?' * len(histories))})")
    # a chat counts when any copy of it is in a folder this config reads: one copied into a
    # second profile is stored once but found through either
    where.append(
        "EXISTS (SELECT 1 FROM copies WHERE copies.session = sessions.id AND "
        f"({' OR '.join(tests)}))"
    )
    for folder in folders:
        params += [len(folder), folder]
    params += histories
    if flt.get("source"):
        where.append("sessions.source = ?")
        params.append(flt["source"])
    if flt.get("folder"):
        where.append("sessions.cwd LIKE ? ESCAPE '\\'")
        params.append(f"%{like_literal(flt['folder'])}%")
    if flt.get("here"):
        here = flt["here"].rstrip(os.sep) or os.sep
        under = here if here.endswith(os.sep) else here + os.sep
        where.append("(sessions.cwd = ? OR substr(sessions.cwd, 1, ?) = ?)")
        params += [here, len(under), under]
    if flt.get("since"):
        where.append(f"{ts_column} >= ?")
        params.append(flt["since"])
    return where, params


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
    line = Lineage(db)
    skip = line.within(exclude)
    where, params = filters(flt, "meta.ts")
    where, params = ["msgs MATCH ?", *where], [query, *params]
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
            line.head(s)
            for (s,) in db.execute(
                "SELECT sessions.id FROM chats JOIN sessions ON sessions.rowid = chats.rowid "
                "WHERE chats MATCH ?",
                (tq,),
            )
        }
        if tq
        else set()
    )
    # a continued chat shows once, through the copy that matched best; a subagent shows as
    # the chat it ran in
    order, owner, hits = [], {}, {}
    for mid, sid in rows:
        if sid in skip:
            continue
        group = line.head(sid)
        if group not in owner:
            order.append(group)
            owner[group], hits[group] = sid, []
        if sid == owner[group] and len(hits[group]) < per_chat:
            hits[group].append(mid)
    order.sort(key=lambda g: g not in titled)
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
        shown = main_chat(db, owner[group])
        info = session_info(db, shown)
        later = [c for c in line.later(shown) if c not in skip]
        info["resume_session"], info["deleted"] = target(db, shown, later, flt["scope"])
        info["hits"], seen = [], set()
        for mid in hits[group]:
            seq, ts, role, excerpt = detail[mid]
            if excerpt not in seen:
                seen.add(excerpt)
                info["hits"].append(
                    {
                        "chat": owner[group],
                        "index": seq,
                        "time": ts,
                        "role": role,
                        "excerpt": excerpt,
                    }
                )
        chats.append(info)
    return chats


def recent(db, flt, exclude, n):
    """The chats worked in last, newest first."""
    line = Lineage(db)
    skip = line.within(exclude)
    where, params = filters(flt, "sessions.last_ts")
    where.append("sessions.parent IS NULL")
    ids = db.execute(
        f"SELECT id FROM sessions WHERE {' AND '.join(where)} ORDER BY last_ts DESC", params
    ).fetchall()
    chats, shown = [], set()
    for (sid,) in ids:
        group = line.head(sid)
        if sid in skip or group in shown:
            continue
        # what was typed last, else said last
        last = db.execute(
            """SELECT seq, ts, role, text FROM meta JOIN msgs ON msgs.rowid = meta.id
            WHERE meta.session = ? ORDER BY role = 'user' DESC, seq DESC LIMIT 1""",
            (sid,),
        ).fetchone()
        if not last:
            continue
        shown.add(group)
        info = session_info(db, sid)
        later = [c for c in line.later(sid) if c not in skip]
        info["resume_session"], info["deleted"] = target(db, sid, later, flt["scope"])
        excerpt = fit(" ".join(last[3].split()), 300)
        info["hits"] = [
            {"chat": sid, "index": last[0], "time": last[1], "role": last[2], "excerpt": excerpt}
        ]
        chats.append(info)
        if len(chats) == n:
            break
    return chats


def resumable(db, sid, scope):
    """Whether a transcript of the chat is on disk in a folder this config reads, where its
    tool can open it: a copy in another profile is out of its reach."""
    folders, _ = scope
    for (path,) in db.execute("SELECT path FROM copies WHERE session = ?", (sid,)):
        if is_history(path):
            continue
        if any(path.startswith(f) for f in folders) and Path(path).exists():
            return True
    return False


def target(db, sid, later, scope):
    """The newest chat that continues this one and can be opened, else this one if it can,
    with False; when none can be opened, this one with True."""
    for s in (*later, sid):
        if resumable(db, s, scope):
            return s, False
    return sid, True


def session_info(db, sid):
    row = db.execute(
        """SELECT source, cwd, coalesce(title, first_user, ''), first_ts, last_ts, messages, path
        FROM sessions WHERE id = ?""",
        (sid,),
    ).fetchone()
    keys = ("source", "cwd", "title", "first", "last", "message_count", "transcript")
    info = {"session": sid, **dict(zip(keys, row, strict=True))}
    if is_history(info["transcript"]) or not Path(info["transcript"]).exists():
        info["transcript"] = None
    return info


def parse_ts(ts):
    ts = re.sub(r"(\.\d{6})\d+", r"\1", ts.replace("Z", "+00:00"))
    return datetime.fromisoformat(ts)


def local_time(ts):
    try:
        return parse_ts(ts).astimezone().strftime("%Y-%m-%d %H:%M")
    except (ValueError, OverflowError):
        return ts[:16]


# ---- llm ----


class LLMError(Exception):
    pass


# endpoints that turned down structured output in this run, asked in the prompt instead
PLAIN_ENDPOINTS = set()


def post(url, body, key, timeout):
    u = urlsplit(url)
    u = u._replace(path=u.path.rstrip("/") + "/chat/completions")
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
    except (OSError, http.client.HTTPException, ValueError) as e:
        raise LLMError(f"{u.hostname}: {e}") from e
    finally:
        conn.close()
    if resp.status != 200:
        raise LLMError(f"HTTP {resp.status}: {data.decode(errors='replace')[:300]}")
    try:
        return json.loads(data)
    except (ValueError, RecursionError) as e:
        raise LLMError(f"reply is not JSON: {data.decode(errors='replace')[:300]}") from e


def loose_json(text):
    # reasoning models can put their thinking, braces and all, before the answer
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S)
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
    out = None
    if llm["url"] not in PLAIN_ENDPOINTS:
        try:
            out = post(llm["url"], body, key, llm["timeout"])
        except LLMError as e:
            if "response_format" not in str(e) and "json_schema" not in str(e):
                raise
            PLAIN_ENDPOINTS.add(llm["url"])
    if out is None:
        # endpoints without structured output get the schema in the prompt
        body.pop("response_format")
        hint = f"\n\nReply with only a JSON object matching this schema: {json.dumps(schema)}"
        body["messages"] = [{"role": "system", "content": system + hint}, messages[1]]
        out = post(llm["url"], body, key, llm["timeout"])
    try:
        choice = out["choices"][0]
        content = choice["message"].get("content") or ""
    except (KeyError, IndexError, TypeError, AttributeError) as e:
        raise LLMError(f"reply has no message: {json.dumps(out)[:300]}") from e
    if isinstance(content, list):
        content = "".join(
            p["text"] for p in content if isinstance(p, dict) and isinstance(p.get("text"), str)
        )
    if not isinstance(content, str):
        raise LLMError(f"bad reply: {json.dumps(out)[:300]}")
    try:
        reply = loose_json(content)
    except (ValueError, RecursionError) as e:
        raise LLMError(f"bad reply ({choice.get('finish_reason')}): {e}") from e
    if not isinstance(reply, dict):
        raise LLMError(f"bad reply: {content[:300]}")
    return reply


def expand(cfg, query):
    schema = {
        "type": "object",
        "properties": {
            "terms": {"type": "array", "items": {"type": "string"}, "minItems": 8, "maxItems": 15}
        },
        "required": ["terms"],
    }
    terms = ask(cfg, EXPAND_PROMPT, query, schema).get("terms") or []
    if not isinstance(terms, list):
        raise LLMError(f"bad reply: terms is {terms!r}")
    return [string(t).lower().split() for t in terms if isinstance(t, str)]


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
    if not isinstance(picks, list):
        raise LLMError(f"bad reply: picks is {picks!r}")
    out = []
    for i in picks:
        if isinstance(i, int) and 1 <= i <= len(cands) and cands[i - 1][0] not in out:
            out.append(cands[i - 1][0])
    # nothing picked means nothing matched; otherwise the best word matches follow the picks
    return (out + [c for c in chats if c not in out])[:n] if out else []


# ---- output ----

RESUME = {
    "claude": ["claude", "-r"],
    "codex": ["codex", "resume"],
    "pi": ["pi", "--session"],
    "agy": ["agy", "--conversation"],
}


def resume_cmd(c):
    sid = c["resume_session"]
    if c["deleted"]:
        # its tool can't reopen it, but dove kept its messages
        return f"dove --show {c['session']}"
    tool = " ".join(RESUME[c["source"]])
    cwd = c["cwd"]
    cd = f"cd {shell_path(cwd)} && " if cwd and is_dir(Path(cwd)) else ""
    return f"{cd}{tool} {sid}"


def shell_path(path):
    """A path for a printed shell command, with ~ for the home folder. The ~ stays unquoted so
    the shell expands it."""
    p = Path(path)
    if p == HOME:
        return "~"
    if p.is_relative_to(HOME):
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
        head = f"{i}  {local_time(hit['time'])}  {r['source']}  {short_path(r['cwd'])}{mark(r)}"
        title = " ".join(r["title"].split())
        for line in (head, f"   {title}", f"   {hit['excerpt'][:240]}", f"   {r['resume']}"):
            print(printable(line))
        if i < len(results):
            print()


def mark(r):
    return "  deleted" if r["deleted"] else ""


CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def printable(text):
    """Chat text for the terminal: escape sequences in it would act on the terminal."""
    return CONTROL.sub(lambda m: f"\\x{ord(m.group()):02x}", text)


def cells(c):
    if unicodedata.combining(c):
        return 0
    return 2 if unicodedata.east_asian_width(c) in "WF" else 1


def fit(text, width):
    """Cut text to a number of terminal columns: wide characters such as CJK take two."""
    text = printable(text)
    if sum(cells(c) for c in text) <= width:
        return text
    out, used = [], 0
    for c in text:
        if used + cells(c) > width - 3:
            break
        out.append(c)
        used += cells(c)
    return "".join(out) + "..."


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
    drawn = top = 0

    def draw():
        nonlocal drawn, top
        size = shutil.get_terminal_size()
        width = size.columns - 1
        # four rows a chat and the key help; more than the screen holds would scroll away
        fits = max(1, (size.lines - 2) // 4)
        top = max(min(top, cur), cur - fits + 1)
        rows = []
        for i in range(top, min(top + fits, len(results))):
            r = results[i]
            hit = r["hits"][0]
            head = fit(
                f"{i + 1}  {local_time(hit['time'])}  {r['source']}  {short_path(r['cwd'])}"
                + mark(r),
                width - 2,
            )
            title = fit(" ".join(r["title"].split()), width - 5)
            excerpt = fit(" ".join(hit["excerpt"].split()), width - 5)
            if i == cur:
                rows += [f"\033[1;36m› {head}\033[0m", f"     \033[1m{title}\033[0m"]
            else:
                rows += [f"  {head}", f"     {title}"]
            rows += [f"     \033[2m{excerpt}\033[0m", ""]
        keys = "↑↓ move  enter resume  q quit"
        if fits < len(results):
            keys += f"  {cur + 1}/{len(results)}"
        rows.append(f"\033[2m{fit(keys, width)}\033[0m")
        up = f"\033[{drawn}A" if drawn else ""
        sys.stdout.write(up + "".join(f"\r\033[K{row}\n" for row in rows) + "\033[J")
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
    argv = [*RESUME[r["source"]], sid]
    print(r["resume"], flush=True)
    if r["cwd"] and is_dir(Path(r["cwd"])):
        os.chdir(r["cwd"])
    try:
        os.execvp(argv[0], argv)
    except FileNotFoundError:
        die(f"{argv[0]} is not on the PATH")


def show_chat(db, prefix, at, context, as_json, terms, scope):
    ids = [
        s
        for (s,) in db.execute(
            "SELECT id FROM sessions WHERE id LIKE ? ESCAPE '\\' AND headless = 0 LIMIT 5",
            (like_literal(prefix) + "%",),
        )
    ]
    if not ids:
        die(f"no chat {prefix}")
    if len(ids) > 1:
        die(f"{prefix} matches several chats: {', '.join(ids)}")
    sid = ids[0]
    msgs = chat_messages(db, sid)
    subagents = [
        {"chat": s, "title": t or "", "message_count": n}
        for s, t, n in db.execute(
            "SELECT id, title, messages FROM sessions WHERE parent = ? AND headless = 0 "
            "ORDER BY first_ts",
            (sid,),
        )
    ]
    if terms:
        # the words are looked for in the chat's subagents too
        found = {}
        for chat, seq in db.execute(
            """SELECT meta.session, meta.seq FROM msgs JOIN meta ON meta.id = msgs.rowid
            WHERE msgs MATCH ?1 AND meta.session IN
                (SELECT id FROM sessions WHERE id = ?2 OR (parent = ?2 AND headless = 0))""",
            (" OR ".join(terms), sid),
        ):
            found.setdefault(chat, set()).add(seq)
        if not found:
            die(f"nothing found in {sid}")
        msgs = around(msgs, found.get(sid, ()), context)
        for s in subagents:
            if s["chat"] in found:
                s["messages"] = around(chat_messages(db, s["chat"]), found[s["chat"]], context)
    elif at is not None:
        if not any(m["index"] == at for m in msgs):
            die(
                f"{sid} has messages 0 to {msgs[-1]['index']}" if msgs else f"{sid} has no messages"
            )
        msgs = around(msgs, {at}, context)
    info = session_info(db, sid)
    parent = main_chat(db, sid)
    later = Lineage(db).later(parent)
    info["resume_session"], info["deleted"] = target(db, parent, later, scope)
    info["resume"] = resume_cmd(info)
    del info["resume_session"]
    if parent != sid:
        info["subagent_of"] = parent
    if as_json:
        out = {"chat": info, "messages": msgs, "subagents": subagents}
        json.dump(out, sys.stdout, indent=2, ensure_ascii=False)
        print()
        return
    lines = [
        f"{info['source']}  {short_path(info['cwd'])}  {' '.join(info['title'].split())}"
        + mark(info),
        f"{info['message_count']} messages, {info['resume']}",
    ]
    if parent != sid:
        lines.append(f"a subagent of {parent}")
    for s in subagents:
        lines.append(f"subagent {s['chat']}  {s['message_count']} messages  {s['title']}")
    lines += message_lines(msgs)
    for s in subagents:
        if "messages" in s:
            lines.append(f"\nin subagent {s['chat']}  {s['title']}".rstrip())
            lines += message_lines(s["messages"])
    for line in lines:
        print(printable(line))


def chat_messages(db, sid):
    return [
        {"index": seq, "time": ts, "role": role, "text": text}
        for seq, ts, role, text in db.execute(
            """SELECT meta.seq, meta.ts, meta.role, msgs.text FROM meta
            JOIN msgs ON msgs.rowid = meta.id WHERE meta.session = ? ORDER BY meta.seq""",
            (sid,),
        )
    ]


def around(msgs, found, context):
    """The messages found and the ones within context of each."""
    near = {seq + d for seq in found for d in range(-context, context + 1)}
    return [m for m in msgs if m["index"] in near]


def message_lines(msgs):
    lines, prev = [], None
    for m in msgs:
        if prev is not None and m["index"] != prev + 1:
            lines.append("\n...")
        lines += [f"\n[{m['index']}] {local_time(m['time'])} {m['role']}", m["text"]]
        prev = m["index"]
    return lines


# ---- main ----


def fancy_terminal(stream):
    """A terminal that takes the picker and the progress line, off on Windows."""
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
        description="Find a past Claude Code, Codex, pi or Antigravity CLI chat from a vague "
        "description. "
        "With no words, list the chats worked in last.",
        epilog=JSON_HELP,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        allow_abbrev=False,
    )
    ap.add_argument(
        "query",
        nargs="*",
        help="what you remember, any words; put -- before words that start with a dash",
    )
    ap.add_argument("-n", "--results", type=int, help="number of chats to return")
    ap.add_argument(
        "-k",
        "--keyword",
        action="store_true",
        help="word search without the LLM: each argument is a search term, quote a phrase",
    )
    ap.add_argument("--json", action="store_true", help="print results as JSON, see below")
    ap.add_argument(
        "--in", dest="folder", metavar="FOLDER", help="only chats whose folder has this"
    )
    ap.add_argument("--here", action="store_true", help="only chats in this folder or below")
    ap.add_argument("--since", metavar="DATE", help="only messages from DATE on, as YYYY-MM-DD")
    ap.add_argument("--source", choices=SOURCES, help="only chats of one tool")
    ap.add_argument(
        "--role", choices=("user", "assistant", "subagent"), help="only messages from one role"
    )
    ap.add_argument(
        "--show",
        metavar="CHAT",
        help="print a chat (id or prefix); with words, only the messages that have them, "
        "its subagents' too",
    )
    ap.add_argument("--at", type=int, metavar="N", help="with --show, center on message N")
    ap.add_argument(
        "-C",
        "--context",
        type=int,
        metavar="N",
        help="with --at or words, messages around each (default 3 with --at, 1 with words)",
    )
    ap.add_argument("-v", "--verbose", action="store_true", help="print terms and timings")
    ap.add_argument(
        "--rebuild", action="store_true", help="read every chat again; deleted chats stay"
    )
    ap.add_argument("--config", type=Path, help=f"default {CONFIG_PATH}")
    ap.add_argument("--version", action="version", version=f"dove {version()}")
    args, unknown = ap.parse_known_args()
    if unknown:
        ap.error(
            f"unrecognized arguments: {' '.join(unknown)}; "
            "put -- before search words that start with a dash"
        )
    # bytes that aren't UTF-8 in the arguments can't go to sqlite as they are
    for key, value in vars(args).items():
        if isinstance(value, str):
            setattr(args, key, string(value))
        elif isinstance(value, list):
            setattr(args, key, [string(v) for v in value])
    global status
    # a program reading --json often reads stderr along with it
    status = Status(
        fancy_terminal(sys.stderr) and not args.verbose, quiet=args.json and not args.verbose
    )
    cfg = load_config(args.config or CONFIG_PATH, args.config is not None)
    query = " ".join(args.query).strip()
    n = args.results if args.results is not None else cfg["search"]["results"]
    if n < 1:
        ap.error("-n must be at least 1")
    if args.at is not None and args.show is None:
        ap.error("--at needs --show")
    if args.context is not None and (args.show is None or (args.at is None and not query)):
        ap.error("-C needs --show with --at or words")
    if args.show == "":
        ap.error("--show needs a chat id")
    if args.at is not None and query:
        ap.error("--show takes --at or words, not both")
    if args.role and not query:
        ap.error("--role needs words to search for")
    if args.context is not None and args.context < 0:
        ap.error("-C can't be negative")
    since = None
    if args.since:
        try:
            # messages carry UTC times as text; a date without a zone is local
            when = datetime.fromisoformat(args.since).astimezone(UTC)
        except (ValueError, OverflowError, OSError):
            ap.error("--since needs a date like 2026-09-30")
        since = when.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    if not any(is_dir(root) for roots in cfg["sources"].values() for root in roots):
        paths = ", ".join(str(r) for roots in cfg["sources"].values() for r in roots)
        die(f"no Claude Code, Codex, pi or Antigravity CLI chats found in {paths}")

    def log(msg):
        if args.verbose:
            print(f"dove: {msg}", file=sys.stderr)

    t0 = time.monotonic()
    try:
        db, changed = open_index(cfg, args.rebuild)
    except sqlite3.OperationalError as e:
        if "fts5" in str(e):
            die("this Python's sqlite3 has no FTS5 support")
        raise
    status.clear()
    log(f"index: {changed} files updated in {time.monotonic() - t0:.2f}s")
    words = [a.strip().lower() for a in args.query if a.strip()]
    words = [t for t in words if t not in STOPWORDS] or words
    if args.show:
        if query and not fts_terms(words):
            ap.error("--show needs words with letters or digits to find")
        context = args.context if args.context is not None else (1 if words else 3)
        show_chat(db, args.show, args.at, context, args.json, fts_terms(words), scope(cfg))
        return
    if args.rebuild and not query:
        return

    # Claude Code, Codex, pi and agy set these in their shells, so a chat never finds itself
    ids = (
        "CLAUDE_CODE_SESSION_ID",
        "CODEX_THREAD_ID",
        "PI_SESSION_ID",
        "ANTIGRAVITY_CONVERSATION_ID",
    )
    exclude = {os.environ.get(v) for v in ids} - {None}
    flt = {
        "scope": scope(cfg),
        "source": args.source,
        "folder": args.folder,
        "here": here() if args.here else None,
        "since": since,
        "role": args.role,
    }
    use_llm = bool(query) and not args.keyword and bool(cfg["llm"]["url"])
    if not query:
        chats = recent(db, flt, exclude, n)
    else:
        chats = find(db, cfg, query, words, args.keyword, use_llm, flt, exclude, n, log)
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
    # the picker needs room for one chat and its keys
    interactive = (
        fancy_terminal(sys.stdin)
        and fancy_terminal(sys.stdout)
        and shutil.get_terminal_size().lines >= 6
    )
    if args.json:
        json.dump(results, sys.stdout, indent=2, ensure_ascii=False)
        print()
    elif not results:
        print("nothing found", file=sys.stderr)
        sys.exit(1)
    elif interactive:
        chosen = choose(results, 0)
        if chosen and chosen["deleted"]:
            print(chosen["resume"], flush=True)
            show_chat(db, chosen["session"], None, 0, False, [], flt["scope"])
        elif chosen:
            db.close()
            resume(chosen)
    else:
        show(results)


def here():
    try:
        return string(os.getcwd())
    except FileNotFoundError:
        die("this folder no longer exists")


def find(db, cfg, query, words, keyword, use_llm, flt, exclude, n, log):
    """Chats that match what the user remembers, picked by the LLM when there is one."""
    if keyword:
        phrases = words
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
    per_chat = cfg["search"]["per_chat"]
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
    return chats


def run():
    try:
        try:
            main()
        finally:
            sys.stdout.flush()
    except KeyboardInterrupt:
        status.clear()
        sys.exit(130)
    except BrokenPipeError:
        # the reader left early, as head does; Python would complain at exit
        devnull = os.open(os.devnull, os.O_WRONLY)
        for stream in (sys.stdout, sys.stderr):
            os.dup2(devnull, stream.fileno())
        sys.exit(1)


if __name__ == "__main__":
    run()
