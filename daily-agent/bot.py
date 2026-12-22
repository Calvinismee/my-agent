from __future__ import annotations

import asyncio
import io
import logging
import re
import time
from collections import deque
from pathlib import Path
from typing import Any, Literal

import discord
from discord import app_commands

from agent import DailyAgent
from config import BotConfig
from memory import MemoryStore
from tools.coding_agent import CodingAgentClient, CodingWorkerError

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("daily-agent")

REPO_PREFIX_RE = re.compile(r"^repo\s*:\s*([A-Za-z0-9._-]+)\s*$", re.IGNORECASE)
SKILL_MENTION_RE = re.compile(r"(?:^|\s)(?:/|\$|skill:)([a-z0-9][a-z0-9_-]{0,63})\b", re.IGNORECASE)
DISCORD_MSG_LIMIT = 1950
STATUS_EDIT_INTERVAL = 2.5


def find_referenced_skills(content: str, skills_catalog: list[dict[str, Any]], limit: int = 2) -> list[str]:
    if not skills_catalog:
        return []
    known = {str(item["name"]).lower(): str(item["name"]) for item in skills_catalog if item.get("name")}
    matched: list[str] = []
    seen: set[str] = set()
    for m in SKILL_MENTION_RE.finditer(content):
        key = m.group(1).lower()
        canonical = known.get(key)
        if canonical and canonical not in seen:
            seen.add(canonical)
            matched.append(canonical)
            if len(matched) >= limit:
                break
    return matched


def chunk_text(text: str, limit: int = DISCORD_MSG_LIMIT) -> list[str]:
    if not text:
        return ["(empty)"]
    chunks: list[str] = []
    remaining = text
    while len(remaining) > limit:
        split_at = remaining.rfind("\n", 0, limit)
        if split_at <= limit // 2:
            split_at = limit
        chunks.append(remaining[:split_at].rstrip())
        remaining = remaining[split_at:].lstrip("\n")
    if remaining:
        chunks.append(remaining)
    return chunks


def parse_coding_message(content: str, default_repo: str | None) -> tuple[str | None, str]:
    """Parse optional first-line `repo: <name>` prefix in #coding-agent."""
    stripped = content.strip()
    if not stripped:
        return default_repo, ""

    lines = stripped.splitlines()
    match = REPO_PREFIX_RE.match(lines[0].strip())
    if match:
        repo = match.group(1)
        prompt = "\n".join(lines[1:]).strip()
        return repo, prompt
    return default_repo, stripped


def make_thread_name(repo: str, task: str) -> str:
    single_line = " ".join(task.split())
    title = f"{repo}: {single_line}"
    return title[:95] if len(title) > 95 else title


def make_disabled_action_view(task_id: str) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(
        discord.ui.Button(
            label="Approve & Push",
            style=discord.ButtonStyle.success,
            emoji="✅",
            custom_id=f"task:push:{task_id}",
            disabled=True,
        )
    )
    view.add_item(
        discord.ui.Button(
            label="Revise",
            style=discord.ButtonStyle.secondary,
            emoji="✏️",
            custom_id=f"task:revise:{task_id}",
            disabled=True,
        )
    )
    view.add_item(
        discord.ui.Button(
            label="Discard",
            style=discord.ButtonStyle.danger,
            emoji="🗑️",
            custom_id=f"task:discard:{task_id}",
            disabled=True,
        )
    )
    return view


class TaskActionButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"task:(?P<action>push|revise|discard):(?P<task_id>[A-Za-z0-9_-]+)",
):
    """Persistent button handler that survives bot restarts."""

    def __init__(self, action: str, task_id: str) -> None:
        self.action = action
        self.task_id = task_id

        if action == "push":
            label = "Approve & Push"
            style = discord.ButtonStyle.success
            emoji = "✅"
        elif action == "revise":
            label = "Revise"
            style = discord.ButtonStyle.secondary
            emoji = "✏️"
        else:
            label = "Discard"
            style = discord.ButtonStyle.danger
            emoji = "🗑️"

        super().__init__(
            discord.ui.Button(
                label=label,
                style=style,
                emoji=emoji,
                custom_id=f"task:{action}:{task_id}",
            )
        )

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Button,
        match: re.Match[str],
    ) -> TaskActionButton:
        return cls(action=match.group("action"), task_id=match.group("task_id"))

    async def callback(self, interaction: discord.Interaction) -> None:
        bot = interaction.client
        assert isinstance(bot, DailyAgentBot)

        if not bot.is_owner(interaction.user.id):
            await interaction.response.send_message("Access denied. Unrecognized unit.", ephemeral=True)
            return

        if self.action == "revise":
            await interaction.response.send_message(
                "Understood. Transmit your revision orders directly in this thread—"
                "the coding unit will continue on the same branch.",
                ephemeral=False,
            )
            return

        await interaction.response.defer(thinking=True)

        if self.action == "push":
            try:
                result = await bot.worker.push_task(self.task_id)
            except CodingWorkerError as exc:
                await interaction.followup.send(f"❌ Push failed: {exc.message}")
                await bot.log_vps(f"❌ Push failed for unit task `{self.task_id}`: {exc.message}")
                return

            if interaction.message is not None:
                try:
                    await interaction.message.edit(view=make_disabled_action_view(self.task_id))
                except discord.HTTPException:
                    pass

            embed = discord.Embed(
                title="✅ Authorization Confirmed — Branch Pushed",
                color=discord.Color.green(),
            )
            embed.add_field(name="Repo", value=f"`{result['repo']}`", inline=True)
            embed.add_field(name="Branch", value=f"`{result['branch']}`", inline=True)
            embed.add_field(name="Commit", value=f"`{result['commit_sha']}`", inline=True)
            if result.get("warning"):
                embed.add_field(name="Advisory", value=str(result["warning"])[:1000], inline=False)

            await interaction.followup.send(embed=embed)
            await bot.log_vps(
                f"✅ Push confirmed — `{result['repo']}` branch `{result['branch']}` (`{result['commit_sha']}`). Standing by."
            )
            return

        if self.action == "discard":
            try:
                result = await bot.worker.discard_task(self.task_id)
            except CodingWorkerError as exc:
                await interaction.followup.send(f"❌ Discard failed: {exc.message}")
                await bot.log_vps(f"❌ Discard failed for unit task `{self.task_id}`: {exc.message}")
                return

            if interaction.message is not None:
                try:
                    await interaction.message.edit(view=make_disabled_action_view(self.task_id))
                except discord.HTTPException:
                    pass

            await interaction.followup.send(
                f"🗑️ Copy. Operation aborted—branch `{result['branch']}` removed and `{result['repo']}` restored to `{result.get('base_branch', 'base')}`."
            )
            await bot.log_vps(
                f"🗑️ Operation aborted — `{result['repo']}` branch `{result['branch']}` purged; repo lock released."
            )


def build_action_view(task_id: str) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(TaskActionButton("push", task_id))
    view.add_item(TaskActionButton("revise", task_id))
    view.add_item(TaskActionButton("discard", task_id))
    return view


def build_diff_embed(
    diff_data: dict[str, Any],
    *,
    summary: str | None = None,
    had_error: bool = False,
    error_message: str | None = None,
) -> discord.Embed:
    repo = str(diff_data.get("repo", "unknown"))
    branch = str(diff_data.get("branch", "unknown"))
    base_branch = str(diff_data.get("base_branch", "main"))
    files = diff_data.get("files") or []
    total_added = int(diff_data.get("total_added", 0))
    total_deleted = int(diff_data.get("total_deleted", 0))
    has_changes = bool(diff_data.get("has_changes", False))

    if had_error:
        title = f"⚠️ Operation Report (Error) — {repo}"
        color = discord.Color.orange()
    elif has_changes:
        title = f"📦 Tactical Diff Report — {repo}"
        color = discord.Color.blue()
    else:
        title = f"ℹ️ Operation Report (No Changes) — {repo}"
        color = discord.Color.light_grey()

    embed = discord.Embed(title=title[:256], color=color)
    embed.add_field(name="Branch", value=f"`{branch}` → `{base_branch}`", inline=False)

    if error_message:
        embed.add_field(name="Error", value=error_message[:1000], inline=False)

    if files:
        lines: list[str] = []
        for f in files[:20]:
            if f.get("binary"):
                lines.append(f"• `{f['path']}` (binary)")
            else:
                lines.append(f"• `{f['path']}` (+{f['added']} / -{f['deleted']})")
        if len(files) > 20:
            lines.append(f"… and {len(files) - 20} more files.")
        file_block = "\n".join(lines)[:1024]
        embed.add_field(
            name=f"Changed Files ({len(files)} files, +{total_added} / -{total_deleted})",
            value=file_block,
            inline=False,
        )

    if summary:
        embed.add_field(name="Tactical Summary", value=summary[:1024], inline=False)

    tail = diff_data.get("output_tail") or []
    if tail and not has_changes:
        tail_text = "\n".join(str(x) for x in tail[-5:])[:950]
        embed.add_field(name="Last Output", value=f"```{tail_text}```", inline=False)

    if diff_data.get("truncated"):
        embed.set_footer(text="The .diff attachment was truncated at 500 KB.")

    return embed


