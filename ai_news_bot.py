import asyncio
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from zoneinfo import ZoneInfo

import feedparser
from google import genai
from PIL import Image, ImageDraw, ImageFont
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
ADMIN_ID_RAW = os.environ.get("ADMIN_ID", "0").strip()
ADMIN_ID = int(ADMIN_ID_RAW) if ADMIN_ID_RAW.lstrip("-").isdigit() else 0
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
CHANNEL_ID_RAW = os.environ.get("CHANNEL_ID", "-1006032988044").strip()
CHANNEL_ID: int | str = int(CHANNEL_ID_RAW) if CHANNEL_ID_RAW.lstrip("-").isdigit() else CHANNEL_ID_RAW
WATERMARK_TEXT = os.environ.get("WATERMARK_TEXT", "@neyrodunyo_news").strip()
PORT = int(os.environ.get("PORT", "10000"))

SUPABASE_URL = os.environ.get("SUPABASE_URL", "").strip().rstrip("/")
SUPABASE_KEY = os.environ.get("SUPABASE_KEY", "").strip()
SUPABASE_ENABLED = bool(SUPABASE_URL and SUPABASE_KEY)

TASHKENT_TZ = ZoneInfo("Asia/Tashkent")
CHECK_INTERVAL_SECONDS = 3 * 60 * 60
SEEN_FILE = "seen_links.json"
SCHEDULE_FILE = "scheduled_posts.json"
FEEDS_FILE = "rss_feeds.json"
STATS_FILE = "bot_stats.json"
MAX_CAPTION_LENGTH = 1024

DEFAULT_RSS_FEEDS = [
    "https://techcrunch.com/category/artificial-intelligence/feed/",
    "https://www.technologyreview.com/topic/artificial-intelligence/feed",
    "https://huggingface.co/blog/feed.xml",
    "https://arstechnica.com/ai/feed/",
    "https://github.blog/ai-and-ml/feed/",
]

AI_KEYWORDS = (
    "ai", "llm", "model", "models", "gpt", "chatgpt", "claude", "gemini",
    "openai", "anthropic", "deepseek", "qwen", "llama", "mistral", "diffusion",
    "imagen", "sora", "veo", "multimodal", "reasoning", "agent", "agents",
    "fine-tune", "lora", "benchmark", "inference", "open-source", "weights",
    "neural", "transformer", "copilot", "cursor", "nvidia", "hugging face",
)

BLOCK_KEYWORDS = (
    "antitrust", "lawsuit", "court", "senate", "congress", "tariff", "tax",
    "earnings", "stock", "ipo", "layoffs", "cybersecurity", "ransomware",
)

client = genai.Client(api_key=GEMINI_API_KEY)
FILE_LOCK = threading.Lock()


def _is_admin(update: Update | None) -> bool:
    if not ADMIN_ID or ADMIN_ID <= 0 or not update:
        return False
    user = update.effective_user
    return bool(user and user.id == ADMIN_ID)


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"OK")

    def log_message(self, format, *args):
        return


def start_health_server() -> None:
    server = ThreadingHTTPServer(("0.0.0.0", PORT), HealthHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()


def _sb_request(method: str, path: str, payload=None, params: str = ""):
    if not SUPABASE_ENABLED:
        return None
    url = f"{SUPABASE_URL}/rest/v1/{path}"
    if params:
        url += f"?{params}"
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None

    headers = {
        "apikey": SUPABASE_KEY,
        "Content-Type": "application/json",
        "Prefer": "resolution=merge-duplicates,return=representation",
    }
    if not SUPABASE_KEY.startswith("sb_"):
        headers["Authorization"] = f"Bearer {SUPABASE_KEY}"

    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=15) as resp:
        body = resp.read().decode("utf-8")
        return json.loads(body) if body else None


def _sb_get_state(key: str):
    if not SUPABASE_ENABLED:
        return None
    try:
        q = urllib.parse.quote(key, safe="")
        rows = _sb_request("GET", "bot_state", params=f"key=eq.{q}&select=value")
        if rows and isinstance(rows, list):
            return rows[0].get("value")
    except Exception as e:
        print(f"[Supabase GET {key}] {e}")
        return None
    return None


def _sb_set_state(key: str, value) -> bool:
    if not SUPABASE_ENABLED:
        return False
    try:
        _sb_request(
            "POST",
            "bot_state",
            payload={
                "key": key,
                "value": value,
                "updated_at": datetime.now(TASHKENT_TZ).isoformat(),
            },
            params="on_conflict=key",
        )
        return True
    except Exception as e:
        print(f"[Supabase SET {key}] {e}")
        return False


