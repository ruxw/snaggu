"""Middleman's Telethon userbot manager: supports multiple sessions/accounts,
owner account promotion, optional alternative GC accounts with custom tags,
folder management, and deal group lifecycle.
"""
import asyncio
import logging
from dataclasses import dataclass
from typing import Dict, List, Optional

from telethon import TelegramClient, events, functions, types, utils
from telethon.errors import FloodWaitError, RPCError, SessionPasswordNeededError
from telethon.sessions import StringSession

import config
import database as db
import settings
import texts
from utils import utcnow

log = logging.getLogger(__name__)

# Backward-compatible active client & user ID pointers
client: Optional[TelegramClient] = None
mm_user_id: Optional[int] = None
active_session_id: str = "env_default"

# Multi-session pool
_clients: Dict[str, TelegramClient] = {}
_client_meta: Dict[str, dict] = {}
_pending_logins: Dict[int, dict] = {}
_bot_username: Optional[str] = None
_folder_lock = asyncio.Lock()

BOT_RIGHTS = types.ChatAdminRights(
    change_info=True, delete_messages=True, ban_users=True,
    invite_users=True, pin_messages=True, manage_call=True, other=True,
)
OWNER_RIGHTS = types.ChatAdminRights(
    change_info=True, delete_messages=True, ban_users=True,
    invite_users=True, pin_messages=True, manage_call=True, add_admins=True, other=True,
)


@dataclass
class GroupInfo:
    chat_id: int       # Bot-API style id (-100...)
    invite_link: str
    session_id: str = "env_default"
    creator_user_id: Optional[int] = None


def _is_limit_error(exc: Exception) -> bool:
    """Return True if the Telethon error indicates a group creation limit or flood wait."""
    if isinstance(exc, FloodWaitError):
        return True
    name = type(exc).__name__.upper()
    msg = str(exc).upper()
    return any(
        tok in name or tok in msg
        for tok in ("CHANNELS_TOO_MUCH", "CHANNELSTOOMUCH", "TOO_MANY", "FLOOD_WAIT", "USER_CHANNELS_TOO_MUCH")
    )


def _get_client(session_id: Optional[str] = None) -> Optional[TelegramClient]:
    """Return the requested connected client, falling back to the active client."""
    if session_id and session_id in _clients:
        c = _clients[session_id]
        if c and c.is_connected():
            return c
    if client and client.is_connected():
        return client
    for c in _clients.values():
        if c and c.is_connected():
            return c
    return client


def is_session_user(user_id: int) -> bool:
    """Return True if user_id belongs to any configured or connected userbot session."""
    if not user_id:
        return False
    if mm_user_id and user_id == mm_user_id:
        return True
    for meta in _client_meta.values():
        if meta.get("user_id") == user_id:
            return True
    for s in settings.get_userbot_sessions():
        if s.get("user_id") == user_id:
            return True
    return False


async def _connect_session(sid: str, session_string: str, is_env: bool = False, label: str = None) -> dict:
    """Connect a Telethon StringSession and register it in the pool."""
    c = TelegramClient(StringSession(session_string), config.API_ID, config.API_HASH)
    await asyncio.wait_for(c.connect(), timeout=25)
    if not await c.is_user_authorized():
        await c.disconnect()
        raise RuntimeError(f"Session '{sid}' is invalid or expired.")
    me = await c.get_me()
    meta = {
        "id": sid,
        "label": label or (f"@{me.username}" if me.username else (me.first_name or sid)),
        "user_id": me.id,
        "username": me.username or "",
        "first_name": me.first_name or "",
        "is_env": is_env,
        "connected": True,
        "error": None,
    }
    _clients[sid] = c
    _client_meta[sid] = meta
    if _bot_username:
        _attach_listeners(c, _bot_username)
    return meta


