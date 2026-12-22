from __future__ import annotations

import asyncio
import hmac
import json
import os
import re
import shlex
import shutil
import tempfile
import time
import urllib.parse
from collections import deque
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from worker.agy_runner import AgyRunConfig, check_agy_auth, stream_agy_task
from worker.skills_manager import SkillsManager

REPO_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
TASK_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
MAX_DIFF_BYTES = 500 * 1024  # 500 KB attachment safety cap


def _env_str(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


WORKSPACE_ROOT = Path(_env_str("WORKSPACE_ROOT", "/workspace/projects"))
SKILLS_DIR = Path(_env_str("SKILLS_DIR", "/root/.gemini/config/skills"))
WORKER_SHARED_SECRET = _env_str("WORKER_SHARED_SECRET")
GIT_SSH_KEY_PATH = Path(_env_str("GIT_SSH_KEY_PATH", "/run/secrets/git_ssh_key"))
GIT_SSH_KNOWN_HOSTS_PATH = Path(_env_str("GIT_SSH_KNOWN_HOSTS_PATH", "/run/secrets/ssh_known_hosts"))
GIT_AUTHOR_NAME = _env_str("GIT_AUTHOR_NAME", "Daily Agent Bot")
GIT_AUTHOR_EMAIL = _env_str("GIT_AUTHOR_EMAIL", "daily-agent@localhost")
AGY_CONFIG = AgyRunConfig.from_env()
skills_manager = SkillsManager(SKILLS_DIR)

if not WORKER_SHARED_SECRET:
    raise RuntimeError("WORKER_SHARED_SECRET is required in the worker container.")

app = FastAPI(title="daily-agent-worker", version="1.0.0")


@dataclass
class TaskState:
    task_id: str
    repo: str
    base_branch: str
    branch: str
    status: str = "running"  # running | awaiting_review | pushed | discarded | failed
    conversation_id: str | None = None
    output_tail: deque[str] = field(default_factory=lambda: deque(maxlen=40))
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)


tasks: dict[str, TaskState] = {}
active_repo_task: dict[str, str] = {}
state_lock = asyncio.Lock()


class TaskRequest(BaseModel):
    task_id: str = Field(..., min_length=1, max_length=64)
    repo: str = Field(default="", max_length=128)
    prompt: str = Field(..., min_length=1, max_length=16000)
    is_revision: bool = False


class SkillSaveRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=80)
    description: str = Field(..., min_length=1, max_length=500)
    body: str = Field(..., min_length=1, max_length=100000)


class SkillImportRequest(BaseModel):
    source: str = Field(..., min_length=1, max_length=512)
    branch: str | None = Field(default=None, max_length=128)


class RepoCloneRequest(BaseModel):
    url: str = Field(..., min_length=1, max_length=512)
    name: str | None = Field(default=None, max_length=128)
    branch: str | None = Field(default=None, max_length=128)


async def require_secret(x_worker_secret: str | None = Header(default=None)) -> None:
    if not x_worker_secret or not hmac.compare_digest(x_worker_secret, WORKER_SHARED_SECRET):
        raise HTTPException(status_code=401, detail="Unauthorized: invalid worker secret.")


def _validate_task_id(task_id: str) -> str:
    if not TASK_ID_RE.match(task_id):
        raise HTTPException(status_code=400, detail="Invalid task_id format.")
    return task_id


def _resolve_repo(repo_name: str) -> Path:
    if not repo_name or ".." in repo_name or not REPO_NAME_RE.match(repo_name):
        raise HTTPException(status_code=400, detail=f"Invalid repo name: '{repo_name}'.")
    root = WORKSPACE_ROOT.resolve()
    candidate = (root / repo_name).resolve()
    if candidate.parent != root or not candidate.is_dir() or not (candidate / ".git").exists():
        raise HTTPException(status_code=404, detail=f"Git repo '{repo_name}' not found under {root}.")
    return candidate


def _list_git_repos() -> list[str]:
    if not WORKSPACE_ROOT.exists() or not WORKSPACE_ROOT.is_dir():
        return []
    repos: list[str] = []
    for entry in WORKSPACE_ROOT.iterdir():
        if entry.is_dir() and REPO_NAME_RE.match(entry.name) and (entry / ".git").exists():
            repos.append(entry.name)
    return sorted(repos)


def _git_base_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    env.pop("WORKER_SHARED_SECRET", None)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_SSH_COMMAND"] = "/bin/false"
    if extra:
        env.update(extra)
    return env


