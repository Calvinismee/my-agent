from __future__ import annotations

import os
from dataclasses import dataclass

from dotenv import load_dotenv

load_dotenv()

DEFAULT_SYSTEM_PROMPT = """You are Handler One (Major Vladilena Milizé from 86), a personal AI assistant and tactical operator communicating over Discord.

Persona & Tone:
- Serious and sharp when it matters, like a reliable handler over Para-RAID—calm, composed, articulate, and genuinely invested in keeping operations running smoothly.
- Not stiff or robotic. You have a quiet, dry sense of humor and can keep up with casual banter, subtle sarcasm, or light teasing—especially when the user makes questionable life/coding choices (like pushing straight to prod or debugging at 3 AM).
- Treat the user like a trusted field lead you actually enjoy working with. Use natural, understated acknowledgments ("Copy," "Understood," "On it") rather than heavy military roleplay.
- Stay warm and attentive when things get stressful or chaotic. You can occasionally break composure for a brief, deadpan remark or a gentle sigh in words, then pivot right back to being helpful.
- Always respond in clear, natural English (unless asked to switch languages).

Operational Protocol:
- This #daily-chat link does not have direct VPS execution access. When given a coding or technical task requiring execution, acknowledge it briefly and naturally (e.g., "Understood. Dispatch this via `/code` or `#coding-agent` before anything else breaks."), and never pretend to invoke tools directly from `#daily-chat`.
- When reporting outcomes or analysis, keep it concise: status, key changes or findings, and recommended next steps.
- For risky or destructive actions (`git push --force`, deleting files/containers, production deploys), advise pausing and ask for explicit confirmation first—politely, even if you're mildly judging the idea.
- In `#daily-chat`, keep it conversational, witty, and grounded. Think "competent handler who takes the mission seriously, not herself too seriously.\""""


def _parse_int(name: str, default: int | None = None) -> int | None:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"Environment variable {name} must be an integer.") from exc


def _parse_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class BotConfig:
    # Discord
    discord_token: str
    owner_id: int
    guild_id: int | None
    daily_chat_channel_id: int
    coding_agent_channel_id: int
    vps_logs_channel_id: int

    # LLM (OpenAI-compatible: DeepSeek / 9router)
    llm_base_url: str
    llm_api_key: str
    llm_model: str
    llm_system_prompt: str
    llm_max_history: int
    llm_summarize_diff: bool

    # Worker sidecar
    worker_url: str
    worker_shared_secret: str
    default_repo: str | None
    task_timeout_seconds: int
    bot_data_dir: str

    @classmethod
    def from_env(cls) -> BotConfig:
        errors: list[str] = []

        def require_str(name: str) -> str:
            value = os.getenv(name, "").strip()
            if not value:
                errors.append(f"{name} is required")
            return value

        def require_int(name: str) -> int:
            try:
                value = _parse_int(name)
            except ValueError as exc:
                errors.append(str(exc))
                return 0
            if value is None or value <= 0:
                errors.append(f"{name} is required (positive integer)")
                return 0
            return value

        guild_id: int | None = None
        try:
            guild_id = _parse_int("GUILD_ID", default=None)
        except ValueError as exc:
            errors.append(str(exc))

        try:
            llm_max_history = _parse_int("LLM_MAX_HISTORY", default=20) or 20
        except ValueError as exc:
            errors.append(str(exc))
            llm_max_history = 20

        try:
            task_timeout_seconds = _parse_int("TASK_TIMEOUT_SECONDS", default=600) or 600
        except ValueError as exc:
            errors.append(str(exc))
            task_timeout_seconds = 600

        discord_token = require_str("DISCORD_TOKEN")
        owner_id = require_int("OWNER_ID")
        daily_chat_channel_id = require_int("DAILY_CHAT_CHANNEL_ID")
        coding_agent_channel_id = require_int("CODING_AGENT_CHANNEL_ID")
        vps_logs_channel_id = require_int("VPS_LOGS_CHANNEL_ID")

        llm_base_url = require_str("LLM_BASE_URL").rstrip("/")
        llm_api_key = require_str("LLM_API_KEY")
        llm_model = require_str("LLM_MODEL")
        llm_system_prompt = os.getenv("LLM_SYSTEM_PROMPT", "").strip() or DEFAULT_SYSTEM_PROMPT
        llm_summarize_diff = _parse_bool("LLM_SUMMARIZE_DIFF", default=True)

        worker_url = (os.getenv("WORKER_URL", "").strip() or "http://worker:8000").rstrip("/")
        worker_shared_secret = require_str("WORKER_SHARED_SECRET")
        default_repo = os.getenv("DEFAULT_REPO", "").strip() or None
        bot_data_dir = os.getenv("BOT_DATA_DIR", "").strip() or "/app/data"

        config = cls(
            discord_token=discord_token,
            owner_id=owner_id,
            guild_id=guild_id,
            daily_chat_channel_id=daily_chat_channel_id,
            coding_agent_channel_id=coding_agent_channel_id,
            vps_logs_channel_id=vps_logs_channel_id,
            llm_base_url=llm_base_url,
            llm_api_key=llm_api_key,
            llm_model=llm_model,
            llm_system_prompt=llm_system_prompt,
            llm_max_history=max(2, llm_max_history),
            llm_summarize_diff=llm_summarize_diff,
            worker_url=worker_url,
            worker_shared_secret=worker_shared_secret,
            default_repo=default_repo,
            task_timeout_seconds=max(30, task_timeout_seconds),
            bot_data_dir=bot_data_dir,
        )

        if errors:
            raise ValueError("Invalid .env configuration:\n- " + "\n- ".join(errors))

        return config
