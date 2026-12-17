"""Nemo Forwarder: watches Telegram folders and sends filtered text messages to your Nemo bot."""

import asyncio
import csv
import html
import logging
import os
import re
import sys
from collections import OrderedDict
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

import httpx
from dotenv import dotenv_values, load_dotenv
from telethon import TelegramClient, events, utils
from telethon.tl.functions.messages import GetDialogFiltersRequest
from telethon.tl.types import DialogFilter, DialogFilterChatlist

from product_matcher import PART_CODE_RE, ProductEntry, ProductMatcher, parse_in_stock

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("nemo_forwarder")

BASE_DIR = Path(__file__).resolve().parent
LOCAL_ENV = BASE_DIR / ".env"
MCP_ENV = BASE_DIR.parent / "telegram-mcp" / ".env"
FILTERS_FILE = BASE_DIR / "filters.txt"
EXCLUDE_FILE = BASE_DIR / "exclude.txt"
MUTED_FILE = BASE_DIR / "muted.txt"
PRODUCTS_FILE = BASE_DIR / "products.csv"

TELEGRAM_MAX_MESSAGE_LEN = 4096
FOLDER_REFRESH_SECONDS = 600


class KeywordFilter:
    """Loads brand/keyword filters from filters.txt and auto-reloads on file changes."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._mtime: Optional[float] = None
        self._keywords: list[str] = []
        self._pattern: Optional[re.Pattern[str]] = None
        self.reload_if_changed()

    def reload_if_changed(self) -> None:
        if not self.path.exists():
            if self._mtime is not None:
                self._mtime = None
                self._keywords = []
                self._pattern = None
                logger.warning("filters.txt not found; no messages will match.")
            return

        mtime = self.path.stat().st_mtime
        if mtime == self._mtime:
            return

        self._mtime = mtime
        lines = self.path.read_text(encoding="utf-8").splitlines()
        keywords = [
            line.strip()
            for line in lines
            if line.strip() and not line.strip().startswith("#")
        ]
        self._keywords = keywords
        if keywords:
            escaped = "|".join(re.escape(k) for k in keywords)
            self._pattern = re.compile(
                rf"(?<!\w)(?:{escaped})(?![A-Za-zА-Яа-яЁё])", re.IGNORECASE
            )
        else:
            self._pattern = None
        logger.info("Loaded %d filter keyword(s): %s", len(keywords), ", ".join(keywords))

    def match(self, text: str) -> Optional[str]:
        """Return the matched keyword if text matches any filter, else None."""
        self.reload_if_changed()
        if not self._pattern:
            return None
        cleaned = re.sub(r"@\w+", " ", text)
        m = self._pattern.search(cleaned)
        return m.group(0) if m else None


class MutedSenders:
    """Persists and checks muted sender IDs in muted.txt."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._mtime: Optional[float] = None
        self._muted: Set[int] = set()
        self.reload_if_changed()

    def reload_if_changed(self) -> None:
        if not self.path.exists():
            self._mtime = None
            self._muted = set()
            return

        mtime = self.path.stat().st_mtime
        if mtime == self._mtime:
            return

        self._mtime = mtime
        muted: Set[int] = set()
        for line in self.path.read_text(encoding="utf-8").splitlines():
            raw = line.split("#", 1)[0].strip()
            if raw.lstrip("-").isdigit():
                muted.add(int(raw))
        self._muted = muted
        logger.info("Loaded %d muted sender(s)", len(muted))

    def is_muted(self, sender_id: Optional[int]) -> bool:
        if sender_id is None:
            return False
        self.reload_if_changed()
        return sender_id in self._muted

    def mute(self, sender_id: int, label: str = "") -> bool:
        """Add sender_id to muted.txt. Returns True if newly muted."""
        self.reload_if_changed()
        if sender_id in self._muted:
            return False
        self._muted.add(sender_id)
        entry = f"{sender_id}  # {label}\n" if label else f"{sender_id}\n"
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(entry)
        self._mtime = self.path.stat().st_mtime
        logger.info("Muted sender %s (%s)", sender_id, label)
        return True


