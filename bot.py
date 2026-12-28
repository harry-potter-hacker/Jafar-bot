import asyncio
import json
import os
import re
import shutil
import uuid

import aiohttp
from aiohttp import web
from deep_translator import GoogleTranslator

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
if not BOT_TOKEN:
    raise RuntimeError("Missing BOT_TOKEN")

TG_API = f"https://api.telegram.org/bot{BOT_TOKEN}"
TG_FILE_API = f"https://api.telegram.org/file/bot{BOT_TOKEN}"

SPEECHMATICS_API_KEY = os.environ.get("SPEECHMATICS_API_KEY", "").strip()
SPEECHMATICS_REGION = os.environ.get("SPEECHMATICS_REGION", "eu2").strip()
SUPABASE_URL = os.environ.get("SUPABASE_URL", "").strip().rstrip("/")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY", "").strip()

WORK_DIR = "/tmp/bot1_sm_work"
os.makedirs(WORK_DIR, exist_ok=True)

LANGS = {
    "en": ("English", "en", "Atharv Dev"),
    "hi": ("Hindi", "hi", "अथर्व देव"),
    "ta": ("Tamil", "ta", "வம்சி கதம்பரன்"),
    "bn": ("Bengali", "bn", "অথর্ব দেব"),
    "mr": ("Marathi", "mr", "अथर्व देव"),
    "te": ("Telugu", "te", "అథర్వ దేవ్"),
}

PROVIDERS = ("groq", "cerebras", "mistral", "openrouter", "gemini")


def _pool(env_name: str) -> list[str]:
    return [k.strip() for k in os.environ.get(env_name, "").split(",") if k.strip()]


KEY_POOLS = {p: _pool(f"{p.upper()}_API_KEYS") for p in PROVIDERS}
RR_IDX = {p: 0 for p in PROVIDERS}


def _merge_keys(existing: list[str], incoming_csv: str) -> list[str]:
    merged = list(existing)
    for k in incoming_csv.replace("\n", ",").split(","):
        k = k.strip()
        if k and k not in merged:
            merged.append(k)
    return merged


def _next_key(provider: str) -> str | None:
    pool = KEY_POOLS.get(provider) or []
    if not pool:
        return None
    i = RR_IDX[provider] % len(pool)
    RR_IDX[provider] += 1
    return pool[i]


def _mask_key(k: str) -> str:
    if len(k) <= 8:
        return "***"
    return f"{k[:4]}...{k[-4:]}"


# -------------------- SUPABASE SETTINGS --------------------
def _sb_headers() -> dict:
    return {
        "apikey": SUPABASE_KEY,
        "Authorization": f"Bearer {SUPABASE_KEY}",
        "Content-Type": "application/json",
    }


async def sb_get(key: str):
    if not SUPABASE_URL or not SUPABASE_KEY:
        return None
    url = f"{SUPABASE_URL}/rest/v1/bot_settings?key=eq.{key}&select=value"
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(url, headers=_sb_headers(), timeout=aiohttp.ClientTimeout(total=10)) as r:
                if r.status == 200:
                    rows = await r.json()
                    if rows:
                        return rows[0].get("value")
    except Exception as e:
        print(f"SB get warn: {e}", flush=True)
    return None


async def sb_set(key: str, value: str) -> bool:
    if not SUPABASE_URL or not SUPABASE_KEY:
        return False
    url = f"{SUPABASE_URL}/rest/v1/bot_settings"
    headers = {**_sb_headers(), "Prefer": "resolution=merge-duplicates"}
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(
                url,
                headers=headers,
                json=[{"key": key, "value": value}],
                timeout=aiohttp.ClientTimeout(total=10),
            ) as r:
                return r.status in (200, 201, 204)
    except Exception as e:
        print(f"SB set warn: {e}", flush=True)
        return False


async def load_llm_keys_from_sb():
    for p in PROVIDERS:
        saved = await sb_get(f"llm_keys_{p}")
        if saved:
            KEY_POOLS[p] = _merge_keys(KEY_POOLS[p], saved)


async def save_llm_keys_to_sb(provider: str) -> bool:
    return await sb_set(f"llm_keys_{provider}", ",".join(KEY_POOLS[provider]))


# -------------------- TELEGRAM HELPERS --------------------
async def tg(sess, method, payload=None, timeout=30):
    async with sess.post(f"{TG_API}/{method}", json=payload or {}, timeout=aiohttp.ClientTimeout(total=timeout)) as r:
        data = await r.json()
        if not data.get("ok"):
            print(f"TG {method}: {data.get('description')}", flush=True)
        return data


