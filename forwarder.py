import asyncio
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
import getpass
import io
import os
import re
import sys
import qrcode
from dotenv import load_dotenv
from PIL import Image, ImageOps
from telethon import TelegramClient, events, utils
from telethon.errors import (
    MediaCaptionTooLongError,
    PasswordHashInvalidError,
    SessionPasswordNeededError,
)
from telethon.sessions import SQLiteSession, StringSession
from telethon.tl.types import (
    DocumentAttributeAnimated,
    DocumentAttributeSticker,
    DocumentAttributeVideo,
    MessageMediaDocument,
    MessageMediaPhoto,
    MessageMediaWebPage,
)

load_dotenv()


def parse_channel(value: str) -> int | str:
    """Convert numeric channel IDs (e.g., -100...) to int, keep usernames as str."""
    value = value.strip()
    try:
        return int(value)
    except ValueError:
        return value


# 1. API Credentials & Channels
API_ID = int(os.getenv("API_ID", "0") or "0")
API_HASH = os.getenv("API_HASH", "").strip()
SOURCE_CHANNEL = parse_channel(os.getenv("SOURCE_CHANNEL", ""))
DESTINATION_CHANNEL = parse_channel(os.getenv("DESTINATION_CHANNEL", ""))
SESSION_NAME = os.getenv("SESSION_NAME", "forwarder_session").strip() or "forwarder_session"
SESSION_STRING = os.getenv("SESSION_STRING", "").strip()

# 2. Filtering Rules (case-insensitive whole-word matching)
REQUIRED_KEYWORDS: list[str] = []  # Leave empty to allow all; e.g., ["breaking", "alert"]
BLOCKED_KEYWORDS: list[str] = []  # e.g., ["sponsored", "giveaway"]

# 3. Media Rules (Allow text signals and auto-cropped photos/albums; block GIFs, videos, stickers, and other media)
ALLOW_PHOTOS = True
ALLOW_GIFS = False
ALLOW_VIDEOS = False
ALLOW_STICKERS = False
ALLOW_OTHER_MEDIA = False
ALLOW_ALBUMS = True

# Automatic Photo Cropping (fraction 0.0 to 0.45 trimmed from each edge when photos are allowed)
AUTO_CROP_PHOTOS = True
CROP_TOP_PCT = 0.08     # Trim top 8% (status bar / top header / watermark)
CROP_BOTTOM_PCT = 0.12  # Trim bottom 12% (bottom watermark / handle / nav bar)
CROP_LEFT_PCT = 0.0
CROP_RIGHT_PCT = 0.0

# 4. Text Replacements (case-insensitive match -> replacement; longest patterns first)
REPLACEMENTS: dict[str, str] = {
    "https://t.me/xaudxbfx": "",
    "http://t.me/xaudxbfx": "",
    "t.me/xaudxbfx": "",
    "https://t.me/xaudxbsupport": "https://t.me/WWTreasureHunt",
    "http://t.me/xaudxbsupport": "https://t.me/WWTreasureHunt",
    "t.me/xaudxbsupport": "t.me/WWTreasureHunt",
    "@xaudxbsupport": "@WWTreasureHunt",
    "xaudxbsupport": "WWTreasureHunt",
    "https://t.me/xaudxb": "https://t.me/WWTreasureHunt",
    "http://t.me/xaudxb": "https://t.me/WWTreasureHunt",
    "t.me/xaudxb": "t.me/WWTreasureHunt",
    "@xaudxbfx": "@WWTreasureHunt",
    "@xaudxb": "@WWTreasureHunt",
    "xaudxbfx": "WWTreasureHunt",
    "xaudxb": "WWTreasureHunt",
    "xau dxb": "WWTreasureHunt",
}

# 5. Regex Cleanup Toggles
REMOVE_ALL_LINKS = False
REMOVE_ALL_MENTIONS = False
STRIP_MARKDOWN_LINKS = False  # Converts [text](url) -> text

# 6. Telegram Limits & Catch-Up Polling
MAX_CAPTION_LENGTH = 1024
MAX_MESSAGE_LENGTH = 4096
POLL_INTERVAL_SECONDS = 30
POLL_GRACE_SECONDS = 5


