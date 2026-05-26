# Claude Code OpenAI Proxy

A local shim. Listens on `127.0.0.1:3456`, talks OpenAI's `/v1/chat/completions`, and hands each request off to [Claude Code](https://docs.claude.com/en/docs/claude-code) via `claude -p`. Point any app that only takes a custom OpenAI base URL — [Meetily](https://github.com/Zackriya-Solutions/meeting-minutes) is what I built it for — at the proxy, and its LLM calls go through your Claude Code subscription. No `ANTHROPIC_API_KEY` needed.

Most agentic IDE tools (Cline, Continue, Cursor, Zed, Aider) already wire Claude Code in directly via the [Agent SDK](https://docs.claude.com/en/api/agent-sdk). They don't need this. This is for the apps that only speak OpenAI HTTP.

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

## Setup

You need macOS, [`uv`](https://github.com/astral-sh/uv) (`brew install uv`), and the Claude Code CLI installed and logged in. Sanity check: `claude -p "ok"` should reply without asking you to log in.

```bash
git clone https://github.com/sanjeevpenupala/claude-code-openai-proxy.git
cd claude-code-openai-proxy
uv sync
uv run uvicorn main:app --host 127.0.0.1 --port 3456
```

In another shell:

```bash
curl -s http://127.0.0.1:3456/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model":"claude-sonnet-4-6","messages":[{"role":"user","content":"Reply OK"}]}'
```

Ctrl-C when you're done. If you don't want to start it by hand every time, the next section turns it into a background service.

## Quickstart: Pointing a Client at the Proxy

Any client with a "custom OpenAI endpoint" setting asks for the same three things:

| Field         | Value                       |
| ------------- | --------------------------- |
| Base URL      | `http://127.0.0.1:3456/v1`  |
| Model name    | `claude-sonnet-4-6`         |
| API key       | blank, or `na`              |

The API key is ignored. Billing rides on your Claude Code OAuth session.

One gotcha worth knowing about: clients differ on whether they append `/chat/completions` to the base URL or expect you to write it out. The proxy serves `/v1/chat/completions`. If the client appends, give it `http://127.0.0.1:3456/v1`. Otherwise give it the full path. When in doubt, send a request and `tail -f ~/Library/Logs/claude-code-openai-proxy.log` — a 404 in the access log tells you which side is wrong.

### Tested Clients

- **[Meetily](https://github.com/Zackriya-Solutions/meeting-minutes)** — Summary Model Configuration → Custom Server (OpenAI). Base URL: `http://127.0.0.1:3456/v1`. Meetily appends `/chat/completions` on its own.

Got something else working? PR welcome. If it doesn't work, file an issue.

## Run as a Background Service (Optional)

For when you'd rather not start the proxy by hand. The repo ships `com.local.claude-code-openai-proxy.plist` as a template for a macOS LaunchAgent. It'll start at login and auto-restart if the process dies. If you only need the proxy running once in a while, skip this — the `uv run` command from Setup is fine.

Before you install, three fields in the plist have to match your machine:

- `ProgramArguments[0]`: absolute path to your `uv` binary (`which uv`).
- `WorkingDirectory`: absolute path to your clone.
- `EnvironmentVariables → PATH`: must include both the `uv` directory and the `claude` directory. `which uv && which claude` will tell you.

The plist runs `uv run --no-sync uvicorn ...`. The `--no-sync` matters. Without it, `uv run` sits forever under launchd waiting on a lockfile check it can't satisfy without a TTY. (I found out the slow way.) Run `uv sync` once by hand after the clone to populate `.venv/`. After that the daemon just execs from it.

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

## API Surface

`GET /health` returns `{"status":"ok"}`. Use it for liveness checks.

`POST /v1/chat/completions` is OpenAI-compatible, non-streaming.

Things the proxy quietly drops vs. rejects:

- `temperature`, `top_p`, `max_tokens`: accepted, ignored. `claude -p` doesn't expose sampling knobs.
- `stream: true`: rejected with HTTP 400. Not implemented.
- `tools`, `function_call`, `image_url` content parts: accepted, ignored. Text only.
- `usage` token counts come back as zero. `claude -p --output-format text` doesn't surface them.

Internally: system and developer messages collapse into one `--append-system-prompt` argument. User and assistant turns get joined into `[role]`-labeled blocks and piped to the subprocess on stdin.

## Troubleshooting

**`claude: command not found` in the err log.** The LaunchAgent's `PATH` is missing the directory where `claude` lives. Run `which claude`, add that directory to `EnvironmentVariables → PATH` in the plist, reload the agent.

**Port 3456 is already in use.** `lsof -i :3456` to find the culprit. Kill it, or change `--port` in the plist (and in the client's URL).

**HTTP 401 from the proxy.** Your Claude Code OAuth session expired. Run `claude` interactively once to log back in, then retry.

**HTTP 504 timeouts.** Bump `CCOP_TIMEOUT` in the plist and reload. If short prompts time out too, the CLI itself is slow; the proxy adds no measurable overhead.

**HTTP 502 with "claude error".** The subprocess returned non-zero in a way that didn't match the auth or rate-limit patterns. The first 300 chars of stderr land in the response body. The full thing is in `~/Library/Logs/claude-code-openai-proxy.err`.

## License

MIT. See `LICENSE`.
