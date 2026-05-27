# claude-code-openai-proxy - Action Plan

**Goal:** Build a generic local HTTP proxy that exposes an OpenAI-compatible `/v1/chat/completions` endpoint and translates requests to the official `claude -p` subprocess. Any app that speaks OpenAI's API can then use Claude Code's OAuth subscription billing (Claude Max today; the Agent SDK credit pool starting June 15, 2026) instead of needing a raw Anthropic API key.

**First integration / proof of concept:** Meetily summarization. Meetily's transcription pipeline (Parakeet Lightning, local) stays unchanged - only the summarization model swaps to `claude-sonnet-4-6` via this proxy.

**Why generic, not Meetily-only:** Anthropic's April 2026 crackdown killed the OAuth-token-extraction proxies (Meridian, OpenClaw, OCP, etc.) that thousands of Cline / Continue / Cursor / Zed / Aider / Open WebUI users relied on. Subprocess wrapping of `claude -p` is the officially sanctioned headless mode and the natural migration path for that orphaned cohort. Publishing as a generic shim with Meetily as the documented quickstart costs little extra code and serves a real audience.

**Architecture:**

```
[Any OpenAI-API client]              e.g. Meetily, Cline, Continue, Cursor, Open WebUI, Aider
    ↓ HTTP POST /v1/chat/completions (OpenAI-format)
[claude-code-openai-proxy :3456]   ← FastAPI
    ↓ subprocess: claude -p "$prompt" --model claude-sonnet-4-6
[Claude Code CLI]
    ↓ OAuth (Max subscription / Agent SDK credit pool)
[Anthropic]
```

---

## Decisions Locked In

| Item | Decision |
|---|---|
| Scope | Generic OpenAI-compat proxy. Meetily is the documented quickstart and v1 acceptance test. |
| Name | `claude-code-openai-proxy` |
| Auth path | Claude Code's existing OAuth via `claude -p` subprocess (NOT token extraction - that's what Anthropic killed in April 2026) |
| Default model | `claude-sonnet-4-6` (caller can override via request `model` field) |
| Implementation | DIY Python + FastAPI. v1 ~60 LoC (non-streaming chat completions). Generic feature parity (streaming, tool calls, vision) ~230-320 LoC, accreted via PRs. |
| Package manager | `uv` (replaces `python -m venv` + `pip`) |
| Repo hosting | GitHub under `sanjeevpenupala` account, **public** |
| Code location | `~/Library/Application Support/claude-code-openai-proxy/` |
| Service management | macOS LaunchAgent (`~/Library/LaunchAgents/`) |
| Log location | `~/Library/Logs/claude-code-openai-proxy.{log,err}` |
| Port | `3456` (loopback only) |
| Streaming in v1 | Not implemented. Meetily's `CustomOpenAI` provider does not request streaming (`frontend/src-tauri/src/summary/llm_client.rs` reads non-streaming JSON only), so v1 ships without it. **v1.1 target** (see Phase 6) - required by Cline / Continue / Cursor / Zed and most IDE clients. |
| Custom prompts | Use Meetily defaults in v1 (proxy itself is prompt-agnostic) |
| Meetily diarization | Deferred (Meetily roadmap; not in v1) |
| Hardware | Buy USB conference mic (Jabra Speak 510 or Anker PowerConf S330) |

---

## Phases

### Phase 0: Pre-flight Checks (5 min)

Goal: Verify prerequisites before building.

1. **Verify Claude Code installation:**
   ```bash
   which claude
   claude --version
   ```
   Expected: path under `/opt/homebrew/bin/` or similar; version printed.

2. **Verify Claude Code authentication:**
   ```bash
   claude -p "Reply with the single word: OK"
   ```
   Expected: `OK` (or similar). If it prompts for auth, complete login first.

3. **Verify uv and have it install the latest Python:**
   ```bash
   uv --version         # install via: brew install uv
   uv python install    # installs the latest stable CPython (currently 3.13.x; 3.14 if available)
   uv python list       # confirm latest installed
   ```
   uv manages its own Python toolchain - no need to rely on system Python.