def _api_credential_errors() -> list[str]:
    """Return any configuration errors for API_ID and API_HASH."""
    if API_ID <= 0 or not API_HASH or API_HASH == "your_api_hash_here":
        return ["API_ID and API_HASH must be set to valid Telegram API credentials in .env."]
    return []


def validate_config() -> None:
    """Validate required environment configuration before connecting to Telegram."""
    errors = _api_credential_errors()

    if not SOURCE_CHANNEL or SOURCE_CHANNEL == "channel_a_username":
        errors.append("SOURCE_CHANNEL must be set in .env (username or -100... numeric ID).")

    if not DESTINATION_CHANNEL or DESTINATION_CHANNEL == "channel_b_username":
        errors.append("DESTINATION_CHANNEL must be set in .env (username or -100... numeric ID).")

    if SOURCE_CHANNEL and DESTINATION_CHANNEL and SOURCE_CHANNEL == DESTINATION_CHANNEL:
        errors.append("SOURCE_CHANNEL and DESTINATION_CHANNEL must be different to avoid a repost loop.")

    if errors:
        raise SystemExit("Configuration error:\n- " + "\n- ".join(errors))


def build_session() -> StringSession | str:
    """Return a StringSession when SESSION_STRING is set, otherwise the local session name."""
    if SESSION_STRING:
        return StringSession(SESSION_STRING)
    return SESSION_NAME


def _matches_keyword(text: str, keyword: str) -> bool:
    """Return True if keyword appears in text on non-word boundaries (case-insensitive)."""
    return bool(re.search(rf"(?<!\w){re.escape(keyword)}(?!\w)", text, re.IGNORECASE))


def passes_filters(raw_text: str | None) -> bool:
    """Return True if message text passes blocked and required keyword filters."""
    text = raw_text or ""
    if any(_matches_keyword(text, word) for word in BLOCKED_KEYWORDS):
        return False
    if REQUIRED_KEYWORDS and not any(_matches_keyword(text, word) for word in REQUIRED_KEYWORDS):
        return False
    return True


def clean_text(text: str | None) -> str:
    """Apply string replacements and optional regex cleanups to message text."""
    if not text:
        return ""

    # Unwrap markdown links pointing to the source channel before stripping its URL
    text = re.sub(r"\[([^\]]+)\]\([^)]*xaudxbfx[^)]*\)", r"\1", text, flags=re.IGNORECASE)

    # Normalize any @xaudxb* mention (e.g. @xaudxbsupport, @xaudxbvip) before substring replacements
    text = re.sub(r"@xaudxb\w*", "@WWTreasureHunt", text, flags=re.IGNORECASE)

    for old, new in REPLACEMENTS.items():
        text = re.sub(re.escape(old), lambda _: new, text, flags=re.IGNORECASE)

    if STRIP_MARKDOWN_LINKS:
        text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)

    if REMOVE_ALL_LINKS:
        text = re.sub(r"https?://\S+|t\.me/\S+", "", text)

    if REMOVE_ALL_MENTIONS:
        text = re.sub(r"@\w+", "", text)

    return re.sub(r"\n{3,}", "\n\n", text).strip()


def classify_media(media) -> str | None:
    """Classify Telethon message.media into 'photo', 'gif', 'sticker', 'video', 'other', or None."""
    if media is None or isinstance(media, MessageMediaWebPage):
        return None

    if isinstance(media, MessageMediaPhoto):
        return "photo"

    if isinstance(media, MessageMediaDocument):
        doc = getattr(media, "document", None)
        attrs = getattr(doc, "attributes", None) or []
        mime = (getattr(doc, "mime_type", "") or "").lower()

        if any(isinstance(attr, DocumentAttributeAnimated) for attr in attrs) or mime == "image/gif":
            return "gif"
        if any(isinstance(attr, DocumentAttributeSticker) for attr in attrs):
            return "sticker"
        if mime.startswith("image/"):
            return "photo"
        if any(isinstance(attr, DocumentAttributeVideo) for attr in attrs) or mime.startswith("video/"):
            return "video"
        return "other"

    return "other"


def is_media_allowed(media_kind: str | None) -> bool:
    """Return True if the classified media kind is allowed to be forwarded."""
    if media_kind is None:
        return True
    allowed_map = {
        "photo": ALLOW_PHOTOS,
        "gif": ALLOW_GIFS,
        "video": ALLOW_VIDEOS,
        "sticker": ALLOW_STICKERS,
        "other": ALLOW_OTHER_MEDIA,
    }
    return allowed_map.get(media_kind, ALLOW_OTHER_MEDIA)