async def start():
    global client, mm_user_id, active_session_id
    # 1. Always connect the primary .env session
    try:
        env_meta = await _connect_session("env_default", config.SESSION_STRING, is_env=True, label="Primary (.env)")
        if (env_meta["username"] or "").lower() != config.MM_USERNAME.lower():
            log.warning("Session account is @%s but MM_USERNAME is @%s", env_meta["username"], config.MM_USERNAME)
        log.info("Primary userbot connected as @%s (%s)", env_meta["username"], env_meta["user_id"])
    except Exception as e:
        log.error("Primary .env session failed to connect: %s", e)
        _client_meta["env_default"] = {
            "id": "env_default",
            "label": "Primary (.env)",
            "user_id": config.MM_USER_ID or None,
            "username": config.MM_USERNAME,
            "first_name": "",
            "is_env": True,
            "connected": False,
            "error": str(e),
        }

    # 2. Connect any additional saved sessions from MongoDB settings
    for s in settings.get_userbot_sessions():
        sid = s["id"]
        try:
            meta = await _connect_session(sid, s["session_string"], is_env=False, label=s.get("label"))
            log.info("Additional userbot '%s' connected as @%s (%s)", sid, meta["username"], meta["user_id"])
        except Exception as e:
            log.warning("Saved session '%s' could not connect: %s", sid, e)
            _client_meta[sid] = {
                "id": sid,
                "label": s.get("label") or sid,
                "user_id": s.get("user_id"),
                "username": s.get("username", ""),
                "first_name": s.get("first_name", ""),
                "is_env": False,
                "connected": False,
                "error": str(e),
            }

    # 3. Activate the configured active_session_id (or fall back to any connected session)
    desired_sid = settings.get("active_session_id", "env_default")
    if desired_sid in _clients and _clients[desired_sid].is_connected():
        active_session_id = desired_sid
    elif "env_default" in _clients and _clients["env_default"].is_connected():
        active_session_id = "env_default"
    elif _clients:
        active_session_id = next(iter(_clients.keys()))
    else:
        raise RuntimeError("No valid userbot session could be connected. Check SESSION_STRING.")

    client = _clients[active_session_id]
    mm_user_id = _client_meta[active_session_id]["user_id"]
    log.info("Active GC creator session: %s (@%s)", active_session_id, _client_meta[active_session_id]["username"])


async def stop():
    for admin_id in list(_pending_logins.keys()):
        await cancel_phone_login(admin_id)
    for sid, c in list(_clients.items()):
        try:
            await c.disconnect()
        except Exception:
            log.debug("Error disconnecting session %s", sid)
    _clients.clear()


async def add_session_from_string(session_str: str, label: str = None) -> dict:
    """Validate, connect, and persist a new Telethon StringSession."""
    cleaned = (session_str or "").strip()
    if not cleaned:
        raise ValueError("Session string cannot be empty.")

    try:
        sess_obj = StringSession(cleaned)
    except Exception:
        raise ValueError("Invalid StringSession format.")

    temp = TelegramClient(sess_obj, config.API_ID, config.API_HASH)
    await asyncio.wait_for(temp.connect(), timeout=25)
    try:
        if not await temp.is_user_authorized():
            raise ValueError("Session string is invalid or expired.")
        me = await temp.get_me()
    except Exception:
        await temp.disconnect()
        raise

    env_uid = (_client_meta.get("env_default") or {}).get("user_id")
    if env_uid and me.id == env_uid:
        await temp.disconnect()
        raise ValueError(f"@{me.username or me.id} is already connected as the Primary (.env) session.")

    sid = f"sess_{me.id}"
    # Disconnect old client for same user if replacing
    if sid in _clients:
        try:
            await _clients[sid].disconnect()
        except Exception:
            pass

    meta = {
        "id": sid,
        "label": label or (f"@{me.username}" if me.username else (me.first_name or sid)),
        "user_id": me.id,
        "username": me.username or "",
        "first_name": me.first_name or "",
        "is_env": False,
        "connected": True,
        "error": None,
    }
    _clients[sid] = temp
    _client_meta[sid] = meta
    if _bot_username:
        _attach_listeners(temp, _bot_username)

    await settings.save_userbot_session({
        "id": sid,
        "label": meta["label"],
        "session_string": cleaned,
        "user_id": me.id,
        "username": me.username or "",
        "first_name": me.first_name or "",
    })
    return meta