async def send_msg(sess, chat_id, text, kb=None, reply_to=None):
    p = {"chat_id": chat_id, "text": text, "parse_mode": "Markdown"}
    if kb:
        p["reply_markup"] = kb
    if reply_to:
        p["reply_to_message_id"] = reply_to
    return await tg(sess, "sendMessage", p)


async def edit_msg(sess, chat_id, msg_id, text, kb=None):
    p = {"chat_id": chat_id, "message_id": msg_id, "text": text, "parse_mode": "Markdown"}
    if kb:
        p["reply_markup"] = kb
    return await tg(sess, "editMessageText", p)


async def answer_cb(sess, cb_id, text="", alert=False):
    return await tg(sess, "answerCallbackQuery", {"callback_query_id": cb_id, "text": text, "show_alert": alert})


async def send_doc(sess, chat_id, path, caption=""):
    form = aiohttp.FormData()
    form.add_field("chat_id", str(chat_id))
    if caption:
        form.add_field("caption", caption)
        form.add_field("parse_mode", "Markdown")
    with open(path, "rb") as f:
        form.add_field("document", f.read(), filename=os.path.basename(path), content_type="text/plain")
    async with sess.post(f"{TG_API}/sendDocument", data=form, timeout=aiohttp.ClientTimeout(total=120)) as r:
        return await r.json()


async def download_file(sess, file_id, dest):
    res = await tg(sess, "getFile", {"file_id": file_id})
    fp = res["result"]["file_path"]
    async with sess.get(f"{TG_FILE_API}/{fp}", timeout=aiohttp.ClientTimeout(total=120)) as r:
        with open(dest, "wb") as f:
            async for chunk in r.content.iter_chunked(65536):
                f.write(chunk)


# -------------------- SPEECHMATICS --------------------
async def transcribe_hi(audio_path: str) -> str:
    if not SPEECHMATICS_API_KEY:
        raise RuntimeError("Set SPEECHMATICS_API_KEY or /setspeechmaticskey")
    base = f"https://{SPEECHMATICS_REGION}.asr.api.speechmatics.com/v2/jobs"
    headers = {"Authorization": f"Bearer {SPEECHMATICS_API_KEY}"}
    cfg = json.dumps(
        {"type": "transcription", "transcription_config": {"language": "hi", "operating_point": "enhanced"}}
    )
    form = aiohttp.FormData()
    form.add_field("config", cfg, content_type="application/json")
    with open(audio_path, "rb") as f:
        form.add_field("data_file", f.read(), filename=os.path.basename(audio_path), content_type="audio/mpeg")

    timeout = aiohttp.ClientTimeout(total=120)
    async with aiohttp.ClientSession(timeout=timeout) as s:
        async with s.post(base, headers=headers, data=form) as r:
            body = await r.text()
            if r.status not in (200, 201):
                raise RuntimeError(f"Speechmatics {r.status}: {body[:180]}")
            job_id = json.loads(body)["id"]

        for _ in range(90):
            await asyncio.sleep(3)
            async with s.get(f"{base}/{job_id}", headers=headers) as pr:
                st = ((await pr.json()).get("job") or {}).get("status", "")
                if st == "done":
                    break
                if st in ("rejected", "deleted", "expired"):
                    raise RuntimeError(f"Speechmatics {st}")
        else:
            raise RuntimeError("Speechmatics timeout")

        async with s.get(f"{base}/{job_id}/transcript?format=txt", headers=headers) as tr:
            txt = (await tr.text()).strip()
            if not txt:
                raise RuntimeError("Empty transcript")
            return txt


# -------------------- TRANSLATION (LLM ROTATION -> FREE FALLBACK) --------------------
def _chunks(text: str, size: int = 2400):
    sents = re.split(r"(?<=[.!?।॥\n])\s+", text.strip())
    out, cur = [], ""
    for s in sents:
        s = s.strip()
        if not s:
            continue
        if len(cur) + len(s) + 1 <= size:
            cur = f"{cur} {s}".strip()
        else:
            if cur:
                out.append(cur)
            cur = s[:size]
    if cur:
        out.append(cur)
    return out


