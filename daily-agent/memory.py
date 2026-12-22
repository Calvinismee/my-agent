from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path


@dataclass(frozen=True)
class MemoryEntry:
    id: int
    text: str
    created_at: str


class MemoryStore:
    """Persistent JSON store for #daily-chat custom instructions and remembered rules."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        self.file_path = data_dir / "instructions.json"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._custom_instructions: str = ""
        self._next_id: int = 1
        self._memories: list[MemoryEntry] = []
        self._load()

    def _load(self) -> None:
        if not self.file_path.is_file():
            return
        try:
            raw = self.file_path.read_text(encoding="utf-8").strip()
            if not raw:
                return
            payload = json.loads(raw)
        except (OSError, json.JSONDecodeError):
            return

        if not isinstance(payload, dict):
            return

        custom = payload.get("custom_instructions")
        if isinstance(custom, str):
            self._custom_instructions = custom.strip()

        memories: list[MemoryEntry] = []
        max_id = 0
        raw_memories = payload.get("memories")
        if isinstance(raw_memories, list):
            for item in raw_memories:
                if not isinstance(item, dict):
                    continue
                item_id = item.get("id")
                text = item.get("text")
                created_at = item.get("created_at")
                if isinstance(item_id, int) and isinstance(text, str) and text.strip():
                    memories.append(
                        MemoryEntry(
                            id=item_id,
                            text=text.strip(),
                            created_at=str(created_at or ""),
                        )
                    )
                    if item_id > max_id:
                        max_id = item_id

        self._memories = memories
        raw_next_id = payload.get("next_id")
        if isinstance(raw_next_id, int) and raw_next_id > max_id:
            self._next_id = raw_next_id
        else:
            self._next_id = max_id + 1

    def _save(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "custom_instructions": self._custom_instructions,
            "next_id": self._next_id,
            "memories": [
                {
                    "id": entry.id,
                    "text": entry.text,
                    "created_at": entry.created_at,
                }
                for entry in self._memories
            ],
        }
        serialized = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
        fd, tmp_name = tempfile.mkstemp(
            prefix=".instructions-",
            suffix=".tmp",
            dir=str(self.data_dir),
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(serialized)
            os.replace(tmp_name, self.file_path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def get_custom_instructions(self) -> str:
        return self._custom_instructions

    def set_custom_instructions(self, text: str) -> None:
        self._custom_instructions = text.strip()
        self._save()

    def clear_custom_instructions(self) -> None:
        self._custom_instructions = ""
        self._save()

    def list_memories(self) -> list[MemoryEntry]:
        return list(self._memories)

    def add_memory(self, text: str) -> MemoryEntry:
        clean = text.strip()
        if not clean:
            raise ValueError("Memory text cannot be empty.")
        entry = MemoryEntry(
            id=self._next_id,
            text=clean,
            created_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        )
        self._next_id += 1
        self._memories.append(entry)
        self._save()
        return entry

    def delete_memory(self, memory_id: int) -> bool:
        before = len(self._memories)
        self._memories = [entry for entry in self._memories if entry.id != memory_id]
        if len(self._memories) == before:
            return False
        self._save()
        return True

    def clear_memories(self) -> int:
        count = len(self._memories)
        if count == 0:
            return 0
        self._memories = []
        self._save()
        return count

    def format_memories_for_system_prompt(self) -> str:
        if not self._memories:
            return ""
        bullets = "\n".join(f"- {entry.text}" for entry in self._memories)
        return f"## Remembered Preferences\n{bullets}"

    def format_for_system_prompt(self) -> str:
        sections: list[str] = []
        if self._custom_instructions:
            sections.append(f"## Custom Instructions\n{self._custom_instructions}")
        memories_block = self.format_memories_for_system_prompt()
        if memories_block:
            sections.append(memories_block)
        return "\n\n".join(sections)
