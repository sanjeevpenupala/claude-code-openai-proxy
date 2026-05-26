# claude-code-openai-proxy — v1.1 Spec (Generic OpenAI-Compat Layer)

**Status:** Design. Implementation gated on v1.0 shipping and Meetily end-to-end validation.

**Goal:** Take the v1.0 proxy from "Meetily works" to "honestly generic." After v1.1, a credible compatibility-table claim of ✅ covers: Meetily, Open WebUI, LibreChat, Aider, Continue.dev (chat mode), AnythingLLM. IDE agent clients that require OpenAI tool-calling (Cline, Cursor, Continue.dev agent mode, Roo Code, Zed agent mode) are deferred to v2.0.

**Non-goals for v1.1:**
- OpenAI `tools` / function calling (own design pass; ~200 LoC + integration tests against Cline)
- Vision (`image_url` content parts) — accept and warn-log, no decode
- `logprobs` — impossible through `claude -p`; return `null`
- `n > 1` — clamp to 1 or 400
- `/v1/embeddings`, `/v1/completions` (legacy text), `/v1/responses` — 501 stub

---

## Scope summary

| Capability | v1.0 | v1.1 | v2.0 |
|---|---|---|---|
| Non-streaming chat completions | ✅ | ✅ | ✅ |
| `system` → `--append-system-prompt` | ✅ | ✅ | ✅ |
| `--tools ""`, `--setting-sources ""`, stdin prompt | ✅ | ✅ | ✅ |
| Async subprocess | ✅ | ✅ | ✅ |
| Streaming SSE | ❌ | ✅ | ✅ |
| `GET /v1/models` | ❌ | ✅ | ✅ |
| OpenAI error envelope | ❌ | ✅ | ✅ |
| CORS + `OPTIONS` preflight | ❌ | ✅ | ✅ |
| Multi-part `content` flattening | partial (text only) | full (decode-aware) | full |
| `usage` token counts | zeros | tiktoken estimate | exact |
| `reasoning_effort` → thinking budget | ❌ | ✅ | ✅ |
| `response_format: json_object` / `json_schema` | ❌ | best-effort via prompt | exact |
| OpenAI tool calling | ❌ | ❌ | ✅ |

LoC delta v1.0 → v1.1: ~115. v1.1 → v2.0: ~200 + tests.

---

## Feature 1: Streaming SSE

### Trigger
`stream: true` in request body. Non-streaming path stays untouched.

### Subprocess
Add `--output-format stream-json --verbose --include-partial-messages`. Claude emits newline-delimited JSON events on stdout, one event per line. `--include-partial-messages` is what enables token-level `text_delta` events; without it you only get full-message snapshots.

### Translation
Read lines from the subprocess via `process.stdout` async iterator. Parse JSON, then translate:

**Event schema (empirically verified, Claude Code 2.1.142):**

| Claude event | What it means | OpenAI translation |
|---|---|---|
| `{type:"system", subtype:"init", ...}` | Session metadata | **Trigger:** emit OpenAI role-only opener chunk |
| `{type:"rate_limit_event", ...}` | Rate-limit status | Ignore (log if `status != "allowed"`) |
| `{type:"stream_event", event:{type:"message_start", ...}}` | Anthropic message envelope start | Ignore |
| `{type:"stream_event", event:{type:"content_block_start", ...}}` | Text block opens | Ignore |
| `{type:"stream_event", event:{type:"content_block_delta", delta:{type:"text_delta", text:"<tok>"}}}` | **Token delta** | **Emit OpenAI content chunk** with `delta.content = text` |
| `{type:"stream_event", event:{type:"content_block_stop", ...}}` | Text block closes | Ignore |
| `{type:"stream_event", event:{type:"message_delta", delta:{stop_reason:"end_turn"}, usage:{...}}}` | Stop info + final usage | Capture stop_reason + usage for the final chunk |
| `{type:"stream_event", event:{type:"message_stop"}}` | Anthropic message done | Ignore |
| `{type:"assistant", message:{...}}` | **Full message snapshot — duplicate of accumulated deltas** | **Ignore (would double-send content)** |
| `{type:"result", subtype:"success", result:"...", usage:{...}, total_cost_usd, is_error, api_error_status}` | Final summary | **Emit final OpenAI chunk** with `finish_reason: "stop"` (map from `stop_reason`) + optional usage chunk if `stream_options.include_usage` |