async def _openai_compat(sess, url, key, model, prompt):
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    body = {
        "model": model,
        "temperature": 0.2,
        "messages": [
            {"role": "system", "content": "Translate accurately. Return ONLY the translated text, no notes."},
            {"role": "user", "content": prompt},
        ],
    }
    async with sess.post(url, headers=headers, json=body, timeout=aiohttp.ClientTimeout(total=45)) as r:
        if r.status != 200:
            raise RuntimeError(f"{model} HTTP {r.status}")
        data = await r.json()
        return (data["choices"][0]["message"]["content"] or "").strip()


async def _gemini_chat(sess, key, prompt):
    url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={key}"
    body = {"contents": [{"parts": [{"text": prompt}]}]}
    async with sess.post(url, json=body, timeout=aiohttp.ClientTimeout(total=45)) as r:
        if r.status != 200:
            raise RuntimeError(f"gemini HTTP {r.status}")
        data = await r.json()
        parts = (((data.get("candidates") or [{}])[0].get("content") or {}).get("parts") or [])
        return "".join(p.get("text", "") for p in parts).strip()


async def translate_chunk_llm(sess, chunk: str, lang_code: str) -> str | None:
    lang_name, _, name_fix = LANGS[lang_code]
    prompt = (
        f"Translate this Hindi audio-drama text to {lang_name}. "
        f"Keep character names natural; if protagonist name appears, use '{name_fix}'.\n\n{chunk}"
    )
    providers = [
        ("groq", lambda k: _openai_compat(sess, "https://api.groq.com/openai/v1/chat/completions", k, "llama-3.3-70b-versatile", prompt)),
        ("cerebras", lambda k: _openai_compat(sess, "https://api.cerebras.ai/v1/chat/completions", k, "llama-3.3-70b", prompt)),
        ("mistral", lambda k: _openai_compat(sess, "https://api.mistral.ai/v1/chat/completions", k, "mistral-small-latest", prompt)),
        ("openrouter", lambda k: _openai_compat(sess, "https://openrouter.ai/api/v1/chat/completions", k, "meta-llama/llama-3.3-70b-instruct:free", prompt)),
        ("gemini", lambda k: _gemini_chat(sess, k, prompt)),
    ]
    for name, call_fn in providers:
        key = _next_key(name)
        if not key:
            continue
        try:
            res = await call_fn(key)
            if res:
                return res
        except Exception as e:
            print(f"LLM {name} warn: {e}", flush=True)
    return None


async def translate_text(sess, hindi_text: str, lang_code: str) -> str:
    if lang_code == "hi":
        return hindi_text.strip()
    _, tgt, _ = LANGS[lang_code]
    chunks = _chunks(hindi_text, 2400)
    out = []
    loop = asyncio.get_running_loop()

    for ch in chunks:
        res = await translate_chunk_llm(sess, ch, lang_code)
        if not res:
            res = await loop.run_in_executor(
                None, lambda c=ch: GoogleTranslator(source="hi", target=tgt).translate(c[:4500])
            )
        out.append((res or "").strip())
        await asyncio.sleep(0.25)

    text = " ".join(p for p in out if p)
    if lang_code == "ta":
        text = re.sub(r"(Atharva?\s+Dev|अथर्वा?\s+देव|Vamsi\s+Kadambaran)", LANGS["ta"][2], text, flags=re.I)
    return text.strip()


# -------------------- BOT LOOP --------------------
PENDING = {}
BATCH_LANG = {}
BATCH_BUF = {}
BATCH_TMR = {}


async def run_job(sess, job, lang_code, chat_id, status_id):
    jdir = os.path.join(WORK_DIR, job["id"])
    os.makedirs(jdir, exist_ok=True)
    try:
        raw = os.path.join(jdir, f"in{job['ext']}")
        await download_file(sess, job["file_id"], raw)
        hi = await transcribe_hi(raw)
        final = await translate_text(sess, hi, lang_code)
        safe_title = re.sub(r'[\\/*?:"<>|]', "_", job["title"])
        out_path = os.path.join(jdir, f"{safe_title} [{LANGS[lang_code][0]}].txt")
        with open(out_path, "w", encoding="utf-8") as f:
            f.write(final)
        await send_doc(sess, chat_id, out_path, caption=f"📝 *{job['title']} [{LANGS[lang_code][0]}]*")
        await tg(sess, "deleteMessage", {"chat_id": chat_id, "message_id": status_id})
    except Exception as e:
        await edit_msg(sess, chat_id, status_id, f"❌ *Failed:* `{str(e)[:240]}`")
    finally:
        shutil.rmtree(jdir, ignore_errors=True)