def crop_image_bytes(image_bytes: bytes) -> io.BytesIO:
    """Crop percentage margins off an image in memory and return a JPEG BytesIO buffer."""
    with Image.open(io.BytesIO(image_bytes)) as img:
        img = ImageOps.exif_transpose(img)
        width, height = img.size

        left = int(round(width * CROP_LEFT_PCT))
        top = int(round(height * CROP_TOP_PCT))
        right = width - int(round(width * CROP_RIGHT_PCT))
        bottom = height - int(round(height * CROP_BOTTOM_PCT))

        if right <= left or bottom <= top:
            raise ValueError(
                f"Invalid crop bounds ({left}, {top}, {right}, {bottom}) for image size {width}x{height}."
            )

        cropped = img.crop((left, top, right, bottom))
        if cropped.mode != "RGB":
            cropped = cropped.convert("RGB")

        out = io.BytesIO()
        cropped.save(out, format="JPEG", quality=92)
        out.name = "image.jpg"
        out.seek(0)
        return out


async def prepare_photo_file(client: TelegramClient, message) -> io.BytesIO:
    """Download a photo message into memory and return its cropped JPEG buffer."""
    raw_bytes = await client.download_media(message, file=bytes)
    if not raw_bytes:
        raise ValueError("Failed to download photo media for cropping")
    return await asyncio.to_thread(crop_image_bytes, raw_bytes)


def split_text_chunks(text: str, max_len: int = MAX_MESSAGE_LENGTH) -> list[str]:
    """Split text into chunks of at most max_len characters on natural boundaries."""
    if not text:
        return []

    chunks: list[str] = []
    remaining = text
    while len(remaining) > max_len:
        window = remaining[: max_len + 1]
        split_at = -1
        for sep in ("\n\n", "\n", " "):
            idx = window.rfind(sep)
            if idx > 0:
                split_at = idx
                break

        if split_at <= 0:
            split_at = max_len

        chunk = remaining[:split_at].rstrip()
        if chunk:
            chunks.append(chunk)
        remaining = remaining[split_at:].lstrip()

    if remaining.strip():
        chunks.append(remaining.strip())
    return chunks


def _rewind_files(media_file) -> None:
    """Reset any in-memory file buffers back to offset 0 before a retry upload."""
    items = media_file if isinstance(media_file, list) else [media_file]
    for item in items:
        if hasattr(item, "seek"):
            item.seek(0)


async def send_media_and_text(
    client: TelegramClient,
    dest_entity,
    *,
    media_file,
    text: str,
    is_album: bool,
) -> None:
    """Send media and text, splitting long captions into media followed by text chunks."""
    if media_file is None:
        for chunk in split_text_chunks(text):
            await client.send_message(dest_entity, message=chunk, link_preview=False)
        return

    async def _send_media(caption_text: str) -> None:
        if is_album:
            await client.send_file(dest_entity, file=media_file, caption=caption_text)
        else:
            await client.send_message(
                dest_entity,
                message=caption_text,
                file=media_file,
                link_preview=False,
            )

    if len(text) <= MAX_CAPTION_LENGTH:
        try:
            await _send_media(text)
            return
        except MediaCaptionTooLongError:
            _rewind_files(media_file)

    await _send_media("")
    for chunk in split_text_chunks(text):
        await client.send_message(dest_entity, message=chunk, link_preview=False)


@dataclass
class ForwardState:
    """Tracks processed message/album IDs and last polled ID to prevent duplicates."""

    last_seen_id: int = 0
    max_entries: int = 1000
    seen_message_ids: set[int] = field(default_factory=set)
    seen_message_order: deque[int] = field(default_factory=deque)
    seen_grouped_ids: set[int] = field(default_factory=set)
    seen_grouped_order: deque[int] = field(default_factory=deque)

    @staticmethod
    def _remember(seen_set: set[int], seen_order: deque[int], item_id: int, limit: int) -> None:
        if item_id in seen_set:
            return
        if len(seen_order) >= limit:
            oldest = seen_order.popleft()
            seen_set.discard(oldest)
        seen_set.add(item_id)
        seen_order.append(item_id)

    def has_message(self, msg_id: int) -> bool:
        return msg_id in self.seen_message_ids

    def mark_message(self, msg_id: int) -> None:
        self._remember(self.seen_message_ids, self.seen_message_order, msg_id, self.max_entries)

    def has_group(self, grouped_id: int) -> bool:
        return grouped_id in self.seen_grouped_ids

    def mark_group(self, grouped_id: int) -> None:
        self._remember(self.seen_grouped_ids, self.seen_grouped_order, grouped_id, self.max_entries)


