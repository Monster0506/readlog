from __future__ import annotations

import asyncio
import html
import logging
import os
import re
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import NamedTuple

import aiohttp
import discord

from ._duplicates import URL_START, UrlKey, line_links, note_text, strip_tracking, url_key

OWNER_ID = 738015097921732638
USER_AGENT = "Mozilla/5.0 (readlog capture bot)"
TITLE_FETCH_TIMEOUT = aiohttp.ClientTimeout(total=5)
TITLE_FETCH_READ_LIMIT = 2 * 1024 * 1024

REACTION_SUCCESS = "\u2705"
REACTION_TITLE_MISSING = "\u26a0\ufe0f"
REACTION_ERROR = "\u274c"
REACTION_HOME = "\U0001f3e0"

TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)

logger = logging.getLogger("readlog.bot")


@dataclass(frozen=True, slots=True)
class BotConfig:
    owner_id: int
    repo_dir: Path
    pages_dir: Path


class TitleResult(NamedTuple):
    title: str
    found: bool


@dataclass(slots=True)
class PendingLink:
    path: Path
    url: str
    notes: dict[str, None]

    @property
    def body(self) -> str:
        return "\n\n".join((self.url, *self.notes))


class Listing(Enum):
    HOME = False
    ALL_ONLY = True


def find_repo_root(start: Path) -> Path:
    result = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=start,
        capture_output=True,
        text=True,
        check=True,
    )
    return Path(result.stdout.strip())