**Stop reason map:** Anthropic → OpenAI
- `end_turn` → `stop`
- `max_tokens` → `length`
- `stop_sequence` → `stop`
- `tool_use` → `tool_calls` (n/a in v1.1 since tools disabled)

**Error handling:** if `result.is_error == true` or `api_error_status` is set, emit OpenAI error envelope chunk then `[DONE]` (see "Error mid-stream" below).

Event sequence the proxy MUST emit:

1. **Role-only opener** (first chunk):
   ```json
   {"id":"chatcmpl-…","object":"chat.completion.chunk","created":N,"model":"…",
    "choices":[{"index":0,"delta":{"role":"assistant","content":""},"finish_reason":null}]}
   ```
   LiteLLM-based and LangChain-based clients (Cline, Continue, Aider) rely on seeing role first. Don't skip this.

2. **N content chunks:**
   ```json
   {"…","choices":[{"index":0,"delta":{"content":"<token slice>"},"finish_reason":null}]}
   ```

3. **Final chunk** with empty delta and a finish reason:
   ```json
   {"…","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}
   ```

4. **Optional usage chunk** when `stream_options.include_usage == true`:
   ```json
   {"…","choices":[],"usage":{"prompt_tokens":N,"completion_tokens":N,"total_tokens":N}}
   ```

5. **Terminator:** `data: [DONE]\n\n`.

Same `id` across all chunks in a stream. Same `created` timestamp. Same `model`.

### FastAPI wiring
`StreamingResponse(generator, media_type="text/event-stream")` with headers:
```
Cache-Control: no-cache
Connection: keep-alive
X-Accel-Buffering: no
```
The third header defeats nginx-style buffering should anyone ever put a reverse proxy in front.

### Error mid-stream
If `claude -p` exits nonzero after some content already flushed, emit a final `error` event in OpenAI's shape and then `[DONE]`:
```json
data: {"error":{"message":"…","type":"server_error"}}\n\n
data: [DONE]\n\n
```
This is non-standard but widely tolerated; the alternative (closing the connection abruptly) breaks more clients.

### Test cases
- `curl -N` with `stream: true` — verify incremental flush, not blob.
- Sync (`stream: false`) request continues to use the non-streaming path with identical output to v1.0.
- Subprocess killed mid-stream — proxy must not leak the process; cancel and propagate.
- `stream_options.include_usage = true` — verify the usage chunk arrives before `[DONE]`.

---

## Feature 2: `GET /v1/models`

### Why
Open WebUI, LibreChat, and Cline issue this on connect to populate the model picker. A 404 here yields an empty model list in those UIs.

### Response
```json
{
  "object": "list",
  "data": [
    {"id":"claude-opus-4-7","object":"model","created":1700000000,"owned_by":"anthropic"},
    {"id":"claude-sonnet-4-6","object":"model","created":1700000000,"owned_by":"anthropic"},
    {"id":"claude-haiku-4-5","object":"model","created":1700000000,"owned_by":"anthropic"}
  ]
}
```

### Notes
- Hardcode the list. No need to dynamically probe `claude --help` or call the Anthropic models API.
- `created` can be a fixed sentinel.
- `owned_by` is informational; clients display it but don't act on it.

---

## Feature 3: OpenAI Error Envelope

### Why
FastAPI's default `HTTPException` yields `{"detail":"…"}`. OpenAI SDK and most clients special-case the `{"error": {...}}` shape — wrong shape can manifest as `KeyError` traces or silent generic-error messages.

