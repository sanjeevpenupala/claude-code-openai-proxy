"""
claude-code-openai-proxy v1.0

Local OpenAI-compatible chat completions proxy that wraps `claude -p`.
Scoped for Meetily (non-streaming, single user/system message). The generic-client
roadmap (streaming, /v1/models, OpenAI error envelope, CORS, multi-part content,
tool calls) lives in docs/SPEC-v1.1.md.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from typing import Any

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("proxy")

CLAUDE_TIMEOUT_SECONDS = int(os.environ.get("CCOP_TIMEOUT", "300"))
DEFAULT_MODEL = "claude-sonnet-4-6"

app = FastAPI(title="claude-code-openai-proxy", version="1.0")


class Message(BaseModel):
    role: str
    # Accept either a string (Meetily) or a list of OpenAI content parts (future clients).
    # v1 flattens text parts and drops image/audio/file parts.
    content: str | list[dict[str, Any]]

    model_config = {"extra": "ignore"}


class ChatRequest(BaseModel):
    model: str = DEFAULT_MODEL
    messages: list[Message]
    # `claude -p` exposes no sampling knobs; these are accepted to keep clients happy
    # and dropped on the floor. Document this prominently in the README.
    temperature: float | None = None
    top_p: float | None = None
    max_tokens: int | None = None
    stream: bool = False

    model_config = {"extra": "ignore"}


def _flatten_content(content: str | list[dict[str, Any]]) -> str:
    if isinstance(content, str):
        return content
    parts: list[str] = []
    for part in content:
        if isinstance(part, dict) and part.get("type") == "text":
            parts.append(part.get("text", ""))
    return "\n".join(parts)


def _split_messages(messages: list[Message]) -> tuple[str, str]:
    """Return (system_prompt, conversation_transcript).

    System / developer messages collapse into one --append-system-prompt payload.
    Remaining turns are joined as [role]-labeled blocks fed via stdin.
    """
    system_parts: list[str] = []
    convo_parts: list[str] = []
    for m in messages:
        text = _flatten_content(m.content)
        if m.role in ("system", "developer"):
            if text:
                system_parts.append(text)
        else:
            convo_parts.append(f"[{m.role}]\n{text}")
    return "\n\n".join(system_parts), "\n\n".join(convo_parts)


def _map_claude_error(returncode: int, stdout: str, stderr: str) -> HTTPException:
    # `claude -p` writes user-facing errors to stdout, not stderr. Prefer stdout;
    # fall back to stderr if stdout is empty.
    text = (stdout or stderr or "").strip()
    snippet = text[:300]
    low = snippet.lower()
    if "not logged in" in low or "please run /login" in low or "unauthorized" in low:
        return HTTPException(401, f"claude auth expired or missing: {snippet}")
    if "rate limit" in low or "rate-limit" in low or "429" in low or "quota" in low:
        return HTTPException(429, f"claude rate-limited: {snippet}")
    return HTTPException(502, f"claude error (rc={returncode}): {snippet}")


def _parse_claude_json(stdout: str) -> dict[str, Any] | None:
    """Extract the `--output-format json` result object from stdout.

    `claude -p --output-format json` prints one JSON object. But the CLI can also
    splice diagnostic lines into stdout (intermittently, e.g. an MCP "listTools"
    notice when many MCP servers are configured). Parse defensively so stray
    non-JSON lines before or after the object are tolerated and ignored.
    """
    s = stdout.strip()
    if not s:
        return None
    # Happy path: stdout is exactly the JSON object.
    try:
        obj = json.loads(s)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass
    # Noise tolerance: the object is emitted on a single line, so scan lines
    # (newest first) for one that parses as a JSON object.
    for line in reversed(s.splitlines()):
        line = line.strip()
        if not (line.startswith("{") and line.endswith("}")):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            return obj
    # Last resort: carve out the outermost brace span.
    i, j = s.find("{"), s.rfind("}")
    if 0 <= i < j:
        try:
            obj = json.loads(s[i : j + 1])
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass
    return None


def _usage_from_claude(usage: Any) -> dict[str, int]:
    """Map claude's usage block to OpenAI-style token counts."""
    if not isinstance(usage, dict):
        return {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

    def _int(value: Any) -> int:
        return value if isinstance(value, int) else 0

    prompt = (
        _int(usage.get("input_tokens"))
        + _int(usage.get("cache_read_input_tokens"))
        + _int(usage.get("cache_creation_input_tokens"))
    )
    completion = _int(usage.get("output_tokens"))
    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
    }


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/v1/chat/completions")
async def chat(req: ChatRequest) -> dict[str, Any]:
    if req.stream:
        raise HTTPException(400, "Streaming not supported in v1.0; see docs/SPEC-v1.1.md")

    system_prompt, user_prompt = _split_messages(req.messages)
    if not user_prompt:
        raise HTTPException(400, "messages must contain at least one non-system message")

    # Flags rationale:
    #   --tools ""              : disable all built-in tools (text-only output)
    #   --max-turns 1           : belt-and-suspenders against agentic loops
    #   --output-format json    : structured result object; the assistant answer is the
    #                             `result` field, isolated from any stray stdout
    #                             diagnostics (e.g. intermittent MCP "listTools" notices)
    #                             that --output-format text would splice into the reply.
    #   --setting-sources ""    : skip user/project/local settings - no hooks, no plugins,
    #                             no MCP servers, no CLAUDE.md auto-discovery. Critical:
    #                             do NOT use --bare here; --bare disables OAuth reads and
    #                             forces ANTHROPIC_API_KEY, defeating the subscription-
    #                             billing premise. --setting-sources "" preserves OAuth.
    #                             Side benefit: ~16x cheaper per call when the user has
    #                             many plugins/skills installed (~$0.03 vs ~$0.56 baseline).
    cmd: list[str] = [
        "claude", "-p",
        "--model", req.model,
        "--tools", "",
        "--max-turns", "1",
        "--output-format", "json",
        "--setting-sources", "",
    ]
    if system_prompt:
        cmd.extend(["--append-system-prompt", system_prompt])

    async def _invoke() -> tuple[int, str, str]:
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError:
            log.error("claude binary not found on PATH")
            raise HTTPException(500, "claude binary not found; check PATH in LaunchAgent plist")
        try:
            out, err = await asyncio.wait_for(
                proc.communicate(input=user_prompt.encode("utf-8")),
                timeout=CLAUDE_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            log.error("claude -p timed out after %ds", CLAUDE_TIMEOUT_SECONDS)
            raise HTTPException(504, f"claude subprocess timed out after {CLAUDE_TIMEOUT_SECONDS}s")
        return (
            proc.returncode or 0,
            out.decode("utf-8", errors="replace"),
            err.decode("utf-8", errors="replace"),
        )

    start = time.time()
    rc, out_text, err_text = await _invoke()

    # Silent rc=1 (no stdout, no stderr) is a known transient failure mode. Retry once.
    if rc != 0 and not out_text.strip() and not err_text.strip():
        log.warning("claude -p silent rc=%s; retrying once", rc)
        await asyncio.sleep(1.0)
        rc, out_text, err_text = await _invoke()

    duration = time.time() - start

    if rc != 0:
        log.error("claude -p failed: rc=%s out=%s err=%s", rc, out_text[:200], err_text[:200])
        raise _map_claude_error(rc, out_text, err_text)

    # Pull the assistant answer from the structured result object. The `result` field
    # is the model's reply only; diagnostic lines the CLI may print to stdout live
    # outside it and are dropped. Fall back to raw stdout if the shape ever changes,
    # so an unexpected output format degrades instead of hard-failing.
    parsed = _parse_claude_json(out_text)
    if parsed is None:
        log.warning("claude -p JSON parse failed; falling back to raw stdout")
        content = out_text.strip()
        usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    elif parsed.get("is_error") or parsed.get("subtype") not in (None, "success"):
        message = str(parsed.get("result") or parsed.get("subtype") or "unknown error")
        log.error("claude -p reported error: %s", message[:200])
        raise _map_claude_error(rc, message, err_text)
    else:
        content = str(parsed.get("result") or "").strip()
        usage = _usage_from_claude(parsed.get("usage"))

    log.info(
        "ok model=%s duration=%.1fs out_bytes=%d sys_chars=%d user_chars=%d",
        req.model, duration, len(content), len(system_prompt), len(user_prompt),
    )

    return {
        "id": f"chatcmpl-{uuid.uuid4().hex[:24]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": req.model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ],
        "usage": usage,
    }
