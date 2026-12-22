from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SENSITIVE_ENV_VARS = (
    "WORKER_SHARED_SECRET",
    "GIT_SSH_KEY_PATH",
    "GIT_SSH_KNOWN_HOSTS_PATH",
    "SSH_AUTH_SOCK",
    "SSH_AGENT_PID",
)


@dataclass(frozen=True)
class AgyRunConfig:
    agy_bin: str = "agy"
    model: str | None = None
    effort: str | None = None
    mode: str | None = None
    skip_permissions: bool = True
    timeout_seconds: int = 540

    @classmethod
    def from_env(cls) -> AgyRunConfig:
        raw_timeout = os.getenv("AGY_TIMEOUT_SECONDS", "").strip()
        timeout_seconds = 540
        if raw_timeout:
            try:
                timeout_seconds = max(30, int(raw_timeout))
            except ValueError:
                timeout_seconds = 540

        skip_raw = os.getenv("AGY_SKIP_PERMISSIONS", "true").strip().lower()
        skip_permissions = skip_raw in {"1", "true", "yes", "on"}

        return cls(
            agy_bin=os.getenv("AGY_BIN", "").strip() or "agy",
            model=os.getenv("AGY_MODEL", "").strip() or None,
            effort=os.getenv("AGY_EFFORT", "").strip() or None,
            mode=os.getenv("AGY_MODE", "").strip() or None,
            skip_permissions=skip_permissions,
            timeout_seconds=timeout_seconds,
        )


def build_sanitized_env() -> dict[str, str]:
    """Return subprocess env with worker/SSH secrets removed and git SSH disabled."""
    env = os.environ.copy()
    for key in SENSITIVE_ENV_VARS:
        env.pop(key, None)

    env["GIT_SSH_COMMAND"] = "/bin/false"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["NO_COLOR"] = "1"
    return env


def build_agy_command(
    config: AgyRunConfig,
    prompt: str,
    *,
    is_revision: bool = False,
    conversation_id: str | None = None,
) -> list[str]:
    """Build argument list for headless agy execution without shell interpolation."""
    cmd: list[str] = [
        config.agy_bin,
        "-p",
        prompt,
        "--output-format",
        "stream-json",
        "--print-timeout",
        f"{config.timeout_seconds}s",
    ]
    if config.model:
        cmd.extend(["--model", config.model])
    if config.effort:
        cmd.extend(["--effort", config.effort])
    if config.mode:
        cmd.extend(["--mode", config.mode])
    if config.skip_permissions:
        cmd.append("--dangerously-skip-permissions")

    if is_revision:
        if conversation_id:
            cmd.extend(["--conversation", conversation_id])
        else:
            cmd.append("--continue")

    return cmd


async def check_agy_auth(agy_bin: str) -> tuple[bool, str]:
    """Check whether agy CLI is installed and authenticated."""
    try:
        proc = await asyncio.create_subprocess_exec(
            agy_bin,
            "login",
            "--status",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=build_sanitized_env(),
        )
    except FileNotFoundError:
        return False, f"Binary '{agy_bin}' not found in PATH."
    except Exception as exc:  # pragma: no cover - defensive runtime guard
        return False, f"Failed to check agy auth status: {exc}"

    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=10)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return False, "Timed out while checking agy login status."

    text = (stdout.decode("utf-8", errors="replace") or stderr.decode("utf-8", errors="replace")).strip()
    if not text:
        text = "Logged in" if proc.returncode == 0 else f"Exit code {proc.returncode}"
    return proc.returncode == 0, text[:300]