async def start_phone_login(admin_id: int, phone: str) -> dict:
    """Begin an interactive Telethon phone + OTP login flow for an admin."""
    await cancel_phone_login(admin_id)
    cleaned_phone = (phone or "").strip()
    if not cleaned_phone:
        raise ValueError("Phone number cannot be empty.")

    temp = TelegramClient(StringSession(), config.API_ID, config.API_HASH)
    await asyncio.wait_for(temp.connect(), timeout=25)
    try:
        sent = await temp.send_code_request(cleaned_phone)
        _pending_logins[admin_id] = {
            "client": temp,
            "phone": cleaned_phone,
            "phone_code_hash": sent.phone_code_hash,
        }
        return {"status": "code_sent", "phone": cleaned_phone}
    except Exception:
        await temp.disconnect()
        raise


async def complete_phone_login(admin_id: int, code: str = None, password: str = None) -> dict:
    """Finish phone + OTP (and optional 2FA password) login and save the session."""
    pending = _pending_logins.get(admin_id)
    if not pending:
        raise ValueError("No pending phone login found. Please start again.")

    temp: TelegramClient = pending["client"]
    try:
        if password is not None:
            await temp.sign_in(password=password)
        else:
            cleaned_code = "".join(ch for ch in (code or "") if ch.isdigit())
            if not cleaned_code:
                raise ValueError("Please enter the numeric OTP code.")
            try:
                await temp.sign_in(
                    phone=pending["phone"],
                    code=cleaned_code,
                    phone_code_hash=pending["phone_code_hash"],
                )
            except SessionPasswordNeededError:
                return {"status": "2fa_required"}

        session_str = temp.session.save()
        await temp.disconnect()
        _pending_logins.pop(admin_id, None)
        meta = await add_session_from_string(session_str)
        return {"status": "ok", "account": meta}
    except Exception:
        raise


async def cancel_phone_login(admin_id: int):
    pending = _pending_logins.pop(admin_id, None)
    if pending and pending.get("client"):
        try:
            await pending["client"].disconnect()
        except Exception:
            pass


async def switch_active_session(session_id: str) -> dict:
    """Switch the active GC creator session at runtime."""
    global client, mm_user_id, active_session_id
    if session_id not in _clients:
        # Try reconnecting if it's a saved session
        saved = next((s for s in settings.get_userbot_sessions() if s["id"] == session_id), None)
        if saved:
            await _connect_session(session_id, saved["session_string"], is_env=False, label=saved.get("label"))
        elif session_id == "env_default":
            await _connect_session("env_default", config.SESSION_STRING, is_env=True, label="Primary (.env)")
        else:
            raise ValueError(f"Session '{session_id}' not found.")

    c = _clients[session_id]
    if not c.is_connected():
        await asyncio.wait_for(c.connect(), timeout=25)
    if not await c.is_user_authorized():
        raise RuntimeError(f"Session '{session_id}' is no longer authorized.")

    active_session_id = session_id
    client = c
    mm_user_id = (_client_meta.get(session_id) or {}).get("user_id")
    await settings.set_setting("active_session_id", session_id)
    return _client_meta.get(session_id, {"id": session_id})


async def remove_session(session_id: str) -> bool:
    """Disconnect and remove a non-env session."""
    global client, mm_user_id, active_session_id
    if session_id == "env_default":
        raise ValueError("Cannot remove the Primary (.env) session.")

    c = _clients.pop(session_id, None)
    if c:
        try:
            await c.disconnect()
        except Exception:
            pass
    _client_meta.pop(session_id, None)
    removed = await settings.remove_userbot_session(session_id)

    if active_session_id == session_id:
        fallback = "env_default" if "env_default" in _clients else (next(iter(_clients.keys()), None))
        if fallback:
            await switch_active_session(fallback)
        else:
            client = None
            mm_user_id = None
            active_session_id = "env_default"
    return removed