async def flush_batch(sess, uid, chat_id):
    await asyncio.sleep(4.0)
    items = BATCH_BUF.pop(uid, [])
    BATCH_TMR.pop(uid, None)
    if not items:
        return
    lc = items[0]["lang"]
    s = await send_msg(sess, chat_id, f"⚡ Batch ({len(items)} files | {LANGS[lc][0]})...")
    sid = (s.get("result") or {}).get("message_id")
    for j in items:
        await run_job(sess, j, lc, chat_id, sid)
    if sid:
        await edit_msg(sess, chat_id, sid, "✅ Batch complete.")


async def on_message(sess, msg):
    global SPEECHMATICS_API_KEY, SPEECHMATICS_REGION, SUPABASE_URL, SUPABASE_KEY
    if (msg.get("chat") or {}).get("type") != "private":
        return
    uid = (msg.get("from") or {}).get("id")
    chat_id = msg["chat"]["id"]
    text = (msg.get("text") or "").strip()

    if text.startswith("/start"):
        return await send_msg(
            sess,
            chat_id,
            "⚡ *Bot 1 Ready* (No Pyrogram, No GitHub Actions)\n"
            "`/setspeechmaticskey KEY` | `/setregion eu2` | `/setsupabase URL|KEY`\n"
            "`/setllmkey groq KEY1,KEY2` | `/llmstatus` | `/delllmkey groq` | `/batch`",
        )

    if text.startswith("/setspeechmaticskey"):
        parts = text.split(maxsplit=1)
        if len(parts) < 2:
            return await send_msg(sess, chat_id, "Usage: `/setspeechmaticskey KEY`")
        SPEECHMATICS_API_KEY = parts[1].strip()
        await sb_set("speechmatics_api_key", SPEECHMATICS_API_KEY)
        return await send_msg(sess, chat_id, "✅ Speechmatics key saved.")

    if text.startswith("/setregion"):
        parts = text.split(maxsplit=1)
        if len(parts) < 2:
            return await send_msg(sess, chat_id, "Usage: `/setregion eu2`")
        SPEECHMATICS_REGION = parts[1].strip().lower()
        await sb_set("speechmatics_region", SPEECHMATICS_REGION)
        return await send_msg(sess, chat_id, f"✅ Region: `{SPEECHMATICS_REGION}`")

    if text.startswith("/setsupabase"):
        parts = text.split(maxsplit=1)
        if len(parts) < 2 or "|" not in parts[1]:
            return await send_msg(sess, chat_id, "Usage: `/setsupabase URL|KEY`")
        SUPABASE_URL, SUPABASE_KEY = [x.strip() for x in parts[1].split("|", 1)]
        SUPABASE_URL = SUPABASE_URL.rstrip("/")
        await load_llm_keys_from_sb()
        return await send_msg(sess, chat_id, "✅ Supabase updated.")

    if text.startswith("/setllmkey"):
        parts = text.split(maxsplit=2)
        if len(parts) < 3:
            return await send_msg(
                sess,
                chat_id,
                "Usage: `/setllmkey <provider> <key1,key2>`\n"
                "Providers: `groq`, `cerebras`, `mistral`, `openrouter`, `gemini`",
            )
        provider = parts[1].strip().lower()
        if provider not in PROVIDERS:
            return await send_msg(sess, chat_id, f"❌ Invalid provider `{provider}`.")
        KEY_POOLS[provider] = _merge_keys(KEY_POOLS[provider], parts[2])
        saved = await save_llm_keys_to_sb(provider)
        await tg(sess, "deleteMessage", {"chat_id": chat_id, "message_id": msg["message_id"]})
        where = "Supabase" if saved else "memory only"
        return await send_msg(
            sess,
            chat_id,
            f"✅ `{provider}` keys saved ({where}). Active: *{len(KEY_POOLS[provider])}*.",
        )

    if text.startswith("/llmstatus"):
        lines = ["🔑 *LLM Key Pools:*"]
        for p in PROVIDERS:
            pool = KEY_POOLS[p]
            preview = ", ".join(f"`{_mask_key(k)}`" for k in pool[:2])
            extra = f" (+{len(pool)-2})" if len(pool) > 2 else ""
            lines.append(f"• `{p}`: *{len(pool)}* {preview}{extra}")
        return await send_msg(sess, chat_id, "\n".join(lines))

    if text.startswith("/delllmkey"):
        parts = text.split(maxsplit=1)
        if len(parts) < 2 or parts[1].strip().lower() not in PROVIDERS:
            return await send_msg(sess, chat_id, "Usage: `/delllmkey <provider>`")
        provider = parts[1].strip().lower()
        KEY_POOLS[provider] = []
        await sb_set(f"llm_keys_{provider}", "")
        return await send_msg(sess, chat_id, f"🗑️ `{provider}` keys cleared.")

    if text.startswith("/batch"):
        kb = {
            "inline_keyboard": [
                [{"text": "Tamil", "callback_data": "b|ta"}, {"text": "English", "callback_data": "b|en"}],
                [{"text": "Hindi", "callback_data": "b|hi"}, {"text": "OFF", "callback_data": "b|off"}],
            ]
        }
        return await send_msg(sess, chat_id, "Batch mode:", kb)

    media = msg.get("audio") or msg.get("voice") or msg.get("document")
    if not media:
        return
    title = os.path.splitext(
        (msg.get("audio", {}).get("title") if msg.get("audio") else None) or media.get("file_name") or "Episode"
    )[0]
    ext = os.path.splitext(media.get("file_name") or "")[1] or ".mp3"
    job = {
        "id": uuid.uuid4().hex[:10],
        "file_id": media["file_id"],
        "title": title,
        "ext": ext,
        "lang": BATCH_LANG.get(uid),
    }

    if job["lang"]:
        BATCH_BUF.setdefault(uid, []).append(job)
        old = BATCH_TMR.get(uid)
        if old and not old.done():
            old.cancel()
        BATCH_TMR[uid] = asyncio.create_task(flush_batch(sess, uid, chat_id))
        return

    PENDING[job["id"]] = job
    jid = job["id"]
    kb = {
        "inline_keyboard": [
            [{"text": "Tamil", "callback_data": f"t|{jid}|ta"}, {"text": "English", "callback_data": f"t|{jid}|en"}],
            [{"text": "Hindi", "callback_data": f"t|{jid}|hi"}, {"text": "Bengali", "callback_data": f"t|{jid}|bn"}],
            [{"text": "Marathi", "callback_data": f"t|{jid}|mr"}, {"text": "Telugu", "callback_data": f"t|{jid}|te"}],
        ]
    }
    await send_msg(sess, chat_id, f"📝 `{title}` — language:", kb, reply_to=msg["message_id"])