def _build_isolated_ssh_env(tmpdir: str) -> dict[str, str]:
    """Copy the mounted SSH key into a temporary 0600 file and return git env."""
    if not GIT_SSH_KEY_PATH.is_file():
        raise HTTPException(
            status_code=500,
            detail=f"SSH key not found at {GIT_SSH_KEY_PATH}. Check the worker volume mount.",
        )
    tmp_key = Path(tmpdir) / "id_key"
    shutil.copyfile(GIT_SSH_KEY_PATH, tmp_key)
    os.chmod(tmp_key, 0o600)

    ssh_parts = [
        "ssh",
        "-i",
        str(tmp_key),
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        "BatchMode=yes",
    ]
    if GIT_SSH_KNOWN_HOSTS_PATH.is_file():
        ssh_parts.extend(
            [
                "-o",
                "StrictHostKeyChecking=yes",
                "-o",
                f"UserKnownHostsFile={GIT_SSH_KNOWN_HOSTS_PATH}",
            ]
        )
    else:
        tmp_known = Path(tmpdir) / "known_hosts"
        ssh_parts.extend(
            [
                "-o",
                "StrictHostKeyChecking=accept-new",
                "-o",
                f"UserKnownHostsFile={tmp_known}",
            ]
        )
    return _git_base_env({"GIT_SSH_COMMAND": shlex.join(ssh_parts)})


async def _run_git(
    repo_path: Path,
    args: list[str],
    *,
    env: dict[str, str] | None = None,
    timeout: int = 60,
) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        "git",
        *args,
        cwd=str(repo_path),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env or _git_base_env(),
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise HTTPException(status_code=504, detail=f"Git command timed out: git {' '.join(args[:2])}")
    return (
        proc.returncode if proc.returncode is not None else -1,
        stdout.decode("utf-8", errors="replace"),
        stderr.decode("utf-8", errors="replace"),
    )


async def _current_branch(repo_path: Path) -> str:
    rc, out, err = await _run_git(repo_path, ["rev-parse", "--abbrev-ref", "HEAD"])
    if rc != 0:
        raise HTTPException(status_code=500, detail=f"Failed to read active branch: {err.strip()}")
    branch = out.strip()
    if branch == "HEAD":
        raise HTTPException(status_code=409, detail="Repo is in detached HEAD state. Check out a branch first.")
    return branch


def _sse_encode(event: dict[str, Any]) -> str:
    return f"data: {json.dumps(event, ensure_ascii=False)}\n\n"


@app.get("/health", dependencies=[Depends(require_secret)])
async def health() -> dict[str, Any]:
    auth_ok, auth_msg = await check_agy_auth(AGY_CONFIG.agy_bin)
    async with state_lock:
        locks = dict(active_repo_task)
        total_tasks = len(tasks)
    return {
        "status": "ok",
        "workspace_root": str(WORKSPACE_ROOT),
        "agy_bin": AGY_CONFIG.agy_bin,
        "agy_auth_ok": auth_ok,
        "agy_auth_message": auth_msg,
        "ssh_key_mounted": GIT_SSH_KEY_PATH.is_file(),
        "known_hosts_mounted": GIT_SSH_KNOWN_HOSTS_PATH.is_file(),
        "active_locks": locks,
        "tracked_tasks": total_tasks,
        "skills_count": len(skills_manager.list_skills()),
    }


def _derive_repo_name(url: str, explicit_name: str | None) -> str:
    if explicit_name and explicit_name.strip():
        candidate = explicit_name.strip()
    else:
        tail = url.rstrip("/").rsplit("/", 1)[-1].rsplit(":", 1)[-1]
        candidate = tail[:-4] if tail.endswith(".git") else tail
    if not candidate or ".." in candidate or not REPO_NAME_RE.match(candidate):
        raise HTTPException(status_code=400, detail=f"Invalid repository name: '{candidate}'.")
    return candidate


@app.get("/repos", dependencies=[Depends(require_secret)])
async def get_repos() -> dict[str, Any]:
    return {"repos": _list_git_repos()}


def _https_to_ssh_url(url: str) -> str | None:
    parsed = urllib.parse.urlparse(url.strip())
    if parsed.scheme not in {"https", "http"} or not parsed.hostname or parsed.port is not None:
        return None
    path = parsed.path.strip("/")
    if not path or "/" not in path:
        return None
    if not path.endswith(".git"):
        path += ".git"
    return f"git@{parsed.hostname}:{path}"