def list_session_statuses() -> List[dict]:
    """Return all configured sessions with live connection & active status."""
    out = []
    seen = set()
    ordered_ids = ["env_default"] + [s["id"] for s in settings.get_userbot_sessions()]
    for sid in ordered_ids:
        if sid in seen:
            continue
        seen.add(sid)
        meta = dict(_client_meta.get(sid) or {})
        if not meta:
            saved = next((s for s in settings.get_userbot_sessions() if s["id"] == sid), {})
            meta = {
                "id": sid,
                "label": saved.get("label") or sid,
                "user_id": saved.get("user_id"),
                "username": saved.get("username", ""),
                "first_name": saved.get("first_name", ""),
                "is_env": sid == "env_default",
                "connected": False,
                "error": "Not connected",
            }
        c = _clients.get(sid)
        meta["connected"] = bool(c and c.is_connected())
        meta["is_active"] = (sid == active_session_id)
        out.append(meta)
    return out


async def _promote_with_rank(c: TelegramClient, peer, target_ent, rank: str, rights: types.ChatAdminRights) -> bool:
    """Best-effort invite + promote a user with a custom admin rank/tag (max 16 chars)."""
    clean_rank = (rank or "MM").strip()[:16] or "MM"
    invited = True
    try:
        await c(functions.channels.InviteToChannelRequest(channel=peer, users=[target_ent]))
    except Exception as e:
        err_up = str(e).upper()
        if "ALREADY" in err_up or "PARTICIPANT" in err_up:
            invited = True
        else:
            invited = False
            log.info("Direct invite skipped (privacy/contact restriction): %s", e)
    if not invited:
        return False
    await c(functions.channels.EditAdminRequest(
        channel=peer, user_id=target_ent, admin_rights=rights, rank=clean_rank
    ))
    return True


async def _set_own_tag(c: TelegramClient, peer, rank: str = "MM"):
    me = await c.get_input_entity("me")
    clean_rank = (rank or "MM").strip()[:16] or "MM"
    try:
        await c(functions.channels.EditAdminRequest(
            channel=peer, user_id=me, admin_rights=OWNER_RIGHTS, rank=clean_rank))
        return
    except Exception as e:
        log.info("EditAdmin(self) for tag failed (%s), trying member-tag API", e)
    try:
        req = getattr(functions.messages, "EditChatParticipantRankRequest", None)
        if req is None:
            raise RuntimeError("Telethon version has no EditChatParticipantRankRequest")
        await c(req(peer=peer, participant=me, rank=clean_rank))
    except Exception:
        log.warning("Could not set the '%s' tag on the creator account (group still created)", clean_rank)