async def on_cb(sess, cq):
    uid = cq["from"]["id"]
    chat_id = cq["message"]["chat"]["id"]
    mid = cq["message"]["message_id"]
    data = cq.get("data") or ""
    await answer_cb(sess, cq["id"])

    if data.startswith("b|"):
        val = data.split("|", 1)[1]
        BATCH_LANG[uid] = None if val == "off" else val
        return await edit_msg(sess, chat_id, mid, f"Batch: *{val.upper()}*")
    if data.startswith("t|"):
        _, jid, lc = data.split("|", 2)
        job = PENDING.pop(jid, None)
        if not job:
            return
        await edit_msg(sess, chat_id, mid, f"⚡ `{job['title']}` ({LANGS[lc][0]})...")
        asyncio.create_task(run_job(sess, job, lc, chat_id, mid))


async def start_health():
    port = int(os.environ.get("PORT", "10000"))
    app = web.Application()
    app.router.add_get("/", lambda _: web.Response(text="OK"))
    app.router.add_get("/health", lambda _: web.Response(text="OK"))
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", port).start()


async def main():
    global SPEECHMATICS_API_KEY, SPEECHMATICS_REGION
    await start_health()
    if not SPEECHMATICS_API_KEY:
        SPEECHMATICS_API_KEY = (await sb_get("speechmatics_api_key")) or ""
    reg = await sb_get("speechmatics_region")
    if reg:
        SPEECHMATICS_REGION = reg
    await load_llm_keys_from_sb()

    async with aiohttp.ClientSession() as sess:
        await tg(sess, "deleteWebhook", {"drop_pending_updates": False})
        me = await tg(sess, "getMe")
        print(f"LIVE @{me['result']['username']}", flush=True)
        offset = 0
        while True:
            try:
                res = await tg(sess, "getUpdates", {"offset": offset, "timeout": 30}, timeout=40)
                for u in res.get("result", []):
                    offset = u["update_id"] + 1
                    if "message" in u:
                        asyncio.create_task(on_message(sess, u["message"]))
                    elif "callback_query" in u:
                        asyncio.create_task(on_cb(sess, u["callback_query"]))
            except Exception as e:
                print(f"poll err: {e}", flush=True)
                await asyncio.sleep(3)


if __name__ == "__main__":
    asyncio.run(main())