def _extract_conversation_id(payload: dict[str, Any]) -> str | None:
    for key in ("conversation_id", "conversationId", "session_id", "sessionId"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    for nested_key in ("meta", "metadata", "data", "session"):
        nested = payload.get(nested_key)
        if isinstance(nested, dict):
            found = _extract_conversation_id(nested)
            if found:
                return found
    return None


def _parse_stream_json_line(line: str) -> list[dict[str, Any]]:
    """Defensively translate one stdout line from `agy --output-format stream-json`."""
    stripped = line.strip()
    if not stripped:
        return []

    try:
        payload = json.loads(stripped)
    except json.JSONDecodeError:
        return [{"type": "log", "message": stripped[:500]}]

    if not isinstance(payload, dict):
        return [{"type": "log", "message": str(payload)[:500]}]

    events: list[dict[str, Any]] = []
    conv_id = _extract_conversation_id(payload)
    if conv_id:
        events.append({"type": "meta", "conversation_id": conv_id})

    event_kind = str(payload.get("type") or payload.get("event") or "").lower()

    # Handle explicit error payloads
    if event_kind == "error" or payload.get("error"):
        err_val = payload.get("error") or payload.get("message") or payload
        if isinstance(err_val, dict):
            err_msg = str(err_val.get("message") or err_val)
        else:
            err_msg = str(err_val)
        events.append({"type": "error", "message": err_msg[:800]})
        return events

    # Handle tool call/status hints
    if "tool" in event_kind or payload.get("tool_name") or payload.get("toolName"):
        tool_name = payload.get("tool_name") or payload.get("toolName") or payload.get("name") or "tool"
        events.append({"type": "status", "message": f"Executing tool: {tool_name}"[:300]})
        return events

    # Extract readable text snippets across common JSON streaming schemas
    for key in ("delta", "text", "content", "message", "status", "summary", "result"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            evt_type = "status" if key == "status" else "log"
            events.append({"type": evt_type, "message": value.strip()[:500]})
            break
        if isinstance(value, dict):
            inner_text = value.get("text") or value.get("content") or value.get("message")
            if isinstance(inner_text, str) and inner_text.strip():
                events.append({"type": "log", "message": inner_text.strip()[:500]})
                break

    return events


async def _terminate_process(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    try:
        proc.terminate()
        await asyncio.wait_for(proc.wait(), timeout=5)
    except (asyncio.TimeoutError, ProcessLookupError):
        try:
            proc.kill()
            await proc.wait()
        except ProcessLookupError:
            pass


async def stream_agy_task(
    config: AgyRunConfig,
    repo_path: Path,
    prompt: str,
    *,
    is_revision: bool = False,
    conversation_id: str | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """Spawn agy CLI non-blocking and yield structured event dicts."""
    cmd = build_agy_command(
        config,
        prompt,
        is_revision=is_revision,
        conversation_id=conversation_id,
    )
    yield {
        "type": "status",
        "message": "Resuming coding unit session..." if is_revision else "Deploying coding unit...",
    }

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(repo_path),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=build_sanitized_env(),
        )
    except FileNotFoundError:
        yield {
            "type": "error",
            "message": f"Binary '{config.agy_bin}' not found in worker container.",
            "exit_code": 127,
        }
        return
    except Exception as exc:  # pragma: no cover - defensive runtime guard
        yield {"type": "error", "message": f"Failed to start agy: {exc}", "exit_code": -1}
        return

    queue: asyncio.Queue[tuple[str, str | None]] = asyncio.Queue()

    async def pump(stream: asyncio.StreamReader | None, source: str) -> None:
        if stream is None:
            await queue.put((source, None))
            return
        try:
            while True:
                raw_line = await stream.readline()
                if not raw_line:
                    break
                decoded = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                await queue.put((source, decoded))
        finally:
            await queue.put((source, None))

    stdout_task = asyncio.create_task(pump(proc.stdout, "stdout"))
    stderr_task = asyncio.create_task(pump(proc.stderr, "stderr"))
    eof_count = 0
    hard_timeout = config.timeout_seconds + 15
    loop = asyncio.get_running_loop()
    deadline = loop.time() + hard_timeout
    timed_out = False

    try:
        while eof_count < 2:
            remaining = deadline - loop.time()
            if remaining <= 0:
                timed_out = True
                break
            try:
                source, line = await asyncio.wait_for(queue.get(), timeout=remaining)
            except asyncio.TimeoutError:
                timed_out = True
                break

            if line is None:
                eof_count += 1
                continue

            if source == "stdout":
                for evt in _parse_stream_json_line(line):
                    yield evt
            else:
                cleaned = line.strip()
                if cleaned:
                    yield {"type": "log", "source": "stderr", "message": cleaned[:500]}

        if timed_out:
            await _terminate_process(proc)
            yield {
                "type": "error",
                "message": f"Operation timed out after {hard_timeout} seconds.",
                "exit_code": -1,
            }
            return

        returncode = await proc.wait()
        if returncode == 0:
            yield {"type": "done", "exit_code": 0, "message": "Coding unit completed operation."}
        else:
            yield {
                "type": "error",
                "exit_code": returncode,
                "message": f"Coding unit exited with code {returncode}.",
            }
    finally:
        for t in (stdout_task, stderr_task):
            if not t.done():
                t.cancel()
        await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)
        await _terminate_process(proc)
