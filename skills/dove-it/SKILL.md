---
name: dove-it
description: Searches the user's past Claude Code, Codex, pi and Antigravity CLI chats on this machine, in every project folder, with the dove CLI. Use when the user says "dove it" (not a typo of "do it"), and whenever they point at history this chat does not hold, such as "remember", "we did", "like last time", or something they say was already fixed, found or decided. Search before asking them to explain it again.
---

# dove-it

dove keeps a full-text index of the message text of every Claude Code, Codex, pi and Antigravity CLI (agy) chat on this machine, their subagents included. You choose the search words and judge the hits; dove does the lookup.

1. Turn what the user points at into 5 to 15 search terms: the names, commands, files, error messages, devices and places that chat would have used, plus plain synonyms. Chats are often in English even when the user writes in another language, so include English terms. Quote multi-word phrases.
2. Run `dove -k --json -n 10 term term "two words"`. Each result is a chat with its best matching messages. The fields are listed at the end of `dove --help`; read them there rather than guessing. When the user hints at a project or a time, narrow with the filters in `dove --help`.
3. Read around a promising hit with `dove --show <chat> --at <index>`, using the hit's own `chat` and `index`. To find something inside a long chat, give words instead of `--at`: `dove --show <chat> word word`. Check a hit before trusting it. When chats disagree, the newest one usually has the final word.
4. If nothing fits, search once more with different terms before saying so.

When the user means a recent chat rather than a topic ("the previous chat", "what I was doing earlier"), run `dove --json` with no words for the chats worked in last, and add `--here` for this folder only.

Tell the user which chat it was and give its `resume` command from the results. A chat marked `deleted` can't be resumed: its `resume` is the `dove --show` that prints what dove kept. The chat you are in never shows up in the results.

dove writes its index in `~/.cache/dove`. When it says it can't update the index, it searched the index as of the time it prints, so newer chats are missing. When it can't write the index at all, as in a sandbox, run it once with permission to write outside the workspace, asking the user if needed.

If `dove` is not on the PATH, run `bin/dove` from the plugin folder, two levels above this file. Outside a plugin, it installs with `uv tool install git+https://github.com/holofermes/dove`. If dove fails or its output doesn't match `dove --help`, tell the user what broke and what you saw, and fall back to searching the transcripts in `~/.claude/projects`, `~/.codex/sessions` and `~/.pi/agent/sessions` directly. agy chats are sqlite files in `~/.gemini/antigravity-cli/conversations`, with the prompts also in `history.jsonl` one folder up.