4. **Verify gh CLI and `sanjeevpenupala` account is available:**
   ```bash
   gh --version
   gh auth status
   ```
   - If `sanjeevpenupala` is not listed → `gh auth login` and choose `github.com`, browser-based login, sign in as `sanjeevpenupala`.
   - If listed but inactive → fine; we'll activate it in Phase 5.

5. **Decide on mic purchase** (decoupled, parallel track):
   - Order Jabra Speak 510 ($80-130) or Anker PowerConf S330 ($50)
   - Validate built-in MacBook mic for 1-2 person meetings until the USB mic arrives

---

### Phase 1: Build the Proxy (45 min)

Goal: Create a working FastAPI shim that accepts OpenAI chat completion requests and invokes `claude -p`.

1. **Create directory:**
   ```bash
   mkdir -p ~/Library/Application\ Support/claude-code-openai-proxy
   cd ~/Library/Application\ Support/claude-code-openai-proxy
   ```

2. **Create venv with uv (latest Python):**
   ```bash
   uv venv --python 3.13   # or 3.14 if installed in Phase 0; use whatever `uv python list` showed as latest
   ```
   Creates `.venv/` with the latest stable Python uv manages.

3. **Create `requirements.txt`:**
   ```
   fastapi>=0.115
   uvicorn[standard]>=0.32
   pydantic>=2.9
   ```

4. **Install deps with uv:**
   ```bash
   uv pip install -r requirements.txt
   ```

5. **Create `claude_code_openai_proxy.py`** (~60 LoC):

   ```python
   import logging
   import subprocess
   import time
   import uuid

   from fastapi import FastAPI, HTTPException
   from pydantic import BaseModel

   logging.basicConfig(
       level=logging.INFO,
       format="%(asctime)s %(levelname)s %(message)s",
   )
   log = logging.getLogger("proxy")

   app = FastAPI(title="claude-code-openai-proxy")


   class Message(BaseModel):
       role: str
       content: str


   class ChatRequest(BaseModel):
       model: str = "claude-sonnet-4-6"
       messages: list[Message]
       temperature: float | None = None
       top_p: float | None = None
       max_tokens: int | None = None
       stream: bool = False

       model_config = {"extra": "ignore"}  # tolerate fields Meetily or future clients add


   @app.get("/health")
   def health():
       return {"status": "ok"}


   @app.post("/v1/chat/completions")
   def chat(req: ChatRequest):
       if req.stream:
           raise HTTPException(400, "Streaming not supported in v1")

       prompt = "\n\n".join(f"[{m.role}]\n{m.content}" for m in req.messages)
       start = time.time()

       try:
           result = subprocess.run(
               ["claude", "-p", prompt, "--model", req.model],
               capture_output=True,
               text=True,
               timeout=300,
           )
       except subprocess.TimeoutExpired:
           log.error("claude -p timed out after 300s")
           raise HTTPException(504, "claude subprocess timed out")

       duration = time.time() - start

       if result.returncode != 0:
           log.error("claude -p failed: rc=%s err=%s", result.returncode, result.stderr[:200])
           raise HTTPException(502, f"claude error: {result.stderr[:200]}")

       log.info("ok model=%s duration=%.1fs", req.model, duration)

       return {
           "id": f"chatcmpl-{uuid.uuid4().hex[:24]}",
           "object": "chat.completion",
           "created": int(time.time()),
           "model": req.model,
           "choices": [
               {
                   "index": 0,
                   "message": {"role": "assistant", "content": result.stdout.strip()},
                   "finish_reason": "stop",
               }
           ],
           "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
       }
   ```