def _read_json_local(filename: str, default):
    with FILE_LOCK:
        if not os.path.exists(filename):
            return default
        try:
            with open(filename, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return default


def _write_json_local(filename: str, data) -> None:
    with FILE_LOCK:
        with open(filename, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)


def load_feeds() -> list[str]:
    remote = _sb_get_state("rss_feeds")
    if isinstance(remote, list) and remote:
        feeds = [str(u).strip() for u in remote if str(u).strip()]
        if feeds:
            return feeds

    data = _read_json_local(FEEDS_FILE, None)
    if isinstance(data, list) and data:
        feeds = [str(u).strip() for u in data if str(u).strip()]
        if feeds:
            _sb_set_state("rss_feeds", feeds)
            return feeds

    _sb_set_state("rss_feeds", list(DEFAULT_RSS_FEEDS))
    return list(DEFAULT_RSS_FEEDS)


def save_feeds(feeds: list[str]) -> None:
    cleaned = [str(u).strip() for u in feeds if str(u).strip()]
    _write_json_local(FEEDS_FILE, cleaned)
    _sb_set_state("rss_feeds", cleaned)


def load_stats() -> dict:
    today = datetime.now(TASHKENT_TZ).strftime("%Y-%m-%d")
    default = {"paused": False, "date": today, "published_today": 0, "published_total": 0}

    remote = _sb_get_state("bot_stats")
    data = remote if isinstance(remote, dict) else _read_json_local(STATS_FILE, None)
    if not isinstance(data, dict):
        return default

    merged = {**default, **data}
    if merged["date"] != today:
        merged["date"] = today
        merged["published_today"] = 0
        save_stats(merged)
    return merged


def save_stats(stats: dict) -> None:
    _write_json_local(STATS_FILE, stats)
    _sb_set_state("bot_stats", stats)


def record_published_stat() -> None:
    stats = load_stats()
    stats["published_today"] = int(stats.get("published_today", 0)) + 1
    stats["published_total"] = int(stats.get("published_total", 0)) + 1
    save_stats(stats)


def load_seen() -> set[str]:
    seen: set[str] = set()
    if SUPABASE_ENABLED:
        try:
            rows = _sb_request("GET", "seen_links", params="select=link&order=created_at.desc&limit=500")
            if isinstance(rows, list):
                for row in rows:
                    link = str(row.get("link", "")).strip()
                    if link:
                        seen.add(link)
                if seen:
                    return seen
        except Exception as e:
            print(f"[Supabase seen_links GET] {e}")

    data = _read_json_local(SEEN_FILE, [])
    if isinstance(data, list):
        return {str(x).strip() for x in data if str(x).strip()}
    return set()


def save_seen(seen: set[str]) -> None:
    trimmed = list(seen)[-500:]
    _write_json_local(SEEN_FILE, trimmed)


def mark_link_seen(link: str) -> None:
    link = (link or "").strip()
    if not link:
        return
    seen = load_seen()
    seen.add(link)
    save_seen(seen)

    if SUPABASE_ENABLED:
        try:
            _sb_request(
                "POST",
                "seen_links",
                payload={"link": link, "created_at": datetime.now(TASHKENT_TZ).isoformat()},
                params="on_conflict=link",
            )
        except Exception as e:
            print(f"[Supabase seen_links POST] {e}")


def _parse_schedule_rows(raw_items: list[dict]) -> dict[str, dict]:
    restored: dict[str, dict] = {}
    for item in raw_items:
        job_id = str(item.get("id", "")).strip()
        run_at_iso = item.get("run_at")
        if not job_id or not run_at_iso:
            continue
        try:
            dt = datetime.fromisoformat(str(run_at_iso))
        except Exception:
            continue
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=TASHKENT_TZ)
        else:
            dt = dt.astimezone(TASHKENT_TZ)
        restored[job_id] = {
            "id": job_id,
            "title": item.get("title", "Post"),
            "post": item.get("post", ""),
            "photo_id": item.get("photo_id", ""),
            "run_at": dt,
        }
    return restored


def load_scheduled_disk() -> dict[str, dict]:
    if SUPABASE_ENABLED:
        try:
            rows = _sb_request("GET", "scheduled_posts", params="select=*&order=run_at.asc")
            if isinstance(rows, list):
                return _parse_schedule_rows(rows)
        except Exception as e:
            print(f"[Supabase scheduled_posts GET] {e}")

    raw = _read_json_local(SCHEDULE_FILE, {})
    if not isinstance(raw, dict):
        return {}
    rows_list = [{"id": k, **(v if isinstance(v, dict) else {})} for k, v in raw.items()]
    return _parse_schedule_rows(rows_list)


def save_scheduled_disk(store: dict[str, dict], removed_id: str | None = None) -> None:
    serializable = {}
    rows_payload = []
    for job_id, item in store.items():
        run_at = item.get("run_at")
        run_at_iso = run_at.isoformat() if isinstance(run_at, datetime) else str(run_at)
        row = {
            "id": item.get("id", job_id),
            "title": item.get("title", "Post"),
            "post": item.get("post", ""),
            "photo_id": item.get("photo_id", ""),
            "run_at": run_at_iso,
        }
        serializable[job_id] = row
        rows_payload.append(row)

    _write_json_local(SCHEDULE_FILE, serializable)

    if SUPABASE_ENABLED:
        try:
            if removed_id:
                q = urllib.parse.quote(str(removed_id), safe="")
                _sb_request("DELETE", "scheduled_posts", params=f"id=eq.{q}")
            elif rows_payload:
                _sb_request("POST", "scheduled_posts", payload=rows_payload, params="on_conflict=id")
        except Exception as e:
            print(f"[Supabase scheduled_posts sync] {e}")


def _parse_feed_with_timeout(url: str, timeout: int = 10):
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "NeyroDunyoBot/1.0 (+https://t.me/neyrodunyo_news)"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
    return feedparser.parse(raw)


def _is_ai_model_news(title: str, summary: str) -> bool:
    text = f"{title} {summary}".lower()
    if any(bad in text for bad in BLOCK_KEYWORDS) and not any(
        good in text for good in ("release", "released", "launch", "launched", "weights", "open-source", "benchmark")
    ):
        return False
    return any(kw in text for kw in AI_KEYWORDS)


def _normalize_title(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (title or "").lower()).strip()


def fetch_new_article() -> dict[str, str] | None:
    seen = load_seen()
    seen_titles = {_normalize_title(t) for t in seen if t}
    for url in load_feeds():
        try:
            feed = _parse_feed_with_timeout(url)
            for entry in feed.entries[:20]:
                link = entry.get("link", "").strip()
                if not link or link in seen:
                    continue
                title = entry.get("title", "").strip()
                norm_title = _normalize_title(title)
                if norm_title and norm_title in seen_titles:
                    continue
                summary = entry.get("summary", "").strip()
                if not _is_ai_model_news(title, summary):
                    continue
                return {"title": title, "summary": summary, "link": link}
        except Exception:
            continue
    return None