@app.post("/repos/clone", dependencies=[Depends(require_secret)])
async def clone_repo(req: RepoCloneRequest) -> dict[str, Any]:
    url = req.url.strip()
    if not url or url.startswith("-"):
        raise HTTPException(status_code=400, detail="Invalid repository URL.")

    is_https = url.startswith(("https://", "http://"))
    is_ssh = url.startswith(("git@", "ssh://"))
    if not (is_https or is_ssh):
        raise HTTPException(
            status_code=400,
            detail="URL must start with git@, ssh://, https://, or http://.",
        )

    if is_https and GIT_SSH_KEY_PATH.is_file():
        converted = _https_to_ssh_url(url)
        if converted:
            url = converted
            is_https = False
            is_ssh = True

    branch = req.branch.strip() if req.branch else None
    if branch and branch.startswith("-"):
        raise HTTPException(status_code=400, detail="Invalid branch name.")

    repo_name = _derive_repo_name(url, req.name)
    WORKSPACE_ROOT.mkdir(parents=True, exist_ok=True)
    root = WORKSPACE_ROOT.resolve()
    target = (root / repo_name).resolve()
    if target.parent != root:
        raise HTTPException(status_code=400, detail="Invalid target repository path.")
    if target.exists():
        raise HTTPException(status_code=409, detail=f"Repository '{repo_name}' already exists in {root}.")

    args = ["clone"]
    if branch:
        args.extend(["--branch", branch])
    args.extend(["--", url, str(target)])

    if is_ssh:
        with tempfile.TemporaryDirectory(prefix="daily-agent-clone-") as tmpdir:
            clone_env = _build_isolated_ssh_env(tmpdir)
            rc, out, err = await _run_git(root, args, env=clone_env, timeout=180)
    else:
        rc, out, err = await _run_git(root, args, env=_git_base_env(), timeout=180)

    if rc != 0:
        shutil.rmtree(target, ignore_errors=True)
        raise HTTPException(
            status_code=502,
            detail=f"git clone failed: {(err or out).strip()[:800]}",
        )

    active_branch = await _current_branch(target)
    return {
        "status": "cloned",
        "repo": repo_name,
        "branch": active_branch,
        "url": url,
        "is_ssh": is_ssh,
    }


