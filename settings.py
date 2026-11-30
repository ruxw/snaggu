"""Dynamic settings and configurable templates module for Middleman Bot.
Stored in MongoDB 'settings' collection and cached in-memory for instant access.
All values and templates can be edited, previewed, and reset by the middleman via /settings.
"""
import logging
import re
from typing import Any, Dict, List, Optional, Tuple

import config
import emojis
from utils import get_currency_symbol, safe_format

log = logging.getLogger(__name__)

# List of 26 Supported Cryptocurrencies & Networks
CRYPTO_NETWORKS = {
    "usdt_trc20": {"name": "USDT", "network": "Tron (TRC-20)", "symbol": "USDT-TRC20"},
    "usdt_bep20": {"name": "USDT", "network": "BNB Smart Chain (BEP-20)", "symbol": "USDT-BEP20"},
    "usdt_erc20": {"name": "USDT", "network": "Ethereum (ERC-20)", "symbol": "USDT-ERC20"},
    "usdt_ton": {"name": "USDT", "network": "TON Network", "symbol": "USDT-TON"},
    "usdt_sol": {"name": "USDT", "network": "Solana (SPL)", "symbol": "USDT-SOL"},
    "btc": {"name": "Bitcoin", "network": "Bitcoin Core", "symbol": "BTC"},
    "eth": {"name": "Ethereum", "network": "Ethereum Mainnet", "symbol": "ETH"},
    "sol": {"name": "Solana", "network": "Solana Mainnet", "symbol": "SOL"},
    "ton": {"name": "Toncoin", "network": "TON Mainnet", "symbol": "TON"},
    "ltc": {"name": "Litecoin", "network": "Litecoin Core", "symbol": "LTC"},
    "trx": {"name": "Tron", "network": "Tron Network", "symbol": "TRX"},
    "bnb": {"name": "BNB", "network": "BNB Smart Chain (BEP-20)", "symbol": "BNB"},
    "xrp": {"name": "Ripple", "network": "XRP Ledger", "symbol": "XRP"},
    "doge": {"name": "Dogecoin", "network": "Dogecoin Network", "symbol": "DOGE"},
    "matic": {"name": "Polygon (POL)", "network": "Polygon PoS", "symbol": "POL/MATIC"},
    "avax": {"name": "Avalanche", "network": "AVAX C-Chain", "symbol": "AVAX"},
    "xmr": {"name": "Monero", "network": "Monero Network", "symbol": "XMR"},
    "ada": {"name": "Cardano", "network": "Cardano Network", "symbol": "ADA"},
    "dot": {"name": "Polkadot", "network": "Polkadot Relay", "symbol": "DOT"},
    "near": {"name": "NEAR Protocol", "network": "NEAR Mainnet", "symbol": "NEAR"},
    "bch": {"name": "Bitcoin Cash", "network": "Bitcoin Cash", "symbol": "BCH"},
    "sui": {"name": "Sui", "network": "Sui Mainnet", "symbol": "SUI"},
    "apt": {"name": "Aptos", "network": "Aptos Mainnet", "symbol": "APT"},
    "arb": {"name": "Arbitrum", "network": "Arbitrum One (ERC-20)", "symbol": "ARB"},
    "base": {"name": "Base ETH", "network": "Base Network", "symbol": "BASE"},
    "usdc": {"name": "USDC", "network": "Multi-Chain (ERC-20/SPL)", "symbol": "USDC"},
}

GC_NAME_PRESETS = [
    "Deal {label} | @{mm}",
    "🤝 {label} • @{buyer} x @{seller}",
    "🛡️ Escrow {label} | @{mm}",
    "Deal {label} ({amount}) | @{mm}",
    "Deal #{startno} | @{mm}",
]