def fetch_digest_articles(limit: int = 3) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    seen_titles: set[str] = set()
    for url in load_feeds():
        try:
            feed = _parse_feed_with_timeout(url)
            for entry in feed.entries[:10]:
                title = entry.get("title", "").strip()
                norm_title = _normalize_title(title)
                summary = entry.get("summary", "").strip()
                link = entry.get("link", "").strip()
                if not title or norm_title in seen_titles:
                    continue
                if not _is_ai_model_news(title, summary):
                    continue
                seen_titles.add(norm_title)
                items.append({"title": title, "summary": summary, "link": link})
                if len(items) >= limit:
                    return items
        except Exception:
            continue
    return items


def apply_watermark_bytes(image_bytes: bytes, text: str = WATERMARK_TEXT) -> BytesIO:
    base = Image.open(BytesIO(image_bytes)).convert("RGBA")
    overlay = Image.new("RGBA", base.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    w, h = base.size
    font_size = max(18, int(w * 0.032))
    try:
        font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", font_size)
    except Exception:
        font = ImageFont.load_default()

    bbox = draw.textbbox((0, 0), text, font=font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    pad_x, pad_y = int(w * 0.025), int(h * 0.025)
    x = w - tw - pad_x - 16
    y = h - th - pad_y - 10

    draw.rounded_rectangle(
        [x - 12, y - 6, x + tw + 12, y + th + 8],
        radius=12,
        fill=(0, 0, 0, 125),
    )
    draw.text((x, y), text, font=font, fill=(255, 255, 255, 225))

    combined = Image.alpha_composite(base, overlay).convert("RGB")
    out = BytesIO()
    out.name = "watermarked.jpg"
    combined.save(out, format="JPEG", quality=92)
    out.seek(0)
    return out


def _extract_json_block(text: str) -> str:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned).strip()
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end != -1 and end > start:
        return cleaned[start : end + 1]
    return cleaned


def _fit_caption(text: str, limit: int = MAX_CAPTION_LENGTH) -> str:
    if len(text) <= limit:
        return text
    parts = text.rsplit("\n\n", 1)
    if len(parts) == 2 and len(parts[1]) < 150:
        footer = "\n\n" + parts[1]
        available = limit - len(footer) - 3
        if available > 100:
            return parts[0][:available].rstrip() + "..." + footer
    return text[: limit - 3].rstrip() + "..."


def _extract_title_preview(post_text: str) -> str:
    first_line = post_text.splitlines()[0] if post_text.splitlines() else "Post"
    clean = re.sub(r"<[^>]+>", "", first_line).strip()
    return clean[:70] + ("..." if len(clean) > 70 else "")


def _get_scheduled_store(context: ContextTypes.DEFAULT_TYPE) -> dict[str, dict]:
    if "scheduled_posts" not in context.application.bot_data:
        context.application.bot_data["scheduled_posts"] = load_scheduled_disk()
    return context.application.bot_data["scheduled_posts"]


def _build_preview_keyboard(allow_no_photo: bool = False) -> InlineKeyboardMarkup:
    pub_label = "✅ Hoziroq joylash" if allow_no_photo else "✅ Hoziroq joylash"
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(pub_label, callback_data="publish_post")],
        [InlineKeyboardButton("✏️ Matnni tahrirlash", callback_data="edit_post")],
        [
            InlineKeyboardButton("⏰ 1 soatdan keyin", callback_data="sched_1h"),
            InlineKeyboardButton("⏰ 3 soatdan keyin", callback_data="sched_3h"),
        ],
        [InlineKeyboardButton("🕒 Aniq vaqt kiritish (HH:MM)", callback_data="sched_custom")],
        [InlineKeyboardButton("🔄 Boshqa yangilik ber", callback_data="next_post")],
    ])


def _parse_hhmm_to_tashkent(time_str: str) -> datetime | None:
    match = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", time_str.strip())
    if not match:
        return None
    hour = int(match.group(1))
    minute = int(match.group(2))
    now = datetime.now(TASHKENT_TZ)
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return target


async def publish_payload_to_channel(bot, photo_id: str | None, post_text: str) -> tuple[bool, str]:
    try:
        if photo_id:
            await bot.send_photo(
                chat_id=CHANNEL_ID,
                photo=photo_id,
                caption=_fit_caption(post_text),
                parse_mode="HTML",
            )
        else:
            await bot.send_message(
                chat_id=CHANNEL_ID,
                text=post_text,
                parse_mode="HTML",
                disable_web_page_preview=False,
            )
        record_published_stat()
        return True, ""
    except Exception as e:
        return False, str(e)


async def scheduled_post_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    if not ADMIN_ID or ADMIN_ID <= 0:
        return
    job_id = context.job.data if context.job else None
    if not job_id:
        return

    store = _get_scheduled_store(context)
    item = store.pop(job_id, None)
    if not item:
        return

    save_scheduled_disk(store, removed_id=job_id)

    ok, err = await publish_payload_to_channel(context.bot, item.get("photo_id") or None, item["post"])
    if ok:
        await context.bot.send_message(
            chat_id=ADMIN_ID,
            text=(
                f"✅ Rejalashtirilgan post <code>{CHANNEL_ID}</code> kanaliga joylandi!\n"
                f"📌 <b>{item['title']}</b>"
            ),
            parse_mode="HTML",
        )
    else:
        await context.bot.send_message(
            chat_id=ADMIN_ID,
            text=(
                f"❌ Rejalashtirilgan postni joylashda xatolik: {err}\n"
                f"📌 <b>{item['title']}</b>"
            ),
            parse_mode="HTML",
        )