6. **Create `README.md`** with:
   - **One-paragraph purpose** - lead with "use Claude Code subscription billing from any OpenAI-API client"; mention `claude -p` so SEO catches the orphaned-OAuth-proxy crowd
   - **Why this exists** - short note that OAuth-token-extraction proxies (Meridian, OpenClaw, etc.) stopped working April 2026; this uses Anthropic's officially supported headless mode instead
   - **Quickstart: Meetily** - the proven, end-to-end-tested path (recap Phase 3 settings)
   - **Compatibility table** - one row per known OpenAI-API client. Columns: client, status (✅ tested / ⚠️ needs streaming / ❌ blocked on tool calls / ❓ untested), notes. Start with: Meetily ✅, Cline ⚠️ needs v1.1 streaming, Continue.dev ⚠️, Cursor ⚠️, Open WebUI ✅ probable, Aider ⚠️, LibreChat ✅ probable, AnythingLLM ✅ probable. Invite PRs for new rows.
   - **Setup commands** (recap of this phase)
   - **Start/stop commands** (`launchctl bootstrap` / `launchctl bootout`)
   - **Log locations**
   - **Troubleshooting** (Claude not in PATH, port conflicts, auth expired)
   - **Roadmap link** - point to Phase 6 / Open Items for streaming + tool-call status

7. **Test locally in foreground:**
   ```bash
   .venv/bin/uvicorn claude_code_openai_proxy:app --host 127.0.0.1 --port 3456
   ```

   In another terminal:
   ```bash
   # Health check
   curl http://127.0.0.1:3456/health
   # → {"status":"ok"}

   # End-to-end chat completion
   curl -s http://127.0.0.1:3456/v1/chat/completions \
     -H "Content-Type: application/json" \
     -d '{
       "model": "claude-sonnet-4-6",
       "messages": [{"role": "user", "content": "Reply with the single word: OK"}]
     }' | python3 -m json.tool
   # → choices[0].message.content should be "OK" or similar
   ```

   Kill foreground server (Ctrl-C) when satisfied.

---

### Phase 2: Deploy as LaunchAgent (15 min)

Goal: Have launchd run the proxy persistently in the background, auto-start at login, auto-restart on crash.

1. **Create `~/Library/LaunchAgents/com.local.claude-code-openai-proxy.plist`:**

   ```xml
   <?xml version="1.0" encoding="UTF-8"?>
   <!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN"
     "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
   <plist version="1.0">
   <dict>
     <key>Label</key>
     <string>com.local.claude-code-openai-proxy</string>

     <key>ProgramArguments</key>
     <array>
       <string>/Users/sanjeevpenupala/Library/Application Support/claude-code-openai-proxy/.venv/bin/uvicorn</string>
       <string>claude_code_openai_proxy:app</string>
       <string>--host</string>
       <string>127.0.0.1</string>
       <string>--port</string>
       <string>3456</string>
     </array>

     <key>WorkingDirectory</key>
     <string>/Users/sanjeevpenupala/Library/Application Support/claude-code-openai-proxy</string>

     <key>EnvironmentVariables</key>
     <dict>
       <key>PATH</key>
       <string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string>
       <key>HOME</key>
       <string>/Users/sanjeevpenupala</string>
     </dict>

     <key>RunAtLoad</key>
     <true/>

     <key>KeepAlive</key>
     <true/>

     <key>StandardOutPath</key>
     <string>/Users/sanjeevpenupala/Library/Logs/claude-code-openai-proxy.log</string>

     <key>StandardErrorPath</key>
     <string>/Users/sanjeevpenupala/Library/Logs/claude-code-openai-proxy.err</string>
   </dict>
   </plist>
   ```

   **Critical:** The `PATH` env var must include the directory containing the `claude` binary (typically `/opt/homebrew/bin`). Verify with `which claude` first.

2. **Load the agent:**
   ```bash
   launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.local.claude-code-openai-proxy.plist
   ```

3. **Verify it's running:**
   ```bash
   launchctl list | grep claude-code-openai-proxy
   # Should show: PID  0  com.local.claude-code-openai-proxy

   curl http://127.0.0.1:3456/health
   # → {"status":"ok"}
   ```

4. **Verify it survives restart:**
   ```bash
   # Kill the running uvicorn manually
   pkill -f "claude_code_openai_proxy"

   # Wait 2 sec, check again
   sleep 2
   launchctl list | grep claude-code-openai-proxy
   # Should be running again with a new PID (KeepAlive worked)
   ```