### Implementation
Install a single FastAPI exception handler that intercepts `HTTPException` and rewrites the body to:
```json
{
  "error": {
    "message": "…",
    "type": "invalid_request_error" | "authentication_error" | "rate_limit_error" | "server_error",
    "code": null,
    "param": null
  }
}
```

Status-code → `type` map:
- 400 → `invalid_request_error`
- 401 → `authentication_error`
- 403 → `permission_error`
- 429 → `rate_limit_error`
- 5xx → `server_error`

Update v1.0's `_map_claude_error` to throw with these statuses; the envelope wrapper handles the rest.

### Test cases
- Send invalid JSON → 400 with `invalid_request_error`.
- Auth-expired path (simulate via mocked stderr) → 401 with `authentication_error`.
- Rate-limit stderr pattern → 429 with `rate_limit_error`.

---

## Feature 4: CORS and `OPTIONS` Preflight

### Why
Browser-based clients (Open WebUI, LibreChat web UI) enforce CORS even against `127.0.0.1`. Without CORS, the proxy is invisible to them.

### Implementation
`fastapi.middleware.cors.CORSMiddleware` configured:
```python
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],          # loopback-only deployment; permissive is fine
    allow_methods=["GET","POST","OPTIONS"],
    allow_headers=["authorization","content-type"],
)
```

Confirm `OPTIONS /v1/chat/completions` returns 200 with the right headers — Open WebUI's preflight is its first contact.

---

## Feature 5: Multi-Part Content Flattening (Full)

### v1.0 behavior
Already flattens `content: [{type:"text", text:"…"}, …]` by extracting `type:"text"` parts. Drops image/audio/file silently.

