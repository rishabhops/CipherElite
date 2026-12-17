# =============================================================================
#  CipherElite Digital Scrubber
#  Author: CipherElite Dev (@rishabhops)
# =============================================================================

import asyncio
import logging
import time
from dataclasses import dataclass

from telethon import events, types
from telethon.errors import (
    ChatAdminRequiredError,
    FloodWaitError,
    MessageDeleteForbiddenError,
    RPCError,
)
from telethon.utils import get_display_name

from utils.utils import CipherElite
from plugins.bot import add_handler
from utils.decorators import rishabh

VERSION = "2.0.0"
CATEGORY = "utilities"

BATCH_SIZE = 100
BATCH_DELAY = 1.5
SCAN_DELAY = 1.0
PROGRESS_INTERVAL = 5.0
CONFIRM_TTL = 300
MAX_FLOOD_WAIT = 120
MAX_FLOOD_RETRIES = 3

log = logging.getLogger(__name__)


@dataclass
class ScrubPlan:
    target_id: int
    target_name: str
    ids: list
    skipped: int
    expires_at: float


@dataclass
class ScrubStats:
    accepted: int = 0
    absent: int = 0
    visible: int = 0
    forbidden: int = 0
    uncertain: int = 0


class ScrubCancelled(Exception):
    pass


# Keys include account ID so multiple sessions do not share state.
_pending = {}
_active = {}


def init(client_instance):
    commands = [
        ".scrub - Preview your messages in the current chat",
        ".scrub <@username or user ID> - Preview another user's messages (Admin)",
        ".scrub (reply) - Preview the replied user's messages (Admin)",
        ".scrub --dry-run - Preview only; no deletion",
        ".scrub --confirm - Confirm the latest preview in this chat",
        ".scrub --cancel - Cancel a pending or active scrub",
    ]
    description = (
        "🧹 **Digital Scrubber v2.0.0**\n"
        "Preview and remove messages from the current chat.\n"
        "• Confirmation required before deletion.\n"
        "• Admin permission and sender validation.\n"
        "• Bounded FloodWait handling and deletion verification.\n"
        "• Cancellable operations and persistent summaries."
    )
    add_handler("scrubber", commands, description)


def _check_cancel(stop):
    if stop.is_set():
        raise ScrubCancelled()


async def _pause(seconds, stop):
    _check_cancel(stop)
    try:
        await asyncio.wait_for(stop.wait(), timeout=seconds)
    except asyncio.TimeoutError:
        return
    raise ScrubCancelled()


async def _retry(stop, method, *args, **kwargs):
    """Retry only explicit Telegram FloodWait errors, respecting the wait."""
    for attempt in range(MAX_FLOOD_RETRIES + 1):
        _check_cancel(stop)
        try:
            return await method(*args, **kwargs)
        except FloodWaitError as exc:
            if attempt >= MAX_FLOOD_RETRIES or exc.seconds > MAX_FLOOD_WAIT:
                raise
            await _pause(max(1, exc.seconds + 1), stop)


async def _edit(status, text):
    """A missing status or failed edit must not interrupt deletion."""
    if status is None:
        return False
    try:
        await status.edit(text, parse_mode=None)
        return True
    except Exception:
        log.debug("Scrubber status update failed", exc_info=True)
        return False


async def _report(event, status, text):
    if not await _edit(status, text):
        try:
            await event.respond(text, parse_mode=None)
        except Exception:
            log.warning("Scrubber could not send its summary: %s", text)


async def _require_permission(event, peer, me_id, target_id, stop):
    if target_id == me_id:
        return
    # Deliberately require group moderation rights for other users.
    if not event.is_group:
        raise PermissionError("Scrubbing another user is restricted to groups.")
    permissions = await _retry(
        stop, event.client.get_permissions, peer, me_id
    )
    if not (permissions.is_creator or (
        permissions.is_admin and permissions.delete_messages
    )):
        raise PermissionError("Admin rights with Delete Messages are required.")


async def _resolve_target(event, me, arg, stop):
    if arg.lower() == "me":
        return me
    if arg:
        entity = int(arg) if arg.isdecimal() else arg
        try:
            target = await _retry(stop, event.client.get_entity, entity)
        except (ValueError, TypeError) as exc:
            raise ValueError("User not found. Use a valid username, ID or reply.") from exc
    elif event.is_reply:
        reply = await _retry(stop, event.get_reply_message)
        if reply is None or reply.chat_id != event.chat_id:
            raise ValueError("The replied message is unavailable in this chat.")
        target = await _retry(stop, reply.get_sender)
    else:
        target = me

    if not isinstance(target, types.User):
        raise ValueError("Select a Telegram user, not a channel or anonymous sender.")
    return target


