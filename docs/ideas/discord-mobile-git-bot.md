# Discord Mobile Git-Bot (`daily-agent` v1)

## Problem Statement
How might we assign, review diffs, and approve code changes on an Ubuntu VPS from a phone via Discord safely and reliably—without opening SSH and without giving the bot direct access to the execution environment?

## Recommended Direction
**Thin Mobile Git-Bot (2-Container Sidecar Architecture on Dokploy).**

The system is split cleanly into two containers inside a private Docker network: **`bot`** (`python:3.12-slim` for Discord UI and LLM chat) and **`worker`** (a thin HTTP/SSE daemon wrapping the Antigravity CLI `agy` via `asyncio.create_subprocess_exec` and mounting `/workspace/projects`). This keeps the bot lightweight and isolated without mounting `/var/run/docker.sock`.

The workflow uses **Option A (no LLM tool calling)**: `#daily-chat` is purely for daily chat via an OpenAI-compatible API (DeepSeek / `9router`), while `#coding-agent` or `/code <repo> <task>` sends tasks directly to `worker` in a new Discord thread. Safety is enforced structurally via a **Branch-Only Sandbox**: `worker` always operates on `agent/<thread-id>` without push credentials; changes can only be pushed via the Discord **`Approve & Push`** button after reviewing the **Mobile Diff Card** (a single live-updated status message plus changed-file summary and `.diff` attachment).

**Target User & Success Criteria:** Personal use (`OWNER_ID` only) while away from a laptop. Success means using it routinely from a phone for 2 weeks stably without falling back to SSH, and zero unapproved pushes or destructive changes.

## Resolved Decisions
1. **Primary CLI in `worker`:** Exclusively **Google Antigravity CLI (`agy`)** in headless mode (`agy -p <prompt> --output-format stream-json`), using `--conversation <id>` / `--continue` for revisions in the same thread.
2. **Git push authentication:** An **SSH private key** mounted read-only **only** into the `worker` container (`/run/secrets/git_ssh_key`), used exclusively by `POST /tasks/{id}/push` after clicking `Approve & Push`. While the `agy` subprocess runs, its environment is sanitized (`GIT_SSH_COMMAND=/bin/false`, secret paths and tokens removed).
3. **Target repository selection:** **`/code` slash command with live autocomplete** from `GET /repos` **plus** an optional first-line `repo: <name>` prefix in `#coding-agent` (falling back to `DEFAULT_REPO` when configured).

## Key Assumptions to Validate
- [ ] **`agy` CLI runs fully non-interactively (headless) inside a Linux container** — *Test:* Run a real task via `docker compose exec worker` with stdin closed (`< /dev/null`) and verify it does not hang waiting for interactive prompts.
- [ ] **`agy` authentication persists across container restarts** — *Test:* Restart the `worker` container in Dokploy, then run `agy login --status` and another task without logging in again.
- [ ] **Reviewing diffs on a phone screen is comfortable enough to approve pushes** — *Test:* Use for 1 week across 5–10 real tasks; check whether the summary + `.diff` attachment is sufficient without opening a laptop.
- [ ] **One active task per repo (repo lock) is sufficient for daily work** — *Test:* Track how often you actually need 2 parallel tasks in the same repo over 2 weeks.

## MVP Scope

**In Scope (v1):**
- **`bot` container (`daily-agent/`):**
  - Strict `OWNER_ID` whitelist on all events, slash commands, and buttons.
  - `#daily-chat`: chat via `AsyncOpenAI` (custom `base_url` for DeepSeek / `9router`) with bounded in-memory history per channel.
  - `#coding-agent` & `/code <repo> <task>`: auto-create a Discord thread, dispatch jobs to `worker` over HTTP/SSE, and update **1 live status message** (throttled).
  - **Mobile Diff Card + Persistent Dynamic Buttons:** diff summary (changed files, `+`/`-` lines, optional LLM summary, `.diff` attachment when non-empty) with `Approve & Push`, `Revise` (continue prompt in the same thread), and `Discard` (reset and delete branch).
  - `#vps-logs`: audit log for start/completion/error/push/discard events.
- **`worker` container (`daily-agent/worker/`):**
  - Internal HTTP API (`X-Worker-Secret`, never exposed publicly): `GET /health`, `GET /repos`, `POST /tasks` (SSE stream), `GET /tasks/{id}/diff`, `POST /tasks/{id}/push`, `POST /tasks/{id}/discard`.
  - Simple per-repo lock (1 active task per repo), clean-repo check, subprocess timeout, and execution on `agent/<thread-id>`.
- **Deployment:** `Dockerfile` for `bot` and `worker`, Dokploy-ready `docker-compose.yml`, `.env.example`, and `README.md`.

**Out of Scope (v2+):**
- Parallel git worktrees, persistent job queue, automated test/lint verification loop, and LLM auto tool calling.

## Not Doing (and Why)
- **LLM auto tool calling in `#daily-chat`** — Free models via `9router` are often inconsistent at function calling and prone to false triggers during casual discussion.
- **Regex/prompt-based destructive command detection** — Easily bypassed by CLI agents; isolating push credentials and locking work to temporary branches is far safer.
- **1 Thread = 1 Git Worktree** — Adds complexity around untracked `.env`/dependency files and orphan worktree cleanup before parallel same-repo work is proven necessary.
- **Job queue & auto test/lint runner in `worker`** — Bloats the `worker` image (requiring every project's runtimes/DBs) and shifts MVP focus from mobile UX to building a mini-CI/CD system.
- **Mounting `/var/run/docker.sock` into `bot`** — Grants host-root-equivalent access to an internet/Discord-connected container.
- **Multi-user / RBAC** — Personal tool; a single `OWNER_ID` is sufficient.