### v1.1 changes
- Warn-log when non-text parts are present: `WARN dropped 1 image_url part; vision deferred to v2`.
- Accept assistant messages with `content: null` (occurs when a prior turn was a tool call — even though we don't support tool calls yet, some clients always send the field). Treat as empty string.
- Accept `refusal` parts on assistant messages by surfacing the refusal text as content.

### Test cases
- `content` is a string → unchanged.
- `content` is `[{type:"text", text:"a"}, {type:"image_url", …}, {type:"text", text:"b"}]` → result `"a\nb"`, one WARN log line.
- `content: null` on assistant message → empty string, no exception.

---

## Feature 6: `usage` Token Estimates via tiktoken

### Why
Cline, Continue.dev, LibreChat surface usage in their UIs. Hardcoded zeros mislead users about cost. Real Anthropic-accurate counts require post-processing claude's JSON output; tiktoken's `cl100k_base` is wrong by ~10-15% for Claude but order-of-magnitude correct.

### Implementation
```python
import tiktoken
_ENC = tiktoken.get_encoding("cl100k_base")

def _estimate_tokens(text: str) -> int:
    return len(_ENC.encode(text))
```

Populate:
- `prompt_tokens`: sum over all message content + system prompt.
- `completion_tokens`: count on the response.
- `total_tokens`: sum.

For streaming with `include_usage`, compute completion_tokens by accumulating chunk content and encoding once at the end.

Add `tiktoken>=0.8` to `requirements.txt`.

### Honesty note
README compatibility table should add: "Usage counts are tiktoken estimates and ~10-15% off Anthropic's actual counts. Use Anthropic's billing dashboard for spend tracking."

---

## Feature 7: `reasoning_effort` → `--effort`

### Why
o-series clients (and any GPT-5 client) send `reasoning_effort: "low"|"medium"|"high"|"xhigh"|"minimal"`. Claude Code natively exposes `--effort <level>` with the **exact same set of levels** — verified on Claude Code 2.1.142. 1:1 passthrough.

### Implementation
Direct map, no translation logic needed:

| `reasoning_effort` | `--effort` |
|---|---|
| `minimal` / `none` | omit flag (or `low` if proxy wants a floor) |
| `low` | `low` |
| `medium` | `medium` |
| `high` | `high` |
| `xhigh` | `xhigh` |
| (any value) `max` | `max` |

If the field is absent from the request, omit `--effort` and let claude pick its default. Free win.

---

## Feature 8: `response_format`

### Trigger
`response_format: {"type":"json_object"}` or `{"type":"json_schema", "json_schema": {...}}`.

### Implementation
Claude Code natively exposes `--json-schema <schema>` for structured output enforcement — verified on Claude Code 2.1.142. Use it instead of prompt-injection hacks.

| OpenAI `response_format` | Claude action |
|---|---|
| `{type:"text"}` or absent | No flag |
| `{type:"json_object"}` | `--json-schema '{"type":"object"}'` (permissive object schema) |
| `{type:"json_schema", json_schema:{schema:S}}` | `--json-schema '<S serialized>'` |
| `{type:"json_schema", json_schema:{strict:true, schema:S}}` | `--json-schema '<S serialized>'` + post-validate response with `jsonschema` library; on validation fail, return 502 with descriptive error |

For non-strict mode, trust claude's native enforcement and don't post-validate.

### Test cases
- `json_object` request → response parses with `json.loads()`.
- `json_schema` non-strict → response parses; schema mismatches logged but returned.
- `json_schema` strict → response parses AND validates; mismatches surface as 502.

---

## Open questions to resolve during implementation

1. ~~Exact `claude -p` streaming JSON event schema.~~ **Resolved.** Schema captured against Claude Code 2.1.142 (see Feature 1 table). Re-verify if claude is upgraded across major versions.

2. **Does `claude -p` propagate SIGTERM cleanly to its child Anthropic API call?** If proxy kills the subprocess mid-stream, do we leak HTTP connections on the Anthropic side? Test: kill mid-stream, verify no zombie process and no residual network connection.

3. ~~Thinking-budget flag in current Claude Code release.~~ **Resolved.** `--effort low|medium|high|xhigh|max` confirmed on 2.1.142.

4. **Concurrent streams.** Two simultaneous Meetily summaries with `stream: true` — does claude OAuth handle this? Likely yes (separate subprocesses, separate API calls), but worth a smoke test.

5. **CORS allowlist vs `*`.** For a single-user local tool, `*` is fine. Worth revisiting if we ever bind to non-loopback or distribute as a shared install.

6. **Cost note.** `--setting-sources ""` reduces cost ~16x on accounts with many plugins/skills/MCPs because it skips loading them into the system prompt (verified: $0.034 vs $0.56 per "say hello" call). Must be present on EVERY invocation — without it the proxy will silently burn the user's Agent SDK credit pool.

---

## Implementation order

1. Refactor v1.0 error responses to OpenAI envelope (Feature 3). Touches every error path.
2. Add `GET /v1/models` (Feature 2). Trivial, unblocks browser UI clients.
3. Add CORS middleware (Feature 4). Trivial.
4. Streaming SSE (Feature 1). The bulk of the work.
5. tiktoken usage estimates (Feature 6).
6. Multi-part content polish (Feature 5).
7. `reasoning_effort` mapping (Feature 7).
8. `response_format` prompt injection (Feature 8).

Each step ships independently. Step 4 is the gating value-add; everything else is hygiene around it.

---

## Validation matrix for v1.1 ship

| Client | Test | Pass criterion |
|---|---|---|
| Meetily | Summarize a real 10-min meeting | Same output as v1.0; non-streaming path untouched |
| Open WebUI | Connect, pick a model, chat | Model list populates; messages stream live in UI |
| LibreChat | Same | Same |
| Aider | `aider --openai-api-base http://127.0.0.1:3456/v1` on a sample repo | Tokens stream; no tool-call requirement triggered |
| Continue.dev (chat mode) | Configure as OpenAI provider, ask a question | Streaming works; usage displayed |
| curl `-N` | `stream: true` request | Incremental chunks visible, terminator received |

Cline / Cursor / Continue agent mode are **expected to fail** at v1.1 (no tool calling). README should say so explicitly with a link to v2.0 tracking issue.
