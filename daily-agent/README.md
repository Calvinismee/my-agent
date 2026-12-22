# Daily Agent v1 — Discord Mobile Git-Bot (Dokploy + Antigravity CLI)

Personal Discord bot for remote coding from your phone on an Ubuntu VPS using a **sidecar architecture (`bot` + `worker` + `9router`)** — no LLM tool calling and no `/var/run/docker.sock` mount.

## Architecture

```text
Discord (Phone)
   │
   ▼
[Container: bot] ──HTTP/SSE (internal Docker)──▶ [Container: worker]
   │  • #coding-agent / /code → thread + diff        • agy -p ... --output-format stream-json
   │  • #vps-logs → audit log                        • Branch-only: agent/<thread-id>
   │  • #daily-chat ──HTTP──▶ [Container: 9router]   • Isolated SSH key (Approve & Push only)
   └─ Strict OWNER_ID whitelist   (OpenAI-compatible gateway on :20128)
```

- **`bot`**: Lightweight (`python:3.12-slim`) with no access to project files or SSH keys.
- **`worker`**: The only container that mounts `/workspace/projects` and runs `agy`. While `agy` executes, secrets are stripped and `GIT_SSH_COMMAND` is forced to `/bin/false`. The SSH key is only copied to a temporary `chmod 600` file when `POST /tasks/{id}/push` is triggered by the **`Approve & Push`** button.

## 1. Discord Bot Setup

1. Open the [Discord Developer Portal](https://discord.com/developers/applications) → create an Application → open the **Bot** tab.
2. Enable **Message Content Intent** under *Privileged Gateway Intents*.
3. Copy the **Bot Token** into `DISCORD_TOKEN`.
4. Invite the bot to your private server with scopes `bot` and `applications.commands` and permissions:
   - View Channels, Send Messages, Send Messages in Threads, Create Public Threads, Read Message History, Attach Files, Embed Links.
5. Enable **Developer Mode** in Discord and copy the IDs for:
   - `OWNER_ID` (your Discord user ID)
   - `GUILD_ID` (server ID — optional, enables instant slash command sync)
   - `DAILY_CHAT_CHANNEL_ID` (`#daily-chat`)
   - `CODING_AGENT_CHANNEL_ID` (`#coding-agent`)
   - `VPS_LOGS_CHANNEL_ID` (`#vps-logs`)

## 2. Prepare a Dedicated SSH Deploy Key on the VPS

Create a secrets directory and a dedicated deploy key (do not reuse your primary personal key):

```bash
sudo mkdir -p /opt/daily-agent/secrets
ssh-keygen -t ed25519 -f /opt/daily-agent/secrets/id_ed25519 -C "daily-agent-worker" -N ""
cat /opt/daily-agent/secrets/id_ed25519.pub
```

Add the public key as a **Deploy Key (Read/Write)** on your GitHub/GitLab repositories.

*(Optional, recommended for strict host verification)* generate `known_hosts` and uncomment its mount in `docker-compose.yml`:

```bash
ssh-keyscan github.com gitlab.com | sudo tee /opt/daily-agent/secrets/known_hosts
```

Make sure all repos live under `HOST_PROJECTS_DIR` (default `/workspace/projects`) and use SSH remotes (`git@...`).

## 3. Deploy with Dokploy

1. In Dokploy, create a **Compose** service pointing to `daily-agent/`.
2. Copy `.env.example` into Dokploy's **Environment** tab and fill in all required values.
   - Generate the internal shared secret with `openssl rand -hex 32` → set `WORKER_SHARED_SECRET`.
   - Set `NINE_ROUTER_INITIAL_PASSWORD` to a strong password.
   - Keep `LLM_BASE_URL=http://9router:20128/v1` (uses the internal `9router` container).
3. Keep `worker` private — do **not** expose its port or attach a public domain.
4. Click **Deploy**.

### 9Router Setup

1. Attach a domain in Dokploy's **Domains** tab to service **`9router`** on port **`20128`** (or uncomment the `127.0.0.1:20128:20128` port mapping in `docker-compose.yml` and use an SSH tunnel).
2. Log in to the 9Router dashboard with `NINE_ROUTER_INITIAL_PASSWORD` and change your password.
3. Link your upstream providers under **Providers** and generate a gateway API key.
4. Set `LLM_API_KEY` (the 9Router gateway key) and `LLM_MODEL` (your configured model/combo ID) in Dokploy's **Environment** tab, then redeploy `bot`.

## 4. First-Time Antigravity CLI (`agy`) Login

Auth state is persisted in Docker named volumes (`agy_gemini` & `agy_config`) so it survives restarts:

```bash
docker compose exec worker agy login --no-browser
docker compose exec worker agy login --status
```

Run `/worker-status` in Discord to confirm `Antigravity CLI` shows `Logged in` and `SSH Key Mounted` shows `Yes`.

## 5. Mobile Usage

- **Daily chat:** Send messages in `#daily-chat` (pure LLM chat, no VPS access). Use `/clear` to reset channel history.
- **Start a coding task (recommended):** Run `/code`, pick a repo from autocomplete, and enter your instructions.
- **Start a task from `#coding-agent`:**
  ```text
  repo: repo-name
  Add email validation to the register endpoint
  ```
  (If `DEFAULT_REPO` is set, the `repo:` line is optional.)
- **Review diff:** The bot updates **1 live status message** inside the thread, then posts a **Diff Card**, `.diff` attachment, and 3 buttons:
  - **`Approve & Push`**: Commits any uncommitted changes, pushes `agent/<thread-id>` to `origin`, checks back out to the base branch, and releases the repo lock.
  - **`Revise`**: Reply directly in the same thread with follow-up instructions; `agy` continues the session on the same branch.
  - **`Discard`**: Runs `git reset --hard`, `git clean -fd`, checks back out to the base branch, deletes the temporary branch, and releases the repo lock.
- **Other commands:** `/repos`, `/worker-status`, `/clear`.

## v1 Operational Notes

- Each repository allows **1 active task** at a time (repo lock).
- Repositories must be clean (`git status --porcelain` empty) before starting a new task.
- Task state is stored in memory on `worker`. If `worker` restarts while an unpushed branch exists, old thread buttons will return HTTP 404 — finish or discard `agent/<thread-id>` manually if needed.