# Configurable Message Templates with Sensible Defaults
DEFAULT_TEMPLATES: Dict[str, str] = {
    "deal_creation": (
        "🤝 <b>Deal #{deal_id}</b>\n\n"
        "Escrower: @{mm}\n"
        "Both parties, confirm your roles below."
    ),
    "payment_confirmed": (
        "✅ <b>Funds Secured</b>\n\n"
        "Payment verified by @{mm}. Funds are held safely in escrow.\n\n"
        "{seller}, proceed with delivery."
    ),
    "tat_notification": (
        "⏱ <b>DEAL ACTIVE · TAT COUNTDOWN</b>\n\n"
        "Deal: #{deal_id}\n"
        "Buyer: {buyer}\n"
        "Seller: {seller}\n"
        "Amount: {amount} {currency} | TAT: {tat}\n"
        "Deadline: {deadline}\n"
        "Timer: {timer}"
    ),
    "tat_extension": (
        "⏱ <b>TAT EXTENDED</b>\n\n"
        "Extension: +{duration}\n"
        "New deadline: <b>{deadline}</b>\n"
        "Escrower @{mm} updated the turnaround time."
    ),
    "tat_expiration": (
        "⚠️ <b>TAT EXPIRED</b>\n\n"
        "The turnaround time ({tat}) for <b>Deal #{deal_id}</b> has expired.\n\n"
        "Buyer: {buyer}\n"
        "Seller: {seller}\n"
        "Escrower: @{mm}\n\n"
        "{buyer}, confirm delivery status. @{mm}, please review."
    ),
    "hold": (
        "🔒 <b>DEAL ON HOLD</b>\n\n"
        "Deal #{deal_id} placed on hold by @{mm}.\n"
        "Status: <code>{title}</code>"
    ),
    "release": (
        "🔓 <b>DEAL RELEASED</b>\n\n"
        "Deal #{deal_id} released by @{mm}.\n"
        "Status: <code>{title}</code>"
    ),
    "deal_closure": (
        "🚪 <b>Deal Closed #{deal_id}</b>\n\n"
        "Deal closed by @{mm}. Participants muted."
    ),
    "vouch": "Vouch @{mm} for MM'd {amount} {currency}",
}

TEMPLATE_LABELS: Dict[str, str] = {
    "deal_creation": "Deal Creation Welcome",
    "payment_confirmed": "Payment Confirmed (/begin)",
    "tat_notification": "TAT Countdown Card",
    "tat_extension": "TAT Extension Message",
    "tat_expiration": "TAT Expiration Notice",
    "hold": "Deal Hold Message (/hold)",
    "release": "Deal Release Message (/release)",
    "deal_closure": "Deal Closure Message (/close)",
    "vouch": "Vouch Format Template",
}

DEFAULT_FEE_CHART_RAW = (
    "200 to 900 deal amt fix mm fee - 35\n"
    "901 to 1400 deal amt fix mm fee - 50\n"
    "1401 to 2000 deal amt fix mm fee - 100\n"
    "2000+ mm fee 4%"
)


def parse_fee_chart(text: str) -> List[Dict[str, Any]]:
    """Parses custom tiered middleman fee charts into structured slabs."""
    slabs = []
    lines = [l.strip() for l in (text or "").strip().splitlines() if l.strip()]
    for line in lines:
        m_range = re.search(r"(\d+(?:\.\d+)?)\s*(?:to|-|–)\s*(\d+(?:\.\d+)?)", line, re.I)
        m_plus = re.search(r"(\d+(?:\.\d+)?)\s*(?:\+|and above|above|plus|>)", line, re.I)

        if m_range:
            low = float(m_range.group(1))
            high = float(m_range.group(2))
            rest = line[m_range.end():].strip()
        elif m_plus:
            low = float(m_plus.group(1))
            high = None
            rest = line[m_plus.end():].strip()
        else:
            continue

        m_pct = re.search(r"(\d+(?:\.\d+)?)\s*%", rest)
        if m_pct:
            fee_str = f"{m_pct.group(1)}%"
            fee_type = "percent"
        else:
            nums = re.findall(r"(\d+(?:\.\d+)?)", rest)
            if nums:
                fee_str = nums[-1]
                fee_type = "fixed"
            else:
                continue

        slabs.append({
            "min": low,
            "max": high,
            "fee": fee_str,
            "type": fee_type,
            "raw": line,
        })
    return slabs


def format_fee_chart(slabs: List[Dict[str, Any]], currency: str = "INR") -> str:
    """Formats fee slabs into clean bullet points for display."""
    if not slabs:
        return "<i>No fee chart configured (using standard default fee).</i>"
    lines = []
    sym = get_currency_symbol(currency)
    curr_label = sym if sym in ("₹", "$", "€", "£") else currency
    for s in slabs:
        low = int(s["min"]) if s["min"].is_integer() else s["min"]
        high = s.get("max")
        fee = s["fee"]
        is_pct = "%" in fee or s.get("type") == "percent"

        if is_pct:
            fee_label = fee
        else:
            fee_label = f"{fee} {currency}".strip() if curr_label == currency else f"{curr_label}{fee}"

        if high is not None:
            high_val = int(high) if high.is_integer() else high
            lines.append(f"• <b>{low} to {high_val}</b>: <code>{fee_label}</code>")
        else:
            lines.append(f"• <b>{low}+</b>: <code>{fee_label}</code>")
    return "\n".join(lines)