class DailyAgentBot(discord.Client):
    def __init__(self, config: BotConfig) -> None:
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(intents=intents)

        self.config = config
        self.tree = app_commands.CommandTree(self)
        self.memory = MemoryStore(Path(config.bot_data_dir))
        self.agent = DailyAgent(config, self.memory)
        self.worker = CodingAgentClient(
            base_url=config.worker_url,
            shared_secret=config.worker_shared_secret,
            timeout_seconds=config.task_timeout_seconds,
        )
        self._bg_tasks: set[asyncio.Task[Any]] = set()

    def is_owner(self, user_id: int) -> bool:
        return user_id == self.config.owner_id

    async def setup_hook(self) -> None:
        self.add_dynamic_items(TaskActionButton)
        register_slash_commands(self)

        if self.config.guild_id:
            guild = discord.Object(id=self.config.guild_id)
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
            logger.info("Slash commands synced to guild %s", self.config.guild_id)
        else:
            await self.tree.sync()
            logger.info("Slash commands synced globally")

    async def close(self) -> None:
        for task in list(self._bg_tasks):
            task.cancel()
        if self._bg_tasks:
            await asyncio.gather(*self._bg_tasks, return_exceptions=True)
        await self.worker.aclose()
        await self.agent.aclose()
        await super().close()

    async def on_ready(self) -> None:
        logger.info("Handler One online as %s (ID: %s)", self.user, self.user.id if self.user else "?")
        await self.log_vps(
            f"🟢 Handler One online as **{self.user}**. Para-RAID link established; standing by."
        )

    async def log_vps(self, message: str) -> None:
        channel = self.get_channel(self.config.vps_logs_channel_id)
        if channel is None:
            try:
                channel = await self.fetch_channel(self.config.vps_logs_channel_id)
            except discord.HTTPException as exc:
                logger.warning("Failed to fetch #vps-logs: %s", exc)
                return

        if not isinstance(channel, (discord.TextChannel, discord.Thread)):
            return

        for part in chunk_text(message):
            try:
                await channel.send(part)
            except discord.HTTPException as exc:
                logger.warning("Failed to send log to #vps-logs: %s", exc)

    def spawn_task(self, coro: Any) -> None:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def get_coding_channel(self) -> discord.TextChannel:
        channel = self.get_channel(self.config.coding_agent_channel_id)
        if channel is None:
            channel = await self.fetch_channel(self.config.coding_agent_channel_id)
        if not isinstance(channel, discord.TextChannel):
            raise RuntimeError("CODING_AGENT_CHANNEL_ID must point to a Discord TextChannel.")
        return channel

    async def run_coding_workflow(
        self,
        thread: discord.Thread,
        repo: str,
        prompt: str,
        *,
        is_revision: bool = False,
    ) -> None:
        task_id = str(thread.id)
        start_ts = time.monotonic()
        last_edit = 0.0
        latest_status = "Establishing worker link..."
        tail: deque[str] = deque(maxlen=4)
        had_error = False
        error_message: str | None = None
        branch_name = f"agent/{task_id}"
        active_repo = repo or "thread-repo"

        status_msg = await thread.send(
            f"⏳ **Acknowledged.** {'Resuming coding unit on' if is_revision else 'Deploying coding unit to'} `{active_repo}`...\n"
            f"Status: {latest_status}"
        )
        await self.log_vps(
            f"▶️ {'Revision order' if is_revision else 'Operation'} dispatched | "
            f"repo: `{active_repo}` | thread: {thread.mention} (`{task_id}`)"
        )

        async def maybe_edit_status(*, force: bool = False) -> None:
            nonlocal last_edit
            now = time.monotonic()
            if not force and (now - last_edit) < STATUS_EDIT_INTERVAL:
                return
            last_edit = now
            elapsed = int(now - start_ts)
            body = (
                f"⏳ **Unit active** — `{active_repo}` (`{branch_name}`) • `{elapsed}s`\n"
                f"**Status:** {latest_status}"
            )
            if tail:
                snippet = "\n".join(tail)[-800:]
                body += f"\n```\n{snippet}\n```"
            try:
                await status_msg.edit(content=body[:DISCORD_MSG_LIMIT])
            except discord.HTTPException:
                pass

        try:
            async for event in self.worker.stream_task(
                task_id=task_id,
                repo=repo,
                prompt=prompt,
                is_revision=is_revision,
            ):
                evt_type = str(event.get("type", "log"))
                msg = str(event.get("message", "")).strip()

                if evt_type == "meta":
                    if event.get("repo"):
                        active_repo = str(event["repo"])
                    if event.get("branch"):
                        branch_name = str(event["branch"])
                elif evt_type == "status" and msg:
                    latest_status = msg[:200]
                elif evt_type == "log" and msg:
                    tail.append(msg[:220])
                elif evt_type == "error":
                    had_error = True
                    error_message = msg or "An error occurred during coding unit execution."
                    latest_status = f"Error: {error_message[:150]}"
                    tail.append(f"[ERROR] {error_message[:200]}")
                elif evt_type == "done":
                    latest_status = msg or "Coding unit completed operation."

                await maybe_edit_status(force=(evt_type in {"error", "done"}))
        except CodingWorkerError as exc:
            had_error = True
            error_message = exc.message
            latest_status = f"Worker fault: {exc.message[:150]}"
            await maybe_edit_status(force=True)
            await self.log_vps(
                f"❌ Worker fault | thread: {thread.mention} | `{exc.message}`"
            )
            # If initial creation failed before a branch existed, stop cleanly without a diff card.
            if not is_revision and exc.status_code in {400, 404, 409}:
                await status_msg.edit(
                    content=f"❌ **Unable to deploy unit:** {exc.message}"[:DISCORD_MSG_LIMIT]
                )
                return
            if is_revision and exc.status_code in {404, 409}:
                await status_msg.edit(
                    content=f"⚠️ **Revision order denied:** {exc.message}"[:DISCORD_MSG_LIMIT]
                )
                return
        except Exception as exc:  # pragma: no cover - defensive runtime guard
            had_error = True
            error_message = str(exc)
            latest_status = f"Unexpected fault: {error_message[:150]}"
            await maybe_edit_status(force=True)
            await self.log_vps(f"❌ Unexpected fault in {thread.mention}: `{exc}`")

        elapsed_total = int(time.monotonic() - start_ts)
        try:
            diff_data = await self.worker.get_diff(task_id)
        except CodingWorkerError as exc:
            await status_msg.edit(
                content=(
                    f"{'⚠️' if had_error else '✅'} **Operation ended in `{elapsed_total}s`**\n"
                    f"Unable to retrieve diff report: {exc.message}"
                )[:DISCORD_MSG_LIMIT]
            )
            await self.log_vps(f"⚠️ Failed to retrieve diff for `{task_id}`: {exc.message}")
            return

        active_repo = str(diff_data.get("repo", active_repo))
        branch_name = str(diff_data.get("branch", branch_name))
        await status_msg.edit(
            content=(
                f"{'⚠️' if had_error else '✅'} **{'Revision' if is_revision else 'Operation'} complete** — "
                f"`{active_repo}` (`{branch_name}`) in `{elapsed_total}s`. Tactical report below."
            )[:DISCORD_MSG_LIMIT]
        )

        diff_text = str(diff_data.get("diff_text", ""))
        files = diff_data.get("files") or []
        summary: str | None = None
        if diff_text.strip() and self.config.llm_summarize_diff:
            summary = await self.agent.summarize_diff(active_repo, files, diff_text)

        embed = build_diff_embed(
            diff_data,
            summary=summary,
            had_error=had_error,
            error_message=error_message,
        )

        discord_file: discord.File | None = None
        if diff_text.strip():
            safe_repo = re.sub(r"[^A-Za-z0-9._-]+", "_", active_repo)
            discord_file = discord.File(
                fp=io.BytesIO(diff_text.encode("utf-8", errors="replace")),
                filename=f"{safe_repo}-{task_id}.diff",
            )

        view = build_action_view(task_id)
        if discord_file is not None:
            await thread.send(embed=embed, file=discord_file, view=view)
        else:
            await thread.send(embed=embed, view=view)

        await self.log_vps(
            f"{'⚠️' if had_error else '✅'} Report logged | repo: `{active_repo}` | "
            f"branch: `{branch_name}` | +{diff_data.get('total_added', 0)}/-{diff_data.get('total_deleted', 0)} "
            f"| elapsed: `{elapsed_total}s`"
        )

    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot:
            return
        if not self.is_owner(message.author.id):
            return

        content = message.content.strip()
        if not content:
            return

        # 1) #daily-chat — pure OpenAI-compatible chat with persistent memory & optional skills
        if message.channel.id == self.config.daily_chat_channel_id:
            async with message.channel.typing():
                skills_catalog: list[dict[str, Any]] = []
                active_skills: list[dict[str, Any]] = []
                try:
                    skills_catalog = await self.worker.list_skills(use_cache=True)
                    for skill_name in find_referenced_skills(content, skills_catalog, limit=2):
                        try:
                            active_skills.append(await self.worker.get_skill(skill_name))
                        except CodingWorkerError:
                            continue
                except CodingWorkerError:
                    # Keep #daily-chat working even if worker is restarting
                    skills_catalog = []

                try:
                    reply = await self.agent.chat(
                        message.channel.id,
                        content,
                        skills_catalog=skills_catalog,
                        active_skills=active_skills,
                    )
                except Exception as exc:
                    logger.exception("LLM chat error")
                    await message.reply(f"❌ Relay fault—could not reach the LLM: {exc}")
                    await self.log_vps(f"❌ LLM relay fault in `#daily-chat`: `{exc}`")
                    return
            for part in chunk_text(reply):
                await message.reply(part)
            return

        # 2) #coding-agent — direct trigger, creates a new Discord Thread
        if message.channel.id == self.config.coding_agent_channel_id:
            repo, prompt = parse_coding_message(content, self.config.default_repo)
            if not repo:
                try:
                    repos = await self.worker.list_repos()
                    repo_list = ", ".join(f"`{r}`" for r in repos) if repos else "(none yet)"
                except CodingWorkerError as exc:
                    repo_list = f"(failed to list repos: {exc.message})"
                await message.reply(
                    "Understood, though I need the target repository on the first line:\n"
                    "```\nrepo: repo-name\ninstructions here\n```\n"
                    f"Or dispatch via `/code`. Available repos: {repo_list}"
                )
                return

            if not prompt:
                await message.reply("Please include your instructions after the `repo: ...` line.")
                return

            thread = await message.create_thread(name=make_thread_name(repo, prompt))
            self.spawn_task(self.run_coding_workflow(thread, repo, prompt, is_revision=False))
            return

        # 3) Reply inside a thread under #coding-agent — revision on the same branch/session
        if (
            isinstance(message.channel, discord.Thread)
            and message.channel.parent_id == self.config.coding_agent_channel_id
        ):
            self.spawn_task(
                self.run_coding_workflow(
                    message.channel,
                    repo="",
                    prompt=content,
                    is_revision=True,
                )
            )


