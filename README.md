# Claude Code OpenAI Proxy

A small local shim that exposes [Claude Code](https://docs.claude.com/en/docs/claude-code) as an OpenAI-compatible `/v1/chat/completions` endpoint. Built for apps that only accept a custom OpenAI base URL (e.g. [Meetily](https://github.com/Zackriya-Solutions/meeting-minutes)) — point them at the proxy and their LLM calls route through your Claude Code subscription instead of a raw `ANTHROPIC_API_KEY`.

Most agentic IDE tooling (Cline, Continue, Cursor, Zed, Aider, etc.) already integrates Claude Code directly via the [Agent SDK](https://docs.claude.com/en/api/agent-sdk) and does not need this. This proxy is for the long tail of apps that only speak the OpenAI HTTP API.

## Architecture

```mermaid
flowchart TD
    A["OpenAI-endpoint client<br/><i>e.g. Meetily</i>"]
    B["claude-code-openai-proxy :3456<br/><i>FastAPI · loopback only</i>"]
    C["Claude Code CLI<br/><i>claude -p --model ...</i>"]
    D["Anthropic"]

    A -->|"HTTP POST /v1/chat/completions<br/>(OpenAI-format JSON)"| B
    B -->|"subprocess via stdin"| C
    C -->|"OAuth<br/>(Claude Max · Agent SDK credits)"| D
```

## Setup

Prerequisites: macOS, [`uv`](https://github.com/astral-sh/uv) (`brew install uv`), Claude Code CLI installed and authenticated (`claude -p "ok"` should reply without prompting for login).

```bash
git clone https://github.com/sanjeevpenupala/claude-code-openai-proxy.git
cd claude-code-openai-proxy
uv sync
uv run uvicorn main:app --host 127.0.0.1 --port 3456
```

In a second shell:

```bash
curl -s http://127.0.0.1:3456/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model":"claude-sonnet-4-6","messages":[{"role":"user","content":"Reply OK"}]}'
```

Ctrl-C the uvicorn when satisfied. The next section runs it as a background service so you don't have to start it manually every time.

## Quickstart: pointing a client at the proxy

Any client that accepts a custom OpenAI endpoint configures the same three fields. Example values:

| Field         | Value                       |
| ------------- | --------------------------- |
| Base URL      | `http://127.0.0.1:3456/v1`  |
| Model name    | `claude-sonnet-4-6`         |
| API key       | leave blank, or `na`        |

The proxy ignores the API key — billing goes through your Claude Code OAuth session.

**Watch the trailing path.** Some clients append `/chat/completions` to the base URL you provide; others expect you to include it. The proxy serves `/v1/chat/completions`, so if the client adds the suffix itself, give it `http://127.0.0.1:3456/v1`. If not, give it `http://127.0.0.1:3456/v1/chat/completions`. Check the client's docs or run a request and watch `~/Library/Logs/claude-code-openai-proxy.log` for 404s.

### Tested clients

- **[Meetily](https://github.com/Zackriya-Solutions/meeting-minutes)** — Summary Model Configuration → Custom Server (OpenAI). Use the base URL `http://127.0.0.1:3456/v1`; Meetily appends `/chat/completions` itself.

Got a client working? Open a PR adding it here, or file an issue if something doesn't work.

## Run as a background service (optional)

If you'd rather not start the proxy by hand each time, install it as a macOS LaunchAgent. It will start at login and auto-restart on crash. Skip this if you only want it running occasionally — `uv run uvicorn main:app ...` from the Setup section is enough.

The repo ships `com.local.claude-code-openai-proxy.plist` as a template. Three fields must match your machine before installing:

- `ProgramArguments[0]` — absolute path to your `uv` binary (`which uv`).
- `WorkingDirectory` — absolute path to your clone.
- `EnvironmentVariables -> PATH` — must include the directories of both `uv` and `claude` (`which uv && which claude`).

The plist invokes `uv run --no-sync uvicorn ...`. `--no-sync` is required under launchd — without it, `uv run` blocks indefinitely on lockfile checks since there's no TTY. Run `uv sync` once manually after clone to populate `.venv/`; the daemon then just execs from it.

Install:

```bash
cp com.local.claude-code-openai-proxy.plist ~/Library/LaunchAgents/
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.local.claude-code-openai-proxy.plist
curl http://127.0.0.1:3456/health   # {"status":"ok"}
```

Manage it:

```bash
# Stop (until next login, or until you bootstrap again)
launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/com.local.claude-code-openai-proxy.plist

# Reload after editing the plist or main.py
launchctl bootout   gui/$(id -u) ~/Library/LaunchAgents/com.local.claude-code-openai-proxy.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.local.claude-code-openai-proxy.plist

# Tail logs
tail -f ~/Library/Logs/claude-code-openai-proxy.log
tail -f ~/Library/Logs/claude-code-openai-proxy.err

# Is it running?
launchctl list | grep claude-code-openai-proxy
```

Uninstall:

```bash
launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/com.local.claude-code-openai-proxy.plist
rm ~/Library/LaunchAgents/com.local.claude-code-openai-proxy.plist
```

## Configuration

| Env var        | Default | Purpose                                                                                                  |
| -------------- | ------- | -------------------------------------------------------------------------------------------------------- |
| `CCOP_TIMEOUT` | `300`   | Max seconds to wait for `claude -p` before returning 504. Set inside the plist's `EnvironmentVariables`. |

## API surface

- `GET /health` — returns `{"status":"ok"}`. Use for liveness checks.
- `POST /v1/chat/completions` — OpenAI-compatible, non-streaming.

What's silently dropped vs. rejected:

- `temperature`, `top_p`, `max_tokens` — accepted and ignored. `claude -p` exposes no sampling knobs.
- `stream: true` — rejected with HTTP 400. Not implemented.
- `tools`, `function_call`, `image_url` content parts — accepted and ignored. Text-only.
- `usage` token counts in responses are always zero. `claude -p --output-format text` does not expose them.

System and developer messages collapse into a single `--append-system-prompt` argument; user/assistant turns are joined as `[role]`-labeled blocks and piped to the subprocess via stdin.

## Troubleshooting

**`claude: command not found` in the err log.** The LaunchAgent's `PATH` doesn't include the directory holding `claude`. Run `which claude`, prepend that directory to `EnvironmentVariables -> PATH` in the plist, reload the agent.

**Port 3456 already in use.** `lsof -i :3456` to find the process. Either kill it or change the `--port` in the plist (and your client's URL).

**HTTP 401 from the proxy.** Claude Code OAuth session expired. Run `claude` interactively once to re-login, then retry.

**HTTP 504 timeouts.** Bump `CCOP_TIMEOUT` in the plist and reload. If timeouts are chronic with short prompts, the CLI itself is slow — the proxy adds no measurable overhead.

**HTTP 502 with "claude error".** Subprocess returned non-zero for some other reason. First 300 chars of stderr are in the response body; full stderr is in `~/Library/Logs/claude-code-openai-proxy.err`.

## License

MIT. See `LICENSE`.
