from __future__ import annotations

from collections import deque
from typing import Any

from openai import AsyncOpenAI

from config import BotConfig


class DailyAgent:
    """Thin AsyncOpenAI wrapper for #daily-chat and optional mobile diff summaries."""

    def __init__(self, config: BotConfig) -> None:
        self.config = config
        self.client = AsyncOpenAI(
            api_key=config.llm_api_key,
            base_url=config.llm_base_url,
            timeout=60.0,
        )
        self._histories: dict[int, deque[dict[str, str]]] = {}

    def _get_history(self, channel_id: int) -> deque[dict[str, str]]:
        history = self._histories.get(channel_id)
        if history is None:
            history = deque(maxlen=self.config.llm_max_history)
            self._histories[channel_id] = history
        return history

    def clear_history(self, channel_id: int) -> None:
        self._histories.pop(channel_id, None)

    async def chat(self, channel_id: int, user_message: str) -> str:
        history = self._get_history(channel_id)
        messages: list[dict[str, str]] = [
            {"role": "system", "content": self.config.llm_system_prompt},
            *list(history),
            {"role": "user", "content": user_message},
        ]

        response = await self.client.chat.completions.create(
            model=self.config.llm_model,
            messages=messages,  # type: ignore[arg-type]
        )
        reply = (response.choices[0].message.content or "").strip()
        if not reply:
            reply = "(Model returned an empty response.)"

        history.append({"role": "user", "content": user_message})
        history.append({"role": "assistant", "content": reply})
        return reply

    async def summarize_diff(
        self,
        repo: str,
        files: list[dict[str, Any]],
        diff_excerpt: str,
    ) -> str | None:
        """Generate a concise 3-bullet English mobile summary. Never raises."""
        if not self.config.llm_summarize_diff or not diff_excerpt.strip():
            return None

        file_summary = ", ".join(f"{f['path']} (+{f['added']}/-{f['deleted']})" for f in files[:15])
        prompt = (
            f"Summarize the following git diff for repo '{repo}' in at most 3 short English bullet points "
            "(max 400 characters total, focusing on what changed and any potential risks). "
            "No intro or outro.\n\n"
            f"Files: {file_summary}\n\n"
            f"Diff:\n{diff_excerpt[:6000]}"
        )
        try:
            response = await self.client.chat.completions.create(
                model=self.config.llm_model,
                messages=[{"role": "user", "content": prompt}],
                max_tokens=220,
            )
            summary = (response.choices[0].message.content or "").strip()
            return summary[:600] if summary else None
        except Exception:
            return None

    async def aclose(self) -> None:
        await self.client.close()