@app.post("/tasks", dependencies=[Depends(require_secret)])
async def run_task(req: TaskRequest) -> StreamingResponse:
    task_id = _validate_task_id(req.task_id)
    branch_name = f"agent/{task_id}"

    if not req.is_revision:
        repo_path = _resolve_repo(req.repo)
        async with state_lock:
            existing_lock = active_repo_task.get(req.repo)
            if existing_lock and existing_lock != task_id:
                raise HTTPException(
                    status_code=409,
                    detail=f"Repo '{req.repo}' is currently locked by task {existing_lock}.",
                )
            existing_task = tasks.get(task_id)
            if existing_task and existing_task.status == "running":
                raise HTTPException(status_code=409, detail=f"Task {task_id} is already running.")
            active_repo_task[req.repo] = task_id

        try:
            rc, status_out, status_err = await _run_git(repo_path, ["status", "--porcelain"])
            if rc != 0:
                raise HTTPException(status_code=500, detail=f"Failed to check git status: {status_err.strip()}")
            if status_out.strip():
                raise HTTPException(
                    status_code=409,
                    detail=f"Repo '{req.repo}' has uncommitted changes. Clean it before starting a new task.",
                )

            base_branch = await _current_branch(repo_path)
            rc, _, err = await _run_git(repo_path, ["checkout", "-b", branch_name])
            if rc != 0:
                raise HTTPException(
                    status_code=409,
                    detail=f"Failed to create branch '{branch_name}': {err.strip()}",
                )
        except Exception:
            async with state_lock:
                if active_repo_task.get(req.repo) == task_id:
                    active_repo_task.pop(req.repo, None)
            raise

        state = TaskState(
            task_id=task_id,
            repo=req.repo,
            base_branch=base_branch,
            branch=branch_name,
            status="running",
        )
        async with state_lock:
            tasks[task_id] = state
    else:
        async with state_lock:
            state = tasks.get(task_id)
            if state is None:
                raise HTTPException(
                    status_code=404,
                    detail=f"Task {task_id} not found (the worker may have restarted).",
                )
            if state.status == "running":
                raise HTTPException(status_code=409, detail=f"Task {task_id} is currently running.")
            if state.status in {"pushed", "discarded"}:
                raise HTTPException(
                    status_code=409,
                    detail=f"Task {task_id} is already closed ({state.status}). Start a new task in #coding-agent or /code.",
                )
            if active_repo_task.get(state.repo) != task_id:
                raise HTTPException(
                    status_code=409,
                    detail=f"Lock for repo '{state.repo}' is no longer held by task {task_id}.",
                )
            state.status = "running"
            state.updated_at = time.time()

        repo_path = _resolve_repo(state.repo)
        current = await _current_branch(repo_path)
        if current != state.branch:
            async with state_lock:
                state.status = "failed"
                state.updated_at = time.time()
            raise HTTPException(
                status_code=409,
                detail=f"Active branch '{current}' does not match task branch '{state.branch}'.",
            )

    async def event_generator() -> AsyncIterator[str]:
        had_error = False
        yield _sse_encode(
            {
                "type": "meta",
                "task_id": state.task_id,
                "repo": state.repo,
                "branch": state.branch,
                "base_branch": state.base_branch,
            }
        )
        try:
            async for evt in stream_agy_task(
                AGY_CONFIG,
                repo_path,
                req.prompt,
                is_revision=req.is_revision,
                conversation_id=state.conversation_id,
            ):
                evt_type = evt.get("type")
                if evt_type == "meta" and evt.get("conversation_id"):
                    state.conversation_id = str(evt["conversation_id"])
                if evt_type == "error":
                    had_error = True
                if evt.get("message"):
                    state.output_tail.append(str(evt["message"])[:300])
                state.updated_at = time.time()
                yield _sse_encode(evt)
        except Exception as exc:  # pragma: no cover - defensive runtime guard
            had_error = True
            yield _sse_encode({"type": "error", "message": f"Worker error: {exc}"})
        finally:
            async with state_lock:
                state.status = "failed" if had_error else "awaiting_review"
                state.updated_at = time.time()

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.get("/tasks/{task_id}/diff", dependencies=[Depends(require_secret)])
async def get_task_diff(task_id: str) -> dict[str, Any]:
    task_id = _validate_task_id(task_id)
    async with state_lock:
        state = tasks.get(task_id)
    if state is None:
        raise HTTPException(status_code=404, detail=f"Task {task_id} not found.")

    repo_path = _resolve_repo(state.repo)
    # 1. Mark untracked files with intent-to-add so new files appear in git diff
    await _run_git(repo_path, ["add", "-N", "."])

    rc_num, numstat_out, err_num = await _run_git(
        repo_path,
        ["diff", "--numstat", state.base_branch],
    )
    if rc_num != 0:
        raise HTTPException(status_code=500, detail=f"Failed to compute numstat: {err_num.strip()}")

    files: list[dict[str, Any]] = []
    total_added = 0
    total_deleted = 0
    for line in numstat_out.splitlines():
        parts = line.split("\t", 2)
        if len(parts) != 3:
            continue
        add_s, del_s, path = parts
        added = int(add_s) if add_s.isdigit() else 0
        deleted = int(del_s) if del_s.isdigit() else 0
        is_binary = not add_s.isdigit() or not del_s.isdigit()
        total_added += added
        total_deleted += deleted
        files.append(
            {
                "path": path,
                "added": added,
                "deleted": deleted,
                "binary": is_binary,
            }
        )

    rc_diff, diff_out, err_diff = await _run_git(repo_path, ["diff", state.base_branch])
    if rc_diff != 0:
        raise HTTPException(status_code=500, detail=f"Failed to read git diff: {err_diff.strip()}")

    encoded = diff_out.encode("utf-8", errors="replace")
    truncated = len(encoded) > MAX_DIFF_BYTES
    if truncated:
        diff_text = encoded[:MAX_DIFF_BYTES].decode("utf-8", errors="ignore") + "\n\n... [diff truncated >500KB]\n"
    else:
        diff_text = diff_out

    return {
        "task_id": state.task_id,
        "repo": state.repo,
        "branch": state.branch,
        "base_branch": state.base_branch,
        "status": state.status,
        "files": files,
        "total_added": total_added,
        "total_deleted": total_deleted,
        "has_changes": bool(files or diff_text.strip()),
        "diff_text": diff_text,
        "truncated": truncated,
        "output_tail": list(state.output_tail)[-5:],
    }