def load_config() -> dict:
    """Load configuration from local .env, falling back to ../telegram-mcp/.env for API credentials."""
    if LOCAL_ENV.exists():
        load_dotenv(LOCAL_ENV)

    mcp_values = dotenv_values(MCP_ENV) if MCP_ENV.exists() else {}

    api_id_raw = os.getenv("TELEGRAM_API_ID") or mcp_values.get("TELEGRAM_API_ID")
    api_hash = os.getenv("TELEGRAM_API_HASH") or mcp_values.get("TELEGRAM_API_HASH")
    bot_token = (os.getenv("NEMO_BOT_TOKEN") or os.getenv("MIMO_BOT_TOKEN") or "").strip()
    target_chat_id_raw = (
        os.getenv("NEMO_TARGET_CHAT_ID") or os.getenv("MIMO_TARGET_CHAT_ID") or ""
    ).strip()
    folders_raw = os.getenv("TARGET_FOLDERS", "Garbuska 1,Garbuska 2")
    max_len_raw = os.getenv("MAX_MESSAGE_LENGTH", "500").strip()
    stock_out_raw = os.getenv("STOCK_OUT_CHAT_ID", "-5063158876").strip()
    sheet_url = os.getenv("GOOGLE_SHEET_CSV_URL", "").strip()

    if not api_id_raw or not api_hash:
        raise RuntimeError(
            "TELEGRAM_API_ID and TELEGRAM_API_HASH must be set in .env or ../telegram-mcp/.env"
        )
    if not bot_token or bot_token == "PASTE_YOUR_BOT_TOKEN_HERE":
        raise RuntimeError(
            "Please set NEMO_BOT_TOKEN (or MIMO_BOT_TOKEN) in .env before running."
        )
    if not target_chat_id_raw:
        raise RuntimeError(
            "Please set NEMO_TARGET_CHAT_ID (or MIMO_TARGET_CHAT_ID) in .env before running."
        )

    target_folders = {
        name.strip().lower() for name in folders_raw.split(",") if name.strip()
    }
    if not target_folders:
        raise RuntimeError("TARGET_FOLDERS must contain at least one folder name.")

    return {
        "api_id": int(api_id_raw),
        "api_hash": api_hash.strip(),
        "bot_token": bot_token,
        "target_chat_id": int(target_chat_id_raw),
        "target_folders": target_folders,
        "max_message_length": int(max_len_raw),
        "stock_out_chat_id": int(stock_out_raw) if stock_out_raw else None,
        "google_sheet_csv_url": sheet_url,
    }


def extract_title(title_obj) -> str:
    """Extract plain string from a Telethon folder title (str or TextWithEntities)."""
    if isinstance(title_obj, str):
        return title_obj
    return getattr(title_obj, "text", str(title_obj))


async def get_folder_chat_map(
    client: TelegramClient, target_folders: Set[str]
) -> Dict[int, str]:
    """Return a mapping of {peer_id: folder_title} for all chats in target folders."""
    result = await client(GetDialogFiltersRequest())
    filters = getattr(result, "filters", result)

    chat_to_folder: Dict[int, str] = {}
    matched_folders = []

    for f in filters:
        if not isinstance(f, (DialogFilter, DialogFilterChatlist)):
            continue
        title = extract_title(f.title)
        if title.strip().lower() not in target_folders:
            continue

        matched_folders.append(title)
        peers = list(getattr(f, "include_peers", []) or []) + list(
            getattr(f, "pinned_peers", []) or []
        )
        for peer in peers:
            peer_id = utils.get_peer_id(peer)
            if peer_id in chat_to_folder:
                if title not in chat_to_folder[peer_id]:
                    chat_to_folder[peer_id] = f"{chat_to_folder[peer_id]}, {title}"
            else:
                chat_to_folder[peer_id] = title

    logger.info(
        "Matched folders: %s | Watching %d chat(s)",
        ", ".join(matched_folders) if matched_folders else "None",
        len(chat_to_folder),
    )
    return chat_to_folder


