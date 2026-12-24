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
    except Exception:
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
    except Exception:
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
        except Exception:
            pass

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
        except Exception:
            pass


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
        except Exception:
            pass

    raw = _read_json_local(SCHEDULE_FILE, {})
    if not isinstance(raw, dict):
        return {}
    rows_list = [{"id": k, **(v if isinstance(v, dict) else {})} for k, v in raw.items()]
    return _parse_schedule_rows(rows_list)


def save_scheduled_disk(store: dict[str, dict]) -> None:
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
            if rows_payload:
                _sb_request("POST", "scheduled_posts", payload=rows_payload, params="on_conflict=id")
            existing = _sb_request("GET", "scheduled_posts", params="select=id")
            if isinstance(existing, list):
                keep_ids = {r["id"] for r in rows_payload}
                for r in existing:
                    rid = r.get("id")
                    if rid and rid not in keep_ids:
                        q = urllib.parse.quote(str(rid), safe="")
                        _sb_request("DELETE", "scheduled_posts", params=f"id=eq.{q}")
        except Exception:
            pass


def _is_ai_model_news(title: str, summary: str) -> bool:
    text = f"{title} {summary}".lower()
    if any(bad in text for bad in BLOCK_KEYWORDS) and not any(
        good in text for good in ("release", "released", "launch", "launched", "weights", "open-source", "benchmark")
    ):
        return False
    return any(kw in text for kw in AI_KEYWORDS)


def fetch_new_article() -> dict[str, str] | None:
    seen = load_seen()
    for url in load_feeds():
        try:
            feed = feedparser.parse(url)
            for entry in feed.entries[:20]:
                link = entry.get("link", "").strip()
                if not link or link in seen:
                    continue
                title = entry.get("title", "").strip()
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
            feed = feedparser.parse(url)
            for entry in feed.entries[:10]:
                title = entry.get("title", "").strip()
                summary = entry.get("summary", "").strip()
                link = entry.get("link", "").strip()
                if not title or title in seen_titles:
                    continue
                if not _is_ai_model_news(title, summary):
                    continue
                seen_titles.add(title)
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


async def scheduled_post_job(context: ContextTypes.
