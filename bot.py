import asyncio
import io
import json
import os
import tempfile
import threading
from collections import defaultdict
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib import error, parse, request

import assemblyai as aai
from telegram import Update
from telegram.ext import ApplicationBuilder, CommandHandler, ContextTypes, MessageHandler, filters

BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
ALLOWED_USER_ID = int(os.environ["ALLOWED_USER_ID"])

CONFIG_FILE = Path("bot_config.json")
AAI_LOCK = threading.Lock()


@dataclass
class QueuedFile:
    file_id: str
    raw_name: str
    chat_id: int
    reply_to_message_id: int


BATCH_MODE: dict[int, bool] = defaultdict(bool)
BATCH_QUEUE: dict[int, list[QueuedFile]] = defaultdict(list)
ALBUM_BUFFERS: dict[str, list[QueuedFile]] = defaultdict(list)
ALBUM_TASKS: dict[str, asyncio.Task] = {}
PROCESSING_LOCK: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)


# --- Render Web Service Health Server ---
class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"OK")

    def log_message(self, format, *args):
        pass


def start_health_server() -> None:
    port = int(os.environ.get("PORT", "10000"))
    server = ThreadingHTTPServer(("0.0.0.0", port), HealthHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()


# --- Local Config Helpers (Supabase creds) ---
def _load_config() -> dict:
    if not CONFIG_FILE.exists():
        return {}
    try:
        return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_config(data: dict) -> None:
    CONFIG_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")


def _is_authorized(update: Update) -> bool:
    user = update.effective_user
    return bool(user and user.id == ALLOWED_USER_ID)


def _mask(value: str) -> str:
    return f"{value[:4]}...{value[-4:]}" if len(value) > 8 else "****"


# --- Supabase REST Helpers ---
def _sb_headers(sb_key: str) -> dict[str, str]:
    return {
        "apikey": sb_key,
        "Authorization": f"Bearer {sb_key}",
        "Content-Type": "application/json",
        "Prefer": "resolution=merge-duplicates,return=representation",
    }


def _sb_upsert_key(sb_url: str, sb_key: str, user_id: str, aai_key: str) -> None:
    endpoint = f"{sb_url.rstrip('/')}/rest/v1/user_keys?on_conflict=telegram_user_id"
    payload = json.dumps(
        [{"telegram_user_id": user_id, "assemblyai_api_key": aai_key}]
    ).encode("utf-8")
    req = request.Request(endpoint, data=payload, headers=_sb_headers(sb_key), method="POST")
    with request.urlopen(req, timeout=15) as resp:
        resp.read()


def _sb_get_key(sb_url: str, sb_key: str, user_id: str) -> str | None:
    query = parse.urlencode({"telegram_user_id": f"eq.{user_id}", "select": "assemblyai_api_key"})
    endpoint = f"{sb_url.rstrip('/')}/rest/v1/user_keys?{query}"
    req = request.Request(endpoint, headers=_sb_headers(sb_key), method="GET")
    with request.urlopen(req, timeout=15) as resp:
        rows = json.loads(resp.read().decode("utf-8"))
    if rows:
        return rows[0].get("assemblyai_api_key")
    return None


def _sb_delete_key(sb_url: str, sb_key: str, user_id: str) -> None:
    query = parse.urlencode({"telegram_user_id": f"eq.{user_id}"})
    endpoint = f"{sb_url.rstrip('/')}/rest/v1/user_keys?{query}"
    req = request.Request(endpoint, headers=_sb_headers(sb_key), method="DELETE")
    with request.urlopen(req, timeout=15) as resp:
        resp.read()


def _get_supabase_creds() -> tuple[str, str] | None:
    cfg = _load_config()
    sb = cfg.get("supabase") or {}
    url = (sb.get("url") or "").strip()
    key = (sb.get("key") or "").strip()
    if not url or not key:
        return None
    return url, key


async def _try_delete_message(update: Update) -> None:
    try:
        await update.message.delete()
    except Exception:
        pass


# --- Bot Commands ---
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_authorized(update):
        await update.message.reply_text("Unauthorized.")
        return

    await update.message.reply_text(
        "Commands:\n"
        "/setsb <url> <key> - Supabase save karein\n"
        "/sbstatus - Supabase status\n"
        "/delsb - Supabase config hatayein\n"
        "/setkey <api_key> - AssemblyAI key save karein\n"
        "/keystatus - AssemblyAI key status\n"
        "/delkey - AssemblyAI key hatayein\n"
        "/batch - Batch mode ON/OFF karein\n"
        "/done - Batch queue ki files transcribe karein\n"
        "/clearbatch - Batch queue clear karein\n\n"
        "Single file ya multiple files bhejein — .txt mil jayegi."
    )


async def set_sb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_authorized(update):
        return
    if len(context.args) < 2:
        await update.message.reply_text("Use: /setsb <supabase_url> <supabase_key>")
        return

    sb_url = context.args[0].strip()
    sb_key = context.args[1].strip()

    cfg = _load_config()
    cfg["supabase"] = {"url": sb_url, "key": sb_key}
    _save_config(cfg)
    await _try_delete_message(update)

    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text="Supabase config save ho gayi. (Chat mein key dikhe to manually delete kar lein.)",
    )