def split_text(text: str, limit: int = TELEGRAM_MAX_MESSAGE_LEN) -> list[str]:
    """Split text into chunks that fit within Telegram's message length limit."""
    if len(text) <= limit:
        return [text]
    chunks = []
    while text:
        if len(text) <= limit:
            chunks.append(text)
            break
        split_at = text.rfind("\n", 0, limit)
        if split_at <= 0:
            split_at = limit
        chunks.append(text[:split_at])
        text = text[split_at:].lstrip("\n")
    return chunks


def match_products_with_codes(
    product_matcher: ProductMatcher,
    text: str,
    matched_brand: Optional[str] = None,
) -> List[Tuple[float, ProductEntry, str]]:
    """Match products per block and attach a product code only for blocks that had a code."""
    product_matcher.reload_if_changed()
    blocks = product_matcher._split_product_blocks(text)
    if len(blocks) > 1:
        by_name: Dict[str, Tuple[float, ProductEntry, str]] = {}
        for block in blocks:
            block_codes = PART_CODE_RE.findall(block)
            for score, prod in product_matcher._match_single(block, matched_brand=None):
                code = (prod.code or block_codes[0]) if block_codes else ""
                existing = by_name.get(prod.name)
                if existing is None or score > existing[0]:
                    by_name[prod.name] = (score, prod, code)
        if by_name:
            return list(by_name.values())

    single_text = blocks[0] if blocks else text
    block_codes = PART_CODE_RE.findall(single_text)
    results: List[Tuple[float, ProductEntry, str]] = []
    for score, prod in product_matcher._match_single(
        single_text, matched_brand=matched_brand
    ):
        code = (prod.code or block_codes[0]) if block_codes else ""
        results.append((score, prod, code))
    return results


def format_prediction_line(prod: ProductEntry, code: str = "") -> str:
    """Format an in-stock matched product as '[code ]Name = Price', hiding out-of-stock items."""
    if not prod.in_stock or not prod.price:
        return ""
    if code and code not in prod.name:
        return f"{code} {prod.name} = {prod.price}"
    return f"{prod.name} = {prod.price}"


def build_prediction_copy_text(
    matched_products: List[Tuple[float, ProductEntry, str]],
    limit: int = 256,
) -> str:
    """Build prediction lines formatted for Telegram's 256-char copy_text button."""
    lines = []
    for _score, prod, code in matched_products:
        line = format_prediction_line(prod, code=code)
        if line:
            lines.append(line)
    if not lines:
        return ""

    chosen = []
    current_len = 0
    for line in lines:
        extra = len(line) + (2 if chosen else 0)
        if current_len + extra <= limit:
            chosen.append(line)
            current_len += extra
        else:
            break
    if not chosen:
        return lines[0][:limit]
    return "\n\n".join(chosen)


def build_reply_markup(
    sender_id: Optional[int],
    sender_username: Optional[str],
    translated: bool = False,
    prediction_copy_text: str = "",
) -> Optional[dict]:
    """Build inline keyboard with 🌐, ✨, 📋 (Copy prediction), and Copy ID buttons."""
    copy_pred_btn = (
        {"text": "📋", "copy_text": {"text": prediction_copy_text}}
        if prediction_copy_text
        else {"text": "📋", "callback_data": "no_pred"}
    )

    buttons = [
        {
            "text": "↩️" if translated else "🌐",
            "callback_data": "tr:orig" if translated else "tr:en",
        },
        {
            "text": "✨",
            "callback_data": "tr:match",
        },
        copy_pred_btn,
    ]

    if sender_username:
        buttons.append(
            {
                "text": "Copy ID",
                "copy_text": {"text": f"@{sender_username}"},
            }
        )
    elif sender_id is not None:
        buttons.append(
            {
                "text": "Copy ID",
                "copy_text": {"text": str(sender_id)},
            }
        )

    return {"inline_keyboard": [buttons]}


