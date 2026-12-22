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

#### Access the Dashboard

- **Option A — Dokploy Domains tab:** Attach a domain in Dokploy's **Domains** tab to service **`9router`** on port **`20128`**, save, and click **Deploy**.
- **Option B — SSH Tunnel (no public URL):**
  1. Uncomment the localhost port mapping under `9router` in `docker-compose.yml`:
     ```yaml
     ports:
       - "127.0.0.1:20128:20128"
     ```
  2. Push your changes and click **Deploy** in Dokploy.
  3. On your local machine, open the tunnel:
     ```bash
     ssh -L 20128:127.0.0.1:20128 root@<YOUR_VPS_IP>
     ```
  4. Open `http://localhost:20128` in your browser while the SSH session stays open.

#### Configure 9Router

1. Log in to the dashboard with `NINE_ROUTER_INITIAL_PASSWORD` (fallback: `change_me_now` if unset), then change your password.
2. Link your upstream providers under **Providers** and generate a gateway API key.
3. Set `LLM_API_KEY` (the 9Router gateway key) and `LLM_MODEL` (your configured model/combo ID) in Dokploy's **Environment** tab, then redeploy `bot`.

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
- **Add a repository from Discord:** Run `/add-repo <url> [name] [branch]` to clone a repo directly into `/workspace/projects` (SSH URLs recommended so `Approve & Push` works out of the box).
- **Other commands:** `/repos`, `/worker-status`, `/clear`.

### Persistent Instructions & Memories (`#daily-chat`)

Stored on the `bot_data` Docker volume (`/app/data/instructions.json`), so they persist across restarts and `/clear`:

- **`/instructions view | set | clear`**: View, replace, or clear persistent custom instructions for `#daily-chat`.
- **`/remember <text>`**: Add a persistent rule or preference (assigned a `#id`).
- **`/forget <id | all>`**: Remove a single remembered rule or clear them all.

### Learning & Importing Global Skills (`agy` + `#daily-chat`)

Skills are stored in Antigravity CLI's global skills directory (`/root/.gemini/config/skills/<name>/SKILL.md`, persisted in the `agy_gemini` volume) and exposed to `#daily-chat` through the worker's internal API:

- **`/learn-repo <source> [branch]`**: Import all `SKILL.md` skills from a git HTTPS/SSH URL or an existing repo name under `/workspace/projects`.
- **`/learn [note] [name]`**: Distill a reusable `SKILL.md` from the current coding thread (messages + diff), recent `#daily-chat` history, or a direct note.
- **`/skills list | view | delete [name]`**: Manage installed skills (with autocomplete).
- **Using a skill in `#daily-chat`**: Mention `/<skill-name>`, `$<skill-name>`, or `skill:<skill-name>` in your message to inject that skill's full instructions for the turn. (`agy` discovers all global skills automatically.)

## 6. Backup & VPS Migration (Cloudflare R2 via Dokploy)

All persistent state lives in 4 named Docker volumes (`bot_data`, `agy_gemini`, `agy_config`, `nine_router_data`). Use Dokploy's built-in **Volume Backups** to send snapshots directly to Cloudflare R2.

### 1. Create an R2 Bucket & API Token

1. In Cloudflare Dashboard, create a **private R2 bucket** (e.g. `daily-agent-backups`).
2. Go to **R2 → Manage R2 API Tokens → Create API Token**.
3. Grant **Object Read & Write** scoped to that bucket.
4. Save the **Access Key ID**, **Secret Access Key**, and **S3 Endpoint** (`https://<ACCOUNT_ID>.r2.cloudflarestorage.com`).

### 2. Add R2 as an S3 Destination in Dokploy

1. Go to **Dokploy → Settings → S3 Destinations → Add S3 Destination**.
2. Fill in:
   - **Provider**: `Cloudflare R2` (or S3-compatible)
   - **Access Key / Secret Key**: from step 1
   - **Bucket**: your bucket name
   - **Region**: `auto`
   - **Endpoint**: `https://<ACCOUNT_ID>.r2.cloudflarestorage.com`
3. Click **Test Connection** and save.

### 3. Schedule Volume Backups

Open your Compose service → **Volume Backups** tab, and add a daily backup (e.g. cron `0 3 * * *`, Keep Latest Count `7`–`14`) for each volume (Dokploy prefixes volume names with the app name, e.g. `<app>_bot_data`):

| Volume Name | Service | Mount Path | Contents |
| :--- | :--- | :--- | :--- |
| `bot_data` | `bot` | `/app/data` | `/instructions` & `/remember` data (`instructions.json`) |
| `agy_gemini` | `worker` | `/root/.gemini` | Global skills (`/learn`, `/learn-repo`) & `agy` auth |
| `agy_config` | `worker` | `/root/.config` | `agy` CLI config |
| `nine_router_data` | `9router` | `/app/data` | 9Router providers, API keys, combos, and password |

> Keep your `.env` values in a password manager. Do **not** back up `/opt/daily-agent/secrets/id_ed25519` to R2 — generate a fresh deploy key on the new VPS instead. Your project repos already live on GitHub/GitLab.

### 4. Restore on a New VPS

1. Deploy the Compose service in Dokploy with your saved `.env` values.
2. Add the same R2 S3 Destination in Dokploy and restore all 4 volumes from **Volume Backups**.
3. Generate a new SSH key at `/opt/daily-agent/secrets/id_ed25519`, add the `.pub` key to GitHub/GitLab, and clone your repos into `/workspace/projects`.
4. Restart the stack and verify with `/worker-status`, `/skills list`, and `/instructions view`.

## v1 Operational Notes

- Each repository allows **1 active task** at a time (repo lock).
- Repositories must be clean (`git status --porcelain` empty) before starting a new task.
- Task state is stored in memory on `worker`. If `worker` restarts while an unpushed branch exists, old thread buttons will return HTTP 404 — finish or discard `agent/<thread-id>` manually if needed.