async def _create_deal_group_with_client(
    c: TelegramClient,
    sid: str,
    title: str,
    bot_username: str,
    invite_users: list = None,
) -> GroupInfo:
    me = await c.get_me()
    my_username_lower = (me.username or "").lower()

    bot_ent = await c.get_input_entity(bot_username)
    res = await c(functions.channels.CreateChannelRequest(title=title, about="", megagroup=True))
    channel = res.chats[0]
    peer = await c.get_input_entity(channel)
    try:
        # 1. Bot in + admin with the "MM BOT" tag
        await c(functions.channels.InviteToChannelRequest(channel=peer, users=[bot_ent]))
        await c(functions.channels.EditAdminRequest(
            channel=peer, user_id=bot_ent, admin_rights=BOT_RIGHTS, rank="MM BOT"))

        # 2. Creator account's own tag
        owner_un = settings.get_mm_username()
        owner_tag = settings.get_owner_tag()
        alt_accounts = settings.get_alt_accounts()

        creator_tag = "MM"
        if owner_un and my_username_lower == owner_un.lower():
            creator_tag = owner_tag
        else:
            matched_alt = next(
                (a for a in alt_accounts if a.get("enabled", True) and a["username"].lower() == my_username_lower),
                None,
            )
            if matched_alt:
                creator_tag = matched_alt["tag"]
        await _set_own_tag(c, peer, rank=creator_tag)

        # 3. Invite & promote the configured Owner Account (if different from creator)
        handled_usernames = {my_username_lower} if my_username_lower else set()
        if owner_un and owner_un.lower() not in handled_usernames:
            handled_usernames.add(owner_un.lower())
            try:
                owner_ent = await c.get_input_entity(owner_un)
                await _promote_with_rank(c, peer, owner_ent, owner_tag, OWNER_RIGHTS)
            except Exception as e:
                log.info("Could not auto-invite/promote owner @%s (will promote on join if possible): %s", owner_un, e)

        # 4. Invite & promote any enabled Optional Alternative Accounts with their custom tags
        for alt in alt_accounts:
            if not alt.get("enabled", True):
                continue
            alt_un = alt["username"]
            if alt_un.lower() in handled_usernames:
                continue
            handled_usernames.add(alt_un.lower())
            try:
                alt_ent = await c.get_input_entity(alt_un)
                await _promote_with_rank(c, peer, alt_ent, alt["tag"], OWNER_RIGHTS)
            except Exception as e:
                log.info("Could not auto-invite/promote alt @%s (will promote on join if possible): %s", alt_un, e)

        # 5. Best-effort invite for counterparty
        if invite_users:
            for u in invite_users:
                try:
                    uent = await c.get_input_entity(u)
                    await c(functions.channels.InviteToChannelRequest(channel=peer, users=[uent]))
                except Exception as e:
                    log.info("Direct invite to deal GC skipped (privacy/contact restriction): %s", e)

        # 6. Folder (best effort)
        try:
            await _add_to_folder(c, peer)
        except Exception:
            log.exception("Could not add group to folder")

        inv = await c(functions.messages.ExportChatInviteRequest(peer=peer))
        return GroupInfo(
            chat_id=utils.get_peer_id(channel),
            invite_link=inv.link,
            session_id=sid,
            creator_user_id=me.id,
        )
    except Exception:
        try:  # don't leave half-built groups behind
            await c(functions.channels.DeleteChannelRequest(channel=peer))
        except Exception:
            log.exception("Cleanup of half-created group failed")
        raise


async def create_deal_group(title: str, bot_username: str, invite_users: list = None) -> GroupInfo:
    """Create a deal group using the active session, with optional auto-fallback on Telegram limits."""
    global active_session_id, client, mm_user_id
    primary_c = _get_client(active_session_id)
    if not primary_c:
        raise RuntimeError("No userbot session is connected.")

    try:
        return await _create_deal_group_with_client(primary_c, active_session_id, title, bot_username, invite_users)
    except Exception as first_err:
        if not (_is_limit_error(first_err) and settings.get("auto_fallback_session", True)):
            raise

        log.warning("Active session '%s' hit a limit (%s). Trying fallback sessions...", active_session_id, first_err)
        for sid, alt_c in list(_clients.items()):
            if sid == active_session_id or not alt_c or not alt_c.is_connected():
                continue
            try:
                info = await _create_deal_group_with_client(alt_c, sid, title, bot_username, invite_users)
                log.info("Fallback session '%s' created deal group %s successfully.", sid, info.chat_id)
                # Switch active session to the healthy fallback so subsequent GCs don't keep hitting the limit
                active_session_id = sid
                client = alt_c
                mm_user_id = (_client_meta.get(sid) or {}).get("user_id")
                try:
                    await settings.set_setting("active_session_id", sid)
                except Exception:
                    pass
                return info
            except Exception as alt_err:
                log.warning("Fallback session '%s' also failed: %s", sid, alt_err)
        raise first_err