def schedule_draft_at(
    context: ContextTypes.DEFAULT_TYPE,
    draft: dict,
    run_at_tashkent: datetime,
) -> str:
    job_id = uuid.uuid4().hex[:10]
    title = _extract_title_preview(draft["post"])
    store = _get_scheduled_store(context)

    store[job_id] = {
        "id": job_id,
        "title": title,
        "post": draft["post"],
        "photo_id": draft.get("photo_id") or "",
        "run_at": run_at_tashkent,
    }
    save_scheduled_disk(store)

    context.application.job_queue.run_once(
        scheduled_post_job,
        when=run_at_tashkent,
        data=job_id,
        name=f"sched_{job_id}",
    )
    return job_id


async def restore_scheduled_jobs(app: Application) -> None:
    store = load_scheduled_disk()
    app.bot_data["scheduled_posts"] = store
    if not store or not app.job_queue:
        return

    now = datetime.now(TASHKENT_TZ)
    changed = False

    for job_id, item in list(store.items()):
        run_at = item.get("run_at")
        if not isinstance(run_at, datetime):
            store.pop(job_id, None)
            save_scheduled_disk(store, removed_id=job_id)
            changed = True
            continue

        if run_at <= now:
            store.pop(job_id, None)
            save_scheduled_disk(store, removed_id=job_id)
            changed = True
            ok, err = await publish_payload_to_channel(app.bot, item.get("photo_id") or None, item["post"])
            if ADMIN_ID > 0:
                if ok:
                    await app.bot.send_message(
                        chat_id=ADMIN_ID,
                        text=(
                            f"♻️ Qayta yuklanish vaqtida o‘tgan navbatdagi post kanalga joylandi:\n"
                            f"📌 <b>{item['title']}</b>"
                        ),
                        parse_mode="HTML",
                    )
                else:
                    await app.bot.send_message(
                        chat_id=ADMIN_ID,
                        text=f"❌ Tiklangan postni yuborishda xatolik: {err}",
                        parse_mode="HTML",
                    )
        else:
            app.job_queue.run_once(
                scheduled_post_job,
                when=run_at,
                data=job_id,
                name=f"sched_{job_id}",
            )

    if changed:
        save_scheduled_disk(store)


def generate_post_and_flow_prompt(article: dict[str, str]) -> dict[str, str]:
    prompt = f"""
Sen texnologiya va sun'iy intellekt (AI) bo'yicha kuchli Telegram kanal muharriri hamda AI visual prompt-muhandisisan.
Quyidagi ma'lumot asosida ikkita narsa tayyorla:
1) O'zbek tilida chiroyli, ixcham, jonli va o'qishga qulay Telegram post.
2) Google Flow (Imagen) uchun professional, kinematografik rasm prompti.

POST QOIDALARI:
- "Suvli" tarjima gaplardan qoch; o'quvchi zerikmay o'qiydigan, ravon va zamonaviy o'zbek tilida yoz.
- Maxsus nomlarni to'g'ri yoz: "Anthropic", "Stanford", "OpenAI", "ChatGPT", "Claude", "Gemini", "Apple".
- Har bir xatboshi qisqa va aniq bo'lsin (1-2 gapdan oshmasin), o'qish oson bo'lishi uchun bo'sh qatorlar bilan ajrat.
- Umumiy uzunlik ixcham bo'lsin (taxminan 650-850 belgi atrofida, 950 belgidan oshmasin).
- Tuzilmasi:
  1-qator: ⚡ <b>Qisqa, kuchli va qiziqarli sarlavha</b>
  Keyin 2 ta qisqa xatboshi (yangilikning eng muhim faktlari).
  💡 <i>Xulosa:</i> 1-2 qatorda bu yangilikning amaliy ta'siri.
  Oxirgi qator: o'quvchini fikr bildirishga undaydigan bitta qisqa savol.
  Eng pastki qator: mavzuga mos 3-5 ta heshteg (masalan: #AI #SuniyIntellekt #Texnologiyalar #Apple). Heshteglarda probel bo'lmasin.
- Faqat Telegram HTML teglaridan (<b>, <i>) foydalan.

RASM PROMPT QOIDALARI (Google Flow / Imagen uchun):
- Ingliz tilida yoz.
- Mavzuga aniq bog'liq vizual sahna tasvirla.
- Yorug'lik, kamera burchagi, uslub va sifatni aniq ko'rsat.
- Rasmda hech qanday yozuv yoki matn bo'lmasin ("no text, no watermark, no letters").

Javobni FAQAT quyidagi JSON formatida qaytar:
{{
  "post": "tayyor post matni (oxirida heshteglar bilan)",
  "image_prompt": "professional english prompt for Google Flow"
}}

YANGILIK SARLAVHASI: {article['title']}
QISQACHA MATN: {article['summary']}
"""
    last_err: Exception | None = None
    for attempt in range(3):
        try:
            response = client.models.generate_content(
                model="gemini-3.5-flash-lite",
                contents=prompt,
            )
            raw = _extract_json_block(response.text or "")
            data = json.loads(raw)
            post_text = _fit_caption(str(data.get("post", "")).strip())
            image_prompt = str(data.get("image_prompt", "")).strip()
            if not post_text or not image_prompt:
                raise ValueError("Model javobida 'post' yoki 'image_prompt' bo'sh qaytdi.")
            return {"post": post_text, "image_prompt": image_prompt}
        except Exception as e:
            last_err = e
            err_str = str(e)
            if ("503" in err_str or "UNAVAILABLE" in err_str) and attempt < 2:
                time.sleep(3 * (attempt + 1))
                continue
            raise
    raise last_err or RuntimeError("Noma'lum xatolik")


