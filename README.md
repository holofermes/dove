# <img src="docs/dove-mark.svg" alt="dove" width="240">

*dove* is Italian for "where". Where was that chat?

dove finds a past Claude Code, Codex, pi or Antigravity CLI chat from a loose description, whatever folder it was started in, and prints the command to resume it.

![dove finds the chat from a loose description and prints the command to resume it](docs/dove.gif)

```
dove that bug where the login page looped forever
dove -k nginx 502                 # word search, no LLM
dove                              # the chats worked in last
dove --here                       # the last ones in this folder
dove --show 3f2a nginx            # the messages of one chat that say nginx
dove --json the docker cache thing | jq
```

## In Claude Code

```
/plugin marketplace add holofermes/dove
/plugin install dove@dove
```

Then say "dove it", or point at the past: "remember when we...", "like last time". Claude picks the search words, runs dove and reads the hits, so no LLM setup is needed. The plugin brings dove along. dove needs Python 3.11 or newer with sqlite. Tested on Linux; macOS and Windows are untested.

## In Codex

```
codex plugin marketplace add https://github.com/holofermes/dove
codex plugin add dove@dove
```

Then say "dove it", as in Claude Code.

## In pi

```
pi install git:github.com/holofermes/dove
```

Then say "dove it", as in Claude Code.

## In Antigravity CLI

```
agy plugin install https://github.com/holofermes/dove
```

Then say "dove it", as in Claude Code.

## In a terminal

With [uv](https://docs.astral.sh/uv/getting-started/installation/):

```
uv tool install git+https://github.com/holofermes/dove
uv tool upgrade dove-cli          # later, to update
```

Without an LLM, dove searches for the words you type. With one, it takes a loose description in any language: the LLM turns it into search words, then picks the matching chats from the hits. Set the endpoint in `~/.config/dove/config.toml`, see [config.example.toml](config.example.toml). It takes an OpenAI-compatible chat endpoint: a local llama.cpp, Ollama or LM Studio server, or a hosted API with a key.

Each search sends the LLM your description, then about 30 short excerpts of matching messages with their dates, folders and chat titles. A local model keeps your chats on your machine.

`dove --help` lists the filters and `--show`, which prints a chat.

## How it works

dove indexes the text of every message (no tool output, no images) from `~/.claude/projects`, `~/.codex/sessions`, `~/.codex/archived_sessions`, `~/.pi/agent/sessions` and `~/.gemini/antigravity-cli/conversations`, Claude Code's and Antigravity CLI's subagents included, into a sqlite full-text index in `~/.cache/dove` that only you can read. Each run reads only what was added since the last one; an Antigravity CLI chat that changed is read whole. `CLAUDE_CONFIG_DIR`, `CODEX_HOME`, `PI_CODING_AGENT_DIR`, `PI_CODING_AGENT_SESSION_DIR` and the XDG folders are honored. Where `~/.cache/dove` can't be written, as in an agent's sandbox, dove searches the index as it was last updated.

Claude Code deletes chats older than 30 days by default. dove keeps what it indexed of a deleted chat, and the prompts in Claude Code's, Codex's and Antigravity CLI's `history.jsonl` for chats it never saw, so it still finds them and prints a `dove --show` to read them; they can't be resumed. `--rebuild` keeps them; deleting `~/.cache/dove` drops them. To keep whole chats longer, raise [`cleanupPeriodDays`](https://code.claude.com/docs/en/settings-reference#cleanupperioddays) in `~/.claude/settings.json`.

## License

MIT
