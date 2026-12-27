# Bot 1 - Speechmatics + Free Translator + Supabase (Pure aiohttp + Telegram Bot API)
# NO Pyrogram, NO API_ID/API_HASH, NO GPU, NO Azure Card Needed!
import asyncio
import json
import os
import re
import shutil
import time
import uuid

import aiohttp
from aiohttp import web
from deep_translator import GoogleTranslator

# ==================== CONFIGURATION ====================
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.environ.get("ADMIN_ID", "0"))
ADMIN_ONLY = os.environ.get("ADMIN_ONLY", "false").lower() == "true"

if not BOT_TOKEN:
    raise RuntimeError("Missing required env var: BOT_TOKEN")

TG_API = f"https://api.telegram.org/bot{BOT_TOKEN}"
TG_FILE_API = f"https://api.telegram.org/file/bot{BOT_TOKEN}"

SPEECHMATICS_API_KEY = os.environ.get("SPEECHMATICS_API_KEY", "").strip()
SPEECHMATICS_REGION = os.environ.get("SPEECHMATICS_REGION", "eu2").strip()
SUPABASE_URL = os.environ.get("SUPABASE_URL", "").strip().rstrip("/")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY", "").strip()

BATCH_DEBOUNCE_SECONDS = 4.0
EPISODE_CONCURRENCY = 3
TRANSLATE_CHUNK_CHARS = 3800
DOWNLOAD_TIMEOUT = 120
JOB_TIMEOUT = 360

WORK_DIR = "/tmp/bot1_sm_work"
LOCAL_CFG_PATH = "/tmp/bot1_sm_config.json"
os.makedirs(WORK_DIR, exist_ok=True)

LANGUAGES = {
    "en": ("English", "en", "Atharv Dev"),
    "hi": ("Hindi", "hi", "अथर्व देव"),
    "ta": ("Tamil", "ta", "வம்சி கதம்பரன்"),
    "bn": ("Bengali", "bn", "অথর্ব দেব"),
    "mr": ("Marathi", "mr", "अथर्व देव"),
    "te": ("Telugu", "te", "అథర్వ దేవ్"),
}
# =======================================================