async def translate_to_english(
    http_client: httpx.AsyncClient, text: str
) -> Optional[str]:
    """Translate text to English using Google Translate's free gtx endpoint."""
    try:
        resp = await http_client.get(
            "https://translate.googleapis.com/translate_a/single",
            params={
                "client": "gtx",
                "sl": "auto",
                "tl": "en",
                "dt": "t",
                "q": text,
            },
            timeout=10.0,
        )
        if not resp.is_success:
            logger.warning("Translate API error %s", resp.status_code)
            return None
        data = resp.json()
        if not isinstance(data, list) or not data or not isinstance(data[0], list):
            return None
        parts = [seg[0] for seg in data[0] if isinstance(seg, list) and seg and seg[0]]
        return "".join(parts).strip() or None
    except Exception as exc:
        logger.warning("Translation failed: %s", exc)
        return None


def format_product_block(
    matched_products: List[Tuple[float, ProductEntry, str]],
) -> str:
    """Format matched products as '[code ]Name = Price' lines."""
    product_lines = []
    for _score, prod, code in matched_products:
        line = format_prediction_line(prod, code=code)
        if line:
            product_lines.append(html.escape(line))
    if not product_lines:
        return ""
    return "\n----------------------------------------\n" + "\n\n".join(product_lines)


def format_bot_message(
    matched_brand: str,
    chat_name: str,
    message_url: Optional[str],
    sender_display: str,
    body_text: str,
    product_block: str,
) -> str:
    """Format the HTML message sent to the Nemo bot."""
    escaped_chat = html.escape(chat_name)
    if message_url:
        source_line = (
            f'Source: <a href="{html.escape(message_url, quote=True)}">{escaped_chat}</a>'
        )
    else:
        source_line = f"Source: {escaped_chat}"

    return (
        f"Match: {html.escape(matched_brand.lower())}\n"
        f"{source_line}\n"
        f"Sender: {html.escape(sender_display)}\n\n"
        f"{html.escape(body_text)}"
        f"{product_block}"
    )


async def register_stock_group_commands(
    http_client: httpx.AsyncClient,
    bot_token: str,
    stock_out_chat_id: int,
) -> None:
    """Register / command autocomplete menu for the Stock In/Out group."""
    url = f"https://api.telegram.org/bot{bot_token}/setMyCommands"
    commands = [
        {"command": "sync", "description": "Sync Google Sheet (keep stock-outs)"},
        {"command": "sync_force", "description": "Full overwrite from Google Sheet"},
        {"command": "help", "description": "Show stock in/out message formats"},
    ]
    try:
        resp = await http_client.post(
            url,
            json={
                "commands": commands,
                "scope": {"type": "chat", "chat_id": stock_out_chat_id},
            },
            timeout=10.0,
        )
        if resp.is_success:
            logger.info("Registered / commands menu for chat %s", stock_out_chat_id)
        else:
            logger.warning(
                "Could not register / commands for chat %s (add @Nemo_msg_bot to group): %s",
                stock_out_chat_id,
                resp.text,
            )
    except Exception as exc:
        logger.warning("Failed to register / commands: %s", exc)


async def send_via_bot(
    http_client: httpx.AsyncClient,
    bot_token: str,
    chat_id: int,
    text: str,
    reply_markup: Optional[dict] = None,
    parse_mode: Optional[str] = None,
) -> Optional[int]:
    """Send a text message through the Nemo Telegram Bot API and return the sent message_id."""
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    chunks = split_text(text)
    sent_message_id: Optional[int] = None
    for idx, chunk in enumerate(chunks):
        payload: dict = {
            "chat_id": chat_id,
            "text": chunk,
            "disable_web_page_preview": True,
        }
        if parse_mode:
            payload["parse_mode"] = parse_mode
        if reply_markup and idx == len(chunks) - 1:
            payload["reply_markup"] = reply_markup

        for _ in range(3):
            resp = await http_client.post(url, json=payload, timeout=15.0)
            if resp.status_code == 429:
                retry_after = resp.json().get("parameters", {}).get("retry_after", 3)
                logger.warning("Bot API rate-limited; waiting %ss", retry_after)
                await asyncio.sleep(float(retry_after))
                continue
            if not resp.is_success:
                logger.error("Bot API error %s: %s", resp.status_code, resp.text)
            else:
                sent_message_id = resp.json().get("result", {}).get("message_id")
            break
    return sent_message_id


