import json
import os
import re
import time
import urllib.parse
import urllib.request

from deep_translator import GoogleTranslator

SUPABASE_URL = os.environ["SUPABASE_URL"].strip().rstrip("/")
SUPABASE_KEY = os.environ["SUPABASE_KEY"].strip()
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
JOB_ID = os.environ["JOB_ID"].strip()
TARGET_LANG = os.environ["TARGET_LANG"].strip()
CHAT_ID = os.environ["CHAT_ID"].strip()

LANG_MAP = {
    "en": "en",
    "hi": "hi",
    "ta": "ta",
    "bn": "bn",
    "mr": "mr",
    "te": "te",
}

TAMIL_NAME = "வம்சி கதம்பரன்"
TRANSLATE_CHUNK_CHARS = 1800


def sb_req(method: str, path: str, payload=None):
    url = f"{SUPABASE_URL}/rest/v1/{path}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={
            "apikey": SUPABASE_KEY,
            "Authorization": f"Bearer {SUPABASE_KEY}",
            "Content-Type": "application/json",
            "Prefer": "return=representation",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        raw = resp.read().decode("utf-8", errors="ignore")
        return json.loads(raw) if raw else None


def split_chunks(text: str, max_chars: int = TRANSLATE_CHUNK_CHARS):
    sents = re.split(r"(?<=[.!?।॥\n])\s+", text.strip())
    chunks, cur = [], ""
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


def apply_tamil_name_replacement(text: str, lang_code: str) -> str:
    if lang_code != "ta":
        return text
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
        text = re.sub(pat, TAMIL_NAME, text, flags=re.IGNORECASE)
    return text


def strip_foreign_hindi(text: str, lang_code: str) -> str:
    if lang_code not in ("hi", "mr"):
        text = re.sub(r"[\u0900-\u097F]+", " ", text)
    if lang_code in ("ta", "bn", "te"):
        text = re.sub(r"\b[A-Za-z]+\b", " ", text)
    text = re.sub(r"[ \t]+", " ", text)
    return text.strip()


def translate_chunk(chunk: str, tgt: str) -> str:
    try:
        out = GoogleTranslator(source="hi", target=tgt).translate(chunk)
        if out and out.strip():
            return out.strip()
    except Exception:
        pass

    q = urllib.parse.quote(chunk)
    url = f"https://translate.googleapis.com/translate_a/single?client=gtx&sl=hi&tl={tgt}&dt=t&q={q}"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=25) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="ignore"))
    parts = [row[0] for row in (data[0] or []) if row and row[0]]
    res = "".join(parts).strip()
    if not res:
        raise RuntimeError("Empty translation from fallback")
    return res


def tg_notify(text: str):
    if not BOT_TOKEN or not CHAT_ID:
        return
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    payload = json.dumps({"chat_id": CHAT_ID, "text": text}).encode("utf-8")
    req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20):
            pass
    except Exception:
        pass


def main():
    if TARGET_LANG not in LANG_MAP:
        raise RuntimeError(f"Unsupported target_lang: {TARGET_LANG}")

    rows = sb_req("GET", f"translation_jobs?job_id=eq.{JOB_ID}&select=source_text")
    if not rows:
        raise RuntimeError(f"Job {JOB_ID} not found in Supabase")

    src_text = (rows[0].get("source_text") or "").strip()
    if not src_text:
        raise RuntimeError(f"Job {JOB_ID} has empty source_text")

    sb_req("PATCH", f"translation_jobs?job_id=eq.{JOB_ID}", {"status": "running"})

    if TARGET_LANG == "hi":
        final_text = src_text
    else:
        prep = src_text
        if TARGET_LANG == "ta":
            prep = re.sub(r"अथर्वा?\s+देव", "Vamsi Kadambaran", prep)
            prep = re.sub(r"अथर्वा?", "Vamsi", prep)

        tgt = LANG_MAP[TARGET_LANG]
        chunks = split_chunks(prep, TRANSLATE_CHUNK_CHARS)
        out = []
        for idx, ch in enumerate(chunks, 1):
            done = None
            for att in range(3):
                try:
                    done = translate_chunk(ch, tgt)
                    break
                except Exception as e:
                    if att == 2:
                        raise RuntimeError(f"Chunk {idx}/{len(chunks)} failed: {e}")
                    time.sleep(2 * (att + 1))
            out.append(done)
            time.sleep(0.4)

        final_text = " ".join(out).strip()
        final_text = apply_tamil_name_replacement(final_text, TARGET_LANG)
        final_text = strip_foreign_hindi(final_text, TARGET_LANG)
        final_text = re.sub(r"\.{2,}|…+", ", ", final_text)
        final_text = re.sub(r"[—–]+", ", ", final_text)
        final_text = re.sub(r"[ \t]+", " ", final_text).strip()

    if not final_text:
        raise RuntimeError("Final translated text is empty")

    sb_req(
        "PATCH",
        f"translation_jobs?job_id=eq.{JOB_ID}",
        {"status": "done", "translated_text": final_text, "error": None},
    )


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        err_msg = str(exc)[:500]
        try:
            sb_req(
                "PATCH",
                f"translation_jobs?job_id=eq.{JOB_ID}",
                {"status": "error", "error": err_msg},
            )
        except Exception:
            pass
        tg_notify(f"❌ GitHub Worker failed ({JOB_ID}): {err_msg[:250]}")
        raise
