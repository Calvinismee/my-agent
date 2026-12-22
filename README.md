# Daily Agent v1 — Discord Mobile Git-Bot (Dokploy + Antigravity CLI)

Personal Discord bot for remote coding from your phone on an Ubuntu VPS using a **sidecar architecture (`bot` + `worker` + `9router`)** — no LLM tool calling and no `/var/run/docker.sock` mount.

## System Architecture

### Sidecar & Security Isolation Overview

```mermaid
flowchart TB
    subgraph Discord["Discord (OWNER_ID Whitelist Only)"]
        DChat["#daily-chat (LLM Chat, Memory & Skills)"]
        DCode["#coding-agent & /code (Threads, Diff Card & Buttons)"]
        DLogs["#vps-logs (Audit Log)"]
    end

    subgraph VPS["Ubuntu VPS — Dokploy (Internal Network: daily_agent_net)"]
        subgraph Bot["Container: bot (python:3.12-slim — No Projects, SSH, or Docker Socket)"]
            BotCore["Discord Bot (bot.py)"]
            DailyAgent["DailyAgent (agent.py — Chat, Diff Summary & /learn)"]
            BotMem["MemoryStore (memory.py)"]
            BotClient["CodingAgentClient (tools/coding_agent.py)"]
        end

        subgraph Worker["Container: worker (Private :8000 — Never Publicly Exposed)"]
            WorkerAPI["FastAPI Worker (worker/app.py — X-Worker-Secret & Repo Lock)"]
            AgyRunner["agy CLI Runner (worker/agy_runner.py — Secrets Stripped, GIT_SSH=/bin/false)"]
            SkillsMgr["SkillsManager (worker/skills_manager.py — Global SKILL.md)"]
            GitSSH["Isolated Git Layer (Temp chmod 600 SSH Key on Demand)"]
        end

        subgraph Router["Container: 9router (:20128)"]
            RouterGW["OpenAI-Compatible Gateway (/v1) & Dashboard"]
        end

        subgraph Storage["Persistent Docker Volumes & Host Mounts"]
            VolBot[("bot_data (/app/data)")]
            VolRouter[("nine_router_data (/app/data)")]
            VolAgy[("agy_gemini & agy_config (/root/.gemini, /root/.config)")]
            HostProj[("Host RW: /workspace/projects")]
            HostSSH[("Host RO: /opt/daily-agent/secrets/id_ed25519")]
        end
    end

    subgraph External["External Services"]
        LLM["Upstream LLM Providers"]
        AgyCloud["Antigravity Cloud"]
        GitRemote["GitHub / GitLab (SSH & HTTPS)"]
    end

    DChat <--> BotCore
    DCode <--> BotCore
    BotCore --> DLogs

    BotCore <--> DailyAgent
    BotCore <--> BotMem
    DailyAgent -->|"Reads instructions & memories"| BotMem
    BotMem <-->|"RW instructions.json"| VolBot
    DailyAgent -->|"OpenAI API (HTTP)"| RouterGW
    BotCore <--> BotClient

    BotClient -->|"Internal HTTP / SSE (X-Worker-Secret)"| WorkerAPI
    WorkerAPI -->|"Branch agent/thread-id"| AgyRunner
    WorkerAPI --> SkillsMgr
    WorkerAPI -->|"Approve & Push / Clone / Skill Import"| GitSSH

    AgyRunner <-->|"Auth & global skills"| VolAgy
    SkillsMgr <-->|"RW SKILL.md"| VolAgy
    AgyRunner <-->|"RW repo checkout"| HostProj
    GitSSH <-->|"RW git ops"| HostProj
    HostSSH -.->|"Read-only copy (temp chmod 600)"| GitSSH

    RouterGW <-->|"RW config & keys"| VolRouter
    RouterGW -->|"API Requests"| LLM
    AgyRunner -->|"Authenticated CLI"| AgyCloud
    GitSSH -->|"git push / clone"| GitRemote
```

### Coding Task & Review Lifecycle