def get_chart_fee_for_amount(amount_val: float, slabs: List[Dict[str, Any]]) -> Optional[str]:
    """Finds matching slab fee for the given amount.
    Applies the lowest slab if amount is below minimum slab.
    """
    if not slabs:
        return None
    sorted_slabs = sorted(slabs, key=lambda s: s["min"])
    if amount_val < sorted_slabs[0]["min"]:
        return sorted_slabs[0]["fee"]
    for s in sorted_slabs:
        s_min = s["min"]
        s_max = s.get("max")
        if s_max is not None:
            if s_min <= amount_val <= s_max:
                return s["fee"]
        else:
            if amount_val >= s_min:
                return s["fee"]
    return None


# In-memory cache
_cache: Dict[str, Any] = {}


def _get_defaults() -> Dict[str, Any]:
    return {
        "mm_channel_url": config.CHANNEL_URL,
        "vouch_channel_url": config.VOUCH_CHANNEL_URL,
        "tos_channel_url": config.TOS_CHANNEL_URL,
        "upi_id": config.DEFAULT_UPI_ID,
        "upi_name": f"{config.MM_USERNAME} Escrow",
        "default_fee": config.DEFAULT_MM_FEE,
        "fsm_mode": True,
        "fee_chart_enabled": True,
        "fee_chart_slabs": parse_fee_chart(DEFAULT_FEE_CHART_RAW),
        "fee_chart_raw": DEFAULT_FEE_CHART_RAW,
        "gc_name_template": GC_NAME_PRESETS[0],
        "gc_photo_file_id": None,
        "gc_start_num": None,
        "gc_baseline_deal_no": None,
        "templates": dict(DEFAULT_TEMPLATES),
        "crypto_wallets": {},
        "active_ad": {"text": "", "enabled": False},
        # Multi-session, owner account, and optional alt GC accounts
        "userbot_sessions": [],
        "active_session_id": "env_default",
        "auto_fallback_session": True,
        "owner_accounts": [config.MM_USERNAME] if config.MM_USERNAME else [],
        "active_owner_username": config.MM_USERNAME,
        "owner_tag": "MM",
        "alt_accounts": [],
    }


async def init_settings():
    """Load settings from MongoDB into cache, backfilled with defaults."""
    import database as db

    defaults = _get_defaults()
    try:
        doc = await db.settings.find_one({"_id": "app_settings"})
        if not doc:
            await db.settings.replace_one({"_id": "app_settings"}, defaults, upsert=True)
            _cache.update(defaults)
        else:
            merged = {**defaults, **doc}
            # Deep merge templates
            saved_templates = dict(defaults.get("templates", {}))
            if "templates" in doc and isinstance(doc["templates"], dict):
                # Upgrade old multi-line template to concise format if not custom-edited
                old_vouch = doc["templates"].get("vouch", "")
                if "Vouch Channel:" in old_vouch or "Completed Successfully" in old_vouch:
                    doc["templates"]["vouch"] = DEFAULT_TEMPLATES["vouch"]
                saved_templates.update(doc["templates"])
            merged["templates"] = saved_templates
            _cache.update(merged)
        log.info("Settings loaded into memory successfully")
    except Exception as e:
        log.warning("Could not load settings from DB; using defaults: %s", e)
        _cache.update(defaults)


def get(key: str, default: Any = None) -> Any:
    return _cache.get(key, default if default is not None else _get_defaults().get(key))


async def set_setting(key: str, value: Any):
    import database as db

    _cache[key] = value
    try:
        await db.settings.update_one(
            {"_id": "app_settings"},
            {"$set": {key: value}},
            upsert=True,
        )
    except Exception as e:
        log.error("Failed to persist setting '%s': %s", key, e)


# ---------------------------------------------------------------- Advertisements
def get_ad() -> Dict[str, Any]:
    return _cache.get("active_ad") or {"text": "", "enabled": False}


async def set_ad(text: str, enabled: bool = True):
    val = {"text": (text or "").strip(), "enabled": bool(enabled)}
    await set_setting("active_ad", val)


# ---------------------------------------------------------------- Templates
def get_template(name: str) -> str:
    templates = _cache.get("templates", {})
    return templates.get(name) or DEFAULT_TEMPLATES.get(name, "")


async def set_template(name: str, content: str):
    templates = dict(_cache.get("templates", {}))
    templates[name] = content
    await set_setting("templates", templates)