def escape_toml_string(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ").strip()


async def fetch_title(session: aiohttp.ClientSession, url: str) -> TitleResult:
    try:
        async with session.get(url, timeout=TITLE_FETCH_TIMEOUT, max_redirects=5) as resp:
            raw = await resp.content.read(TITLE_FETCH_READ_LIMIT)
            text = raw.decode(resp.charset or "utf-8", errors="replace")
    except (aiohttp.ClientError, TimeoutError, LookupError) as exc:
        logger.warning("title fetch failed for %s: %s", url, exc)
        return TitleResult(url, False)

    match = TITLE_RE.search(text)
    title = html.unescape(match.group(1)).strip() if match else ""
    if not title:
        logger.warning("no <title> found for %s", url)
        return TitleResult(url, False)

    logger.info("title for %s: %r", url, title)
    return TitleResult(title, True)


def _run_git(repo_dir: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=repo_dir, capture_output=True, text=True)


def _describe(result: subprocess.CompletedProcess[str]) -> str:
    output = "\n".join(s.strip() for s in (result.stdout, result.stderr) if s.strip())
    return output or f"exit code {result.returncode}, no output"


def _push_with_rebase_retry(repo_dir: Path) -> bool:
    push = _run_git(repo_dir, "push")
    if push.returncode == 0:
        return True

    pull = _run_git(repo_dir, "pull", "--rebase")
    if pull.returncode != 0:
        logger.error("git pull --rebase failed: %s", _describe(pull))
        return False

    retry = _run_git(repo_dir, "push")
    if retry.returncode != 0:
        logger.error("git push failed after rebase: %s", _describe(retry))
        return False
    return True


def commit_and_push(repo_dir: Path, paths: list[Path], message: str) -> bool:
    names = tuple(str(path) for path in paths)
    added = _run_git(repo_dir, "add", "--", *names)
    if added.returncode != 0:
        logger.error("git add failed: %s", _describe(added))
        return False

    has_staged_changes = _run_git(repo_dir, "diff", "--cached", "--quiet", "--", *names).returncode != 0
    if has_staged_changes:
        commit = _run_git(repo_dir, "commit", "--only", "-m", message, "--", *names)
        if commit.returncode != 0:
            logger.error("git commit failed: %s", _describe(commit))
            return False
    else:
        logger.info("no staged changes for %r; pushing any pending local commits", message)

    return _push_with_rebase_retry(repo_dir)


def write_post(
    path: Path, *, title: str, epoch: int, url: str, message_id: int, jump_url: str, body: str, listing: Listing,
) -> None:
    frontmatter = (
        "+++\n"
        'type="link"\n'
        f"unlisted={str(listing.value).lower()}\n"
        f'title="{escape_toml_string(title)}"\n'
        f"date={epoch}\n"
        f'url="{escape_toml_string(url)}"\n'
        f'message_id="{message_id}"\n'
        f'jump_url="{escape_toml_string(jump_url)}"\n'
        "+++\n\n"
    )
    path.write_text(frontmatter + body + "\n", encoding="utf-8", newline="\n")


def posts_for(pages_dir: Path, message_id: int) -> list[Path]:
    single = pages_dir / f"{message_id}.md"
    if single.exists():
        return [single]
    return sorted(pages_dir.glob(f"{message_id}-*.md"))


def append_note(path: Path, note: str) -> None:
    content = path.read_text(encoding="utf-8").rstrip()
    path.write_text(f"{content}\n\n{note}\n", encoding="utf-8", newline="\n")


def publish_note(repo_dir: Path, paths: list[Path], note: str, *, message_id: int) -> bool:
    for path in paths:
        append_note(path, note)
        if is_managed(path):
            write_listing(path, Listing.HOME)
    return commit_and_push(repo_dir, paths, f"add note from message {message_id}")


def post_metadata(path: Path) -> dict[str, object]:
    try:
        opening, frontmatter, _ = path.read_text(encoding="utf-8").split("+++\n", 2)
        if opening:
            raise ValueError("missing opening frontmatter delimiter")
        return tomllib.loads(frontmatter)
    except (OSError, ValueError) as exc:
        logger.warning("%s: %s", path, exc)
        return {}


def post_body(path: Path) -> str:
    return path.read_text(encoding="utf-8").split("+++\n", 2)[-1]


def is_managed(path: Path) -> bool:
    metadata = post_metadata(path)
    return metadata.get("type") == "link" and "unlisted" in metadata


def write_listing(path: Path, listing: Listing) -> None:
    content = path.read_text(encoding="utf-8")
    opening, frontmatter, body = content.split("+++\n", 2)
    frontmatter = re.sub(
        r"(?m)^unlisted[ \t]*=[^\n]*$", f"unlisted={str(listing.value).lower()}", frontmatter, count=1
    )
    path.write_text(f"{opening}+++\n{frontmatter}+++\n{body}", encoding="utf-8", newline="\n")


def set_listing(paths: list[Path], reacted: Listing) -> list[Path]:
    changed = []
    for path in paths:
        if not is_managed(path):
            continue
        listing = Listing.HOME if note_text(post_body(path)) else reacted
        if post_metadata(path)["unlisted"] is listing.value:
            continue

        write_listing(path, listing)
        changed.append(path)
    return changed


def home_marker(paths: list[Path]) -> Listing:
    if any(post_metadata(path).get("unlisted") is False for path in paths):
        return Listing.HOME
    return Listing.ALL_ONLY


def listing_for(message: discord.Message) -> Listing:
    if any(reaction.count > int(reaction.me) for reaction in message.reactions):
        return Listing.HOME
    return Listing.ALL_ONLY


async def react(message: discord.Message, emoji: str, reason: str) -> None:
    logger.info("message %s: reacting %s (%s)", message.id, emoji, reason)
    try:
        await message.add_reaction(emoji)
    except discord.HTTPException as exc:
        logger.error("message %s: failed to add reaction %s: %s", message.id, emoji, exc)


def capture_links(pages_dir: Path, content: str, message_id: int) -> dict[UrlKey, PendingLink]:
    entries: list[tuple[str, UrlKey, list[str]]] = []
    current: list[str] | None = None
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line:
            current = None
            continue
        links = list(line_links(line))
        if links:
            current = [line]
            entries.extend((url, key, current) for url, key, _, _ in links)
        elif current is not None:
            current.append(line)

    candidates: dict[UrlKey, PendingLink] = {}
    for i, (url, key, lines) in enumerate(entries):
        note = note_text("\n".join(lines))
        if (pending := candidates.get(key)) is None:
            suffix = f"-{i}" if len(entries) > 1 else ""
            pending = candidates[key] = PendingLink(pages_dir / f"{message_id}{suffix}.md", strip_tracking(url), {})
        if note:
            pending.notes[note] = None
    return candidates


def find_saved_links(pages_dir: Path, candidates: dict[UrlKey, PendingLink]) -> dict[UrlKey, Path]:
    matches: dict[UrlKey, tuple[int | float, Path]] = {}
    for path in pages_dir.glob("*.md"):
        fields = post_metadata(path)
        url = fields.get("url")
        if fields.get("type", "link") != "link" or not isinstance(url, str):
            continue
        key = url_key(url)
        if key is None or key not in candidates:
            continue
        date = fields.get("date")
        if isinstance(date, str):
            try:
                date = datetime.fromisoformat(date)
            except ValueError:
                date = None
        if isinstance(date, datetime):
            date = date.replace(tzinfo=date.tzinfo or timezone.utc).timestamp()
        match = (date if isinstance(date, (int, float)) else float("inf"), path)
        if key not in matches or match < matches[key]:
            matches[key] = match
    return {key: match[1] for key, match in matches.items()}


def record_duplicate(path: Path, sent_at: str, notes: dict[str, None]) -> None:
    opening, frontmatter, body = path.read_text(encoding="utf-8").split("+++\n", 2)
    fields = tomllib.loads(frontmatter)
    previous = str(fields.get("duplicate_sent_at", ""))
    if sent_at in previous.split(","):
        return
    timestamps = f"{previous},{sent_at}" if previous else sent_at
    line = f'duplicate_sent_at="{timestamps}"'
    if "duplicate_sent_at" in fields:
        frontmatter = re.sub(r"(?m)^duplicate_sent_at[ \t]*=[^\n]*$", line, frontmatter, count=1)
    else:
        frontmatter += line + "\n"
    if notes:
        body = "\n\n".join((body.rstrip(), *notes)) + "\n"
        if "unlisted" in fields:
            frontmatter = re.sub(r"(?m)^unlisted[ \t]*=[^\n]*$", "unlisted=false", frontmatter, count=1)
    path.write_text(f"{opening}+++\n{frontmatter}+++\n{body}", encoding="utf-8", newline="\n")


def publish_links(
    repo_dir: Path, entries: list[tuple[PendingLink, TitleResult]], duplicates: dict[Path, PendingLink],
    replayed: list[Path], *, epoch: int, sent_at: str, message_id: int, jump_url: str, listing: Listing,
) -> bool:
    for link, title in entries:
        write_post(
            link.path, title=title.title, epoch=epoch, url=link.url, message_id=message_id,
            jump_url=jump_url, body=link.body, listing=Listing.HOME if link.notes else listing,
        )
    for path, link in duplicates.items():
        record_duplicate(path, sent_at, link.notes)
    paths = [*(link.path for link, _ in entries), *duplicates, *replayed]
    return commit_and_push(repo_dir, paths, f"Capture links from message {message_id}")


class ReadlogClient(discord.Client):
    def __init__(self, *, config: BotConfig, intents: discord.Intents) -> None:
        super().__init__(intents=intents)
        self.config = config
        self._publish_lock = asyncio.Lock()

    async def on_ready(self) -> None:
        logger.info("logged in as %s (%s)", self.user, getattr(self.user, "id", "?"))
        await self._sync_listings()

    async def on_message(self, message: discord.Message) -> None:
        if message.author.id != self.config.owner_id:
            return
        if not isinstance(message.channel, discord.DMChannel):
            return

        logger.info("incoming DM %s from %s: %r", message.id, message.author, message.content)

        if await self._handle_reply(message):
            return

        candidates = capture_links(self.config.pages_dir, message.content, message.id)
        if not candidates:
            if URL_START.search(message.content):
                await react(message, REACTION_TITLE_MISSING, "no valid HTTP or HTTPS link found")
            return

        try:
            await self._capture(message, candidates)
        except (OSError, ValueError, discord.HTTPException) as exc:
            logger.error("message %s: capture failed: %s", message.id, exc)
            await react(message, REACTION_ERROR, "publish failed")

    async def _capture(self, message: discord.Message, candidates: dict[UrlKey, PendingLink]) -> None:
        pending: list[PendingLink] = []
        duplicates: dict[Path, PendingLink] = {}
        replayed: list[Path] = []
        titles: list[TitleResult] = []
        listing = Listing.ALL_ONLY
        async with self._publish_lock:
            saved = await asyncio.to_thread(find_saved_links, self.config.pages_dir, candidates)
            for key, link in candidates.items():
                if link.path.exists():
                    replayed.append(link.path)
                elif (path := saved.get(key)) is not None:
                    duplicates[path] = link
                else:
                    pending.append(link)
            if pending:
                current = await message.channel.fetch_message(message.id)
                listing = listing_for(current)
                self.config.pages_dir.mkdir(parents=True, exist_ok=True)
                async with aiohttp.ClientSession(headers={"User-Agent": USER_AGENT}) as session:
                    titles = await asyncio.gather(*(fetch_title(session, link.url) for link in pending))
            published = await asyncio.to_thread(
                publish_links, self.config.repo_dir, list(zip(pending, titles)), duplicates, replayed,
                epoch=int(message.created_at.timestamp()), sent_at=message.created_at.isoformat(timespec="milliseconds"),
                message_id=message.id, jump_url=message.jump_url, listing=listing,
            )

        if not published:
            await react(message, REACTION_ERROR, "publish failed")
            return
        await react(
            message, REACTION_TITLE_MISSING if any(not title.found for title in titles) else REACTION_SUCCESS,
            "capture saved",
        )
        if pending and (listing is Listing.HOME or any(link.notes for link in pending)):
            await react(message, REACTION_HOME, "listed on home")

    async def _handle_reply(self, message: discord.Message) -> bool:
        ref = message.reference
        if ref is None or ref.type is not discord.MessageReferenceType.reply or ref.message_id is None:
            return False

        async with self._publish_lock:
            paths = posts_for(self.config.pages_dir, ref.message_id)
            if not paths:
                return False

            note = message.content.strip()
            if not note:
                logger.info("message %s: empty reply to %s, ignoring", message.id, ref.message_id)
                return True

            managed = any(is_managed(path) for path in paths)
            published = await asyncio.to_thread(
                publish_note, self.config.repo_dir, paths, note, message_id=message.id
            )

        if not published:
            await react(message, REACTION_ERROR, "note publish failed")
            return True

        logger.info("message %s: added note to %d post(s) of %s", message.id, len(paths), ref.message_id)
        await react(message, REACTION_SUCCESS, "note added")
        if not managed:
            return True

        try:
            original = await message.channel.fetch_message(ref.message_id)
        except discord.HTTPException as exc:
            logger.error("message %s: failed to read original %s: %s", message.id, ref.message_id, exc)
            return True

        await self._set_marker(original, Listing.HOME)
        return True

    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent) -> None:
        if payload.user_id == self.config.owner_id:
            await self._reaction_listing(payload.channel_id, payload.message_id)

    async def on_raw_reaction_remove(self, payload: discord.RawReactionActionEvent) -> None:
        if payload.user_id == self.config.owner_id:
            await self._reaction_listing(payload.channel_id, payload.message_id)

    async def on_raw_reaction_clear(self, payload: discord.RawReactionClearEvent) -> None:
        await self._reaction_listing(payload.channel_id, payload.message_id)

    async def on_raw_reaction_clear_emoji(self, payload: discord.RawReactionClearEmojiEvent) -> None:
        await self._reaction_listing(payload.channel_id, payload.message_id)

    async def _reaction_listing(self, channel_id: int, message_id: int) -> None:
        async with self._publish_lock:
            paths = posts_for(self.config.pages_dir, message_id)
            if not any(is_managed(path) for path in paths):
                return
            try:
                owner = await self.fetch_user(self.config.owner_id)
                channel = await owner.create_dm()
                if channel.id != channel_id:
                    return
                message = await channel.fetch_message(message_id)
                if message.author.id != self.config.owner_id:
                    return

                reacted = listing_for(message)
                changed = await asyncio.to_thread(set_listing, paths, reacted)
                if changed:
                    published = await asyncio.to_thread(
                        commit_and_push, self.config.repo_dir, changed,
                        f"Update listing for message {message_id}",
                    )
                    if not published:
                        logger.error("message %s: listing publish failed", message_id)
                        return
                    logger.info("message %s: listing updated (reactions: %s)", message_id, reacted.name)

                await self._set_marker(message, home_marker(paths))
            except discord.HTTPException as exc:
                logger.error("message %s: failed to sync reactions: %s", message_id, exc)

    async def _set_marker(self, message: discord.Message, listing: Listing) -> None:
        marked = any(reaction.me and str(reaction.emoji) == REACTION_HOME for reaction in message.reactions)
        home = listing is Listing.HOME
        if marked == home:
            return

        try:
            if home:
                await message.add_reaction(REACTION_HOME)
            elif (user := self.user) is not None:
                await message.remove_reaction(REACTION_HOME, user)
        except discord.HTTPException as exc:
            logger.error("message %s: failed to update home marker: %s", message.id, exc)

    async def _sync_listings(self) -> None:
        async with self._publish_lock:
            managed: dict[int, list[Path]] = {}
            for path in self.config.pages_dir.glob("*.md"):
                if not await asyncio.to_thread(is_managed, path):
                    continue
                fields = await asyncio.to_thread(post_metadata, path)
                message_id = str(fields.get("message_id", ""))
                if not message_id.isascii() or not message_id.isdecimal():
                    logger.warning("%s: invalid Discord message ID", path)
                    continue
                managed.setdefault(int(message_id), []).append(path)
            if not managed:
                return

            changed = []
            synced: list[tuple[discord.Message, list[Path]]] = []
            try:
                owner = await self.fetch_user(self.config.owner_id)
                channel = await owner.create_dm()
                async for message in channel.history(
                    limit=None, after=discord.Object(id=min(managed) - 1), oldest_first=True
                ):
                    if message.author.id != self.config.owner_id or message.id not in managed:
                        continue
                    paths = managed[message.id]
                    changed.extend(await asyncio.to_thread(set_listing, paths, listing_for(message)))
                    synced.append((message, paths))
            except discord.HTTPException as exc:
                logger.error("failed to sync reaction history: %s", exc)

            if changed:
                published = await asyncio.to_thread(
                    commit_and_push, self.config.repo_dir, changed, "Sync article listings from reactions"
                )
                if not published:
                    logger.error("reaction history publish failed")
                    return

            for message, paths in synced:
                await self._set_marker(message, await asyncio.to_thread(home_marker, paths))


def main() -> None:
    token = os.environ.get("DISCORD_BOT_TOKEN")
    if not token:
        logger.error("Set DISCORD_BOT_TOKEN.")
        sys.exit(1)

    repo_dir = find_repo_root(Path(__file__).resolve().parent)
    config = BotConfig(owner_id=OWNER_ID, repo_dir=repo_dir, pages_dir=repo_dir / "_pages")

    intents = discord.Intents.default()
    intents.message_content = True
    intents.dm_reactions = True

    client = ReadlogClient(config=config, intents=intents)
    client.run(token, log_level=logging.INFO, root_logger=True)
