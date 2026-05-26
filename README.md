# Claude Code OpenAI Proxy

Use your Claude Code subscription billing from any OpenAI-API client. A small FastAPI shim that listens on `127.0.0.1:3456`, accepts OpenAI-format `/v1/chat/completions` requests, and dispatches them to the official headless `claude -p` subprocess — so any tool that speaks the OpenAI API (Meetily, Cline, Continue, Cursor, Zed, Aider, Open WebUI) can drive Claude via your Claude Max / Agent SDK credits instead of a raw `ANTHROPIC_API_KEY`.

## Why this exists

In April 2026 Anthropic shut down the OAuth-token-extraction proxies — Meridian, OpenClaw, OCP, and their forks — that thousands of developers were using to point IDE and agent clients at their Claude subscriptions. Those tools broke overnight.

This proxy takes the officially supported path instead: it shells out to [`claude -p` (Claude Code headless mode)](https://docs.claude.com/en/docs/claude-code/headless), which uses your existing Claude Code OAuth session. No token extraction, no reverse engineering, no risk of bans. Same billing pool, supported interface.

## Architecture

```mermaid
flowchart TD
    A["Any OpenAI-API client<br/><i>Meetily · Cline · Continue · Cursor · Zed · Open WebUI · Aider</i>"]
    B["claude-code-openai-proxy :3456<br/><i>FastAPI · loopback only</i>"]
    C["Claude Code CLI<br/><i>claude -p --model ...</i>"]
    D["Anthropic"]

    A -->|"HTTP POST /v1/chat/completions<br/>(OpenAI-format JSON)"| B
    B -->|"subprocess via stdin"| C
    C -->|"OAuth<br/>(Claude Max · Agent SDK credits)"| D
```

## Quickstart: Meetily

1. Settings -> **Summary Model Configuration**.
2. Summarization Model: **Custom Server (OpenAI)**.
3. Endpoint URL: `http://127.0.0.1:3456/v1`
   - Meetily appends `/chat/completions` to whatever URL you enter. Keep the `/v1` suffix and do **not** add `/chat/completions` yourself, or requests land at `/v1/chat/completions/chat/completions` and 404.
4. Model Name: `claude-sonnet-4-6`
5. API Key: leave blank, or enter `na` if Meetily insists on a non-empty value. The proxy ignores it.
6. **Test Connection** -> save.

## Compatibility

| Client       | Status      | Notes                                                       |
| ------------ | ----------- | ----------------------------------------------------------- |
| Meetily      | ✅ tested   | Non-streaming summarization. End-to-end validated.          |
| Cline        | ⚠️ blocked  | Needs v1.1 streaming.                                       |
| Continue.dev | ⚠️ blocked  | Needs v1.1 streaming.                                       |
| Cursor       | ⚠️ blocked  | Needs v1.1 streaming.                                       |
| Zed          | ⚠️ blocked  | Needs v1.1 streaming.                                       |
| Aider        | ⚠️ partial  | Non-streaming modes may work; tool-calling modes need v1.2. |
| Open WebUI   | ❓ untested | Probable — uses non-streaming OpenAI calls by default.      |
| LibreChat    | ❓ untested | Probable.                                                   |
| AnythingLLM  | ❓ untested | Probable.                                                   |

PRs welcome to add rows or flip statuses. Verified by running a real request against the client and confirming the response renders.

## Setup (manual install)

Prerequisites: macOS, [`uv`](https://github.com/astral-sh/uv) (`brew install uv`), Claude Code CLI installed and authenticated (`claude -p "ok"` should return a reply without prompting for login).

```bash
# 1. Clone wherever you like
git clone https://github.com/sanjeevpenupala/claude-code-openai-proxy.git
cd claude-code-openai-proxy

# 2. Resolve + install deps (creates .venv/ and uv.lock from pyproject.toml)
uv sync

# 3. Smoke-test in the foreground
uv run uvicorn claude_code_openai_proxy:app --host 127.0.0.1 --port 3456
# In another shell:
curl -s http://127.0.0.1:3456/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model":"claude-sonnet-4-6","messages":[{"role":"user","content":"Reply OK"}]}'
# Ctrl-C the uvicorn when satisfied.
```

### Install as a LaunchAgent (auto-start, auto-restart)

The repo ships `com.local.claude-code-openai-proxy.plist`. **Edit the absolute paths inside it** to match where you cloned the repo and your home directory before installing — the shipped plist hard-codes `/Users/sanjeevpenupala/...`.

Three things in the plist need to match your machine:

- `ProgramArguments[0]` — absolute path to your `uv` binary (`which uv`).
- `WorkingDirectory` — absolute path to your clone. `uv run` reads `pyproject.toml` and `.venv/` from here.
- `EnvironmentVariables -> PATH` — must include the directories of your `uv` and `claude` binaries. Check with `which uv` and `which claude`.

The plist invokes `uv run --no-sync uvicorn ...`. The `--no-sync` flag is critical under launchd — without it, `uv run` blocks indefinitely on lockfile checks since there's no TTY. Run `uv sync` once manually after clone to populate `.venv/`, then the daemon just execs from it.

Then symlink (or copy) the plist into `~/Library/LaunchAgents/` and bootstrap it:

```bash
cp com.local.claude-code-openai-proxy.plist ~/Library/LaunchAgents/
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.local.claude-code-openai-proxy.plist
curl http://127.0.0.1:3456/health
# -> {"status":"ok"}
```

## Service management

```bash
# Stop
launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/com.local.claude-code-openai-proxy.plist

# Reload after editing the plist or the proxy code
launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/com.local.claude-code-openai-proxy.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.local.claude-code-openai-proxy.plist

# Tail logs
tail -f ~/Library/Logs/claude-code-openai-proxy.log
tail -f ~/Library/Logs/claude-code-openai-proxy.err

# Is it running?
launchctl list | grep claude-code-openai-proxy
```

## Configuration

| Env var        | Default | Purpose                                                                                                                                                         |
| -------------- | ------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `CCOP_TIMEOUT` | `300`   | Max seconds to wait for `claude -p` before returning 504. Bump for long meeting summaries or large prompts. Set inside the plist's `EnvironmentVariables` dict. |

## API surface

- `GET /health` — returns `{"status":"ok"}`. Use for liveness checks.
- `POST /v1/chat/completions` — OpenAI-compatible, **non-streaming only**. Returns a single `chat.completion` object.

Notes on what's silently dropped vs. rejected:

- `temperature`, `top_p`, `max_tokens` — accepted in the request body and **dropped on the floor**. `claude -p` exposes no sampling knobs. Clients that hard-require them will not error, but the values have no effect.
- `stream: true` — explicitly rejected with HTTP 400. Streaming is a v1.1 target (see Roadmap).
- `tools`, `function_call`, `image_url` content parts — accepted by the schema and ignored. Text-only in v1.0.
- `usage` token counts in the response are always zero. `claude -p --output-format text` does not expose them.

System and developer messages collapse into a single `--append-system-prompt` argument; remaining user/assistant turns are joined as `[role]`-labeled blocks and piped to the subprocess via stdin.

## Troubleshooting

**`claude: command not found` in the err log.** The LaunchAgent's `PATH` does not include the directory holding your `claude` binary. Run `which claude` in your normal shell, then prepend that directory to the plist's `EnvironmentVariables -> PATH` and reload the agent. The shipped plist assumes `/Users/<you>/.local/bin` and `/opt/homebrew/bin`.

**Port 3456 already in use.** Find the culprit and decide which to keep:

```bash
lsof -i :3456
```

Either kill the other process or change the `--port` in the plist (and the URL in every client).

**HTTP 401 from the proxy.** Your Claude Code OAuth session expired. Re-authenticate by running `claude` interactively once, completing the login flow, then retry. The proxy detects "not logged in" / "unauthorized" in stderr and surfaces it as 401.

**HTTP 504 timeouts.** `claude -p` took longer than `CCOP_TIMEOUT`. Bump it in the plist:

```xml
<key>EnvironmentVariables</key>
<dict>
    <key>CCOP_TIMEOUT</key>
    <string>600</string>
    <!-- ...existing PATH, HOME... -->
</dict>
```

Then reload the agent. If timeouts are chronic with short prompts, check whether `claude` itself is slow at the CLI — the proxy adds no measurable overhead.

**HTTP 502 with "claude error".** The subprocess returned non-zero for a reason that doesn't map cleanly to auth or rate-limit. The first 300 chars of stderr are in the response body; full stderr is in `~/Library/Logs/claude-code-openai-proxy.err`.

## Roadmap

Tracked in `docs/PLAN.md` (Phase 6 + Open Items):

- **v1.1 — streaming SSE** (`stream: true` -> `claude -p --output-format stream-json` translated to OpenAI `chat.completion.chunk` events). Unblocks Cline, Continue.dev, Cursor, Zed, and most IDE / agent clients.
- **v1.2 — OpenAI tool / function calling.** Required by coding-assistant clients.
- **Vision / `image_url` content parts.**
- **Model name aliasing** (`gpt-4o` -> `claude-opus-4-x`, etc.) for clients that hardcode OpenAI model names.
- **`/v1/models` endpoint** for clients that enumerate models on connect.

See `docs/PLAN.md` for the full plan, decisions, and rationale.

## License

MIT. See `LICENSE`.