def generate_digest_post(articles: list[dict[str, str]]) -> str:
    bullet_text = "\n".join(
        [f"{i}. {a['title']} — {a['summary'][:220]}" for i, a in enumerate(articles, start=1)]
    )
    prompt = f"""
Siz "@neyrodunyo_news" Telegram kanali muharririsiz. Quyidagi {len(articles)} ta AI yangilikdan o'zbek tilida (HTML: <b>, <i>) qisqa, chiroyli "Kunlik AI Dayjest" posti yozing.

Talablar:
- Boshida: 🔥 <b>Kunlik AI Dayjest</b>
- Har bir yangilikni 1️⃣, 2️⃣, 3️⃣ bilan 1-2 gapda aniq tushuntiring.
- Oxirida bitta qisqa savol va 3-4 ta heshteg (#AI #Dayjest #NeyroDunyo).
- Faqat tayyor post matnini qaytaring.

Yangiliklar:
{bullet_text}
"""
    response = client.models.generate_content(model="gemini-3.5-flash-lite", contents=prompt)
    return _fit_caption((response.text or "").strip())


async def send_draft_to_admin(bot, chat_id: int, context: ContextTypes.DEFAULT_TYPE, custom_article: dict[str, str] | None = None) -> None:
    article = custom_article or await asyncio.to_thread(fetch_new_article)
    if not article:
        await bot.send_message(chat_id=chat_id, text="Hozircha yangi o'qilmagan AI xabar topilmadi.")
        return

    try:
        data = await asyncio.to_thread(generate_post_and_flow_prompt, article)
    except Exception as e:
        await bot.send_message(
            chat_id=chat_id,
            text=f"⚠️ Gemini vaqtincha band yoki xatolik berdi, xabar saqlab qolindi. Qayta <code>/new</code> bosing.\n\nTafsilot: {e}",
            parse_mode="HTML",
        )
        return

    if not custom_article:
        await asyncio.to_thread(mark_link_seen, article["link"])

    post_text = data["post"]
    flow_prompt = data["image_prompt"]

    context.user_data["pending_draft"] = {
        "post": post_text,
        "photo_id": None,
        "awaiting_photo": True,
        "awaiting_time": False,
        "awaiting_edit": False,
        "allow_no_photo": False,
    }

    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("✏️ Matnni tahrirlash", callback_data="edit_post")],
        [InlineKeyboardButton("Boshqa yangilik ber", callback_data="next_post")],
    ])

    await bot.send_message(
        chat_id=chat_id,
        text=post_text,
        parse_mode="HTML",
        disable_web_page_preview=True,
    )

    await bot.send_message(
        chat_id=chat_id,
        text=(
            f"<b>Google Flow rasm prompti</b>:\n\n"
            f"<code>{flow_prompt}</code>\n\n"
            f"👉 Ushbu promptni olib, Flow'da rasm qilib oling va menga tashlang — burchagiga avtomatik <b>{WATERMARK_TEXT}</b> qo‘shaman."
        ),
        parse_mode="HTML",
        reply_markup=keyboard,
    )


async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_admin(update):
        return

    photo = update.effective_message.photo[-1]
    draft = context.user_data.get("pending_draft")

    if context.user_data.get("awaiting_direct_post"):
        caption = (update.effective_message.caption or "").strip()
        if not caption:
            await update.effective_message.reply_text("⚠️ Rasm bilan birga post matnini (caption) ham yozing.")
            return
        context.user_data.pop("awaiting_direct_post", None)
        try:
            tg_file = await context.bot.get_file(photo.file_id)
            raw_bytes = await tg_file.download_as_bytearray()
            wm_io = await asyncio.to_thread(apply_watermark_bytes, bytes(raw_bytes))
            sent = await context.bot.send_photo(
                chat_id=ADMIN_ID,
                photo=wm_io,
                caption=_fit_caption(caption),
                parse_mode="HTML",
                reply_markup=_build_preview_keyboard(allow_no_photo=True),
            )
            final_photo_id = sent.photo[-1].file_id
        except Exception:
            final_photo_id = photo.file_id
            await context.bot.send_photo(
                chat_id=ADMIN_ID,
                photo=final_photo_id,
                caption=_fit_caption(caption),
                parse_mode="HTML",
                reply_markup=_build_preview_keyboard(allow_no_photo=True),
            )
        context.user_data["pending_draft"] = {
            "post": _fit_caption(caption),
            "photo_id": final_photo_id,
            "awaiting_photo": False,
            "awaiting_time": False,
            "awaiting_edit": False,
            "allow_no_photo": True,
        }
        return

    if not draft or not draft.get("awaiting_photo"):
        return

    try:
        tg_file = await context.bot.get_file(photo.file_id)
        raw_bytes = await tg_file.download_as_bytearray()
        wm_io = await asyncio.to_thread(apply_watermark_bytes, bytes(raw_bytes))
        sent = await context.bot.send_photo(
            chat_id=ADMIN_ID,
            photo=wm_io,
            caption=draft["post"],
            parse_mode="HTML",
            reply_markup=_build_preview_keyboard(allow_no_photo=True),
        )
        final_photo_id = sent.photo[-1].file_id
    except Exception:
        final_photo_id = photo.file_id
        await context.bot.send_photo(
            chat_id=ADMIN_ID,
            photo=final_photo_id,
            caption=draft["post"],
            parse_mode="HTML",
            reply_markup=_build_preview_keyboard(allow_no_photo=True),
        )

    draft["photo_id"] = final_photo_id
    draft["awaiting_photo"] = False
    draft["awaiting_time"] = False
    draft["awaiting_edit"] = False
    draft["allow_no_photo"] = True

    await update.effective_message.reply_text(
        f"👀 <b>Ko‘rib chiqish:</b> hoziroq joylang, tahrirlang yoki vaqt belgilang.\n"
        f"Kanal: <code>{CHANNEL_ID}</code>",
        parse_mode="HTML",
    )


