---
name: dove-it
description: Searches the user's past Claude Code and Codex chats on this machine, in every project folder, with the dove CLI. Use when the user says "dove it" (not a typo of "do it"), and whenever they point at history this chat does not hold, such as "remember", "we did", "like last time", or something they say was already fixed, found or decided. Search before asking them to explain it again.
---

# dove-it

dove keeps a full-text index of the message text of every Claude Code and Codex chat on this machine. You choose the search words and judge the hits; dove does the lookup.

1. Turn what the user points at into 5 to 15 search terms: the names, commands, files, error messages, devices and places that chat would have used, plus plain synonyms. Chats are often in English even when the user writes in another language, so include English terms. Quote multi-word phrases.
2. Run `dove -k --json -n 10 term term "two words"`. Each result is a chat with its best matching messages and their index. When the user hints at a project or a time, narrow with the filters in `dove --help`.
3. Read around a promising hit with `dove --show <session> --at <index>`, or the whole chat without `--at`. A hit is a lead, not proof. When chats disagree, the newest one usually has the final word.
4. If nothing fits, search once more with different terms before saying so.

Tell the user which chat it was and give its resume command from the results. The chat you are in never shows up in the results.

If `dove` is not on the PATH, it installs with `uv tool install git+https://github.com/holofermes/dove`.