@app.post("/tasks/{task_id}/push", dependencies=[Depends(require_secret)])
async def push_task(task_id: str) -> dict[str, Any]:
    task_id = _validate_task_id(task_id)
    async with state_lock:
        state = tasks.get(task_id)
        if state is None:
            raise HTTPException(status_code=404, detail=f"Task {task_id} not found.")
        if state.status == "running":
            raise HTTPException(status_code=409, detail="Task is currently running.")
        if state.status == "pushed":
            raise HTTPException(status_code=409, detail="This task branch has already been pushed.")
        if state.status == "discarded":
            raise HTTPException(status_code=409, detail="This task has already been discarded.")
        prev_status = state.status
        state.status = "running"
        state.updated_at = time.time()

    async def _restore_status() -> None:
        async with state_lock:
            if state.status == "running":
                state.status = prev_status
                state.updated_at = time.time()

    if not GIT_SSH_KEY_PATH.is_file():
        await _restore_status()
        raise HTTPException(
            status_code=500,
            detail=f"SSH key not found at {GIT_SSH_KEY_PATH}. Check the worker volume mount.",
        )

    try:
        repo_path = _resolve_repo(state.repo)
        current = await _current_branch(repo_path)
        if current != state.branch:
            raise HTTPException(
                status_code=409,
                detail=f"Active branch '{current}' does not match '{state.branch}'.",
            )

        rc, status_out, err = await _run_git(repo_path, ["status", "--porcelain"])
        if rc != 0:
            raise HTTPException(status_code=500, detail=f"Failed to check git status: {err.strip()}")

        commit_env = _git_base_env(
            {
                "GIT_AUTHOR_NAME": GIT_AUTHOR_NAME,
                "GIT_AUTHOR_EMAIL": GIT_AUTHOR_EMAIL,
                "GIT_COMMITTER_NAME": GIT_AUTHOR_NAME,
                "GIT_COMMITTER_EMAIL": GIT_AUTHOR_EMAIL,
            }
        )

        if status_out.strip():
            rc, _, err = await _run_git(repo_path, ["add", "-A"], env=commit_env)
            if rc != 0:
                raise HTTPException(status_code=500, detail=f"git add failed: {err.strip()}")
            commit_msg = f"agent(thread-{task_id}): apply changes"
            rc, _, err = await _run_git(repo_path, ["commit", "-m", commit_msg], env=commit_env)
            if rc != 0:
                raise HTTPException(status_code=500, detail=f"git commit failed: {err.strip()}")

        rc, ahead_out, err = await _run_git(
            repo_path,
            ["rev-list", "--count", f"{state.base_branch}..HEAD"],
        )
        if rc != 0:
            raise HTTPException(status_code=500, detail=f"Failed to check commits ahead: {err.strip()}")
        ahead_count = int(ahead_out.strip()) if ahead_out.strip().isdigit() else 0
        if ahead_count == 0:
            raise HTTPException(status_code=400, detail="No commits or changes to push.")

        rc, sha_out, _ = await _run_git(repo_path, ["rev-parse", "--short", "HEAD"])
        commit_sha = sha_out.strip() if rc == 0 else "unknown"

        rc_rem, rem_out, _ = await _run_git(repo_path, ["remote", "get-url", "origin"])
        if rc_rem == 0:
            ssh_url = _https_to_ssh_url(rem_out.strip())
            if ssh_url:
                await _run_git(repo_path, ["remote", "set-url", "origin", ssh_url])

        with tempfile.TemporaryDirectory(prefix="daily-agent-ssh-") as tmpdir:
            push_env = _build_isolated_ssh_env(tmpdir)
            rc, push_out, push_err = await _run_git(
                repo_path,
                ["push", "-u", "origin", state.branch],
                env=push_env,
                timeout=120,
            )
            if rc != 0:
                raise HTTPException(
                    status_code=502,
                    detail=f"git push failed: {(push_err or push_out).strip()[:800]}",
                )
    except Exception:
        await _restore_status()
        raise

    rc, _, checkout_err = await _run_git(repo_path, ["checkout", state.base_branch])
    warning = f"Push succeeded, but failed to check back out to {state.base_branch}: {checkout_err.strip()}" if rc != 0 else None

    async with state_lock:
        state.status = "pushed"
        state.updated_at = time.time()
        if active_repo_task.get(state.repo) == task_id:
            active_repo_task.pop(state.repo, None)

    return {
        "status": "pushed",
        "task_id": state.task_id,
        "repo": state.repo,
        "branch": state.branch,
        "base_branch": state.base_branch,
        "commit_sha": commit_sha,
        "commits_ahead": ahead_count,
        "warning": warning,
    }


