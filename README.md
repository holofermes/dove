# dove

Find a past Claude Code or Codex chat from a loose description, whatever folder it was started in.

```
dove that bug where the login page looped forever
dove -k nginx 502                 # plain word search, no LLM
dove --json the docker cache thing | jq
```

Prints the matching chats, newest first, each with the matching message and the command to resume it. Run inside Claude Code, it leaves out the current chat.

## How it works

1. Indexes the text of every message (no tool output, no images) from `~/.claude/projects` and `~/.codex/sessions` into `~/.cache/dove/index.sqlite`. Each run only reads what was appended since the last one.
2. An LLM turns the description into search terms, sqlite full-text search finds candidate messages, and the LLM picks the matches.
3. If the LLM is unreachable, it falls back to plain word search and says so on stderr.

## Requirements

- [uv](https://docs.astral.sh/uv/)
- An OpenAI-compatible chat endpoint without auth that supports a JSON schema `response_format`, such as a llama.cpp server. Requests carry `chat_template_kwargs: {"enable_thinking": false}`, which llama.cpp and vLLM understand.

## Install

```
uv tool install git+https://github.com/holofermes/dove
```

Copy `config.example.toml` to `~/.config/dove/config.toml` and set the endpoint and model. The config is required even for `-k`. Paths follow `XDG_CONFIG_HOME` and `XDG_CACHE_HOME`.

## License

MIT