async def reset_template(name: str):
    default_tmpl = DEFAULT_TEMPLATES.get(name, "")
    await set_template(name, default_tmpl)


def render_template(name: str, **kwargs) -> str:
    raw = get_template(name)
    kwargs.setdefault("mm", get_mm_username())
    kwargs.setdefault("channel_url", get("mm_channel_url", config.CHANNEL_URL))
    kwargs.setdefault("vouch_channel", get("vouch_channel_url", config.CHANNEL_URL))
    return safe_format(raw, **kwargs)


def preview_template(name: str) -> str:
    sample_data = {
        "deal_id": "1042",
        "deal_no": "1042",
        "buyer": "@buyer_sample",
        "seller": "@seller_sample",
        "currency": "$",
        "amount": "250",
        "tat": "24 hours",
        "deadline": '<tg-time unix="1795112812">24 Oct 2026, 06:00 PM IST</tg-time>',
        "timer": '<tg-time unix="1795112812" format="r">In 23 hours</tg-time>',
        "deadline_unix": "1795112812",
        "duration": "1 hour",
        "title": "MM 1042 $ hold",
        "deal_type": "Instagram Account 50k",
        "mm": get_mm_username(),
        "vouch_channel": get("vouch_channel_url", config.CHANNEL_URL),
        "channel_url": get("mm_channel_url", config.CHANNEL_URL),
    }
    return render_template(name, **sample_data)


# ---------------------------------------------------------------- Cryptos
async def set_crypto_wallet(coin_key: str, address: str):
    wallets = dict(_cache.get("crypto_wallets", {}))
    wallets[coin_key] = address.strip()
    await set_setting("crypto_wallets", wallets)


def get_crypto_wallet(coin_key: str) -> str:
    wallets = _cache.get("crypto_wallets", {})
    return wallets.get(coin_key, "")


# ---------------------------------------------------------------- Helpers
def render_gc_title(
    label: str = "",
    buyer: str = "Buyer",
    seller: str = "Seller",
    amount: str = "",
    deal_no: Any = None,
    **kwargs,
) -> str:
    import re
    tmpl = get("gc_name_template", GC_NAME_PRESETS[0])

    # Determine internal deal_no
    internal_no = None
    if isinstance(deal_no, int):
        internal_no = deal_no
    elif isinstance(deal_no, str) and deal_no.isdigit():
        internal_no = int(deal_no)
    elif label:
        m = re.search(r"\d+", label)
        if m:
            internal_no = int(m.group(0))

    start_num = get("gc_start_num")
    baseline = get("gc_baseline_deal_no")
    if start_num is not None and baseline is not None and internal_no is not None:
        diff = max(0, internal_no - baseline)
        display_num = start_num + diff
    else:
        display_num = internal_no if internal_no is not None else 1

    title = safe_format(
        tmpl,
        label=label or f"#{internal_no or 1}",
        mm=get_mm_username(),
        buyer=buyer.lstrip("@"),
        seller=seller.lstrip("@"),
        amount=amount,
        startno=display_num,
        **kwargs,
    )
    return title[:120]


def render_vouch(deal: dict) -> str:
    amt = str(deal.get("amount", "0"))
    curr = str(deal.get("currency") or "").strip()
    return render_template(
        "vouch",
        deal_id=str(deal.get("deal_no", "")),
        deal_type=deal.get("purpose") or deal.get("deal_type") or "P2P Deal",
        amount=amt,
        currency=curr,
        curr_sym=get_currency_symbol(curr or "$"),
        buyer=deal.get("buyer_username") or "Anonymous",
        seller=deal.get("seller_username") or "Anonymous",
        vouch_channel=get("vouch_channel_url", config.CHANNEL_URL),
        mm=get_mm_username(),
    )


# ---------------------------------------------------------------- Accounts, Owners & Alt GC Accounts
def _clean_username(username: str) -> str:
    return (username or "").strip().lstrip("@")


def _clean_tag(tag: str, default: str = "MM") -> str:
    cleaned = (tag or "").strip()
    if not cleaned:
        cleaned = default
    return cleaned[:16]  # Telegram admin custom rank limit is 16 characters


def get_mm_username() -> str:
    active = _clean_username(get("active_owner_username", "") or "")
    return active or config.MM_USERNAME


def get_owner_tag() -> str:
    return _clean_tag(get("owner_tag", "MM"), default="MM")