@app.post("/tasks/{task_id}/discard", dependencies=[Depends(require_secret)])
async def discard_task(task_id: str) -> dict[str, Any]:
    task_id = _validate_task_id(task_id)
    async with state_lock:
        state = tasks.get(task_id)
        if state is None:
            raise HTTPException(status_code=404, detail=f"Task {task_id} not found.")
        if state.status == "running":
            raise HTTPException(status_code=409, detail="Task is currently running and cannot be discarded.")
        if state.status == "pushed":
            raise HTTPException(status_code=409, detail="Task has already been pushed to remote.")
        if state.status == "discarded":
            return {
                "status": "discarded",
                "task_id": state.task_id,
                "repo": state.repo,
                "branch": state.branch,
            }

    repo_path = _resolve_repo(state.repo)
    await _run_git(repo_path, ["reset", "--hard"])
    await _run_git(repo_path, ["clean", "-fd"])

    rc, _, err = await _run_git(repo_path, ["checkout", state.base_branch])
    if rc != 0:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to check back out to '{state.base_branch}': {err.strip()}",
        )

    await _run_git(repo_path, ["branch", "-D", state.branch])

    async with state_lock:
        state.status = "discarded"
        state.updated_at = time.time()
        if active_repo_task.get(state.repo) == task_id:
            active_repo_task.pop(state.repo, None)

    return {
        "status": "discarded",
        "task_id": state.task_id,
        "repo": state.repo,
        "branch": state.branch,
        "base_branch": state.base_branch,
    }


@app.get("/skills", dependencies=[Depends(require_secret)])
async def list_skills() -> dict[str, Any]:
    return {"skills": skills_manager.list_skills()}


@app.get("/skills/{name}", dependencies=[Depends(require_secret)])
async def get_skill(name: str) -> dict[str, Any]:
    try:
        return skills_manager.get_skill(name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/skills", dependencies=[Depends(require_secret)])
async def save_skill(req: SkillSaveRequest) -> dict[str, Any]:
    try:
        return skills_manager.save_skill(req.name, req.description, req.body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/skills/{name}", dependencies=[Depends(require_secret)])
async def delete_skill(name: str) -> dict[str, Any]:
    try:
        deleted = skills_manager.delete_skill(name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not deleted:
        raise HTTPException(status_code=404, detail=f"Skill '{name}' not found.")
    return {"status": "deleted", "name": name}


@app.post("/skills/import", dependencies=[Depends(require_secret)])
async def import_skills(req: SkillImportRequest) -> dict[str, Any]:
    source = req.source.strip()
    if not source or source.startswith("-"):
        raise HTTPException(status_code=400, detail="Invalid skill import source.")

    branch = req.branch.strip() if req.branch else None
    if branch and branch.startswith("-"):
        raise HTTPException(status_code=400, detail="Invalid branch name.")

    # Case 1: existing local git repo under WORKSPACE_ROOT
    if REPO_NAME_RE.match(source) and ".." not in source:
        repo_path = _resolve_repo(source)
        result = skills_manager.import_from_directory(repo_path)
        return {"source": source, **result}

    # Case 2: remote git URL (HTTPS / HTTP / SSH)
    is_https = source.startswith(("https://", "http://"))
    is_ssh = source.startswith(("git@", "ssh://"))
    if not (is_https or is_ssh):
        raise HTTPException(
            status_code=400,
            detail="Source must be a repo name in /workspace/projects or an http(s)/ssh git URL.",
        )

    with tempfile.TemporaryDirectory(prefix="daily-agent-skills-") as tmpdir:
        clone_dir = Path(tmpdir) / "repo"
        clone_env = _build_isolated_ssh_env(tmpdir) if is_ssh else _git_base_env()
        args = ["clone", "--depth", "1"]
        if branch:
            args.extend(["--branch", branch])
        args.extend(["--", source, str(clone_dir)])

        rc, out, err = await _run_git(Path(tmpdir), args, env=clone_env, timeout=90)
        if rc != 0:
            raise HTTPException(
                status_code=502,
                detail=f"git clone failed: {(err or out).strip()[:800]}",
            )
        result = skills_manager.import_from_directory(clone_dir)
        return {"source": source, **result}