5. **Useful management commands** (record in README):
   ```bash
   # Stop and unload
   launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/com.local.claude-code-openai-proxy.plist

   # Reload after plist edits
   launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/com.local.claude-code-openai-proxy.plist
   launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.local.claude-code-openai-proxy.plist

   # Tail logs
   tail -f ~/Library/Logs/claude-code-openai-proxy.log
   tail -f ~/Library/Logs/claude-code-openai-proxy.err
   ```

---

### Phase 3: Wire Meetily to the Proxy (5 min)

Goal: Replace Meetily's native Claude provider with the proxy.

1. Open Meetily → Settings → Summary Model Configuration.
2. **Summarization Model:** Custom Server (OpenAI)
3. **Endpoint URL:** `http://127.0.0.1:3456/v1`
   - **Important:** Meetily appends `/chat/completions` to whatever URL you enter. With `/v1` suffix, requests land at `/v1/chat/completions` (matches our FastAPI route). Do NOT add `/chat/completions` to the URL yourself.
4. **Model Name:** `claude-sonnet-4-6`
5. **API Key:** leave blank (proxy ignores it; if Meetily requires non-empty, enter any placeholder like `na`)
6. Click **Test Connection** - should succeed.
7. Save settings.

---

### Phase 4: End-to-End Validation (15 min)

Goal: Prove the full chain works on a real meeting.

1. Record a 5-10 minute test meeting (solo dictation is fine for the first test).
2. Stop recording.
3. Trigger "Generate Summary" in Meetily.
4. Confirm:
   - Summary appears in Meetily UI (no error)
   - Quality matches what Phase 0's native-Claude test produced
   - `~/Library/Logs/claude-code-openai-proxy.log` shows `ok model=claude-sonnet-4-6 duration=<N>s`
5. If errors:
   - Check `claude-code-openai-proxy.err` first
   - Common: `claude: command not found` → fix PATH in plist
   - Common: timeout → bump timeout in `claude_code_openai_proxy.py`
   - Common: subprocess permission denied → check Claude Code auth still valid

6. Record a real 2-5 person meeting once the USB mic arrives. Validate end-to-end with realistic audio.

---

### Phase 5: Git Repo + GitHub Push (15 min)

Goal: Track changes in git, push to a private GitHub repo under the `sanjeevpenupala` account, and set up automatic per-directory account selection so future `gh` commands in this dir always use the right account without manual switching.

#### Background: gh CLI per-directory accounts