async def promote_gc_account(chat_id: int, user_id: int, username: str = None, session_id: str = None) -> bool:
    """If the configured owner or an enabled alt account joins via invite link, promote them with their custom tag."""
    c = _get_client(session_id)
    if not c or not c.is_connected():
        return False

    un_lower = (username or "").lower().lstrip("@")
    target_tag = None

    owner_un = settings.get_mm_username().lower()
    if un_lower and owner_un and un_lower == owner_un:
        target_tag = settings.get_owner_tag()
    elif un_lower:
        for alt in settings.get_alt_accounts():
            if alt.get("enabled", True) and alt["username"].lower() == un_lower:
                target_tag = alt["tag"]
                break

    if not target_tag:
        return False

    try:
        peer = await c.get_input_entity(chat_id)
        uent = None
        if un_lower:
            try:
                uent = await c.get_input_entity(un_lower)
            except Exception:
                uent = None
        if uent is None:
            uent = await c.get_input_entity(user_id)
        await c(functions.channels.EditAdminRequest(
            channel=peer, user_id=uent, admin_rights=OWNER_RIGHTS, rank=target_tag[:16]
        ))
        log.info("Auto-promoted @%s in %s with tag '%s'", un_lower, chat_id, target_tag)
        return True
    except Exception as e:
        log.info("Auto-promote on join skipped for %s in %s: %s", user_id, chat_id, e)
        return False


def _folder_title(name: str, wrapped: bool):
    return types.TextWithEntities(text=name, entities=[]) if wrapped else name


async def _add_to_folder(c: TelegramClient, channel_peer):
    ipeer = types.InputPeerChannel(channel_id=channel_peer.channel_id, access_hash=channel_peer.access_hash)
    async with _folder_lock:
        saved = await db.meta.find_one({"_id": "folder"})
        res = await c(functions.messages.GetDialogFiltersRequest())
        flist = getattr(res, "filters", res)
        used, existing = set(), None
        for f in flist:
            fid = getattr(f, "id", None)
            if fid is not None:
                used.add(fid)
            if saved and fid == saved.get("folder_id") and isinstance(f, types.DialogFilter):
                existing = f

        if existing:
            if not any(getattr(p, "channel_id", None) == ipeer.channel_id for p in existing.include_peers):
                existing.include_peers = list(existing.include_peers) + [ipeer]
            await c(functions.messages.UpdateDialogFilterRequest(id=existing.id, filter=existing))
            return

        fid = saved["folder_id"] if saved and saved["folder_id"] not in used else max(used | {1}) + 1
        last_err = None
        for wrapped in (True, False):  # newer layers want TextWithEntities, older want str
            try:
                flt = types.DialogFilter(
                    id=fid, title=_folder_title(config.FOLDER_NAME, wrapped),
                    pinned_peers=[], include_peers=[ipeer], exclude_peers=[],
                )
                await c(functions.messages.UpdateDialogFilterRequest(id=fid, filter=flt))
                await db.meta.update_one({"_id": "folder"}, {"$set": {"folder_id": fid}}, upsert=True)
                return
            except RPCError:
                raise
            except Exception as e:
                last_err = e
        raise last_err


# ------------------------------------------------------------- /mm trigger in DMs
_instant_callback = None


def set_instant_deal_callback(cb):
    global _instant_callback
    _instant_callback = cb


def _attach_listeners(c: TelegramClient, bot_username: str):
    @c.on(events.NewMessage(func=lambda e: e.is_private and e.out and e.raw_text and e.raw_text.strip().lower().startswith("/mm")))
    async def on_mm_cmd(event):
        try:
            await event.delete()
        except Exception:
            pass

        other_id = event.chat_id
        asyncio.create_task(_handle_instant_mm(event, other_id, bot_username))


def setup_listeners(bot_username: str):
    global _bot_username
    _bot_username = bot_username
    for c in _clients.values():
        _attach_listeners(c, bot_username)