async def _scan(event, peer, target, status, stop):
    """Snapshot only messages older than the preview command."""
    ids = []
    seen = set()
    skipped = 0
    cursor = event.id
    protected = {event.id, status.id}
    last_update = time.monotonic()
    retries = 0

    while True:
        _check_cancel(stop)
        try:
            options = dict(limit=None, offset_id=cursor, wait_time=SCAN_DELAY)
            # Telegram does not reliably filter sender on private-chat search.
            # Scan private history and validate the sender locally instead.
            if not event.is_private:
                options["from_user"] = target
            async for msg in event.client.iter_messages(peer, **options):
                _check_cancel(stop)
                if msg.id >= cursor:
                    continue
                cursor = msg.id
                if msg.chat_id != event.chat_id or msg.sender_id != target.id:
                    continue
                if msg.id in protected or msg.id in seen:
                    continue
                seen.add(msg.id)
                if not isinstance(msg, types.Message):
                    skipped += 1
                    continue
                ids.append(msg.id)
                if time.monotonic() - last_update >= PROGRESS_INTERVAL:
                    await _edit(status, f"🔍 Scanning…\nMatched: {len(ids):,}\nNothing deleted yet.")
                    last_update = time.monotonic()
            return ids, skipped
        except FloodWaitError as exc:
            if retries >= MAX_FLOOD_RETRIES or exc.seconds > MAX_FLOOD_WAIT:
                raise
            retries += 1
            # Resume from the last yielded message, not from the beginning.
            await _pause(max(1, exc.seconds + 1), stop)


async def _delete_batch(client, peer, chat_id, ids, stats, stop):
    """Delete only a verified snapshot; isolate forbidden messages."""
    _check_cancel(stop)
    try:
        await _retry(stop, client.delete_messages, peer, ids, revoke=True)
    except MessageDeleteForbiddenError:
        await _pause(BATCH_DELAY, stop)
        if len(ids) == 1:
            stats.forbidden += 1
            return
        middle = len(ids) // 2
        await _delete_batch(client, peer, chat_id, ids[:middle], stats, stop)
        await _delete_batch(client, peer, chat_id, ids[middle:], stats, stop)
        return
    except (FloodWaitError, ChatAdminRequiredError, ScrubCancelled):
        raise
    except Exception:
        # A transport failure can occur after the server processed the request.
        stats.uncertain += len(ids)
        raise

    stats.accepted += len(ids)
    await _pause(BATCH_DELAY, stop)

    # A successful RPC does not establish the number actually removed.
    # Verify which IDs are no longer returned by Telegram.
    result = await _retry(stop, client.get_messages, peer, ids=ids)
    if len(result) != len(ids):
        raise RuntimeError("Unexpected deletion verification response length.")
    for expected_id, msg in zip(ids, result):
        if msg is None or isinstance(msg, types.MessageEmpty):
            stats.absent += 1
        elif msg.id == expected_id and msg.chat_id == chat_id:
            stats.visible += 1
        else:
            # An unexpected peer/ID is intentionally left unverified.
            log.warning("Unexpected verification result for message %s", expected_id)


def _summary(title, plan, stats, detail=None):
    total = len(plan.ids)
    unverified = max(0, stats.accepted - stats.absent - stats.visible)
    remaining = max(0, total - stats.accepted - stats.forbidden - stats.uncertain)
    text = (
        f"{title}\n\n"
        f"👤 Target: {plan.target_name}\n"
        f"📋 Previewed: {total:,}\n"
        f"📨 API accepted: {stats.accepted:,}\n"
        f"✅ Verified no longer visible: {stats.absent:,}\n"
        f"👁 Still visible: {stats.visible:,}\n"
        f"⚠️ Accepted but unverified: {unverified:,}\n"
        f"⛔ Forbidden: {stats.forbidden:,}\n"
        f"❔ Uncertain request outcome: {stats.uncertain:,}\n"
        f"⏸ Not processed: {remaining:,}\n"
        f"🛡 Service messages skipped: {plan.skipped:,}"
    )
    return f"{text}\n\n{detail}" if detail else text