`gh` has **no native per-directory account selection** (confirmed: feature request cli/cli#12459 is open, unimplemented as of May 2026). The clean workaround is `direnv` + `GH_TOKEN` env var. `GH_TOKEN` overrides global `gh auth switch` state without mutating it - other terminals stay on their own active accounts.

#### Setup steps

1. **Install direnv** (skip if already installed):
   ```bash
   brew install direnv
   ```
   Add to `~/.zshrc` (if not present):
   ```bash
   eval "$(direnv hook zsh)"
   ```
   Reload shell: `exec zsh`.

2. **Stage the App Support directory:**
   ```bash
   cd ~/Library/Application\ Support/claude-code-openai-proxy
   ```

3. **Get a token for `sanjeevpenupala`:**
   ```bash
   gh auth token --user sanjeevpenupala
   ```
   Copy the output (starts with `gho_` or `ghp_`).

4. **Create `.envrc` in the project directory:**
   ```bash
   cat > .envrc <<'EOF'
   export GH_TOKEN=<paste-token-here>
   EOF
   chmod 600 .envrc
   direnv allow
   ```

5. **Add `.gitignore`** (critical: `.envrc` contains a credential):
   ```bash
   cat > .gitignore <<'EOF'
   .venv/
   .envrc
   *.log
   __pycache__/
   *.pyc
   EOF
   ```

6. **Copy the active plist into the repo** as source-of-truth:
   ```bash
   cp ~/Library/LaunchAgents/com.local.claude-code-openai-proxy.plist .
   ```

7. **Configure local git identity** (so commits attribute to the personal account, not work):
   ```bash
   git init
   git config user.name "Sanjeev Penupala"
   git config user.email "<sanjeevpenupala-email>"   # use the email tied to the sanjeevpenupala GitHub account
   ```
   Local config (no `--global`) keeps work-account commits unaffected elsewhere.

8. **Verify `GH_TOKEN` is in effect:**
   ```bash
   gh auth status
   # Should show: "Logged in to github.com account sanjeevpenupala (GH_TOKEN)"
   ```

9. **Initial commit:**
   ```bash
   git add .
   git commit -m "Initial claude-code-openai-proxy for Meetily summarization"
   ```

10. **Create the GitHub repo and push:**
    ```bash
    gh repo create claude-code-openai-proxy \
      --public \
      --source=. \
      --remote=origin \
      --description "Local OpenAI-compatible proxy that wraps the 'claude -p' subprocess so any OpenAI-API client (Meetily, Cline, Continue, Cursor, Open WebUI, Aider, etc.) can use Claude Code subscription billing." \
      --push
    ```

11. **Verify:**
    ```bash
    gh repo view --web   # opens the repo in browser
    ```

#### How the auto-switch works after setup

- `cd ~/Library/Application\ Support/claude-code-openai-proxy` → direnv loads `.envrc` → `GH_TOKEN` is set → all `gh` commands here use `sanjeevpenupala`.
- `cd` away → direnv unloads → `GH_TOKEN` is unset → `gh` reverts to whatever account is globally active.
- Works for any clone of the repo: just create `.envrc` in the clone dir and `direnv allow`.

#### Tradeoffs and maintenance

- **Token in plaintext:** `.envrc` is `chmod 600` and `.gitignore`-listed, but it's still a file. For higher security, use `op` (1Password CLI) to fetch the token at load time: `export GH_TOKEN=$(op read "op://Personal/GitHub sanjeevpenupala/token")`.
- **Token rotation:** PATs don't auto-rotate. If you create a fine-grained PAT, set an expiry (90 days is common) and calendar a reminder to refresh `.envrc`.
- **Why not `gh auth switch`:** That mutates the global active account. If you forget to switch back, the next gh command outside this dir uses the wrong account. `GH_TOKEN` is scoped to the directory via direnv.

---

### Phase 6: Streaming support (v1.1, post-launch)

Goal: Unlock the IDE / agent client cohort (Cline, Continue.dev, Cursor, Zed, Roo Code, Aider in some modes). Without streaming, these clients either hang, timeout, or refuse to connect.

This phase is **not part of v1 shipping**. v1 ships with v1 working for Meetily. Phase 6 is the first post-launch milestone and the most-requested generic feature.

1. **Detect `stream: true` in the request body.** Branch into the streaming code path; non-streaming path stays unchanged.

2. **Invoke `claude -p` with `--output-format stream-json`.** This makes Claude Code emit one JSON object per line on stdout instead of buffering the full response.

3. **Stream the subprocess stdout line-by-line** using `asyncio.create_subprocess_exec` and `process.stdout.readline()` in an async loop. Don't use `subprocess.run` here - it buffers.

4. **Translate each Claude stream-json line into one OpenAI SSE chunk:**
   ```
   data: {"id":"chatcmpl-...","object":"chat.completion.chunk","choices":[{"index":0,"delta":{"content":"..."},"finish_reason":null}]}\n\n
   ```
   Emit a final `data: [DONE]\n\n` terminator.

5. **Return as `StreamingResponse(content_generator, media_type="text/event-stream")`** from FastAPI. Set `Cache-Control: no-cache` and `X-Accel-Buffering: no` headers to defeat any intermediate buffering.

6. **Test matrix:**
   - `curl -N` against the endpoint with `"stream": true` - verify chunks arrive incrementally, not in one blob at the end
   - Cline: connect, send a request, watch tokens stream in the UI
   - Continue.dev: same
   - One streaming-aware non-IDE client (e.g., a Python OpenAI SDK script with `stream=True`)

7. **Verify v1 (Meetily, non-streaming) still works unchanged** - Meetily does not send `stream: true`, so it must continue hitting the original code path with no behavior change.

8. **Bump README compatibility table** - flip ⚠️ rows to ✅ as each client is verified.

---

## Open Items / Future Considerations

v1 ships non-streaming chat completions, which is everything Meetily needs. Generic-scope items below are tracked as PR-able follow-ups, not blockers.

### Generic-scope follow-ups (track in GitHub issues once repo is public)

| Item | Priority | Trigger / unlock |
|---|---|---|
| Streaming SSE responses | **v1.1, high** | Required by Cline, Continue.dev, Cursor, Zed, Roo Code, most IDE/agent clients. Implementation: `claude -p --output-format stream-json`, translate to OpenAI `data: {...}\n\n` SSE chunks. ~+50 LoC. See Phase 6. |
| OpenAI tool / function calling | Medium | Required for coding-assistant clients (Aider in some modes, Cline, Continue). Map OpenAI `tools[]` to Claude tool definitions, translate `tool_use` blocks back. ~+80-120 LoC. |
| Vision / `image_url` content parts | Medium | Required by multimodal clients. Base64 decode, pipe to stdin or temp file. ~+30-50 LoC. |
| Model name aliasing (`gpt-4o` → `claude-opus-4-x`, etc.) | Low | Clients hardcode OpenAI model names. Config-file map. ~+20 LoC. |
| `/v1/models` endpoint | Low | Some clients enumerate models on connect. Trivial. |
| Graceful 501 for unsupported endpoints (`/v1/embeddings`, `/v1/completions`) | Low | Better than 404 for client error messages. |
| Subprocess pooling / warm starts | Defer | If cold-start latency consistently >10s. |
| Retry / fallback to direct Anthropic API key | Defer | If `claude -p` becomes unreliable or Agent SDK credits run out mid-month. |

### Meetily-specific follow-ups

| Item | Trigger to revisit |
|---|---|
| Custom summarization prompt template | If Meetily defaults produce poor action items |
| Diarization (switch to MacWhisper Pro) | If action-item attribution is wrong often enough to matter |
| Speed upgrade: switch to MacWhisper for Parakeet via MLX | If ONNX-CPU Parakeet feels too slow for long meetings |

---

## Cost Notes

- **Before June 15, 2026:** `claude -p` usage draws from your flat Claude Max subscription pool (interactive + programmatic share the same limits).
- **After June 15, 2026:** `claude -p` and Agent SDK use draws from a separate monthly Agent SDK credit:
  - Pro: $20/mo
  - Max 5x: $100/mo
  - Max 20x: $200/mo
- **Per-meeting estimate:** ~10k input tokens + ~2k output tokens at Sonnet 4.6 rates = ~$0.06 per meeting.
- **Monthly estimate** (20 meetings/mo): ~$1.20. Negligible vs the Agent SDK credit cap.

---

## Files Created

```
~/Library/Application Support/claude-code-openai-proxy/
├── .venv/
├── .gitignore
├── claude_code_openai_proxy.py
├── com.local.claude-code-openai-proxy.plist    # source copy
├── README.md
└── requirements.txt

~/Library/LaunchAgents/
└── com.local.claude-code-openai-proxy.plist    # active copy

~/Library/Logs/
├── claude-code-openai-proxy.log
└── claude-code-openai-proxy.err
```

---

## Rollback

If anything breaks Meetily (or any other client) or causes problems:

1. **Disable the proxy but keep code:**
   ```bash
   launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/com.local.claude-code-openai-proxy.plist
   ```

2. **Switch Meetily back to native Claude** (with direct API key) or Ollama.

3. **Full uninstall:**
   ```bash
   launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/com.local.claude-code-openai-proxy.plist
   rm ~/Library/LaunchAgents/com.local.claude-code-openai-proxy.plist
   rm -rf ~/Library/Application\ Support/claude-code-openai-proxy
   rm ~/Library/Logs/claude-code-openai-proxy.{log,err}
   ```