async def _handle_instant_mm(event, other_id: int, bot_username: str):
    try:
        src_client = event.client or _get_client()
        other_ent = await src_client.get_entity(other_id)
        other_username = getattr(other_ent, "username", None) or getattr(other_ent, "first_name", "User")

        deal_no = await db.next_deal_no()
        label = f"#{config.DEAL_ID_PREFIX}{deal_no}"
        gc_title = settings.render_gc_title(label, "Buyer", "Seller", deal_no=deal_no)

        info = await create_deal_group(gc_title, bot_username, invite_users=[other_ent])

        # Notify other user in DM with invite link
        try:
            await src_client.send_message(
                other_id,
                texts.gc_created_text(info.invite_link),
                parse_mode="html",
            )
        except Exception as e:
            log.warning("Could not send DM to client about new group: %s", e)

        deal = {
            "deal_no": deal_no,
            "status": "instant_role_selection",
            "created_via": "instant_mm",
            "group_chat_id": info.chat_id,
            "invite_link": info.invite_link,
            "creator_session_id": info.session_id,
            "creator_user_id": info.creator_user_id,
            "dm_user_id": other_id,
            "dm_username": other_username,
            "buyer_id": None,
            "buyer_username": None,
            "seller_id": None,
            "seller_username": None,
            "created_at": utcnow(),
        }
        res = await db.deals.insert_one(deal)
        deal["_id"] = res.inserted_id

        if _instant_callback:
            await _instant_callback(deal)
    except Exception:
        log.exception("Error handling /mm instant room creation")


async def get_recent_messages(chat_id: int, limit: int = 60, session_id: str = None) -> list:
    """Fetch recent human conversation message strings from a group chat using Telethon userbot."""
    c = _get_client(session_id)
    if not c or not c.is_connected():
        return []
    try:
        msgs = []
        peer = None
        try:
            peer = await c.get_input_entity(chat_id)
        except Exception:
            try:
                entity = await c.get_entity(chat_id)
                peer = await c.get_input_entity(entity)
            except Exception as e2:
                log.warning("Could not resolve input entity for chat %s: %s", chat_id, e2)

        if not peer:
            cid_str = str(chat_id)
            real_id = int(cid_str[4:]) if cid_str.startswith("-100") else abs(int(chat_id))
            peer = types.InputChannel(channel_id=real_id, access_hash=0)

        bot_un_lower = (config.BOT_USERNAME or "").lower().lstrip("@")
        async for m in c.iter_messages(peer, limit=limit):
            if not m:
                continue
            text = (m.text or m.message or getattr(m, "caption", "") or "").strip()
            if not text:
                continue
            if text.startswith(("/", "!", ".")) and len(text.split()[0]) < 25:
                cmd_word = text.split()[0].lower().lstrip("/!.")
                if cmd_word in ("ai", "paid", "hold", "release", "close", "begin", "extendtat",
                                "tatedit", "editamt", "editdeal", "vouch", "dlt", "start"):
                    continue

            sender = "Participant"
            if m.sender:
                s_un = getattr(m.sender, "username", None)
                s_fn = getattr(m.sender, "first_name", None)
                if s_un and bot_un_lower and s_un.lower() == bot_un_lower:
                    continue
                if s_un:
                    sender = f"@{s_un}"
                elif s_fn:
                    sender = s_fn

            msgs.append(f"{sender}: {text}")
        msgs.reverse()
        return msgs
    except Exception as e:
        log.warning("Could not fetch recent chat messages: %s", e)
        return []


async def delete_deal_group(chat_id: int, session_id: str = None) -> bool:
    """Permanently delete / destroy a deal group using the creator userbot account (or any connected fallback)."""
    candidates = []
    preferred = _get_client(session_id)
    if preferred and preferred.is_connected():
        candidates.append(preferred)
    for c in _clients.values():
        if c and c.is_connected() and c not in candidates:
            candidates.append(c)

    if not candidates:
        log.warning("No userbot client connected; cannot delete deal group %s", chat_id)
        return False

    for c in candidates:
        try:
            peer = None
            try:
                peer = await c.get_input_entity(chat_id)
            except Exception:
                try:
                    entity = await c.get_entity(chat_id)
                    peer = await c.get_input_entity(entity)
                except Exception:
                    pass

            if not peer:
                cid_str = str(chat_id)
                real_id = int(cid_str[4:]) if cid_str.startswith("-100") else abs(int(chat_id))
                peer = types.InputChannel(channel_id=real_id, access_hash=0)

            await c(functions.channels.DeleteChannelRequest(channel=peer))
            log.info("Permanently destroyed and deleted deal group %s via userbot", chat_id)
            return True
        except Exception as e:
            log.warning("Delete attempt for group %s failed on one session: %s", chat_id, e)
    return False