def get_owner_accounts() -> List[str]:
    raw = list(get("owner_accounts", []) or [])
    seen = set()
    out = []
    for u in raw:
        cu = _clean_username(u)
        if cu and cu.lower() not in seen:
            seen.add(cu.lower())
            out.append(cu)
    active = get_mm_username()
    if active and active.lower() not in seen:
        out.insert(0, active)
    return out


async def add_owner_account(username: str, select: bool = True) -> str:
    cu = _clean_username(username)
    if not cu:
        raise ValueError("Owner username cannot be empty.")
    owners = get_owner_accounts()
    existing = next((o for o in owners if o.lower() == cu.lower()), None)
    if not existing:
        owners.append(cu)
        await set_setting("owner_accounts", owners)
        existing = cu
    if select:
        await set_setting("active_owner_username", existing)
    return existing


async def set_active_owner(username: str) -> str:
    return await add_owner_account(username, select=True)


async def remove_owner_account(username: str) -> bool:
    cu = _clean_username(username).lower()
    owners = get_owner_accounts()
    filtered = [o for o in owners if o.lower() != cu]
    if len(filtered) == len(owners):
        return False
    await set_setting("owner_accounts", filtered)
    if get_mm_username().lower() == cu:
        new_active = filtered[0] if filtered else config.MM_USERNAME
        await set_setting("active_owner_username", new_active)
    return True


async def set_owner_tag(tag: str) -> str:
    cleaned = _clean_tag(tag, default="MM")
    await set_setting("owner_tag", cleaned)
    return cleaned


def get_alt_accounts() -> List[Dict[str, Any]]:
    raw = list(get("alt_accounts", []) or [])
    out = []
    seen = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        cu = _clean_username(item.get("username", ""))
        if not cu or cu.lower() in seen:
            continue
        seen.add(cu.lower())
        out.append({
            "username": cu,
            "tag": _clean_tag(item.get("tag", "ALT MM"), default="ALT MM"),
            "enabled": bool(item.get("enabled", True)),
        })
    return out


async def add_alt_account(username: str, tag: str = "ALT MM") -> Dict[str, Any]:
    cu = _clean_username(username)
    if not cu:
        raise ValueError("Username cannot be empty.")
    ctag = _clean_tag(tag, default="ALT MM")
    alts = get_alt_accounts()
    updated = False
    entry = {"username": cu, "tag": ctag, "enabled": True}
    for i, a in enumerate(alts):
        if a["username"].lower() == cu.lower():
            alts[i] = entry
            updated = True
            break
    if not updated:
        alts.append(entry)
    await set_setting("alt_accounts", alts)
    return entry


async def toggle_alt_account(username: str) -> Optional[Dict[str, Any]]:
    cu = _clean_username(username).lower()
    alts = get_alt_accounts()
    for a in alts:
        if a["username"].lower() == cu:
            a["enabled"] = not a["enabled"]
            await set_setting("alt_accounts", alts)
            return a
    return None


async def update_alt_tag(username: str, tag: str) -> Optional[Dict[str, Any]]:
    cu = _clean_username(username).lower()
    ctag = _clean_tag(tag, default="ALT MM")
    alts = get_alt_accounts()
    for a in alts:
        if a["username"].lower() == cu:
            a["tag"] = ctag
            await set_setting("alt_accounts", alts)
            return a
    return None


async def remove_alt_account(username: str) -> bool:
    cu = _clean_username(username).lower()
    alts = get_alt_accounts()
    filtered = [a for a in alts if a["username"].lower() != cu]
    if len(filtered) == len(alts):
        return False
    await set_setting("alt_accounts", filtered)
    return True


def get_userbot_sessions() -> List[Dict[str, Any]]:
    raw = list(get("userbot_sessions", []) or [])
    return [dict(s) for s in raw if isinstance(s, dict) and s.get("id") and s.get("session_string")]


async def save_userbot_session(entry: Dict[str, Any]):
    sessions_list = get_userbot_sessions()
    replaced = False
    for i, s in enumerate(sessions_list):
        if s["id"] == entry["id"] or (entry.get("user_id") and s.get("user_id") == entry["user_id"]):
            sessions_list[i] = entry
            replaced = True
            break
    if not replaced:
        sessions_list.append(entry)
    await set_setting("userbot_sessions", sessions_list)


async def remove_userbot_session(session_id: str) -> bool:
    sessions_list = get_userbot_sessions()
    filtered = [s for s in sessions_list if s.get("id") != session_id]
    if len(filtered) == len(sessions_list):
        return False
    await set_setting("userbot_sessions", filtered)
    if get("active_session_id", "env_default") == session_id:
        await set_setting("active_session_id", "env_default")
    return True