def register_slash_commands(bot: DailyAgentBot) -> None:
    async def repo_autocomplete(
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        if not bot.is_owner(interaction.user.id):
            return []
        try:
            repos = await bot.worker.list_repos(use_cache=True)
        except CodingWorkerError:
            return []
        lowered = current.lower().strip()
        matched = [r for r in repos if lowered in r.lower()][:25]
        return [app_commands.Choice(name=r, value=r) for r in matched]

    @bot.tree.command(name="code", description="Dispatch the coding unit with Antigravity CLI in a new thread.")
    @app_commands.describe(repo="Repository folder name in /workspace/projects", task="Coding instructions")
    @app_commands.autocomplete(repo=repo_autocomplete)
    async def code_command(interaction: discord.Interaction, repo: str, task: str) -> None:
        if not bot.is_owner(interaction.user.id):
            await interaction.response.send_message("Access denied. Unrecognized unit.", ephemeral=True)
            return

        clean_task = task.strip()
        if not clean_task:
            await interaction.response.send_message("Order cannot be empty. Provide instructions for the unit.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            coding_channel = await bot.get_coding_channel()
            starter = await coding_channel.send(
                f"🧵 **Operation dispatched** — `{repo}`\n> {clean_task[:1500]}"
            )
            thread = await starter.create_thread(name=make_thread_name(repo, clean_task))
        except Exception as exc:
            await interaction.followup.send(f"❌ Failed to open operation thread: {exc}", ephemeral=True)
            return

        await interaction.followup.send(
            f"Acknowledged. Dispatching the coding unit in {thread.mention}.",
            ephemeral=True,
        )
        bot.spawn_task(bot.run_coding_workflow(thread, repo, clean_task, is_revision=False))

    @bot.tree.command(name="repos", description="List git repositories available to the worker.")
    async def repos_command(interaction: discord.Interaction) -> None:
        if not bot.is_owner(interaction.user.id):
            await interaction.response.send_message("Access denied. Unrecognized unit.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            repos = await bot.worker.list_repos(use_cache=False)
        except CodingWorkerError as exc:
            await interaction.followup.send(f"❌ Failed to list repositories: {exc.message}", ephemeral=True)
            return

        if not repos:
            await interaction.followup.send("No git repositories detected in the worker workspace.", ephemeral=True)
            return
        formatted = "\n".join(f"• `{r}`" for r in repos)
        await interaction.followup.send(f"**Available repositories ({len(repos)}):**\n{formatted}", ephemeral=True)

    @bot.tree.command(name="add-repo", description="Clone a Git repository into /workspace/projects from Discord.")
    @app_commands.describe(
        url="Git SSH or HTTPS URL (SSH recommended so Approve & Push works)",
        name="Optional folder name override",
        branch="Optional branch to check out",
    )
    async def add_repo_command(
        interaction: discord.Interaction,
        url: str,
        name: str | None = None,
        branch: str | None = None,
    ) -> None:
        if not bot.is_owner(interaction.user.id):
            await interaction.response.send_message("Access denied. Unrecognized unit.", ephemeral=True)
            return

        await interaction.response.defer(thinking=True)
        try:
            result = await bot.worker.clone_repo(
                url.strip(),
                name=name.strip() if name else None,
                branch=branch.strip() if branch else None,
            )
        except CodingWorkerError as exc:
            await interaction.followup.send(f"❌ Repository clone failed: {exc.message}")
            await bot.log_vps(f"❌ Repository clone fault for `{url.strip()}`: {exc.message}")
            return

        repo_name = result.get("repo", "unknown")
        active_branch = result.get("branch", "unknown")
        embed = discord.Embed(
            title=f"📦 Repository Registered — {repo_name}",
            color=discord.Color.green(),
        )
        embed.add_field(name="Branch", value=f"`{active_branch}`", inline=True)
        embed.add_field(name="Source", value=f"`{result.get('url', url.strip())}`", inline=False)
        if not result.get("is_ssh"):
            embed.add_field(
                name="Advisory",
                value="Cloned over HTTP(S). `Approve & Push` requires an SSH remote (`git@...`).",
                inline=False,
            )
        embed.set_footer(text="Ready for /code and #coding-agent.")
        await interaction.followup.send(embed=embed)
        await bot.log_vps(f"📦 Repository registered — `{repo_name}` (`{active_branch}`). Ready for dispatch.")

    @bot.tree.command(name="worker-status", description="Check worker health and agy login status.")
    async def worker_status_command(interaction: discord.Interaction) -> None:
        if not bot.is_owner(interaction.user.id):
            await interaction.response.send_message("Access denied. Unrecognized unit.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            data = await bot.worker.health()
        except CodingWorkerError as exc:
            await interaction.followup.send(f"❌ Worker link unreachable: {exc.message}", ephemeral=True)
            return

        auth_ok = bool(data.get("agy_auth_ok"))
        ssh_ok = bool(data.get("ssh_key_mounted"))
        locks = data.get("active_locks") or {}
        lock_text = ", ".join(f"`{k}` → `{v}`" for k, v in locks.items()) if locks else "None"

        embed = discord.Embed(
            title="Worker Diagnostics — Handler One",
            color=discord.Color.green() if auth_ok and ssh_ok else discord.Color.orange(),
        )
        embed.add_field(name="Workspace", value=f"`{data.get('workspace_root')}`", inline=False)
        embed.add_field(
            name="Antigravity CLI (`agy`)",
            value=f"{'✅ Operational (Logged in)' if auth_ok else '❌ Offline (Not logged in)'}\n{str(data.get('agy_auth_message', ''))[:300]}",
            inline=False,
        )
        embed.add_field(
            name="SSH Key Mounted",
            value="✅ Yes" if ssh_ok else "❌ Missing",
            inline=True,
        )
        embed.add_field(
            name="Known Hosts Mounted",
            value="✅ Yes" if data.get("known_hosts_mounted") else "ℹ️ Optional (accept-new)",
            inline=True,
        )
        embed.add_field(
            name="Installed Skills",
            value=f"`{data.get('skills_count', 0)}`",
            inline=True,
        )
        embed.add_field(name="Active Repo Locks", value=lock_text[:1000], inline=False)
        await interaction.followup.send(embed=embed, ephemeral=True)

    @bot.tree.command(name="clear", description="Clear LLM conversation history for this channel.")
    async def clear_command(interaction: discord.Interaction) -> None:
        if not bot.is_owner(interaction.user.id):
            await interaction.response.send_message("Access denied. Unrecognized unit.", ephemeral=True)
            return

        if interaction.channel_id is not None:
            bot.agent.clear_history(interaction.channel_id)
        await interaction.response.send_message("🧹 Copy. Channel history cleared; standing by.", ephemeral=True)

    # --- Persistent custom instructions & memories (#daily-chat) ---

    @bot.tree.command(name="instructions", description="View, set, or clear persistent #daily-chat custom instructions.")
    @app_commands.describe(action="Action to perform", text="New instructions text (required for 'set')")
    async def instructions_command(
        interaction: discord.Interaction,
        action: Literal["view", "set", "clear"],
        text: str | None = None,
    ) -> None:
        if not bot.is_owner(interaction.user.id):
            await interaction.response.send_message("Access denied. Unrecognized unit.", ephemeral=True)
            return

        if action == "view":
            current = bot.memory.get_custom_instructions()
            memories = bot.memory.list_memories()
            embed = discord.Embed(title="Standing Orders & Memory", color=discord.Color.blurple())
            embed.add_field(
                name="Active System Prompt",
                value=current[:1000] if current else "(using default Handler One fallback)",
                inline=False,
            )
            if memories:
                mem_lines = [f"`#{m.id}` {m.text}" for m in memories[:15]]
                if len(memories) > 15:
                    mem_lines.append(f"… and {len(memories) - 15} more.")
                embed.add_field(
                    name=f"Logged Directives ({len(memories)})",
                    value="\n".join(mem_lines)[:1024],
                    inline=False,
                )
            else:
                embed.add_field(name="Logged Directives (0)", value="(none)", inline=False)
            await interaction.response.send_message(embed=embed, ephemeral=True)
            return

        if action == "set":
            clean = (text or "").strip()
            if not clean:
                await interaction.response.send_message("Provide `text` when using `action: set`.", ephemeral=True)
                return
            bot.memory.set_custom_instructions(clean)
            await interaction.response.send_message(
                f"✅ Acknowledged. Active system prompt replaced via `/instructions` ({len(clean)} chars).",
                ephemeral=True,
            )
            await bot.log_vps("📝 Standing instructions for `#daily-chat` updated.")
            return

        bot.memory.clear_custom_instructions()
        await interaction.response.send_message("🧹 Copy. Custom instructions cleared; reverting to default profile.", ephemeral=True)
        await bot.log_vps("🧹 Custom instructions for `#daily-chat` cleared.")

    @bot.tree.command(name="remember", description="Save a persistent rule or preference for #daily-chat.")
    @app_commands.describe(text="Rule or fact the bot should always remember")
    async def remember_command(interaction: discord.Interaction, text: str) -> None:
        if not bot.is_owner(interaction.user.id):
            await interaction.response.send_message("Access denied. Unrecognized unit.", ephemeral=True)
            return

        try:
            entry = bot.memory.add_memory(text)
        except ValueError as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return

        await interaction.response.send_message(
            f"💾 Understood. Logged as directive **`#{entry.id}`**: {entry.text[:1500]}",
            ephemeral=True,
        )

    @bot.tree.command(name="forget", description="Delete a remembered rule by ID, or 'all' to clear them.")
    @app_commands.describe(target="Memory ID (e.g. 1) or 'all'")
    async def forget_command(interaction: discord.Interaction, target: str) -> None:
        if not bot.is_owner(interaction.user.id):
            await interaction.response.send_message("Access denied. Unrecognized unit.", ephemeral=True)
            return

        clean = target.strip().lower()
        if clean == "all":
            removed = bot.memory.clear_memories()
            await interaction.response.send_message(f"🧹 Copy. Cleared {removed} logged directive(s).", ephemeral=True)
            return

        if clean.startswith("#"):
            clean = clean[1:]
        if not clean.isdigit():
            await interaction.response.send_message("Provide a numeric ID (e.g. `1`) or `all`.", ephemeral=True)
            return

        if bot.memory.delete_memory(int(clean)):
            await interaction.response.send_message(f"🗑️ Copy. Removed directive `#{clean}`.", ephemeral=True)
        else:
            await interaction.response.send_message(f"Directive `#{clean}` not found.", ephemeral=True)

    # --- Persistent global skills (shared by agy CLI and #daily-chat) ---

    async def skill_autocomplete(
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        if not bot.is_owner(interaction.user.id):
            return []
        try:
            skills = await bot.worker.list_skills(use_cache=True)
        except CodingWorkerError:
            return []
        lowered = current.lower().strip()
        matched = [str(s["name"]) for s in skills if lowered in str(s["name"]).lower()][:25]
        return [app_commands.Choice(name=name, value=name) for name in matched]

    @bot.tree.command(name="skills", description="List, view, or delete learned/imported global skills.")
    @app_commands.describe(action="Action to perform", name="Skill name (required for view/delete)")
    @app_commands.autocomplete(name=skill_autocomplete)
    async def skills_command(
        interaction: discord.Interaction,
        action: Literal["list", "view", "delete"],
        name: str | None = None,
    ) -> None:
        if not bot.is_owner(interaction.user.id):
            await interaction.response.send_message("Access denied. Unrecognized unit.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True, thinking=True)

        if action == "list":
            try:
                skills = await bot.worker.list_skills(use_cache=False)
            except CodingWorkerError as exc:
                await interaction.followup.send(f"❌ Failed to retrieve skill catalog: {exc.message}", ephemeral=True)
                return

            if not skills:
                await interaction.followup.send(
                    "No skills logged yet. Use `/learn` or `/learn-repo` to add procedures.",
                    ephemeral=True,
                )
                return

            lines = [
                f"• **`{s['name']}`** — {str(s.get('description', ''))[:120]}"
                for s in skills[:30]
            ]
            header = f"**Installed Skills ({len(skills)}):** *(shared with `agy` CLI and `#daily-chat`)*"
            if len(skills) > 30:
                lines.append(f"… and {len(skills) - 30} more.")
            for part in chunk_text(header + "\n" + "\n".join(lines)):
                await interaction.followup.send(part, ephemeral=True)
            return

        skill_name = (name or "").strip()
        if not skill_name:
            await interaction.followup.send(f"Provide `name` when using `action: {action}`.", ephemeral=True)
            return

        if action == "view":
            try:
                data = await bot.worker.get_skill(skill_name)
            except CodingWorkerError as exc:
                await interaction.followup.send(f"❌ {exc.message}", ephemeral=True)
                return

            content = str(data.get("content", ""))
            files = data.get("files") or []
            embed = discord.Embed(
                title=f"Skill: {data.get('name', skill_name)}",
                description=str(data.get("description", ""))[:400],
                color=discord.Color.teal(),
            )
            embed.add_field(
                name=f"Files ({len(files)})",
                value=", ".join(f"`{f}`" for f in files[:20]) or "`SKILL.md`",
                inline=False,
            )
            if len(content) <= 1700:
                await interaction.followup.send(embed=embed, content=f"```md\n{content}\n```", ephemeral=True)
            else:
                file_obj = discord.File(
                    fp=io.BytesIO(content.encode("utf-8", errors="replace")),
                    filename=f"{skill_name}-SKILL.md",
                )
                await interaction.followup.send(embed=embed, file=file_obj, ephemeral=True)
            return

        try:
            await bot.worker.delete_skill(skill_name)
        except CodingWorkerError as exc:
            await interaction.followup.send(f"❌ {exc.message}", ephemeral=True)
            return

        await interaction.followup.send(f"🗑️ Copy. Removed skill `{skill_name}`.", ephemeral=True)
        await bot.log_vps(f"🗑️ Global skill `{skill_name}` removed from catalog.")

    @bot.tree.command(name="learn-repo", description="Import SKILL.md skills from a git URL or local repo.")
    @app_commands.describe(
        source="Git HTTPS/SSH URL or repo folder name in /workspace/projects",
        branch="Optional branch to clone",
    )
    async def learn_repo_command(
        interaction: discord.Interaction,
        source: str,
        branch: str | None = None,
    ) -> None:
        if not bot.is_owner(interaction.user.id):
            await interaction.response.send_message("Access denied. Unrecognized unit.", ephemeral=True)
            return

        await interaction.response.defer(thinking=True)
        try:
            report = await bot.worker.import_skills_repo(source.strip(), branch=branch.strip() if branch else None)
        except CodingWorkerError as exc:
            await interaction.followup.send(f"❌ Skill import failed: {exc.message}")
            await bot.log_vps(f"❌ Skill import fault from `{source}`: {exc.message}")
            return

        imported = report.get("imported") or []
        skipped = report.get("skipped") or []

        embed = discord.Embed(
            title=f"📚 Skill Import Report ({len(imported)} logged)",
            color=discord.Color.green() if imported else discord.Color.orange(),
        )
        embed.add_field(name="Source", value=f"`{report.get('source', source)}`", inline=False)

        if imported:
            imp_lines = [
                f"• `{item['name']}`" + (" *(updated)*" if item.get("overwritten") else "")
                for item in imported[:25]
            ]
            if len(imported) > 25:
                imp_lines.append(f"… and {len(imported) - 25} more.")
            embed.add_field(name="Imported", value="\n".join(imp_lines)[:1024], inline=False)
        else:
            embed.add_field(name="Imported", value="No valid `SKILL.md` files found.", inline=False)

        if skipped:
            skip_lines = [f"• `{item['path']}` ({item['reason']})" for item in skipped[:10]]
            if len(skipped) > 10:
                skip_lines.append(f"… and {len(skipped) - 10} more.")
            embed.add_field(name=f"Skipped ({len(skipped)})", value="\n".join(skip_lines)[:1024], inline=False)

        embed.set_footer(text="Stored globally—active for both agy CLI and #daily-chat.")
        await interaction.followup.send(embed=embed)
        await bot.log_vps(f"📚 Skill import complete — {len(imported)} logged from `{source}` ({len(skipped)} skipped).")

    @bot.tree.command(name="learn", description="Turn recent work or a note into a persistent global skill.")
    @app_commands.describe(
        note="What the bot should learn (or extra focus when learning from a thread/chat)",
        name="Optional lowercase-kebab-case skill name",
    )
    async def learn_command(
        interaction: discord.Interaction,
        note: str | None = None,
        name: str | None = None,
    ) -> None:
        if not bot.is_owner(interaction.user.id):
            await interaction.response.send_message("Access denied. Unrecognized unit.", ephemeral=True)
            return

        await interaction.response.defer(thinking=True)
        context_parts: list[str] = []
        channel = interaction.channel

        # 1) Inside a #coding-agent thread: gather recent thread messages + diff (if available)
        if isinstance(channel, discord.Thread) and channel.parent_id == bot.config.coding_agent_channel_id:
            try:
                thread_lines: list[str] = []
                async for msg in channel.history(limit=15, oldest_first=False):
                    if msg.content.strip():
                        author = "Bot" if msg.author.bot else "Owner"
                        thread_lines.append(f"{author}: {msg.content.strip()[:500]}")
                if thread_lines:
                    thread_lines.reverse()
                    context_parts.append("Thread conversation:\n" + "\n".join(thread_lines))
            except discord.HTTPException:
                pass

            try:
                diff_data = await bot.worker.get_diff(str(channel.id))
                diff_excerpt = str(diff_data.get("diff_text", ""))[:5000]
                if diff_excerpt.strip():
                    context_parts.append(
                        f"Repo: {diff_data.get('repo', 'unknown')}\nDiff excerpt:\n{diff_excerpt}"
                    )
            except CodingWorkerError:
                pass

        # 2) Inside #daily-chat: gather recent LLM history
        elif interaction.channel_id == bot.config.daily_chat_channel_id:
            history = bot.agent.get_history(interaction.channel_id)
            if history:
                hist_lines = [f"{m['role']}: {m['content'][:600]}" for m in history[-12:]]
                context_parts.append("Recent chat:\n" + "\n".join(hist_lines))

        clean_note = (note or "").strip()
        if not context_parts and not clean_note:
            await interaction.followup.send(
                "Provide a `note` describing what to learn, or run `/learn` inside `#daily-chat` or a coding thread."
            )
            return

        context_text = "\n\n".join(context_parts) if context_parts else clean_note
        try:
            synthesized = await bot.agent.synthesize_skill(
                context_text,
                requested_name=name.strip() if name else None,
                user_note=clean_note or None,
            )
            saved = await bot.worker.save_skill(
                synthesized["name"],
                synthesized["description"],
                synthesized["body"],
            )
        except ValueError as exc:
            await interaction.followup.send(f"❌ Could not create skill: {exc}")
            return
        except CodingWorkerError as exc:
            await interaction.followup.send(f"❌ Failed to save skill to worker: {exc.message}")
            return
        except Exception as exc:
            logger.exception("Error synthesizing skill")
            await interaction.followup.send(f"❌ Error while learning skill: {exc}")
            return

        action_label = "Updated" if saved.get("overwritten") else "Logged"
        embed = discord.Embed(
            title=f"🧠 Skill {action_label}: {saved['name']}",
            description=str(saved.get("description", ""))[:500],
            color=discord.Color.green(),
        )
        body_excerpt = synthesized["body"][:900]
        embed.add_field(name="Preview", value=f"```md\n{body_excerpt}\n```"[:1024], inline=False)
        embed.set_footer(text="Active globally for both agy CLI and #daily-chat (/skills to manage).")
        await interaction.followup.send(embed=embed)
        await bot.log_vps(f"🧠 Global skill `{saved['name']}` {action_label.lower()} via `/learn`.")


def main() -> None:
    config = BotConfig.from_env()
    bot = DailyAgentBot(config)
    bot.run(config.discord_token, log_handler=None)


if __name__ == "__main__":
    main()