def _extract_album_texts(messages: list) -> tuple[str, str]:
    """Return (text, raw_text) from the first captioned message in an album."""
    text = next((getattr(m, "text", "") for m in messages if getattr(m, "text", "")), "")
    raw_text = next((getattr(m, "raw_text", "") for m in messages if getattr(m, "raw_text", "")), "")
    return text or "", raw_text or ""


async def process_album(
    client: TelegramClient,
    dest_entity,
    grouped_id: int,
    messages: list,
    state: ForwardState,
    *,
    raw_text: str | None = None,
    text: str | None = None,
    source_label: str = "live",
) -> None:
    """Filter, crop, and repost an album once, deduplicating by grouped_id."""
    if state.has_group(grouped_id):
        return
    state.mark_group(grouped_id)
    for m in messages:
        if getattr(m, "id", None) is not None:
            state.mark_message(m.id)

    if not ALLOW_ALBUMS:
        print(f"Skipped album {grouped_id} (albums blocked)", flush=True)
        return

    if not all(is_media_allowed(classify_media(getattr(m, "media", None))) for m in messages):
        print(f"Skipped album {grouped_id} (media blocked)", flush=True)
        return

    fallback_text, fallback_raw = _extract_album_texts(messages)
    effective_raw = fallback_raw if raw_text is None else raw_text
    effective_text = fallback_text if text is None else text

    if not passes_filters(effective_raw):
        print(f"Skipped album {grouped_id} (filtered)", flush=True)
        return

    modified_caption = clean_text(effective_text)

    try:
        files_to_send = []
        for m in messages:
            if classify_media(getattr(m, "media", None)) == "photo" and AUTO_CROP_PHOTOS:
                files_to_send.append(await prepare_photo_file(client, m))
            else:
                files_to_send.append(m)

        await send_media_and_text(
            client,
            dest_entity,
            media_file=files_to_send,
            text=modified_caption,
            is_album=True,
        )
        prefix = "[catch-up] " if source_label != "live" else ""
        print(f"{prefix}Reposted album {grouped_id} ({len(messages)} items)", flush=True)
    except Exception as e:
        print(f"Error reposting album {grouped_id}: {e}", flush=True)


async def process_single_message(
    client: TelegramClient,
    dest_entity,
    message,
    state: ForwardState,
    *,
    raw_text: str | None = None,
    source_label: str = "live",
) -> None:
    """Filter, crop, and repost a single message once, deduplicating by message.id."""
    msg_id = message.id
    if state.has_message(msg_id):
        return
    state.mark_message(msg_id)

    media_kind = classify_media(message.media)
    if not is_media_allowed(media_kind):
        print(f"Skipped message {msg_id} ({media_kind} blocked)", flush=True)
        return

    effective_raw = getattr(message, "raw_text", None) if raw_text is None else raw_text
    if not passes_filters(effective_raw):
        print(f"Skipped message {msg_id} (filtered)", flush=True)
        return

    modified_text = clean_text(message.text)

    # Link previews arrive as MessageMediaWebPage (classified as None), not a file
    media = None if media_kind is None else message.media

    # Skip if nothing remains to send
    if not modified_text and not media:
        return

    try:
        if media_kind == "photo" and AUTO_CROP_PHOTOS:
            media = await prepare_photo_file(client, message)

        await send_media_and_text(
            client,
            dest_entity,
            media_file=media,
            text=modified_text,
            is_album=False,
        )
        prefix = "[catch-up] " if source_label != "live" else ""
        print(f"{prefix}Reposted message {msg_id}", flush=True)
    except Exception as e:
        print(f"Error reposting message {msg_id}: {e}", flush=True)