async def extract_sender_info(
    event: events.NewMessage.Event,
) -> Tuple[Optional[int], Optional[str], str]:
    """Return (sender_id, sender_username, sender_display) for the message sender."""
    sender = await event.get_sender()
    if sender is None:
        return event.sender_id, None, "Unknown"

    sender_id = getattr(sender, "id", event.sender_id)
    username = getattr(sender, "username", None)
    if username:
        return sender_id, username, f"@{username}"

    first = getattr(sender, "first_name", None) or ""
    last = getattr(sender, "last_name", None) or ""
    title = getattr(sender, "title", None) or ""
    name = " ".join(part for part in (first, last) if part).strip() or title or "Unknown"
    return sender_id, None, name


def build_message_url(
    chat_id: Optional[int],
    chat_username: Optional[str],
    message_id: Optional[int],
) -> Optional[str]:
    """Build a direct t.me link to the message in a public or private supergroup/channel."""
    if message_id is None:
        return None
    if chat_username:
        return f"https://t.me/{chat_username}/{message_id}"
    if chat_id is not None:
        raw_id = str(chat_id)
        if raw_id.startswith("-100"):
            return f"https://t.me/c/{raw_id.removeprefix('-100')}/{message_id}"
    return None


async def extract_chat_info(
    event: events.NewMessage.Event,
) -> Tuple[str, Optional[str]]:
    """Return (chat_name, message_url) for the source group or channel."""
    chat = await event.get_chat()
    if chat is None:
        name = f"Chat {event.chat_id}"
        url = build_message_url(event.chat_id, None, event.message.id)
        return name, url

    name = (
        getattr(chat, "title", None)
        or getattr(chat, "first_name", None)
        or str(event.chat_id)
    )
    username = getattr(chat, "username", None)
    url = build_message_url(event.chat_id, username, event.message.id)
    return name, url