@CipherElite.on(events.NewMessage(
    pattern=r"^\.scrub(?:[ \t]+([^\r\n]*))?$", outgoing=True
))
@rishabh
async def scrub_messages(event):
    raw = (event.pattern_match.group(1) or "").strip()
    tokens = raw.split()
    mode = "preview"
    args = []
    for token in tokens:
        if token in ("--confirm", "--cancel"):
            if mode != "preview" or len(tokens) != 1:
                return await event.reply("Use --confirm or --cancel by itself.", parse_mode=None)
            mode = token[2:]
        elif token in ("--dry-run", "--preview"):
            continue
        elif token.startswith("--"):
            return await event.reply("Unknown scrub option.", parse_mode=None)
        else:
            args.append(token)
    if len(args) > 1:
        return await event.reply("Use one username or user ID, or reply to a message.", parse_mode=None)

    if event.chat_id is None or not (event.is_group or event.is_private):
        return await event.reply("Scrubber supports private chats and groups only.", parse_mode=None)

    try:
        me = await event.client.get_me()
    except RPCError as exc:
        return await event.reply(f"Unable to identify your account: {type(exc).__name__}", parse_mode=None)
    if me is None:
        return await event.reply("Unable to identify your account.", parse_mode=None)

    key = (me.id, event.chat_id)
    now = time.monotonic()
    for stale_key, stale_plan in list(_pending.items()):
        if stale_plan.expires_at <= now:
            _pending.pop(stale_key, None)

    if mode == "cancel":
        old = _pending.pop(key, None)
        active = _active.get(key)
        if active is not None:
            active.set()
            return await event.reply("🛑 Cancellation requested. Completed deletions cannot be undone.", parse_mode=None)
        return await event.reply("🛑 Preview cancelled." if old else "No scrub to cancel.", parse_mode=None)

    if key in _active:
        return await event.reply("A scrub is already running in this chat. Use .scrub --cancel to stop it.", parse_mode=None)

    # No await between checking and registering: atomic on the event loop.
    stop = asyncio.Event()
    _active[key] = stop
    status = None
    plan = None
    stats = ScrubStats()
    try:
        peer = await _retry(stop, event.get_input_chat)
        if peer is None:
            raise ValueError("Could not resolve the current chat.")

        if mode == "preview":
            _pending.pop(key, None)
            target = await _resolve_target(event, me, args[0] if args else "", stop)
            await _require_permission(event, peer, me.id, target.id, stop)
            name = get_display_name(target) or str(target.id)
            status = await _retry(stop, event.reply, f"🔍 Scanning messages from {name}…\nNothing deleted yet.", parse_mode=None)
            ids, skipped = await _scan(event, peer, target, status, stop)
            _check_cancel(stop)
            if not ids:
                await _report(event, status, f"No matching messages found.\nService messages skipped: {skipped:,}")
                return
            _pending[key] = ScrubPlan(target.id, name, ids, skipped, time.monotonic() + CONFIRM_TTL)
            await _report(event, status, (
                f"🧹 Scrub preview\n\n👤 Target: {name} ({target.id})\n"
                f"📋 Messages: {len(ids):,}\n🛡 Service messages skipped: {skipped:,}\n\n"
                "Nothing deleted yet. Deletion is permanent.\n"
                "Confirm in this chat within 5 minutes: .scrub --confirm\n"
                "Cancel: .scrub --cancel"
            ))
            return

        # Consume the preview once; never silently rescan a new target.
        plan = _pending.pop(key, None)
        if plan is None or plan.expires_at <= time.monotonic():
            plan = None
            return await event.reply("No valid preview. Run .scrub first.", parse_mode=None)
        await _require_permission(event, peer, me.id, plan.target_id, stop)
        status = await _retry(stop, event.reply, f"🧹 Scrubbing {plan.target_name}…\n0 / {len(plan.ids):,}", parse_mode=None)
        protected = {event.id, status.id}
        if protected.intersection(plan.ids):
            raise RuntimeError("Preview contains protected message IDs; deletion stopped.")
        last_update = time.monotonic()
        for start in range(0, len(plan.ids), BATCH_SIZE):
            _check_cancel(stop)
            batch = plan.ids[start:start + BATCH_SIZE]
            await _delete_batch(event.client, peer, event.chat_id, batch, stats, stop)
            if time.monotonic() - last_update >= PROGRESS_INTERVAL:
                await _edit(status, (
                    f"🧹 Scrubbing {plan.target_name}…\n"
                    f"API accepted: {stats.accepted:,} / {len(plan.ids):,}\n"
                    f"Verified absent: {stats.absent:,}\n"
                    f"Forbidden: {stats.forbidden:,}\n"
                    "Cancel: .scrub --cancel"
                ))
                last_update = time.monotonic()
        title = "✅ Scrub finished" if stats.absent == len(plan.ids) else "⚠️ Scrub finished with exceptions"
        await _report(event, status, _summary(title, plan, stats))

    except ScrubCancelled:
        _pending.pop(key, None)
        text = _summary("🛑 Scrub cancelled", plan, stats) if plan else "🛑 Scan cancelled. Nothing deleted."
        await _report(event, status, text)
    except FloodWaitError as exc:
        detail = f"Telegram requires a wait of {exc.seconds}s. Start a fresh preview later."
        await _report(event, status, _summary("⏳ Rate limited", plan, stats, detail) if plan else f"⏳ {detail}")
    except (ChatAdminRequiredError, PermissionError) as exc:
        detail = str(exc) if isinstance(exc, PermissionError) else "Telegram denied the required admin permission."
        await _report(event, status, _summary("⛔ Permission denied", plan, stats, detail) if plan else f"⛔ {detail}")
    except Exception as exc:
        log.exception("CipherElite scrub failed in chat %s", event.chat_id)
        detail = str(exc) if isinstance(exc, ValueError) else f"{type(exc).__name__}. See application logs."
        await _report(event, status, _summary("❌ Scrub stopped", plan, stats, detail) if plan else f"❌ {detail}")
    finally:
        _active.pop(key, None)