async def resolve_channel(client: TelegramClient, channel: int | str):
    """Resolve a channel username or numeric ID, refreshing dialogs if needed."""
    try:
        return await client.get_entity(channel)
    except ValueError:
        await client.get_dialogs()
        return await client.get_entity(channel)


def register_handlers(
    client: TelegramClient,
    source_entity,
    dest_entity,
    state: ForwardState | None = None,
):
    """Register album and single-message forwarding handlers on the Telethon client."""
    active_state = state if state is not None else ForwardState()

    @client.on(events.Album(chats=source_entity))
    async def album_handler(event):
        """Handle multi-photo/video albums as a single grouped post."""
        await process_album(
            client,
            dest_entity,
            event.grouped_id,
            list(event.messages),
            active_state,
            raw_text=event.raw_text,
            text=event.text,
            source_label="live",
        )

    @client.on(events.NewMessage(chats=source_entity))
    async def message_handler(event):
        """Handle standalone text messages and single-media posts."""
        # Skip messages that belong to an album (handled by album_handler)
        if event.message.grouped_id:
            return

        await process_single_message(
            client,
            dest_entity,
            event.message,
            active_state,
            raw_text=event.raw_text,
            source_label="live",
        )

    return album_handler, message_handler


async def poll_once(
    client: TelegramClient,
    source_entity,
    dest_entity,
    state: ForwardState,
) -> None:
    """Fetch recent messages newer than last_seen_id and forward any missed ones."""
    messages = await client.get_messages(source_entity, min_id=state.last_seen_id, limit=20)
    if not messages:
        return

    ordered = sorted((m for m in messages if m is not None), key=lambda m: m.id)
    now = datetime.now(timezone.utc)

    eligible: list = []
    for m in ordered:
        msg_date = getattr(m, "date", None)
        if msg_date is not None:
            aware_date = msg_date if msg_date.tzinfo else msg_date.replace(tzinfo=timezone.utc)
            if (now - aware_date).total_seconds() < POLL_GRACE_SECONDS:
                break
        eligible.append(m)

    if not eligible:
        return

    grouped_buckets: dict[int, list] = {}
    dispatch_order: list[tuple[str, object]] = []

    for m in eligible:
        gid = getattr(m, "grouped_id", None)
        if gid:
            if gid not in grouped_buckets:
                grouped_buckets[gid] = []
                dispatch_order.append(("album", gid))
            grouped_buckets[gid].append(m)
        else:
            dispatch_order.append(("single", m))

    for kind, item in dispatch_order:
        if kind == "album":
            await process_album(
                client,
                dest_entity,
                item,
                grouped_buckets[item],
                state,
                source_label="catch-up",
            )
        else:
            await process_single_message(
                client,
                dest_entity,
                item,
                state,
                source_label="catch-up",
            )

    state.last_seen_id = max(state.last_seen_id, eligible[-1].id)


async def poll_missed_messages(
    client: TelegramClient,
    source_entity,
    dest_entity,
    state: ForwardState,
) -> None:
    """Periodically poll for messages dropped by Telegram's live update stream."""
    while True:
        await asyncio.sleep(POLL_INTERVAL_SECONDS)
        try:
            await poll_once(client, source_entity, dest_entity, state)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            print(f"Catch-up poll error: {e}", flush=True)


def render_qr_terminal(url: str) -> None:
    """Render a Telegram login URL as an inverted ASCII/Unicode QR code for dark terminals."""
    qr = qrcode.QRCode(border=2)
    qr.add_data(url)
    qr.make(fit=True)
    qr.print_ascii(invert=True)


async def _sign_in_2fa(client: TelegramClient) -> None:
    """Prompt for Telegram Two-Step Verification password and sign in."""
    while True:
        password = getpass.getpass("Two-Step Verification password: ")
        try:
            await client.sign_in(password=password)
            return
        except PasswordHashInvalidError:
            print("Incorrect password, please try again.", flush=True)


async def login_with_qr(client: TelegramClient) -> None:
    """Authenticate by displaying a scannable Telegram QR code in the terminal."""
    qr_login = await client.qr_login()
    print(
        "Open Telegram on your phone -> Settings -> Devices -> Link Desktop Device, "
        "then scan this QR code:",
        flush=True,
    )
    while True:
        render_qr_terminal(qr_login.url)
        try:
            await qr_login.wait()
            break
        except asyncio.TimeoutError:
            print("QR code expired, generating a new one...", flush=True)
            await qr_login.recreate()
        except SessionPasswordNeededError:
            await _sign_in_2fa(client)
            break