async def bot_callback_loop(
    http_client: httpx.AsyncClient,
    bot_token: str,
    target_chat_id: int,
    message_cache: "OrderedDict[int, dict]",
    product_matcher: ProductMatcher,
) -> None:
    """Poll Bot API callback queries so 🌐 and ✨ buttons work in real time."""
    base_url = f"https://api.telegram.org/bot{bot_token}"
    offset = 0

    while True:
        try:
            resp = await http_client.get(
                f"{base_url}/getUpdates",
                params={
                    "offset": offset,
                    "timeout": 30,
                    "allowed_updates": '["callback_query"]',
                },
                timeout=35.0,
            )
            if not resp.is_success:
                await asyncio.sleep(3)
                continue

            updates = resp.json().get("result", [])
            for upd in updates:
                offset = max(offset, upd["update_id"] + 1)
                cq = upd.get("callback_query")
                if not cq:
                    continue

                cq_id = cq["id"]
                from_user_id = cq.get("from", {}).get("id")
                data = cq.get("data", "")

                if from_user_id != target_chat_id:
                    await http_client.post(
                        f"{base_url}/answerCallbackQuery",
                        json={"callback_query_id": cq_id, "text": "Unauthorized"},
                        timeout=10.0,
                    )
                    continue

                if data == "no_pred":
                    await http_client.post(
                        f"{base_url}/answerCallbackQuery",
                        json={
                            "callback_query_id": cq_id,
                            "text": "There is no prediction message.",
                            "show_alert": True,
                        },
                        timeout=10.0,
                    )
                    continue

                if data in ("tr:en", "tr:orig", "tr:match"):
                    msg = cq.get("message", {})
                    msg_id = msg.get("message_id")
                    chat_id = msg.get("chat", {}).get("id")
                    cached = message_cache.get(msg_id) if msg_id else None

                    if not cached:
                        await http_client.post(
                            f"{base_url}/answerCallbackQuery",
                            json={
                                "callback_query_id": cq_id,
                                "text": "Message is too old to toggle.",
                            },
                            timeout=10.0,
                        )
                        continue

                    if data == "tr:match" and cached.get("mode") == "matched":
                        new_html = cached["original_html"]
                        new_markup = build_reply_markup(
                            cached["sender_id"],
                            cached["sender_username"],
                            translated=False,
                            prediction_copy_text=cached["prediction_copy_text"],
                        )
                        cached["mode"] = "original"
                        toast = "Showing original"
                    elif data in ("tr:en", "tr:match"):
                        if not cached.get("translated_text"):
                            translated_body = await translate_to_english(
                                http_client, cached["raw_text"]
                            )
                            if not translated_body:
                                await http_client.post(
                                    f"{base_url}/answerCallbackQuery",
                                    json={
                                        "callback_query_id": cq_id,
                                        "text": "Translation failed. Try again.",
                                    },
                                    timeout=10.0,
                                )
                                continue
                            cached["translated_text"] = translated_body

                        translated_body = cached["translated_text"]
                        if data == "tr:match":
                            matched = match_products_with_codes(
                                product_matcher,
                                translated_body,
                                matched_brand=cached["matched_brand"],
                            )
                            product_block = (
                                format_product_block(matched)
                                if matched
                                else cached["product_block"]
                            )
                            pred_copy = (
                                build_prediction_copy_text(matched)
                                if matched
                                else cached["prediction_copy_text"]
                            )
                            new_html = format_bot_message(
                                cached["matched_brand"],
                                cached["chat_name"],
                                cached["message_url"],
                                cached["sender_display"],
                                translated_body,
                                product_block,
                            )
                            cached["mode"] = "matched"
                            toast = (
                                f"Translated + matched {len(matched)} product(s)"
                                if matched
                                else "Translated (no CSV match)"
                            )
                        else:
                            if not cached.get("translated_html"):
                                cached["translated_html"] = format_bot_message(
                                    cached["matched_brand"],
                                    cached["chat_name"],
                                    cached["message_url"],
                                    cached["sender_display"],
                                    translated_body,
                                    cached["product_block"],
                                )
                            new_html = cached["translated_html"]
                            pred_copy = cached["prediction_copy_text"]
                            cached["mode"] = "translated"
                            toast = "Translated to English"

                        new_markup = build_reply_markup(
                            cached["sender_id"],
                            cached["sender_username"],
                            translated=True,
                            prediction_copy_text=pred_copy,
                        )
                    else:
                        new_html = cached["original_html"]
                        new_markup = build_reply_markup(
                            cached["sender_id"],
                            cached["sender_username"],
                            translated=False,
                            prediction_copy_text=cached["prediction_copy_text"],
                        )
                        cached["mode"] = "original"
                        toast = "Showing original"

                    await http_client.post(
                        f"{base_url}/editMessageText",
                        json={
                            "chat_id": chat_id,
                            "message_id": msg_id,
                            "text": new_html,
                            "parse_mode": "HTML",
                            "disable_web_page_preview": True,
                            "reply_markup": new_markup,
                        },
                        timeout=10.0,
                    )
                    await http_client.post(
                        f"{base_url}/answerCallbackQuery",
                        json={"callback_query_id": cq_id, "text": toast},
                        timeout=10.0,
                    )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Callback polling error: %s", exc)
            await asyncio.sleep(3)


async def start_health_server() -> Optional[asyncio.AbstractServer]:
    """Bind a minimal HTTP server on $PORT for platforms like Render Web Services."""
    port_raw = os.getenv("PORT", "").strip()
    if not port_raw:
        return None
    port = int(port_raw)

    async def handle_client(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            await asyncio.wait_for(reader.read(1024), timeout=2.0)
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 2\r\n\r\nOK"
            )
            await writer.drain()
        except Exception:
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(handle_client, "0.0.0.0", port)
    logger.info("Health check HTTP server listening on port %s", port)
    return server


