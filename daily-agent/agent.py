from __future__ import annotations

import json
import re
from collections import deque
from typing import Any

from openai import AsyncOpenAI

from config import BotConfig
from memory import MemoryStore


def _extract_json_object(text: str) -> dict[str, Any]:
    cleaned = text.strip()
    fence_match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", cleaned, re.DOTALL | re.IGNORECASE)
    if fence_match:
        cleaned = fence_match.group(1)
    else:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start != -1 and end != -1 and end > start:
            cleaned = cleaned[start : end + 1]

    parsed = json.loads(cleaned)
    if not isinstance(parsed, dict):
        raise ValueError("LLM did not return a JSON object.")
    return parsed


class DailyAgent:
    """Thin AsyncOpenAI wrapper for #daily-chat, diff summaries, and skill synthesis."""

    def __init__(self, config: BotConfig, memory_store: MemoryStore) -> None:
        self.config = config
        self.memory_store = memory_store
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

    def get_history(self, channel_id: int) -> list[dict[str, str]]:
        return list(self._get_history(channel_id))

    def clear_history(self, channel_id: int) -> None:
        self._histories.pop(channel_id, None)

    def _build_system_prompt(
        self,
        *,
        skills_catalog: list[dict[str, Any]] | None = None,
        active_skills: list[dict[str, Any]] | None = None,
    ) -> str:
        base_prompt = self.memory_store.get_custom_instructions() or self.config.llm_system_prompt
        sections: list[str] = [base_prompt]

        memories_block = self.memory_store.format_memories_for_system_prompt()
        if memories_block:
            sections.append(memories_block)

        if skills_catalog:
            lines = [
                f"- `{skill['name']}`: {str(skill.get('description', '')).strip()}"
                for skill in skills_catalog[:40]
            ]
            sections.append(
                "## Available Skills\n"
                "The user can invoke any skill by writing `/<skill-name>`, `$<skill-name>`, or `skill:<skill-name>`.\n"
                + "\n".join(lines)
            )

        if active_skills:
            skill_blocks = []
            for skill in active_skills:
                content = str(skill.get("content", "")).strip()[:8000]
                if content:
                    skill_blocks.append(f"### Skill: {skill['name']}\n{content}")
            if skill_blocks:
                sections.append("## Active Skills for This Turn\n\n" + "\n\n".join(skill_blocks))

        return "\n\n".join(sections)

    async def chat(
        self,
        channel_id: int,
        user_message: str,
        *,
        skills_catalog: list[dict[str, Any]] | None = None,
        active_skills: list[dict[str, Any]] | None = None,
    ) -> str:
        history = self._get_history(channel_id)
        system_prompt = self._build_system_prompt(
            skills_catalog=skills_catalog,
            active_skills=active_skills,
        )
        messages: list[dict[str, str]] = [
            {"role": "system", "content": system_prompt},
            *list(history),
            {"role": "user", "content": user_message},
        ]

        response = await self.client.chat.completions.create(
            model=self.config.llm_model,
            messages=messages,  # type: ignore[arg-type]
        )
        reply = (response.choices[0].message.content or "").strip()
        if not reply:
            reply = "(No transmission received from model.)"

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
            f"You are Handler One delivering a tactical diff report for repo '{repo}'. "
            "Summarize the git diff below in at most 3 short, calm, decisive English bullet points "
            "(max 400 characters total: key changes made and any operational risks). "
            "No filler, intro, or outro.\n\n"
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

    async def synthesize_skill(
        self,
        context_text: str,
        *,
        requested_name: str | None = None,
        user_note: str | None = None,
    ) -> dict[str, str]:
        """Distill a reusable SKILL.md definition from context and/or a user note."""
        name_hint = (
            f"Use this exact skill name slug: {requested_name}"
            if requested_name
            else "Choose a short, descriptive lowercase-kebab-case skill name."
        )
        note_section = f"User focus / instruction:\n{user_note.strip()}\n\n" if user_note and user_note.strip() else ""
        prompt = (
            "Distill the material below into a reusable Antigravity agent skill (SKILL.md format). "
            "Keep instructions concrete, step-by-step, reusable across tasks, and free of one-off noise or secrets.\n"
            f"{name_hint}\n\n"
            "Respond with ONLY a valid JSON object matching this schema:\n"
            '{"name": "lowercase-kebab-case", "description": "Third-person trigger description explaining what it does and when to use it.", "body": "# Title\\n\\nStep-by-step markdown instructions..."}\n\n'
            f"{note_section}"
            f"Source context:\n{context_text[:10000]}"
        )

        response = await self.client.chat.completions.create(
            model=self.config.llm_model,
            messages=[{"role": "user", "content": prompt}],
            max_tokens=1200,
        )
        raw = (response.choices[0].message.content or "").strip()
        if not raw:
            raise ValueError("LLM returned an empty response while synthesizing the skill.")

        try:
            data = _extract_json_object(raw)
        except (ValueError, json.JSONDecodeError) as exc:
            raise ValueError(f"Could not parse skill JSON from LLM output: {exc}") from exc

        name = (requested_name or str(data.get("name", ""))).strip()
        description = str(data.get("description", "")).strip()
        body = str(data.get("body", "")).strip()

        if not name:
            raise ValueError("Synthesized skill is missing a name.")
        if not description:
            description = f"Use this skill for workflows related to {name}."
        if not body:
            raise ValueError("Synthesized skill is missing instructions body.")

        return {
            "name": name,
            "description": description[:500],
            "body": body,
        }

    async def aclose(self) -> None:
        await self.client.close()