```mermaid
sequenceDiagram
    actor User as Owner (Discord)
    participant Bot as bot Container
    participant Worker as worker Container
    participant Agy as agy CLI
    participant Router as 9router (LLM)
    participant Git as GitHub / GitLab

    User->>Bot: /code or message in #coding-agent
    Bot->>User: Create Discord Thread & live status message
    Bot->>Worker: POST /tasks (SSE, X-Worker-Secret)
    Worker->>Worker: Check clean repo, lock repo & checkout -b agent/{thread_id}
    Worker->>Agy: Spawn headless agy (secrets stripped, GIT_SSH_COMMAND=/bin/false)
    loop Streaming Progress
        Agy-->>Worker: stream-json events (captures conversation_id)
        Worker-->>Bot: SSE meta, status & log events
        Bot-->>User: Edit single live status message (throttled)
    end
    Agy-->>Worker: Process finished
    Bot->>Worker: GET /tasks/{id}/diff (git add -N . & git diff base_branch)
    Worker-->>Bot: Changed files, line stats & .diff (max 500 KB)
    opt LLM_SUMMARIZE_DIFF=true
        Bot->>Router: Summarize diff (OpenAI API)
        Router-->>Bot: Concise 3-bullet summary
    end
    Bot->>User: Post Diff Card + .diff + Approve & Push / Revise / Discard

    alt Approve & Push
        User->>Bot: Click Approve & Push
        Bot->>Worker: POST /tasks/{id}/push
        Worker->>Worker: git add -A & git commit (SSH disabled)
        Worker->>Git: git push -u origin agent/{thread_id} (temp chmod 600 SSH key)
        Worker->>Worker: Checkout base branch & release repo lock
        Bot-->>User: Confirmation embed + #vps-logs audit entry
    else Revise
        User->>Bot: Reply in thread (or click Revise then reply)
        Bot->>Worker: POST /tasks (is_revision=true, same branch & conversation_id)
        Worker->>Agy: Resume agy --conversation & post updated Diff Card
    else Discard
        User->>Bot: Click Discard
        Bot->>Worker: POST /tasks/{id}/discard
        Worker->>Worker: git reset --hard, clean -fd, checkout base, delete branch & unlock
        Bot-->>User: Abort confirmation + #vps-logs audit entry
    end
```

### Component Breakdown

- **`bot`**: Lightweight (`python:3.12-slim`) Discord interface with strict `OWNER_ID` whitelisting and **no access** to project files, SSH keys, or `/var/run/docker.sock`. Stores persistent `#daily-chat` instructions/memories in `bot_data` (`/app/data/instructions.json`) and communicates with `worker` over the private `daily_agent_net` network via `X-Worker-Secret`.
- **`worker`**: Private FastAPI sidecar (never exposed publicly) and the **only** container mounting `/workspace/projects` and running `agy`. Enforces per-repo locking, clean working-tree checks, and `agent/<thread-id>` branch isolation. While `agy` executes, sensitive environment variables are stripped and `GIT_SSH_COMMAND` is forced to `/bin/false`. The read-only SSH deploy key (`/run/secrets/git_ssh_key`) is copied into a temporary `chmod 600` file exclusively for `POST /tasks/{id}/push` (**Approve & Push**), SSH repo cloning (`/add-repo`), and SSH skill imports (`/learn-repo`).
- **`9router`**: Internal OpenAI-compatible LLM gateway (`:20128`) powering `#daily-chat`, optional diff summarization (`LLM_SUMMARIZE_DIFF`), and `/learn` skill synthesis.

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

*(Optional, recommended for strict host verification)* generate `known_hosts` and uncomment its mount in `daily-agent/docker-compose.yml`:

```bash
ssh-keyscan github.com gitlab.com | sudo tee /opt/daily-agent/secrets/known_hosts
```

Make sure all repos live under `HOST_PROJECTS_DIR` (default `/workspace/projects`) and use SSH remotes (`git@...`).

## 3. Deploy with Dokploy

1. In Dokploy, create a **Compose** service pointing to `daily-agent/`.
2. Copy `daily-agent/.env.example` into Dokploy's **Environment** tab and fill in all required values.
   - Generate the internal shared secret with `openssl rand -hex 32` → set `WORKER_SHARED_SECRET`.
   - Set `NINE_ROUTER_INITIAL_PASSWORD` to a strong password.
   - Keep `LLM_BASE_URL=http://9router:20128/v1` (uses the internal `9router` container).
3. Keep `worker` private — do **not** expose its port or attach a public domain.
4. Click **Deploy**.

### 9Router Setup

#### Access the Dashboard

- **Option A — Dokploy Domains tab:** Attach a domain in Dokploy's **Domains** tab to service **`9router`** on port **`20128`**, save, and click **Deploy**.
- **Option B — SSH Tunnel (no public URL):**
  1. Ensure the localhost port mapping is enabled under `9router` in `daily-agent/docker-compose.yml`:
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
cd daily-agent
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