async def run() -> None:
    config = load_config()
    session_path = str(BASE_DIR / "nemo_user")

    client = TelegramClient(session_path, config["api_id"], config["api_hash"])
    await client.start()

    me = await client.get_me()
    logger.info("Connected as %s (ID: %s)", me.first_name, me.id)

    chat_to_folder = await get_folder_chat_map(client, config["target_folders"])
    keyword_filter = KeywordFilter(FILTERS_FILE)
    exclude_filter = KeywordFilter(EXCLUDE_FILE)
    muted_senders = MutedSenders(MUTED_FILE)
    product_matcher = ProductMatcher(PRODUCTS_FILE)
    max_len = config["max_message_length"]
    stock_out_chat_id = config["stock_out_chat_id"]
    sheet_url = config["google_sheet_csv_url"]
    message_cache: OrderedDict[int, dict] = OrderedDict()
    http_client = httpx.AsyncClient()

    async def sync_google_sheet() -> Optional[int]:
        if not sheet_url:
            return None
        try:
            resp = await http_client.get(
                sheet_url, follow_redirects=True, timeout=20.0
            )
            if not resp.is_success:
                logger.warning("Google Sheet sync failed: HTTP %s", resp.status_code)
                return None
            count = product_matcher.apply_csv_text(
                resp.text, preserve_out_of_stock=False
            )
            logger.info("Synced %d product(s) from Google Sheet", count)
            return count
        except Exception as exc:
            logger.warning("Google Sheet sync error: %s", exc)
            return None

    if sheet_url:
        await sync_google_sheet()
    if stock_out_chat_id:
        await register_stock_group_commands(
            http_client, config["bot_token"], stock_out_chat_id
        )

    def parse_csv_stock_line(line: str) -> Optional[Tuple[str, str, str, bool]]:
        """Parse 'code, name, price, stock' or 'name, price, stock' (comma or tab separated)."""
        cleaned = re.sub(r",\s*\t+\s*", ",", line.strip())
        if "," in cleaned:
            parts = [p.strip() for p in next(csv.reader([cleaned]))]
        elif "\t" in cleaned:
            parts = [p.strip() for p in cleaned.split("\t")]
        else:
            return None
        if len(parts) == 4:
            code, name, price, stock_raw = parts
        elif len(parts) == 3:
            code = ""
            name, price, stock_raw = parts
        else:
            return None
        if not name or stock_raw.lower() not in {"0", "1", "in", "out", "true", "false", "yes", "no"}:
            return None
        return code, name, price, parse_in_stock(stock_raw)

    async def handle_stock_out_message(
        event: events.NewMessage.Event, text: str
    ) -> None:
        if text.startswith(
            (
                "🔴 Marked OUT OF STOCK",
                "🟢 Marked IN STOCK",
                "🆕 Added",
                "✅ Synced",
                "📋 Stock In/Out Commands",
                "❌ No matching product",
                "❌ Failed to update",
                "❌ Google Sheet sync",
            )
        ):
            return

        cmd = re.sub(r"@\w+", "", text.strip().lower())
        if cmd == "/help":
            await event.reply(
                "📋 Stock In/Out Commands:\n"
                "• <Product Name or Code> → Mark OUT OF STOCK\n"
                "• + <Product Name or Code> → Mark IN STOCK\n"
                "• <code, name, price, 1> or <name, price, 1> → Update/Add product\n"
                "• /sync → Sync Google Sheet (keep stock-outs)\n"
                "• /sync_force → Full overwrite from Google Sheet"
            )
            return

        if cmd in {"/sync", "/sync_force", "/sync force"}:
            if not sheet_url:
                await event.reply("❌ Google Sheet sync is not configured.")
                return
            count = await sync_google_sheet()
            if count is not None:
                await event.reply(f"✅ Synced {count} product(s) from Google Sheet.")
            else:
                await event.reply("❌ Google Sheet sync failed.")
            return

        csv_items = [
            parsed
            for line in text.splitlines()
            if line.strip()
            for parsed in [parse_csv_stock_line(line)]
            if parsed is not None
        ]
        if csv_items:
            replies: List[str] = []
            for code, name, price, in_stock in csv_items:
                res = product_matcher.upsert_product_row(code, name, price, in_stock)
                if not res:
                    continue
                action, entry = res
                if action == "added":
                    status = "IN STOCK" if entry.in_stock else "OUT OF STOCK"
                    replies.append(f"🆕 Added ({status}): {entry.name} = {entry.price}")
                elif entry.in_stock:
                    replies.append(f"🟢 Marked IN STOCK: {entry.name} = {entry.price}")
                else:
                    replies.append(f"🔴 Marked OUT OF STOCK: {entry.name}")
            if replies:
                await event.reply("\n".join(replies))
            else:
                await event.reply("❌ Failed to update products.csv.")
            return

        restock_match = re.match(r"^(?:\+|in:|restock:)\s*(.+)$", text, re.IGNORECASE | re.DOTALL)
        in_stock = bool(restock_match)
        query_text = restock_match.group(1).strip() if restock_match else text

        matched = product_matcher.match_all(query_text, matched_brand=None)
        if not matched:
            await event.reply("❌ No matching product found in products.csv.")
            return

        updated = product_matcher.update_stock(
            {prod.name for _score, prod in matched}, in_stock=in_stock
        )
        if not updated:
            await event.reply("❌ Failed to update products.csv.")
            return

        if in_stock:
            lines = [f"• {p.name} = {p.price}" for p in updated]
            await event.reply(f"🟢 Marked IN STOCK ({len(updated)}):\n" + "\n".join(lines))
        else:
            lines = [f"• {p.name}" for p in updated]
            await event.reply(f"🔴 Marked OUT OF STOCK ({len(updated)}):\n" + "\n".join(lines))

    @client.on(events.NewMessage())
    async def on_new_message(event: events.NewMessage.Event) -> None:
        text = (event.message.message or "").strip()
        if not text:
            return  # Only forward text messages

        chat_id = event.chat_id
        if stock_out_chat_id and chat_id == stock_out_chat_id:
            await handle_stock_out_message(event, text)
            return

        if max_len > 0 and len(text) > max_len:
            return

        if not chat_to_folder.get(chat_id):
            return

        if exclude_filter.match(text):
            return

        matched_brand = keyword_filter.match(text)
        if not matched_brand:
            return

        sender_id, sender_username, sender_display = await extract_sender_info(event)
        if muted_senders.is_muted(sender_id):
            return

        chat_name, message_url = await extract_chat_info(event)

        matched_products = match_products_with_codes(
            product_matcher, text, matched_brand=matched_brand
        )
        product_block = format_product_block(matched_products)
        prediction_copy_text = build_prediction_copy_text(matched_products)

        formatted = format_bot_message(
            matched_brand,
            chat_name,
            message_url,
            sender_display,
            text,
            product_block,
        )
        reply_markup = build_reply_markup(
            sender_id,
            sender_username,
            translated=False,
            prediction_copy_text=prediction_copy_text,
        )

        sent_msg_id = await send_via_bot(
            http_client,
            config["bot_token"],
            config["target_chat_id"],
            formatted,
            reply_markup=reply_markup,
            parse_mode="HTML",
        )
        if sent_msg_id:
            message_cache[sent_msg_id] = {
                "raw_text": text,
                "matched_brand": matched_brand,
                "chat_name": chat_name,
                "message_url": message_url,
                "sender_display": sender_display,
                "sender_id": sender_id,
                "sender_username": sender_username,
                "product_block": product_block,
                "prediction_copy_text": prediction_copy_text,
                "original_html": formatted,
                "translated_text": None,
                "translated_html": None,
                "mode": "original",
            }
            while len(message_cache) > 1000:
                message_cache.popitem(last=False)

    async def refresh_loop() -> None:
        nonlocal chat_to_folder
        while True:
            await asyncio.sleep(FOLDER_REFRESH_SECONDS)
            try:
                chat_to_folder = await get_folder_chat_map(
                    client, config["target_folders"]
                )
            except Exception as exc:
                logger.warning("Failed to refresh folders: %s", exc)

    health_server = await start_health_server()
    refresh_task = asyncio.create_task(refresh_loop())
    callback_task = asyncio.create_task(
        bot_callback_loop(
            http_client,
            config["bot_token"],
            config["target_chat_id"],
            message_cache,
            product_matcher,
        )
    )
    logger.info("Nemo forwarder is running. Press Ctrl+C to stop.")
    try:
        await client.run_until_disconnected()
    finally:
        refresh_task.cancel()
        callback_task.cancel()
        if health_server is not None:
            health_server.close()
            await health_server.wait_closed()
        await http_client.aclose()


if __name__ == "__main__":
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        logger.info("Stopped by user.")
    except Exception as exc:
        logger.error("Fatal error: %s", exc)
        sys.exit(1)
