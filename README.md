# Claude Code OpenAI Proxy

A local shim that lets any app expecting an OpenAI-compatible endpoint route its LLM calls through your [Claude Code](https://docs.claude.com/en/docs/claude-code) subscription instead, with no `ANTHROPIC_API_KEY` required. I built it for [Meetily](https://github.com/Zackriya-Solutions/meeting-minutes).

Tools with native Claude Code integration (Cline, Cursor, Zed, Aider) don't need this. They speak the [Agent SDK](https://docs.claude.com/en/api/agent-sdk) directly. This is for the apps that only speak OpenAI HTTP.

## Architecture

```mermaid
flowchart TD
    A["OpenAI-endpoint client<br/><i>e.g. Meetily</i>"]
    B["claude-code-openai-proxy :3456<br/><i>FastAPI, loopback only</i>"]
    C["Claude Code CLI<br/><i>claude -p --model ...</i>"]
    D["Anthropic"]

    A -->|"HTTP POST /v1/chat/completions<br/>(OpenAI-format JSON)"| B
    B -->|"subprocess via stdin"| C
    C -->|"OAuth<br/>(Claude Max, Agent SDK credits)"| D
```

## Prerequisites

- [uv](https://github.com/astral-sh/uv)
- [Claude Code CLI](https://docs.claude.com/en/docs/claude-code)
- Any OS that runs both of the above
  - The optional [background service](#run-as-a-background-service-optional) is macOS-only (launchd)

## Setup

```bash
git clone https://github.com/sanjeevpenupala/claude-code-openai-proxy.git
cd claude-code-openai-proxy
uv sync           # populates .venv/
uv run poe run    # serves on 127.0.0.1:3456
```

Smoke test from another shell:

```bash
curl -s http://127.0.0.1:3456/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model":"claude-sonnet-4-6","messages":[{"role":"user","content":"Reply OK"}]}'
```

Ctrl-C when you're done.

### Tasks

Run any of these with `uv run poe <task>`:

| Task     | What it does                                        |
| -------- | --------------------------------------------------- |
| `run`    | Serves the proxy on `127.0.0.1:3456`                |
| `dev`    | Same as `run` with `--reload` for live code updates |
| `health` | `curl`s `/health`                                   |

## Quickstart: Pointing a Client at the Proxy

Any client with a "custom OpenAI endpoint" setting asks for the same three things:

| Field      | Value                      |
| ---------- | -------------------------- |
| Base URL   | `http://127.0.0.1:3456/v1` |
| Model name | `claude-sonnet-4-6`        |
| API key    | blank, or `na`             |

- The API key is ignored. Billing rides on your Claude Code OAuth session.
- The model field is passed through to `claude -p --model`, so any [alias or full model ID](https://docs.claude.com/en/docs/claude-code/model-config) your Claude Code session can reach will work (`sonnet`, `opus`, `haiku`, `claude-sonnet-4-6`, etc.).
- Clients differ on whether they append `/chat/completions` to the base URL or expect you to write it out. The proxy serves `/v1/chat/completions`. If the client appends, give it `http://127.0.0.1:3456/v1`. Otherwise give it the full path. Meetily, for example, appends on its own.
- When in doubt, send a request and `tail -f ~/Library/Logs/claude-code-openai-proxy.log` (or wherever your shell ran `poe run`). A 404 in the access log tells you which side is wrong.

Got another client working? PR welcome.

## API Surface

| Endpoint                    | Behavior                                  |
| --------------------------- | ----------------------------------------- |
| `GET /health`               | Returns `{"status":"ok"}`. Liveness check |
| `POST /v1/chat/completions` | OpenAI-compatible, non-streaming          |

Limitations:

- `temperature`, `top_p`, `max_tokens`: accepted, ignored. `claude -p` doesn't expose sampling knobs.
- `stream: true`: rejected with HTTP 400. Not implemented.
- `tools`, `function_call`, `image_url` content parts: accepted, ignored. Text only.
- `usage` token counts come back as zero. `claude -p --output-format text` doesn't surface them. Clients that gate on token counts will see 0.

Internally: system and developer messages collapse into one `--append-system-prompt` argument. User and assistant turns get joined into `[role]`-labeled blocks and piped to the subprocess on stdin.

## Run as a Background Service (Optional)

> macOS only - uses launchd. On Linux you'd write a systemd unit; on Windows, a service or scheduled task. Both left as an exercise for the reader.

For when you'd rather not start the proxy by hand. The repo ships `com.local.claude-code-openai-proxy.plist` as a LaunchAgent template. It starts at login and auto-restarts if the process dies. If you only need the proxy running once in a while, skip this - `uv run poe run` is fine.

Before you install, three fields in the plist have to match your machine:

| Field                         | Set to                                                                           |
| ----------------------------- | -------------------------------------------------------------------------------- |
| `ProgramArguments[0]`         | Absolute path to your `uv` binary (`which uv`)                                   |
| `WorkingDirectory`            | Absolute path to your clone                                                      |
| `EnvironmentVariables → PATH` | Must include both the `uv` and `claude` directories (`which uv && which claude`) |

The plist runs `uv run --no-sync poe run`. The `--no-sync` matters. Without it, `uv run` sits forever under launchd waiting on a lockfile check it can't satisfy without a TTY. (I found out the slow way.) That's why Setup tells you to run `uv sync` once by hand - it populates `.venv/` so the daemon can exec from it.

Install:

```bash
cp com.local.claude-code-openai-proxy.plist ~/Library/LaunchAgents/
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.local.claude-code-openai-proxy.plist
curl http://127.0.0.1:3456/health   # {"status":"ok"}
```

To reload after editing the plist or `main.py`, run `bootout` then `bootstrap` again (same two commands as the Stop and Install lines).

Manage:

```bash
# Stop (until next login, or until you bootstrap again)
launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/com.local.claude-code-openai-proxy.plist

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

| Env var        | Default | Purpose                                                                                                                           |
| -------------- | ------- | --------------------------------------------------------------------------------------------------------------------------------- |
| `CCOP_TIMEOUT` | `300`   | Max seconds to wait for `claude -p` before returning 504. Set in the plist's `EnvironmentVariables` when running as a LaunchAgent |

## Troubleshooting

| Symptom                                | Likely cause                                                        | Fix                                                                                                                  |
| -------------------------------------- | ------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------- |
| `claude: command not found` in err log | LaunchAgent's `PATH` missing the directory with `claude`            | `which claude`, add that directory to `EnvironmentVariables → PATH` in the plist, reload                             |
| Port 3456 already in use               | Another process bound to it                                         | `lsof -i :3456` to find it. Kill it, or change `--port` in the `start` task (in `pyproject.toml`) and the client URL |
| HTTP 401                               | Claude Code OAuth session expired                                   | Run `claude` interactively once to log back in, then retry                                                           |
| HTTP 504                               | `claude -p` slower than `CCOP_TIMEOUT`                              | Bump `CCOP_TIMEOUT` and reload. If short prompts time out too, the CLI itself is slow                                |
| HTTP 502 with `"claude error"`         | Subprocess returned non-zero, didn't match auth/rate-limit patterns | Truncated stderr lands in the response body; full stderr in `~/Library/Logs/claude-code-openai-proxy.err`            |
