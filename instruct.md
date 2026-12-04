# Telegram Channel Auto-Forwarder (Userbot)

## Objective
Build a Python automation script using **Telethon** (Telegram Client API / MTProto) that listens to a source Telegram channel (**Channel A**, which we do not own) and automatically reposts new messages and multi-media albums to a destination channel (**Channel B**, where our account is an admin).

The script must support:
- Keyword filtering (required keywords and blocked keywords).
- Text/caption cleanup (string replacements, optional link/mention removal).
- Proper album (media group) handling so multi-photo/video posts are sent as a single album without duplicates.

## Project Structure
Create the following files in the workspace root:
- `requirements.txt`
- `.env.example` (and `.env` for local secrets)
- `.gitignore`
- `forwarder.py`

## 1. Dependencies (`requirements.txt`)
```text
telethon>=1.36.0
python-dotenv>=1.0.1
```

## 2. Environment Configuration (`.env.example`)
```env
API_ID=12345678
API_HASH=your_api_hash_here
SOURCE_CHANNEL=channel_a_username
DESTINATION_CHANNEL=channel_b_username
SESSION_NAME=forwarder_session
```
*Note: For private channels without a `@username`, use the numeric ID starting with `-100` (e.g., `-1001234567890`).*

## 3. Git Ignore (`.gitignore`)
Ensure session files and secrets are never committed:
```text
.env
*.session
*.session-journal
__pycache__/
venv/
```

## 4. Implementation (`forwarder.py`)
Create `forwarder.py` with the following logic:

```python
import os
import re
from dotenv import load_dotenv
from telethon import TelegramClient, events

load_dotenv()

def parse_channel(value: str):
    """Convert numeric channel IDs (e.g., -100...) to int, keep usernames as str."""
    value = value.strip()
    try:
        return int(value)
    except ValueError:
        return value

# 1. API Credentials & Channels
API_ID = int(os.getenv("API_ID", "0"))
API_HASH = os.getenv("API_HASH", "")
SOURCE_CHANNEL = parse_channel(os.getenv("SOURCE_CHANNEL", ""))
DESTINATION_CHANNEL = parse_channel(os.getenv("DESTINATION_CHANNEL", ""))
SESSION_NAME = os.getenv("SESSION_NAME", "forwarder_session")

# 2. Filtering Rules (case-insensitive)
REQUIRED_KEYWORDS = []  # Leave empty to allow all; e.g., ["breaking", "alert"]
BLOCKED_KEYWORDS = ["sponsored", "ad", "giveaway"]

# 3. Text Replacements (Exact match -> Replacement)
REPLACEMENTS = {
    "@channel_a_username": "@channel_b_username",
    "Join us here!": "",
}

# 4. Regex Cleanup Toggles
REMOVE_ALL_LINKS = False
REMOVE_ALL_MENTIONS = False
STRIP_MARKDOWN_LINKS = False  # Converts [text](url) -> text

client = TelegramClient(SESSION_NAME, API_ID, API_HASH)


def passes_filters(raw_text: str) -> bool:
    text_lower = (raw_text or "").lower()
    if any(word.lower() in text_lower for word in BLOCKED_KEYWORDS):
        return False
    if REQUIRED_KEYWORDS and not any(word.lower() in text_lower for word in REQUIRED_KEYWORDS):
        return False
    return True


def clean_text(text: str) -> str:
    if not text:
        return ""

    for old, new in REPLACEMENTS.items():
        text = text.replace(old, new)

    if STRIP_MARKDOWN_LINKS:
        text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)

    if REMOVE_ALL_LINKS:
        text = re.sub(r"https?://\S+|t\.me/\S+", "", text)

    if REMOVE_ALL_MENTIONS:
        text = re.sub(r"@\w+", "", text)

    return re.sub(r"\n{3,}", "\n\n", text).strip()


@client.on(events.Album(chats=SOURCE_CHANNEL))
async def album_handler(event):
    """Handles multi-photo/video albums as a single grouped post."""
    if not passes_filters(event.raw_text):
        print(f"Skipped album {event.grouped_id} (filtered)")
        return

    modified_caption = clean_text(event.text)

    try:
        await client.send_file(
            DESTINATION_CHANNEL,
            file=event.messages,
            caption=modified_caption,
        )
        print(f"Reposted album {event.grouped_id} ({len(event.messages)} items)")
    except Exception as e:
        print(f"Error reposting album {event.grouped_id}: {e}")


@client.on(events.NewMessage(chats=SOURCE_CHANNEL))
async def message_handler(event):
    """Handles standalone text messages and single-media posts."""
    # Skip messages that belong to an album (handled by album_handler)
    if event.message.grouped_id:
        return

    if not passes_filters(event.raw_text):
        print(f"Skipped message {event.message.id} (filtered)")
        return

    modified_text = clean_text(event.message.text)

    # Skip if nothing remains to send
    if not modified_text and not event.message.media:
        return

    try:
        await client.send_message(
            DESTINATION_CHANNEL,
            message=modified_text,
            file=event.message.media,
            link_preview=False,
        )
        print(f"Reposted message {event.message.id}")
    except Exception as e:
        print(f"Error reposting message {event.message.id}: {e}")


if __name__ == "__main__":
    print(f"Listening to {SOURCE_CHANNEL} -> reposting to {DESTINATION_CHANNEL}...")
    client.start()
    client.run_until_disconnected()
```

## 5. Setup & Execution Steps
1. Create a virtual environment and install dependencies:
   ```bash
   python -m venv venv
   source venv/bin/activate  # On Windows: venv\Scripts\activate
   pip install -r requirements.txt
   ```
2. Copy `.env.example` to `.env` and populate `API_ID`, `API_HASH` (from https://my.telegram.org), `SOURCE_CHANNEL`, and `DESTINATION_CHANNEL`.
3. Ensure the Telegram account is subscribed to `SOURCE_CHANNEL` and is an admin with posting rights in `DESTINATION_CHANNEL`.
4. Run the script:
   ```bash
   python forwarder.py
   ```
5. Complete the one-time interactive Telegram login prompt in the terminal (phone number + login code). Subsequent runs will reuse the generated `.session` file automatically.
