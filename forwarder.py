import asyncio
import getpass
import os
import re
import qrcode
from dotenv import load_dotenv
from telethon import TelegramClient, events, utils
from telethon.errors import PasswordHashInvalidError, SessionPasswordNeededError
from telethon.tl.types import MessageMediaWebPage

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

# 2. Filtering Rules (case-insensitive whole-word matching)
REQUIRED_KEYWORDS: list[str] = []  # Leave empty to allow all; e.g., ["breaking", "alert"]
BLOCKED_KEYWORDS: list[str] = []  # e.g., ["sponsored", "giveaway"]

# 3. Text Replacements (case-insensitive match -> replacement; longest patterns first)
REPLACEMENTS: dict[str, str] = {
    "https://t.me/xaudxbfx": "",
    "http://t.me/xaudxbfx": "",
    "t.me/xaudxbfx": "",
    "@xaudxbfx": "",
}

# 4. Regex Cleanup Toggles
REMOVE_ALL_LINKS = False
REMOVE_ALL_MENTIONS = False
STRIP_MARKDOWN_LINKS = False  # Converts [text](url) -> text


def validate_config() -> None:
    """Validate required environment configuration before connecting to Telegram."""
    errors: list[str] = []

    if API_ID <= 0 or not API_HASH or API_HASH == "your_api_hash_here":
        errors.append("API_ID and API_HASH must be set to valid Telegram API credentials in .env.")

    if not SOURCE_CHANNEL or SOURCE_CHANNEL == "channel_a_username":
        errors.append("SOURCE_CHANNEL must be set in .env (username or -100... numeric ID).")

    if not DESTINATION_CHANNEL or DESTINATION_CHANNEL == "channel_b_username":
        errors.append("DESTINATION_CHANNEL must be set in .env (username or -100... numeric ID).")

    if SOURCE_CHANNEL and DESTINATION_CHANNEL and SOURCE_CHANNEL == DESTINATION_CHANNEL:
        errors.append("SOURCE_CHANNEL and DESTINATION_CHANNEL must be different to avoid a repost loop.")

    if errors:
        raise SystemExit("Configuration error:\n- " + "\n- ".join(errors))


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

    for old, new in REPLACEMENTS.items():
        text = re.sub(re.escape(old), lambda _: new, text, flags=re.IGNORECASE)

    if STRIP_MARKDOWN_LINKS:
        text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)

    if REMOVE_ALL_LINKS:
        text = re.sub(r"https?://\S+|t\.me/\S+", "", text)

    if REMOVE_ALL_MENTIONS:
        text = re.sub(r"@\w+", "", text)

    return re.sub(r"\n{3,}", "\n\n", text).strip()


async def resolve_channel(client: TelegramClient, channel: int | str):
    """Resolve a channel username or numeric ID, refreshing dialogs if needed."""
    try:
        return await client.get_entity(channel)
    except ValueError:
        await client.get_dialogs()
        return await client.get_entity(channel)


def register_handlers(client: TelegramClient, source_entity, dest_entity):
    """Register album and single-message forwarding handlers on the Telethon client."""

    @client.on(events.Album(chats=source_entity))
    async def album_handler(event):
        """Handle multi-photo/video albums as a single grouped post."""
        if not passes_filters(event.raw_text):
            print(f"Skipped album {event.grouped_id} (filtered)", flush=True)
            return

        modified_caption = clean_text(event.text)

        try:
            await client.send_file(
                dest_entity,
                file=event.messages,
                caption=modified_caption,
            )
            print(f"Reposted album {event.grouped_id} ({len(event.messages)} items)", flush=True)
        except Exception as e:
            print(f"Error reposting album {event.grouped_id}: {e}", flush=True)

    @client.on(events.NewMessage(chats=source_entity))
    async def message_handler(event):
        """Handle standalone text messages and single-media posts."""
        # Skip messages that belong to an album (handled by album_handler)
        if event.message.grouped_id:
            return

        if not passes_filters(event.raw_text):
            print(f"Skipped message {event.message.id} (filtered)", flush=True)
            return

        modified_text = clean_text(event.message.text)

        # Link previews arrive as MessageMediaWebPage, which cannot be passed to file=
        media = None if isinstance(event.message.media, MessageMediaWebPage) else event.message.media

        # Skip if nothing remains to send
        if not modified_text and not media:
            return

        try:
            await client.send_message(
                dest_entity,
                message=modified_text,
                file=media,
                link_preview=False,
            )
            print(f"Reposted message {event.message.id}", flush=True)
        except Exception as e:
            print(f"Error reposting message {event.message.id}: {e}", flush=True)

    return album_handler, message_handler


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


async def ensure_authorized(client: TelegramClient) -> None:
    """Connect the client and run interactive QR or phone login if not yet authorized."""
    await client.connect()
    if await client.is_user_authorized():
        return

    choice = input(
        "Choose login method — [1] QR Code (recommended, scan in Telegram app) or [2] Phone code [1]: "
    ).strip()
    if choice == "2":
        await login_with_phone(client)
    else:
        await login_with_qr(client)


async def main() -> None:
    """Initialize TelegramClient inside the active event loop and run until disconnected."""
    validate_config()

    client = TelegramClient(SESSION_NAME, API_ID, API_HASH)
    await ensure_authorized(client)

    me = await client.get_me()
    print(f"Signed in as {utils.get_display_name(me)}", flush=True)

    source_entity = await resolve_channel(client, SOURCE_CHANNEL)
    dest_entity = await resolve_channel(client, DESTINATION_CHANNEL)
    register_handlers(client, source_entity, dest_entity)

    source_name = utils.get_display_name(source_entity)
    source_id = utils.get_peer_id(source_entity)
    dest_name = utils.get_display_name(dest_entity)
    dest_id = utils.get_peer_id(dest_entity)
    print(
        f"Listening to {source_name} ({source_id}) -> reposting to {dest_name} ({dest_id})...",
        flush=True,
    )
    await client.run_until_disconnected()


if __name__ == "__main__":
    asyncio.run(main())