async def login_with_phone(client: TelegramClient) -> None:
    """Authenticate via phone number verification code (and optional 2FA password)."""
    phone = input("Please enter your phone (with country code, e.g., +254...): ").strip()
    sent = await client.send_code_request(phone)
    print(f"Code requested (delivery method: {type(sent.type).__name__})", flush=True)
    code = input("Please enter the code you received: ").strip()
    try:
        await client.sign_in(phone=phone, code=code)
    except SessionPasswordNeededError:
        await _sign_in_2fa(client)


async def ensure_authorized(client: TelegramClient, allow_interactive: bool = True) -> None:
    """Connect the client and run interactive QR or phone login if not yet authorized."""
    await client.connect()
    if await client.is_user_authorized():
        return

    if SESSION_STRING and not allow_interactive:
        raise SystemExit(
            "SESSION_STRING is invalid or revoked. Generate a new one with: "
            "python forwarder.py --generate-session"
        )

    if not sys.stdin.isatty():
        raise SystemExit(
            "Telegram session is not authorized and no interactive terminal is available. "
            "Set SESSION_STRING in your environment variables."
        )

    choice = input(
        "Choose login method — [1] QR Code (recommended, scan in Telegram app) or [2] Phone code [1]: "
    ).strip()
    if choice == "2":
        await login_with_phone(client)
    else:
        await login_with_qr(client)


def export_session() -> None:
    """Export an existing local SQLite session file as a Telethon StringSession."""
    sqlite_session = SQLiteSession(SESSION_NAME)
    try:
        session_string = StringSession.save(sqlite_session)
    finally:
        sqlite_session.close()

    if not session_string:
        raise SystemExit(
            f"No authorized local session found in '{SESSION_NAME}.session'. "
            "Run 'python forwarder.py --generate-session' to sign in and create a SESSION_STRING."
        )

    print("SESSION_STRING (keep this secret; do not run local and Render simultaneously with it):")
    print(session_string)


async def generate_session() -> None:
    """Interactively sign in with a fresh StringSession and print it for headless deploys."""
    errors = _api_credential_errors()
    if errors:
        raise SystemExit("Configuration error:\n- " + "\n- ".join(errors))

    client = TelegramClient(StringSession(), API_ID, API_HASH)
    try:
        await ensure_authorized(client, allow_interactive=True)
        me = await client.get_me()
        print(f"\nSigned in as {utils.get_display_name(me)}")
        print("SESSION_STRING (add this to Render Environment Variables; keep it secret):")
        print(client.session.save())
    finally:
        await client.disconnect()


async def main() -> None:
    """Initialize TelegramClient inside the active event loop and run until disconnected."""
    validate_config()

    client = TelegramClient(build_session(), API_ID, API_HASH)
    await ensure_authorized(client, allow_interactive=not bool(SESSION_STRING))

    me = await client.get_me()
    print(f"Signed in as {utils.get_display_name(me)}", flush=True)

    source_entity = await resolve_channel(client, SOURCE_CHANNEL)
    dest_entity = await resolve_channel(client, DESTINATION_CHANNEL)

    state = ForwardState()
    latest = await client.get_messages(source_entity, limit=1)
    state.last_seen_id = latest[0].id if latest else 0

    register_handlers(client, source_entity, dest_entity, state)

    source_name = utils.get_display_name(source_entity)
    source_id = utils.get_peer_id(source_entity)
    dest_name = utils.get_display_name(dest_entity)
    dest_id = utils.get_peer_id(dest_entity)
    print(
        f"Listening to {source_name} ({source_id}) -> reposting to {dest_name} ({dest_id})...",
        flush=True,
    )

    poller_task = asyncio.create_task(poll_missed_messages(client, source_entity, dest_entity, state))
    try:
        await client.run_until_disconnected()
    finally:
        poller_task.cancel()
        await asyncio.gather(poller_task, return_exceptions=True)


if __name__ == "__main__":
    if "--export-session" in sys.argv[1:]:
        export_session()
    elif "--generate-session" in sys.argv[1:]:
        asyncio.run(generate_session())
    else:
        asyncio.run(main())