async def handle_text_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_admin(update):
        return
    if not update.effective_message or not update.effective_message.text:
        return

    text = update.effective_message.text.strip()

    if context.user_data.get("awaiting_direct_post"):
        context.user_data.pop("awaiting_direct_post", None)
        context.user_data["pending_draft"] = {
            "post": text,
            "photo_id": None,
            "awaiting_photo": False,
            "awaiting_time": False,
            "awaiting_edit": False,
            "allow_no_photo": True,
        }
        await update.effective_message.reply_text(
            text,
            parse_mode="HTML",
            reply_markup=_build_preview_keyboard(allow_no_photo=True),
        )
        return

    if context.user_data.get("awaiting_custom_topic"):
        context.user_data.pop("awaiting_custom_topic", None)
        await update.effective_message.reply_text("🤖 Maxsus mavzu bo‘yicha post va Flow prompt tayyorlanmoqda...")
        await send_draft_to_admin(
            context.bot,
            ADMIN_ID,
            context,
            custom_article={"title": "Maxsus mavzu", "summary": text, "link": ""},
        )
        return

    draft = context.user_data.get("pending_draft")
    if not draft:
        return

    if draft.get("awaiting_edit"):
        draft["post"] = text
        draft["awaiting_edit"] = False
        if draft.get("photo_id"):
            await context.bot.send_photo(
                chat_id=ADMIN_ID,
                photo=draft["photo_id"],
                caption=_fit_caption(text),
                parse_mode="HTML",
                reply_markup=_build_preview_keyboard(allow_no_photo=True),
            )
        else:
            await update.effective_message.reply_text(
                f"✅ Matn yangilandi!\n\n{text}",
                parse_mode="HTML",
                reply_markup=_build_preview_keyboard(allow_no_photo=True) if draft.get("allow_no_photo") else None,
            )
        return

    if not draft.get("awaiting_time"):
        return
    if not draft.get("photo_id") and not draft.get("allow_no_photo"):
        return

    target_dt = _parse_hhmm_to_tashkent(text)
    if not target_dt:
        await update.effective_message.reply_text(
            "⚠️ Noto‘g‘ri format. Vaqtni <code>HH:MM</code> ko‘rinishida kiriting (masalan: <code>18:30</code> yoki <code>09:15</code>).",
            parse_mode="HTML",
        )
        return

    schedule_draft_at(context, draft, target_dt)
    context.user_data.pop("pending_draft", None)

    await update.effective_message.reply_text(
        f"🗓 Post navbatga qo‘shildi!\n"
        f"⏰ Chiqish vaqti (Toshkent): <b>{target_dt.strftime('%d.%m.%Y %H:%M')}</b>\n"
        f"📋 Navbatni ko‘rish uchun: <code>/queue</code>",
        parse_mode="HTML",
    )


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_admin(update):
        return
    await update.effective_message.reply_text(
        "🤖 <b>Neyro Dunyo Bot — Buyruqlar:</b>\n\n"
        "/new — Filtrlangan AI xabar va Flow prompt olish\n"
        "/weekly — Hafta topilmasi uchun tayyor shablon chiqarish\n"
        "/digest — Oxirgi 3 ta AI yangilikdan Kunlik Dayjest yasash\n"
        "/queue — Rejalashtirilgan postlar navbati\n"
        "/post — Tayyor matn/rasmni Gemini’siz joylash (avto-watermark bilan)\n"
        "/custom — O‘z mavzu/havolangizdan post va Flow prompt yasash\n"
        "/feeds — RSS manbalarini ko‘rish, qo‘shish (<code>/feeds add URL</code>) va o‘chirish (<code>/feeds del #</code>)\n"
        "/stats — Statistika va holat\n"
        "/pause — Avto-tekshiruvni to‘xtatish\n"
        "/resume — Avto-tekshiruvni qayta yoqish\n"
        "/cancel — Joriy kiritishni bekor qilish\n"
        "/help — Yordam",
        parse_mode="HTML",
    )


