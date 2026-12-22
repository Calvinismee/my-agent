from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any

SKILL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
SKIP_DIRS = {
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".next",
    "dist",
    "build",
}
MAX_SKILL_MD_BYTES = 512 * 1024  # 512 KB
MAX_IMPORT_SKILLS = 100


def slugify_skill_name(raw: str) -> str:
    """Normalize a raw skill name into a safe lowercase identifier."""
    lowered = raw.strip().lower()
    normalized = re.sub(r"[^a-z0-9_-]+", "-", lowered)
    normalized = re.sub(r"-{2,}", "-", normalized).strip("-_")
    if not normalized:
        raise ValueError(f"Invalid skill name: '{raw}'.")
    normalized = normalized[:64].rstrip("-_")
    if not normalized or not SKILL_NAME_RE.match(normalized):
        raise ValueError(f"Invalid skill name: '{raw}'.")
    return normalized


def _strip_quotes(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        if value[0] == '"':
            try:
                parsed = json.loads(value)
                if isinstance(parsed, str):
                    return parsed
            except json.JSONDecodeError:
                pass
        return value[1:-1]
    return value


def parse_frontmatter(content: str) -> tuple[dict[str, str], str]:
    """Pure-Python YAML frontmatter parser extracting simple and multiline keys."""
    if not content.startswith("---"):
        return {}, content

    lines = content.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, content

    end_idx: int | None = None
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            end_idx = i
            break

    if end_idx is None:
        return {}, content

    meta: dict[str, str] = {}
    i = 1
    while i < end_idx:
        line = lines[i]
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue
        if ":" not in line or line.startswith((" ", "\t")):
            i += 1
            continue

        key, raw_val = line.split(":", 1)
        key = key.strip().lower()
        val = raw_val.strip()

        if val in {">-", ">", "|-", "|"}:
            block_lines: list[str] = []
            i += 1
            while i < end_idx:
                nxt = lines[i]
                if nxt and not nxt.startswith((" ", "\t")):
                    break
                block_lines.append(nxt.strip())
                i += 1
            joiner = " " if val.startswith(">") else "\n"
            meta[key] = joiner.join(part for part in block_lines if part).strip()
            continue

        meta[key] = _strip_quotes(val).strip()
        i += 1

    body = "\n".join(lines[end_idx + 1 :]).lstrip("\r\n")
    return meta, body


def render_skill_md(name: str, description: str, body: str) -> str:
    clean_desc = " ".join(description.split()).strip() or f"Skill {name}"
    clean_body = body.strip() or f"# {name}\n"
    return (
        "---\n"
        f"name: {name}\n"
        f"description: {json.dumps(clean_desc, ensure_ascii=False)}\n"
        "---\n\n"
        f"{clean_body}\n"
    )


class SkillsManager:
    """Manage Antigravity global skills under SKILLS_DIR (one folder per skill)."""

    def __init__(self, skills_dir: Path) -> None:
        self.skills_dir = skills_dir

    def _ensure_root(self) -> Path:
        self.skills_dir.mkdir(parents=True, exist_ok=True)
        return self.skills_dir.resolve()

    def _safe_skill_dir(self, name: str) -> Path:
        if not SKILL_NAME_RE.match(name):
            raise ValueError(f"Invalid skill name: '{name}'.")
        root = self._ensure_root()
        candidate = root / name
        if candidate.is_symlink():
            raise ValueError(f"Skill '{name}' cannot be a symlink.")
        resolved = candidate.resolve()
        if resolved.parent != root:
            raise ValueError(f"Invalid skill path for '{name}'.")
        return resolved

    def _write_file_atomic(self, target: Path, content: str) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=".skill-",
            suffix=".tmp",
            dir=str(target.parent),
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(content)
            os.replace(tmp_name, target)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def _copy_skill_tree(self, src_dir: Path, dst_dir: Path) -> None:
        dst_dir.mkdir(parents=True, exist_ok=True)
        for current_root, dirnames, filenames in os.walk(src_dir, followlinks=False):
            rel = Path(current_root).relative_to(src_dir)
            # Prune skipped directories and symlinked directories
            kept_dirs: list[str] = []
            for d in dirnames:
                if d in SKIP_DIRS:
                    continue
                full_d = Path(current_root) / d
                if full_d.is_symlink():
                    continue
                kept_dirs.append(d)
            dirnames[:] = kept_dirs

            target_sub = dst_dir / rel if rel != Path(".") else dst_dir
            target_sub.mkdir(parents=True, exist_ok=True)

            for fname in filenames:
                src_file = Path(current_root) / fname
                if src_file.is_symlink() or not src_file.is_file():
                    continue
                dst_file = target_sub / fname
                shutil.copy2(src_file, dst_file)

    def list_skills(self) -> list[dict[str, Any]]:
        if not self.skills_dir.is_dir():
            return []
        root = self.skills_dir.resolve()
        results: list[dict[str, Any]] = []
        for entry in self.skills_dir.iterdir():
            if entry.is_symlink() or not entry.is_dir():
                continue
            if not SKILL_NAME_RE.match(entry.name):
                continue
            if entry.resolve().parent != root:
                continue
            skill_md = entry / "SKILL.md"
            if skill_md.is_symlink() or not skill_md.is_file():
                continue
            try:
                raw = skill_md.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            meta, _ = parse_frontmatter(raw)
            description = meta.get("description", "").strip() or "(no description)"
            has_extras = any(
                child.name != "SKILL.md" and not child.is_symlink()
                for child in entry.iterdir()
            )
            results.append(
                {
                    "name": entry.name,
                    "description": description[:300],
                    "has_extras": has_extras,
                }
            )
        results.sort(key=lambda item: item["name"])
        return results

    def get_skill(self, name: str) -> dict[str, Any]:
        skill_dir = self._safe_skill_dir(name)
        skill_md = skill_dir / "SKILL.md"
        if not skill_dir.is_dir() or skill_md.is_symlink() or not skill_md.is_file():
            raise FileNotFoundError(f"Skill '{name}' not found.")
        content = skill_md.read_text(encoding="utf-8", errors="replace")
        meta, _ = parse_frontmatter(content)
        files: list[str] = []
        for current_root, dirnames, filenames in os.walk(skill_dir, followlinks=False):
            dirnames[:] = [d for d in dirnames if not (Path(current_root) / d).is_symlink()]
            for fname in filenames:
                fpath = Path(current_root) / fname
                if fpath.is_symlink():
                    continue
                files.append(str(fpath.relative_to(skill_dir)))
        files.sort()
        return {
            "name": name,
            "description": meta.get("description", "").strip() or "(no description)",
            "content": content,
            "files": files,
        }

    def save_skill(
        self,
        name: str,
        description: str,
        body: str,
        *,
        raw_content: str | None = None,
    ) -> dict[str, Any]:
        slug = slugify_skill_name(name)
        skill_dir = self._safe_skill_dir(slug)
        overwritten = (skill_dir / "SKILL.md").is_file()
        skill_dir.mkdir(parents=True, exist_ok=True)

        if raw_content is not None:
            meta, parsed_body = parse_frontmatter(raw_content)
            if meta.get("name") and meta.get("description"):
                content = raw_content if raw_content.endswith("\n") else raw_content + "\n"
                saved_desc = meta["description"]
            else:
                saved_desc = (meta.get("description") or description).strip() or f"Skill {slug}"
                content = render_skill_md(slug, saved_desc, parsed_body)
        else:
            saved_desc = " ".join(description.split()).strip() or f"Skill {slug}"
            content = render_skill_md(slug, saved_desc, body)

        self._write_file_atomic(skill_dir / "SKILL.md", content)
        return {
            "name": slug,
            "description": saved_desc[:300],
            "overwritten": overwritten,
        }

    def delete_skill(self, name: str) -> bool:
        skill_dir = self._safe_skill_dir(name)
        if not skill_dir.exists():
            return False
        shutil.rmtree(skill_dir)
        return True

    def import_from_directory(self, root_dir: Path) -> dict[str, Any]:
        root_resolved = root_dir.resolve()
        imported: list[dict[str, Any]] = []
        skipped: list[dict[str, str]] = []
        found_count = 0

        for current_root, dirnames, filenames in os.walk(root_resolved, followlinks=False):
            kept_dirs: list[str] = []
            for d in sorted(dirnames):
                if d in SKIP_DIRS:
                    continue
                full_d = Path(current_root) / d
                if full_d.is_symlink():
                    continue
                kept_dirs.append(d)
            dirnames[:] = kept_dirs

            if "SKILL.md" not in filenames:
                continue

            skill_md = Path(current_root) / "SKILL.md"
            rel_path = str(skill_md.relative_to(root_resolved))

            if skill_md.is_symlink() or not skill_md.is_file():
                skipped.append({"path": rel_path, "reason": "symlink or non-regular file"})
                continue

            if found_count >= MAX_IMPORT_SKILLS:
                skipped.append({"path": rel_path, "reason": f"exceeded limit of {MAX_IMPORT_SKILLS} skills"})
                continue
            found_count += 1

            try:
                size = skill_md.stat().st_size
            except OSError as exc:
                skipped.append({"path": rel_path, "reason": str(exc)})
                continue

            if size > MAX_SKILL_MD_BYTES:
                skipped.append({"path": rel_path, "reason": "SKILL.md exceeds 512 KB"})
                continue

            try:
                raw = skill_md.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                skipped.append({"path": rel_path, "reason": str(exc)})
                continue

            meta, parsed_body = parse_frontmatter(raw)
            parent_name = Path(current_root).name
            raw_name = meta.get("name") or parent_name
            try:
                slug = slugify_skill_name(raw_name)
                dst_dir = self._safe_skill_dir(slug)
            except ValueError as exc:
                skipped.append({"path": rel_path, "reason": str(exc)})
                continue

            description = (meta.get("description") or "Imported skill").strip()
            overwritten = dst_dir.exists()
            if dst_dir.exists():
                shutil.rmtree(dst_dir)

            # Only copy sibling files when SKILL.md is in its own subdirectory (not repo root).
            src_dir = Path(current_root)
            if src_dir.resolve() != root_resolved:
                self._copy_skill_tree(src_dir, dst_dir)
            else:
                dst_dir.mkdir(parents=True, exist_ok=True)

            if meta.get("name") and meta.get("description"):
                content = raw if raw.endswith("\n") else raw + "\n"
            else:
                content = render_skill_md(slug, description, parsed_body)
            self._write_file_atomic(dst_dir / "SKILL.md", content)

            imported.append(
                {
                    "name": slug,
                    "description": description[:300],
                    "overwritten": overwritten,
                }
            )

        return {"imported": imported, "skipped": skipped}