# -------------------- CONFIG PERSISTENCE --------------------
def _load_local_cfg() -> dict:
    try:
        if os.path.exists(LOCAL_CFG_PATH):
            with open(LOCAL_CFG_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception:
        pass
    return {}


def _save_local_cfg(cfg: dict):
    try:
        with open(LOCAL_CFG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


async def supabase_get(key: str):
    if not SUPABASE_URL or not SUPABASE_KEY:
        return None
    url = f"{SUPABASE_URL}/rest/v1/bot_settings?key=eq.{key}&select=value"
    headers = {
        "apikey": SUPABASE_KEY,
        "Authorization": f"Bearer {SUPABASE_KEY}",
    }
    try:
        async with aiohttp.ClientSession() as sess:
            async with sess.get(url, headers=headers, timeout=aiohttp.ClientTimeout(total=10)) as r:
                if r.status == 200:
                    rows = await r.json()
                    if rows and isinstance(rows, list):
                        return rows[0].get("value")
    except Exception as e:
        print(f"Supabase read warning: {e}", flush=True)
    return None


async def supabase_set(key: str, value: str) -> bool:
    if not SUPABASE_URL or not SUPABASE_KEY:
        return False
    url = f"{SUPABASE_URL}/rest/v1/bot_settings"
    headers = {
        "apikey": SUPABASE_KEY,
        "Authorization": f"Bearer {SUPABASE_KEY}",
        "Content-Type": "application/json",
        "Prefer": "resolution=merge-duplicates",
    }
    payload = [{"key": key, "value": value}]
    try:
        async with aiohttp.ClientSession() as sess:
            async with sess.post(url, headers=headers, json=payload, timeout=aiohttp.ClientTimeout(total=10)) as r:
                return r.status in (200, 201, 204)
    except Exception as e:
        print(f"Supabase write warning: {e}", flush=True)
        return False


async def load_saved_settings():
    global SPEECHMATICS_API_KEY, SPEECHMATICS_REGION
    cfg = _load_local_cfg()
    if not SPEECHMATICS_API_KEY:
        SPEECHMATICS_API_KEY = (await supabase_get("speechmatics_api_key")) or cfg.get("speechmatics_api_key", "")
    saved_reg = (await supabase_get("speechmatics_region")) or cfg.get("speechmatics_region", "")
    if saved_reg:
        SPEECHMATICS_REGION = saved_reg.strip()


async def persist_setting(key: str, value: str) -> bool:
    cfg = _load_local_cfg()
    cfg[key] = value
    _save_local_cfg(cfg)
    return await supabase_set(key, value)


# -------------------- TELEGRAM BOT API HELPERS --------------------
async def tg_call(sess: aiohttp.ClientSession, method: str, payload: dict = None, timeout: int = 30):
    url = f"{TG_API}/{method}"
    try:
        async with sess.post(url, json=payload or {}, timeout=aiohttp.ClientTimeout(total=timeout)) as r:
            data = await r.json()
            if not data.get("ok"):
                print(f"TG {method} error: {data.get('description')}", flush=True)
            return data
    except Exception as e:
        print(f"TG {method} exception: {e}", flush=True)
        return {"ok": False, "description": str(e)}


async def tg_send_message(sess, chat_id, text, reply_markup=None, reply_to_message_id=None):
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "Markdown",
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup
    if reply_to_message_id:
        payload["reply_to_message_id"] = reply_to_message_id
    return await tg_call(sess, "sendMessage", payload)


async def tg_edit_message(sess, chat_id, message_id, text, reply_markup=None):
    payload = {
        "chat_id": chat_id,
        "message_id": message_id,
        "text": text,
        "parse_mode": "Markdown",
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup
    return await tg_call(sess, "editMessageText", payload)


async def tg_delete_message(sess, chat_id, message_id):
    return await tg_call(sess, "deleteMessage", {"chat_id": chat_id, "message_id": message_id})


async def tg_answer_cb(sess, callback_query_id, text="", show_alert=False):
    return await tg_call(
        sess,
        "answerCallbackQuery",
        {"callback_query_id": callback_query_id, "text": text, "show_alert": show_alert},
    )


async def tg_send_document(sess: aiohttp.ClientSession, chat_id, file_path: str, caption: str = ""):
    url = f"{TG_API}/sendDocument"
    form = aiohttp.FormData()
    form.add_field("chat_id", str(chat_id))
    if caption:
        form.add_field("caption", caption)
        form.add_field("parse_mode", "Markdown")
    with open(file_path, "rb") as f:
        data = f.read()
    form.add_field("document", data, filename=os.path.basename(file_path), content_type="text/plain")
    async with sess.post(url, data=form, timeout=aiohttp.ClientTimeout(total=120)) as r:
        return await r.json()


async def tg_download_file(sess: aiohttp.ClientSession, file_id: str, dest_path: str):
    res = await tg_call(sess, "getFile", {"file_id": file_id}, timeout=30)
    if not res.get("ok"):
        raise RuntimeError(f"getFile failed: {res.get('description')}")
    file_path = res["result"]["file_path"]
    dl_url = f"{TG_FILE_API}/{file_path}"
    async with sess.get(dl_url, timeout=aiohttp.ClientTimeout(total=DOWNLOAD_TIMEOUT)) as r:
        if r.status != 200:
            raise RuntimeError(f"File download HTTP {r.status}")
        with open(dest_path, "wb") as f:
            async for chunk in r.content.iter_chunked(65536):
                f.write(chunk)


# -------------------- TEXT HELPERS --------------------
def safe_filename(name: str) -> str:
    return re.sub(r'[\\/*?:"<>|]', "_", name).strip() or "episode"


def extract_ep_number(title: str) -> int:
    t = title or ""
    for pat in (
        r"(?:episode|ep|e)\s*[#:\-._ ]*(\d{1,6})",
        r"^\s*(\d{1,6})\b",
        r"(\d{1,6})",
    ):
        m = re.search(pat, t, re.IGNORECASE)
        if m:
            try:
                return int(m.group(1))
            except ValueError:
                pass
    return 10**12


def apply_tamil_name_replacement(text: str, lang_code: str) -> str:
    if lang_code != "ta":
        return text
    target = LANGUAGES["ta"][2]
    patterns = [
        r"\bAtharva?\s+Dev\b",
        r"\bAtharva?\b",
        r"अथर्वा?\s+देव",
        r"अथर्वा?",
        r"அதர்வ்?\s*தேவ்",
        r"அதர்வா?",
        r"\bVamsi\s+Kadambarayan\b",
        r"\bVamsi\s+Kadambaran\b",
        r"\bVamsi\b",
        r"வம்சி\s+கதம்பராயன்",
    ]
    for pat in patterns:
        text = re.sub(pat, target, text, flags=re.IGNORECASE)
    return text


def strip_foreign_hindi(text: str, lang_code: str) -> str:
    if lang_code not in ("hi", "mr"):
        text = re.sub(r"[\u0900-\u097F]+", " ", text)
    if lang_code in ("ta", "bn", "te"):
        text = re.sub(r"\b[A-Za-z]+\b", " ", text)
    text = re.sub(r"[ \t]+", " ", text)
    return text.strip()


def split_chunks(text: str, max_chars: int = TRANSLATE_CHUNK_CHARS):
    sents = re.split(r"(?<=[.!?।॥\n])\s+", text.strip())
    chunks = []
    cur = ""
    for s in sents:
        s = s.strip()
        if not s:
            continue
        if len(cur) + len(s) + 1 <= max_chars:
            cur = (cur + " " + s).strip()
        else:
            if cur:
                chunks.append(cur)
            if len(s) <= max_chars:
                cur = s
            else:
                for i in range(0, len(s), max_chars):
                    chunks.append(s[i : i + max_chars])
                cur = ""
    if cur:
        chunks.append(cur)
    return chunks


# -------------------- SPEECHMATICS TRANSCRIPTION --------------------
async def speechmatics_transcribe(audio_path: str) -> str:
    if not SPEECHMATICS_API_KEY:
        raise RuntimeError("Pehle /setspeechmaticskey AAPKI_KEY bhejein!")

    base_url = f"https://{SPEECHMATICS_REGION}.asr.api.speechmatics.com/v2/jobs"
    headers = {"Authorization": f"Bearer {SPEECHMATICS_API_KEY}"}
    config_json = json.dumps(
        {
            "type": "transcription",
            "transcription_config": {
                "language": "hi",
                "operating_point": "enhanced",
            },
        }
    )

    form = aiohttp.FormData()
    form.add_field("config", config_json, content_type="application/json")
    with open(audio_path, "rb") as f:
        audio_bytes = f.read()
    fname = os.path.basename(audio_path)
    form.add_field("data_file", audio_bytes, filename=fname, content_type="audio/mpeg")

    timeout = aiohttp.ClientTimeout(total=120)
    async with aiohttp.ClientSession(timeout=timeout) as sess:
        async with sess.post(base_url, headers=headers, data=form) as resp:
            body = await resp.text()
            if resp.status not in (200, 201):
                raise RuntimeError(f"Speechmatics submit error ({resp.status}): {body[:220]}")
            job_id = json.loads(body)["id"]

        poll_url = f"{base_url}/{job_id}"
        for _ in range(90):
            await asyncio.sleep(3)
            async with sess.get(poll_url, headers=headers) as pr:
                pdata = await pr.json()
                status = (pdata.get("job") or {}).get("status", "")
                if status == "done":
                    break
                if status in ("rejected", "deleted", "expired"):
                    raise RuntimeError(f"Speechmatics job {status}")
        else:
            raise RuntimeError("Speechmatics polling timeout.")

        tr_url = f"{base_url}/{job_id}/transcript?format=txt"
        async with sess.get(tr_url, headers=headers) as tr:
            if tr.status != 200:
                raise RuntimeError(f"Speechmatics transcript error ({tr.status})")
            text = (await tr.text()).strip()
            if not text:
                raise RuntimeError("Empty transcript returned.")
            return text


# -------------------- FREE TRANSLATION --------------------
def translate_sync(hindi_text: str, lang_code: str) -> str:
    if lang_code == "hi":
        return hindi_text.strip()

    if lang_code == "ta":
        hindi_text = re.sub(r"अथर्वा?\s+देव", "Vamsi Kadambaran", hindi_text)
        hindi_text = re.sub(r"अथर्वा?", "Vamsi", hindi_text)

    _, tgt_code, _ = LANGUAGES[lang_code]
    translator = GoogleTranslator(source="hi", target=tgt_code)
    chunks = split_chunks(hindi_text, TRANSLATE_CHUNK_CHARS)
    out_parts = []
    for ch in chunks:
        for att in range(3):
            try:
                res = translator.translate(ch)
                if res and res.strip():
                    out_parts.append(res.strip())
                    break
            except Exception as e:
                if att == 2:
                    raise e
                time.sleep(1.5 * (att + 1))

    result = " ".join(out_parts)
    result = apply_tamil_name_replacement(result, lang_code)
    result = strip_foreign_hindi(result, lang_code)
    result = re.sub(r"\.{2,}|…+", ", ", result)
    result = re.sub(r"[—–]+", ", ", result)
    result = re.sub(r"[ \t]+", " ", result).strip()
    if not result:
        raise RuntimeError("Translation output empty.")
    return result


# -------------------- BOT STATE --------------------
PENDING_JOBS = {}
USER_BATCH_LANG = {}
BATCH_BUFFERS = {}
BATCH_TIMERS = {}
CANCEL_FLAGS = {}
STATS = {"done": 0}


async def process_one_episode(sess: aiohttp.ClientSession, job: dict, lang_code: str):
    job_dir = os.path.join(WORK_DIR, job["job_id"])
    os.makedirs(job_dir, exist_ok=True)
    t0 = time.time()
    lang_name = LANGUAGES[lang_code][0]
    try:
        async def _inner():
            raw_path = os.path.join(job_dir, f"input{job['ext']}")
            await tg_download_file(sess, job["file_id"], raw_path)
            hindi_text = await speechmatics_transcribe(raw_path)
            hi_words = len(hindi_text.split())
            loop = asyncio.get_running_loop()
            final_text = await loop.run_in_executor(None, translate_sync, hindi_text, lang_code)
            out_words = len(final_text.split())
            out_name = f"{safe_filename(job['title'])} [{lang_name}].txt"
            txt_path = os.path.join(job_dir, out_name)
            with open(txt_path, "w", encoding="utf-8") as f:
                f.write(final_text)
            return txt_path, job_dir, None, int(time.time() - t0), hi_words, out_words, job

        return await asyncio.wait_for(_inner(), timeout=JOB_TIMEOUT)
    except asyncio.TimeoutError:
        shutil.rmtree(job_dir, ignore_errors=True)
        return None, None, f"Timeout ({JOB_TIMEOUT}s)", 0, 0, 0, job
    except Exception as e:
        shutil.rmtree(job_dir, ignore_errors=True)
        return None, None, str(e)[:260], 0, 0, 0, job


async def run_single_job(sess, job: dict, lang_code: str, chat_id: int, status_msg_id: int):
    txt_path, job_dir, err, elapsed, hi_w, out_w, _ = await process_one_episode(sess, job, lang_code)
    lang_name = LANGUAGES[lang_code][0]
    if err:
        return await tg_edit_message(sess, chat_id, status_msg_id, f"❌ *Failed ({job['title']}):* `{err}`")
    STATS["done"] += 1
    caption = (
        f"📝 *{job['title']} [{lang_name}]* ({elapsed}s | Speechmatics)\n"
        f"📊 `{hi_w}w` HI → `{out_w}w` {lang_code.upper()}\n"
        f"👉 Ise *Bot 2* par forward karein!"
    )
    await tg_send_document(sess, chat_id, txt_path, caption=caption)
    shutil.rmtree(job_dir, ignore_errors=True)
    await tg_delete_message(sess, chat_id, status_msg_id)


async def _prepare_batch_item(sem, sess, job: dict, lang_code: str, progress: dict, uid: int):
    async with sem:
        if CANCEL_FLAGS.get(uid):
            return None, None, None, 0, 0, 0, job
        progress["active"].add(job["title"])
        try:
            res = await process_one_episode(sess, job, lang_code)
            progress["ready"] += 1
            return res
        finally:
            progress["active"].discard(job["title"])


async def flush_batch_after_delay(sess, uid: int, chat_id: int):
    try:
        await asyncio.sleep(BATCH_DEBOUNCE_SECONDS)
    except asyncio.CancelledError:
        return

    items = BATCH_BUFFERS.pop(uid, [])
    BATCH_TIMERS.pop(uid, None)
    if not items:
        return

    items.sort(key=lambda j: (extract_ep_number(j["title"]), j["msg_id"]))
    CANCEL_FLAGS[uid] = False
    lang_code = items[0]["lang_code"]
    lang_name = LANGUAGES[lang_code][0]
    total = len(items)
    progress = {"sent": 0, "skipped": 0, "ready": 0, "active": set(), "waiting_for": items[0]["title"]}

    cancel_kb = {"inline_keyboard": [[{"text": "❌ Cancel Batch", "callback_data": f"cancelbatch|{uid}"}]]}
    s_res = await tg_send_message(
        sess,
        chat_id,
        f"⚡ *Bot 1 Speechmatics Batch ({total} episodes | {lang_name})*\n"
        f"`{items[0]['title']}` → `{items[-1]['title']}`\n1, 2, 3 order me scripts ban rahi hain...",
        reply_markup=cancel_kb,
    )
    status_msg_id = (s_res.get("result") or {}).get("message_id")

    stop_ev = asyncio.Event()

    async def _ticker():
        last = ""
        while not stop_ev.is_set():
            await asyncio.sleep(4.0)
            if stop_ev.is_set() or CANCEL_FLAGS.get(uid):
                break
            q_ready = max(0, progress["ready"] - (progress["sent"] + progress["skipped"]))
            txt = (
                f"⚡ *Bot 1 Speechmatics ({lang_name})*\n"
                f"• Sent: *{progress['sent']}/{total}* | Skipped: *{progress['skipped']}* | Ready queue: *{q_ready}*\n"
                f"• Waiting on: `{progress['waiting_for'][:45]}`\n"
                f"• Active now: *{len(progress['active'])}*"
            )
            if txt != last and status_msg_id:
                last = txt
                await tg_edit_message(sess, chat_id, status_msg_id, txt, reply_markup=cancel_kb)

    ticker_task = asyncio.create_task(_ticker())
    sem = asyncio.Semaphore(EPISODE_CONCURRENCY)
    tasks = [asyncio.create_task(_prepare_batch_item(sem, sess, j, lang_code, progress, uid)) for j in items]

    for idx, (jref, t) in enumerate(zip(items, tasks), 1):
        if CANCEL_FLAGS.get(uid):
            for rem in tasks[idx - 1 :]:
                rem.cancel()
            break
        progress["waiting_for"] = jref["title"]
        try:
            txt_path, job_dir, err, elapsed, hi_w, out_w, job = await asyncio.wait_for(t, timeout=JOB_TIMEOUT + 60)
        except asyncio.TimeoutError:
            t.cancel()
            txt_path, job_dir, err, elapsed, hi_w, out_w, job = None, None, "Hard timeout", 0, 0, 0, jref

        if err:
            progress["skipped"] += 1
            await tg_send_message(sess, chat_id, f"❌ *Skipped ({job['title']}):* `{err}`")
        elif txt_path and os.path.exists(txt_path):
            STATS["done"] += 1
            caption = (
                f"📝 *{job['title']} [{lang_name}]* ({elapsed}s | Speechmatics)\n"
                f"📊 `{hi_w}w` HI → `{out_w}w` {lang_code.upper()}\n"
                f"👉 Ise *Bot 2* par forward karein!"
            )
            await tg_send_document(sess, chat_id, txt_path, caption=caption)
            progress["sent"] += 1
            shutil.rmtree(job_dir, ignore_errors=True)

    stop_ev.set()
    ticker_task.cancel()
    if not CANCEL_FLAGS.get(uid) and status_msg_id:
        await tg_edit_message(
            sess,
            chat_id,
            status_msg_id,
            f"🎉 *Batch Complete!*\n• Sent: *{progress['sent']}/{total}* | Skipped: *{progress['skipped']}*\n"
            "Ab in `.txt` files ko *Bot 2* par forward kar dein.",
        )


# -------------------- UPDATE HANDLERS --------------------
async def handle_message(sess, msg: dict):
    global SPEECHMATICS_API_KEY, SPEECHMATICS_REGION, SUPABASE_URL, SUPABASE_KEY
    chat = msg.get("chat") or {}
    if chat.get("type") != "private":
        return
    user = msg.get("from") or {}
    if user.get("is_bot"):
        return
    uid = user.get("id")
    chat_id = chat.get("id")
    msg_id = msg.get("message_id")
    text = (msg.get("text") or "").strip()

    if ADMIN_ONLY and ADMIN_ID and uid != ADMIN_ID:
        return

    print(f"GOT MSG from={uid} text={text or '<media>'!r}", flush=True)

    # Commands
    if text.startswith("/start"):
        bl = USER_BATCH_LANG.get(uid)
        sm_status = "READY" if SPEECHMATICS_API_KEY else "MISSING (/setspeechmaticskey)"
        sb_status = "CONNECTED" if (SUPABASE_URL and SUPABASE_KEY) else "LOCAL ONLY (/setsupabase)"
        return await tg_send_message(
            sess,
            chat_id,
            "⚡ *Bot 1 — Speechmatics + Free Translator Active!*\n\n"
            "• *Pure aiohttp Bot API (No Pyrogram)*\n"
            f"• Speechmatics Key: `{sm_status}` (`region: {SPEECHMATICS_REGION}`)\n"
            f"• Supabase DB: `{sb_status}`\n"
            f"• Batch Mode (`/batch`): `{LANGUAGES[bl][0] if bl else 'OFF'}`\n"
            f"• Completed: `{STATS['done']}` episodes\n\n"
            "*Commands:*\n"
            "• `/setspeechmaticskey YOUR_KEY`\n"
            "• `/setregion eu2` _(eu2 / us1 / au1)_\n"
            "• `/setsupabase URL|SECRET_KEY`\n"
            "• `/batch` | `/cancel`",
        )

    if text.startswith("/setspeechmaticskey"):
        parts = text.split(maxsplit=1)
        if len(parts) < 2 or len(parts[1].strip()) < 10:
            return await tg_send_message(sess, chat_id, "Usage: `/setspeechmaticskey AAPKI_SPEECHMATICS_KEY`")
        SPEECHMATICS_API_KEY = parts[1].strip()
        saved_sb = await persist_setting("speechmatics_api_key", SPEECHMATICS_API_KEY)
        where = "Supabase + local" if saved_sb else "local session"
        return await tg_send_message(sess, chat_id, f"✅ *Speechmatics API Key saved!* ({where})\nAb audio bhejein!")

    if text.startswith("/setregion"):
        parts = text.split(maxsplit=1)
        if len(parts) < 2 or parts[1].strip().lower() not in ("eu2", "us1", "au1"):
            return await tg_send_message(sess, chat_id, "Usage: `/setregion eu2` _(options: `eu2`, `us1`, `au1`)_")
        SPEECHMATICS_REGION = parts[1].strip().lower()
        await persist_setting("speechmatics_region", SPEECHMATICS_REGION)
        return await tg_send_message(sess, chat_id, f"✅ Speechmatics region set to `{SPEECHMATICS_REGION}`.")

    if text.startswith("/setsupabase"):
        parts = text.split(maxsplit=1)
        if len(parts) < 2 or "|" not in parts[1]:
            return await tg_send_message(
                sess,
                chat_id,
                "Usage: `/setsupabase https://xxxx.supabase.co|sb_secret_xxxx`\n"
                "_(Table SQL: `create table if not exists bot_settings (key text primary key, value text);`)_",
            )
        u, k = parts[1].split("|", 1)
        SUPABASE_URL = u.strip().rstrip("/")
        SUPABASE_KEY = k.strip()
        ok = await supabase_set("speechmatics_region", SPEECHMATICS_REGION)
        if SPEECHMATICS_API_KEY:
            await supabase_set("speechmatics_api_key", SPEECHMATICS_API_KEY)
        return await tg_send_message(
            sess,
            chat_id,
            "✅ *Supabase Connected!* Keys ab restart ke baad bhi safe rahengi."
            if ok
            else "⚠️ Supabase save fail — URL, key aur `bot_settings` table check karein.",
        )

    if text.startswith("/cancel"):
        CANCEL_FLAGS[uid] = True
        BATCH_BUFFERS.pop(uid, None)
        t = BATCH_TIMERS.pop(uid, None)
        if t and not t.done():
            t.cancel()
        return await tg_send_message(sess, chat_id, "🛑 *Batch cancelled!*")

    if text.startswith("/batch"):
        cur = LANGUAGES[USER_BATCH_LANG[uid]][0] if USER_BATCH_LANG.get(uid) else "OFF"
        kb = {
            "inline_keyboard": [
                [{"text": "🇮🇳 Tamil", "callback_data": "setbatch|ta"}, {"text": "🇬🇧 English", "callback_data": "setbatch|en"}],
                [{"text": "🇮🇳 Hindi", "callback_data": "setbatch|hi"}, {"text": "🇮🇳 Bengali", "callback_data": "setbatch|bn"}],
                [{"text": "🇮🇳 Marathi", "callback_data": "setbatch|mr"}, {"text": "🇮🇳 Telugu", "callback_data": "setbatch|te"}],
                [{"text": "🛑 Batch OFF", "callback_data": "setbatch|off"}],
            ]
        }
        return await tg_send_message(sess, chat_id, f"🔢 *Batch Mode:* `{cur}`\nLanguage select karein:", reply_markup=kb)

    # Media handling (audio / voice / audio document)
    audio = msg.get("audio")
    voice = msg.get("voice")
    doc = msg.get("document")
    media = audio or voice or doc
    if not media:
        return

    if doc and not (audio or voice):
        mime = (doc.get("mime_type") or "").lower()
        fname = (doc.get("file_name") or "").lower()
        if not (mime.startswith("audio/") or fname.endswith((".mp3", ".m4a", ".wav", ".ogg", ".aac", ".flac"))):
            return

    file_id = media.get("file_id")
    raw_title = (audio.get("title") if audio else None) or media.get("file_name") or "Episode"
    base_title = os.path.splitext(raw_title)[0]
    ext = os.path.splitext(media.get("file_name") or "")[1] or ".mp3"
    job = {
        "job_id": uuid.uuid4().hex[:10],
        "uid": uid,
        "chat_id": chat_id,
        "msg_id": msg_id,
        "file_id": file_id,
        "title": base_title,
        "ext": ext,
        "lang_code": USER_BATCH_LANG.get(uid),
    }

    if job["lang_code"]:
        BATCH_BUFFERS.setdefault(uid, []).append(job)
        old = BATCH_TIMERS.get(uid)
        if old and not old.done():
            old.cancel()
        BATCH_TIMERS[uid] = asyncio.create_task(flush_batch_after_delay(sess, uid, chat_id))
        return

    PENDING_JOBS[job["job_id"]] = job
    jid = job["job_id"]
    kb = {
        "inline_keyboard": [
            [{"text": "🇮🇳 Tamil", "callback_data": f"tr|{jid}|ta"}, {"text": "🇬🇧 English", "callback_data": f"tr|{jid}|en"}],
            [{"text": "🇮🇳 Hindi", "callback_data": f"tr|{jid}|hi"}, {"text": "🇮🇳 Bengali", "callback_data": f"tr|{jid}|bn"}],
            [{"text": "🇮🇳 Marathi", "callback_data": f"tr|{jid}|mr"}, {"text": "🇮🇳 Telugu", "callback_data": f"tr|{jid}|te"}],
            [{"text": "❌ Cancel", "callback_data": f"cancel|{jid}"}],
        ]
    }
    await tg_send_message(
        sess,
        chat_id,
        f"📝 *Episode mila:* `{base_title}`\nLanguage select karein:",
        reply_markup=kb,
        reply_to_message_id=msg_id,
    )


async def handle_callback(sess, cq: dict):
    cb_id = cq.get("id")
    uid = (cq.get("from") or {}).get("id")
    msg = cq.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    msg_id = msg.get("message_id")
    data = cq.get("data") or ""

    print(f"GOT CB from={uid} data={data!r}", flush=True)

    if data.startswith("cancelbatch|"):
        CANCEL_FLAGS[uid] = True
        BATCH_BUFFERS.pop(uid, None)
        t = BATCH_TIMERS.pop(uid, None)
        if t and not t.done():
            t.cancel()
        await tg_answer_cb(sess, cb_id, "Cancelled!")
        return await tg_edit_message(sess, chat_id, msg_id, "🛑 *Batch Cancelled!*")

    if data.startswith("setbatch|"):
        val = data.split("|", 1)[1]
        await tg_answer_cb(sess, cb_id)
        if val == "off":
            USER_BATCH_LANG[uid] = None
            return await tg_edit_message(sess, chat_id, msg_id, "🛑 *Batch Mode OFF*")
        USER_BATCH_LANG[uid] = val
        return await tg_edit_message(sess, chat_id, msg_id, f"🔢 *Batch ON ({LANGUAGES[val][0]})!* Ab audio forward karein.")

    if data.startswith("cancel|"):
        jid = data.split("|", 1)[1]
        PENDING_JOBS.pop(jid, None)
        await tg_answer_cb(sess, cb_id)
        return await tg_edit_message(sess, chat_id, msg_id, "❌ Cancelled.")

    if not data.startswith("tr|"):
        return await tg_answer_cb(sess, cb_id)

    _, jid, lc = data.split("|", 2)
    job = PENDING_JOBS.pop(jid, None)
    if not job:
        return await tg_answer_cb(sess, cb_id, "⚠️ Request expired.", show_alert=True)
    await tg_answer_cb(sess, cb_id)
    await tg_edit_message(sess, chat_id, msg_id, f"⚡ *{LANGUAGES[lc][0]} script ban rahi hai:* `{job['title']}`...")
    asyncio.create_task(run_single_job(sess, job, lc, chat_id, msg_id))


# -------------------- RENDER HEALTH SERVER --------------------
async def start_health_server():
    port = int(os.environ.get("PORT", "10000"))

    async def _health(_req):
        return web.Response(text="Bot 1 Speechmatics (No Pyrogram) OK!")

    app = web.Application()
    app.router.add_get("/", _health)
    app.router.add_get("/health", _health)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    print(f"Health server listening on port {port}", flush=True)


# -------------------- POLLING LOOP --------------------
async def main():
    await start_health_server()
    await load_saved_settings()

    async with aiohttp.ClientSession() as sess:
        await tg_call(sess, "deleteWebhook", {"drop_pending_updates": False})
        me = await tg_call(sess, "getMe")
        if not me.get("ok"):
            raise RuntimeError(f"Invalid BOT_TOKEN: {me}")
        username = me["result"].get("username")
        print(f"Bot 1 LIVE (aiohttp Bot API) as @{username}", flush=True)

        offset = 0
        while True:
            try:
                res = await tg_call(
                    sess,
                    "getUpdates",
                    {"offset": offset, "timeout": 30, "allowed_updates": ["message", "callback_query"]},
                    timeout=40,
                )
                if res.get("ok"):
                    for upd in res.get("result", []):
                        offset = upd["update_id"] + 1
                        if "message" in upd:
                            asyncio.create_task(handle_message(sess, upd["message"]))
                        elif "callback_query" in upd:
                            asyncio.create_task(handle_callback(sess, upd["callback_query"]))
                else:
                    await asyncio.sleep(3)
            except Exception as e:
                print(f"Polling error: {e}", flush=True)
                await asyncio.sleep(3)


if __name__ == "__main__":
    asyncio.run(main())