async def cmd_weekly(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_admin(update):
        return
    template = (
        "🛠 <b>Hafta topilmasi #1: Nomi</b>\n\n"
        "Nima qiladi — 1-2 gapda.\n\n"
        "💡 <i>Foydasi:</i>\n• ...\n• ...\n\n"
        "⚠️ <i>Cheklovi:</i> ...\n\n"
        "👉 <b>Havola:</b> https://...\n\n"
        "#HaftaTopilmasi #AI #NeyroDunyo"
    )
    await update.effective_message.reply_text(
        f"📋 <b>Shablon:</b>\n\n<code>{template}</code>\n\n"
        "To‘ldirib, <code>/post</code> orqali rasm bilan yuboring.",
        parse_mode="HTML",
    )


async def cmd_digest(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_admin(update):
        return
    await update.effective_message.reply_text("🔥 Kunlik AI dayjest tayyorlanmoqda...")
    articles = await asyncio.to_thread(fetch_digest_articles, 3)
    if not articles:
        await update.effective_message.reply_text("📭 Dayjest uchun yetarli AI yangilik topilmadi.")
        return
    try:
        post_text = await asyncio.to_thread(generate_digest_post, articles)
    except Exception as e:
        await update.effective_message.reply_text(f"❌ Dayjest tayyorlashda xato: {e}")
        return
    context.user_data["pending_draft"] = {
        "post": post_text,
        "photo_id": None,
        "awaiting_photo": False,
        "awaiting_time": False,
        "awaiting_edit": False,
        "allow_no_photo": True,
    }
    await update.effective_message.reply_text(
        post_text, parse_mode="HTML", reply_markup=_build_preview_keyboard(allow_no_photo=True)
    )


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_admin(update):
        return
    context.user_data.pop("awaiting_direct_post", None)
    context.user_data.pop("awaiting_custom_topic", None)
    draft = context.user_data.get("pending_draft")
    if draft:
        draft["awaiting_time"] = False
        draft["awaiting_edit"] = False
    await update.effective_message.reply_text("❌ Joriy amal bekor qilindi.")


async def cmd_post(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_admin(update):
        return
    context.user_data.pop("awaiting_custom_topic", None)
    context.user_data["awaiting_direct_post"] = True
    await update.effective_message.reply_text(
        "📤 Tayyor postni yuboring (matn yoki rasm+izoh). Gemini ishlatilmaydi, rasmga watermark qo‘yiladi.\n"
        "Bekor qilish: <code>/cancel</code>",
        parse_mode="HTML",
    )


async def cmd_custom(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_admin(update):
        return
    context.user_data.pop("awaiting_direct_post", None)
    context.user_data["awaiting_custom_topic"] = True
    await update.effective_message.reply_text(
        "✍️ Mavzu, qisqa matn yoki havola yuboring — Gemini post va Flow prompt tayyorlaydi.\n"
        "Bekor qilish: <code>/cancel</code>",
        parse_mode="HTML",
    )


async def cmd_feeds(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_admin(update):
        return
    args = context.args or []
    feeds = load_feeds()

    if len(args) >= 2 and args[0].lower() == "add":
        url = args[1].strip()
        if url in feeds:
            await update.effective_message.reply_text("⚠️ Bu RSS manba allaqachon ro‘yxatda bor.")
            return
        feeds.append(url)
        save_feeds(feeds)
        await update.effective_message.reply_text(f"✅ Qo‘shildi: <code>{url}</code>", parse_mode="HTML")
        return

    if len(args) >= 2 and args[0].lower() == "del":
        try:
            idx = int(args[1]) - 1
            removed = feeds.pop(idx)
            save_feeds(feeds)
            await update.effective_message.reply_text(f"🗑 O‘chirildi: <code>{removed}</code>", parse_mode="HTML")
        except (ValueError, IndexError):
            await update.effective_message.reply_text("⚠️ Masalan: <code>/feeds del 2</code>", parse_mode="HTML")
        return

    lines = ["📡 <b>RSS manbalari:</b>\n"]
    for i, url in enumerate(feeds, start=1):
        lines.append(f"{i}. <code>{url}</code>")
    lines.append("\nQo‘shish: <code>/feeds add https://...</code>\nO‘chirish: <code>/feeds del 1</code>")
    await update.effective_message.reply_text("\n".join(lines), parse_mode="HTML")


async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_admin(update):
        return
    stats = load_stats()
    store = _get_scheduled_store(context)
    seen_count = len(load_seen())
    feeds_count = len(load_feeds())
    status = "⏸ To‘xtatilgan" if stats.get("paused") else "▶️ Faol"
    db_status = "🟢 Supabase" if SUPABASE_ENABLED else "🟡 Lokal JSON"

    await update.effective_message.reply_text(
        "📊 <b>Neyro Dunyo Bot statistikasi:</b>\n\n"
        f"• Holat: <b>{status}</b>\n"
        f"• Baza: <b>{db_status}</b>\n"
        f"• Bugun chiqqan: <b>{stats.get('published_today', 0)}</b>\n"
        f"• Jami chiqqan: <b>{stats.get('published_total', 0)}</b>\n"
        f"• Navbatda: <b>{len(store)}</b>\n"
        f"• Ko‘rilgan havolalar: <b>{seen_count}</b>\n"
        f"• RSS manbalar: <b>{feeds_count}</b>",
        parse_mode="HTML",
    )


async def cmd_pause(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_admin(update):
        return
    stats = load_stats()
    stats["paused"] = True
    save_stats(stats)
    await update.effective_message.reply_text("⏸ Avtomatik RSS tekshiruvi to‘xtatildi. Yoqish: <code>/resume</code>", parse_mode="HTML")


async def cmd_resume(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_admin(update):
        return
    stats = load_stats()
    stats["paused"] = False
    save_stats(stats)
    await update.effective_message.reply_text("▶️ Avtomatik RSS tekshiruvi qayta yoqildi.")


async def cmd_new(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_admin(update):
        return
    await update.effective_message.reply_text("Yangi xabar va prompt tayyorlanmoqda...")
    await send_draft_to_admin(context.bot, ADMIN_ID, context)


async def cmd_queue(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_admin(update):
        return

    store = _get_scheduled_store(context)
    items = sorted(store.values(), key=lambda x: x["run_at"])

    if not items:
        await update.effective_message.reply_text("📭 Hozir navbatda rejalashtirilgan postlar yo‘q.")
        return

    lines = ["📋 <b>Rejalashtirilgan postlar navbati:</b>\n"]
    buttons = []
    for idx, item in enumerate(items, start=1):
        dt_str = item["run_at"].strftime("%d.%m %H:%M")
        lines.append(f"{idx}. ⏰ <b>{dt_str}</b> — {item['title']}")
        buttons.append([
            InlineKeyboardButton(f"❌ #{idx} ({dt_str}) bekor qilish", callback_data=f"cancel_sched_{item['id']}")
        ])

    await update.effective_message.reply_text(
        "\n".join(lines),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(buttons),
    )


async def auto_check_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    if not ADMIN_ID or ADMIN_ID <= 0:
        return
    if load_stats().get("paused"):
        return
    await send_draft_to_admin(context.bot, ADMIN_ID, context)


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not _is_admin(update):
        return

    await query.answer()
    data = query.data or ""

    if data == "next_post":
        await context.bot.send_message(chat_id=ADMIN_ID, text="Boshqa yangilik tayyorlanmoqda...")
        await send_draft_to_admin(context.bot, ADMIN_ID, context)

    elif data == "edit_post":
        draft = context.user_data.get("pending_draft")
        if not draft:
            await context.bot.send_message(chat_id=ADMIN_ID, text="Tahrirlash uchun faol qoralama topilmadi.")
            return
        draft["awaiting_edit"] = True
        draft["awaiting_time"] = False
        await context.bot.send_message(
            chat_id=ADMIN_ID,
            text="✏️ Yangi post matnini yuboring (eski matn o‘rniga qo‘yaman). Bekor qilish: <code>/cancel</code>",
            parse_mode="HTML",
        )

    elif data == "publish_post":
        draft = context.user_data.get("pending_draft")
        if not draft or (not draft.get("photo_id") and not draft.get("allow_no_photo")):
            await context.bot.send_message(
                chat_id=ADMIN_ID,
                text="Joylanadigan rasm yoki post topilmadi. Avval rasm yuboring.",
            )
            return

        ok, err = await publish_payload_to_channel(context.bot, draft.get("photo_id") or None, draft["post"])
        if ok:
            context.user_data.pop("pending_draft", None)
            await context.bot.send_message(
                chat_id=ADMIN_ID,
                text=f"✅ Post <code>{CHANNEL_ID}</code> kanaliga muvaffaqiyatli joylandi!",
                parse_mode="HTML",
            )
        else:
            await context.bot.send_message(
                chat_id=ADMIN_ID,
                text=(
                    f"❌ Kanalga joylashda xatolik: {err}\n\n"
                    f"Bot <code>{CHANNEL_ID}</code> kanaliga Admin qilinganini "
                    f"va <b>Post Messages</b> huquqi yoqilganini tekshiring."
                ),
                parse_mode="HTML",
            )

    elif data in ("sched_1h", "sched_3h"):
        draft = context.user_data.get("pending_draft")
        if not draft or (not draft.get("photo_id") and not draft.get("allow_no_photo")):
            await context.bot.send_message(
                chat_id=ADMIN_ID,
                text="Avval tayyor post uchun rasm yuboring.",
            )
            return

        hours = 1 if data == "sched_1h" else 3
        target_dt = datetime.now(TASHKENT_TZ) + timedelta(hours=hours)
        schedule_draft_at(context, draft, target_dt)
        context.user_data.pop("pending_draft", None)

        await context.bot.send_message(
            chat_id=ADMIN_ID,
            text=(
                f"🗓 Post <b>{hours} soatdan keyin</b>ga rejalashtirildi!\n"
                f"⏰ Chiqish vaqti (Toshkent): <b>{target_dt.strftime('%d.%m.%Y %H:%M')}</b>\n"
                f"📋 Barcha navbat: <code>/queue</code>"
            ),
            parse_mode="HTML",
        )

    elif data == "sched_custom":
        draft = context.user_data.get("pending_draft")
        if not draft or (not draft.get("photo_id") and not draft.get("allow_no_photo")):
            await context.bot.send_message(
                chat_id=ADMIN_ID,
                text="Avval tayyor post uchun rasm yuboring.",
            )
            return

        draft["awaiting_time"] = True
        draft["awaiting_edit"] = False
        await context.bot.send_message(
            chat_id=ADMIN_ID,
            text=(
                "🕒 Post qaysi vaqtda chiqishini <code>HH:MM</code> formatida yozing.\n"
                "Masalan: <code>19:00</code> yoki <code>22:15</code>"
            ),
            parse_mode="HTML",
        )

    elif data.startswith("cancel_sched_"):
        job_id = data.replace("cancel_sched_", "", 1)
        store = _get_scheduled_store(context)
        removed = store.pop(job_id, None)
        save_scheduled_disk(store, removed_id=job_id)
        for job in context.application.job_queue.get_jobs_by_name(f"sched_{job_id}"):
            job.schedule_removal()

        if removed:
            await context.bot.send_message(
                chat_id=ADMIN_ID,
                text=f"🗑 Post bekor qilindi: <b>{removed['title']}</b> ({removed['run_at'].strftime('%H:%M')})",
                parse_mode="HTML",
            )
        else:
            await context.bot.send_message(chat_id=ADMIN_ID, text="Bu post allaqachon yuborilgan yoki o‘chirilgan.")


def main() -> None:
    if not BOT_TOKEN or ADMIN_ID <= 0 or not GEMINI_API_KEY:
        raise ValueError("BOT_TOKEN, to'g'ri ADMIN_ID va GEMINI_API_KEY muhit ozgaruvchilarini kiriting!")

    start_health_server()

    app = Application.builder().token(BOT_TOKEN).post_init(restore_scheduled_jobs).build()
    app.add_handler(CommandHandler("start", cmd_help))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(CommandHandler("new", cmd_new))
    app.add_handler(CommandHandler("weekly", cmd_weekly))
    app.add_handler(CommandHandler("digest", cmd_digest))
    app.add_handler(CommandHandler("queue", cmd_queue))
    app.add_handler(CommandHandler("post", cmd_post))
    app.add_handler(CommandHandler("custom", cmd_custom))
    app.add_handler(CommandHandler("feeds", cmd_feeds))
    app.add_handler(CommandHandler("stats", cmd_stats))
    app.add_handler(CommandHandler("pause", cmd_pause))
    app.add_handler(CommandHandler("resume", cmd_resume))
    app.add_handler(MessageHandler(filters.PHOTO, handle_photo))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text_message))
    app.add_handler(CallbackQueryHandler(handle_callback))

    app.job_queue.run_repeating(auto_check_job, interval=CHECK_INTERVAL_SECONDS, first=10)

    print(f"Web Service va Telegram bot ishga tushdi... (Supabase: {'ON' if SUPABASE_ENABLED else 'OFF'})")
    app.run_polling(stop_signals=None)


if __name__ == "__main__":
    main()