async def sb_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_authorized(update):
        return
    creds = _get_supabase_creds()
    if not creds:
        await update.message.reply_text("Supabase set nahi hai.")
        return
    url, key = creds
    await update.message.reply_text(f"Supabase set hai: {url} | Key: {_mask(key)}")


async def del_sb(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_authorized(update):
        return
    cfg = _load_config()
    cfg.pop("supabase", None)
    _save_config(cfg)
    await update.message.reply_text("Supabase config delete ho gayi.")


async def set_key(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_authorized(update):
        return
    if not context.args:
        await update.message.reply_text("Use: /setkey <assemblyai_api_key>")
        return

    creds = _get_supabase_creds()
    if not creds:
        await update.message.reply_text("Pehle /setsb <url> <key> se Supabase add karein.")
        return

    aai_key = context.args[0].strip()
    user_id = str(update.effective_user.id)

    try:
        await asyncio.to_thread(_sb_upsert_key, creds[0], creds[1], user_id, aai_key)
    except error.HTTPError as e:
        await update.message.reply_text(
            f"Supabase error ({e.code}): {e.read().decode('utf-8', 'ignore')}"
        )
        return
    except Exception as e:
        await update.message.reply_text(f"Error: {e}")
        return

    await _try_delete_message(update)
    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text="AssemblyAI key Supabase mein save ho gayi.",
    )


async def key_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_authorized(update):
        return
    creds = _get_supabase_creds()
    if not creds:
        await update.message.reply_text("Pehle /setsb se Supabase set karein.")
        return

    try:
        key = await asyncio.to_thread(_sb_get_key, creds[0], creds[1], str(update.effective_user.id))
    except Exception as e:
        await update.message.reply_text(f"Error: {e}")
        return

    if not key:
        await update.message.reply_text("Koi AssemblyAI key saved nahi hai.")
        return
    await update.message.reply_text(f"AssemblyAI key set hai: {_mask(key)}")


async def del_key(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_authorized(update):
        return
    creds = _get_supabase_creds()
    if not creds:
        await update.message.reply_text("Pehle /setsb se Supabase set karein.")
        return

    try:
        await asyncio.to_thread(_sb_delete_key, creds[0], creds[1], str(update.effective_user.id))
    except Exception as e:
        await update.message.reply_text(f"Error: {e}")
        return

    await update.message.reply_text("AssemblyAI key Supabase se delete ho gayi.")


async def toggle_batch(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_authorized(update):
        return
    uid = update.effective_user.id
    BATCH_MODE[uid] = not BATCH_MODE[uid]
    state = "ON" if BATCH_MODE[uid] else "OFF"
    pending = len(BATCH_QUEUE[uid])
    await update.message.reply_text(
        f"Batch mode: {state} (Queue mein {pending} files). "
        "Files bhej kar /done dabayein."
    )


async def clear_batch(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_authorized(update):
        return
    uid = update.effective_user.id
    count = len(BATCH_QUEUE[uid])
    BATCH_QUEUE[uid].clear()
    await update.message.reply_text(f"Batch queue clear ho gayi ({count} files removed).")


# --- Transcription (Plain Text, No Speaker Labels) ---
def _transcribe_file(file_path: str, api_key: str) -> str:
    config = aai.TranscriptionConfig(
        speaker_labels=False,
        language_detection=True,
    )
    with AAI_LOCK:
        aai.settings.api_key = api_key
        transcript = aai.Transcriber().transcribe(file_path, config=config)

    if transcript.status == aai.TranscriptStatus.error:
        raise RuntimeError(transcript.error or "Transcription failed.")

    return transcript.text or "(No speech detected)"


async def _get_user_aai_key(update: Update) -> str | None:
    creds = _get_supabase_creds()
    if not creds:
        await update.message.reply_text("Pehle /setsb <url> <key> set karein.")
        return None

    user_id = str(update.effective_user.id)
    try:
        api_key = await asyncio.to_thread(_sb_get_key, creds[0], creds[1], user_id)
    except Exception as e:
        await update.message.reply_text(f"Supabase read error: {e}")
        return None

    if not api_key:
        await update.message.reply_text("Pehle /setkey <api_key> set karein.")
        return None
    return api_key


async def _process_single_item(
    context: ContextTypes.DEFAULT_TYPE,
    item: QueuedFile,
    api_key: str,
) -> tuple[str, bool]:
    base_name = Path(item.raw_name).stem or "transcript"
    suffix = Path(item.raw_name).suffix or ".ogg"
    tmp_path = None

    try:
        tg_file = await context.bot.get_file(item.file_id)
        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
            tmp_path = tmp.name
        await tg_file.download_to_drive(custom_path=tmp_path)

        text = await asyncio.to_thread(_transcribe_file, tmp_path, api_key)

        out_name = f"{base_name}.txt"
        txt_bytes = io.BytesIO(text.encode("utf-8"))
        txt_bytes.name = out_name

        await context.bot.send_document(
            chat_id=item.chat_id,
            document=txt_bytes,
            filename=out_name,
            caption=f"Transcript ready: {out_name}",
            reply_to_message_id=item.reply_to_message_id,
        )
        return out_name, True
    except Exception as exc:
        await context.bot.send_message(
            chat_id=item.chat_id,
            text=f"Error ({item.raw_name}): {exc}",
            reply_to_message_id=item.reply_to_message_id,
        )
        return item.raw_name, False
    finally:
        if tmp_path and os.path.exists(tmp_path):
            os.remove(tmp_path)


async def _run_batch(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    items: list[QueuedFile],
) -> None:
    uid = update.effective_user.id
    async with PROCESSING_LOCK[uid]:
        api_key = await _get_user_aai_key(update)
        if not api_key:
            return

        status_msg = await update.message.reply_text(
            f"Batch start: {len(items)} files transcribe ho rahi hain..."
        )
        ok_count = 0
        fail_count = 0

        for idx, item in enumerate(items, start=1):
            await status_msg.edit_text(
                f"Processing {idx}/{len(items)}: {item.raw_name}"
            )
            _, ok = await _process_single_item(context, item, api_key)
            if ok:
                ok_count += 1
            else:
                fail_count += 1

        await status_msg.edit_text(
            f"Batch complete! Success: {ok_count}, Failed: {fail_count}"
        )


async def done_batch(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_authorized(update):
        return
    uid = update.effective_user.id
    items = list(BATCH_QUEUE[uid])
    BATCH_QUEUE[uid].clear()
    BATCH_MODE[uid] = False

    if not items:
        await update.message.reply_text("Batch queue khali hai.")
        return

    await _run_batch(update, context, items)


async def _flush_album(
    album_key: str,
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    await asyncio.sleep(1.5)
    items = ALBUM_BUFFERS.pop(album_key, [])
    ALBUM_TASKS.pop(album_key, None)
    if items:
        await _run_batch(update, context, items)


async def handle_media(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_authorized(update):
        return

    msg = update.message
    media = msg.voice or msg.audio or msg.video or msg.document
    if not media:
        return

    uid = update.effective_user.id
    raw_name = getattr(media, "file_name", None) or "voice_note.ogg"
    item = QueuedFile(
        file_id=media.file_id,
        raw_name=raw_name,
        chat_id=msg.chat_id,
        reply_to_message_id=msg.message_id,
    )

    # 1) Album / multiple selected files
    if msg.media_group_id:
        album_key = f"{uid}:{msg.media_group_id}"
        ALBUM_BUFFERS[album_key].append(item)
        if album_key not in ALBUM_TASKS:
            ALBUM_TASKS[album_key] = asyncio.create_task(
                _flush_album(album_key, update, context)
            )
        return

    # 2) Explicit /batch mode
    if BATCH_MODE[uid]:
        BATCH_QUEUE[uid].append(item)
        await msg.reply_text(
            f"Added to batch ({len(BATCH_QUEUE[uid])}): {raw_name}. "
            "Aur files bhejein ya /done dabayein."
        )
        return

    # 3) Single file mode
    async with PROCESSING_LOCK[uid]:
        api_key = await _get_user_aai_key(update)
        if not api_key:
            return
        status_msg = await msg.reply_text("Downloading and transcribing...")
        await _process_single_item(context, item, api_key)
        try:
            await status_msg.delete()
        except Exception:
            pass


def main() -> None:
    start_health_server()
    app = ApplicationBuilder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("setsb", set_sb))
    app.add_handler(CommandHandler("sbstatus", sb_status))
    app.add_handler(CommandHandler("delsb", del_sb))
    app.add_handler(CommandHandler("setkey", set_key))
    app.add_handler(CommandHandler("keystatus", key_status))
    app.add_handler(CommandHandler("delkey", del_key))
    app.add_handler(CommandHandler("batch", toggle_batch))
    app.add_handler(CommandHandler("done", done_batch))
    app.add_handler(CommandHandler("clearbatch", clear_batch))
    app.add_handler(
        MessageHandler(
            filters.VOICE | filters.AUDIO | filters.VIDEO | filters.Document.ALL,
            handle_media,
        )
    )
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
