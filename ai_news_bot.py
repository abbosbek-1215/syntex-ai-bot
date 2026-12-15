import asyncio
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
import threading
import time
import uuid
from zoneinfo import ZoneInfo

import feedparser
from google import genai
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
PORT = int(os.environ.get("PORT", "10000"))

TASHKENT_TZ = ZoneInfo("Asia/Tashkent")
CHECK_INTERVAL_SECONDS = 3 * 60 * 60
SEEN_FILE = "seen_links.json"
SCHEDULE_FILE = "scheduled_posts.json"
MAX_CAPTION_LENGTH = 1024

RSS_FEEDS = [
    "https://techcrunch.com/category/artificial-intelligence/feed/",
    "https://www.theverge.com/rss/ai-artificial-intelligence/index.xml",
    "https://venturebeat.com/category/ai/feed/",
    "https://www.wired.com/feed/tag/ai/latest/rss",
    "https://www.technologyreview.com/topic/artificial-intelligence/feed",
]

client = genai.Client(api_key=GEMINI_API_KEY)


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


def load_seen() -> set[str]:
    if os.path.exists(SEEN_FILE):
        with open(SEEN_FILE, "r", encoding="utf-8") as f:
            return set(json.load(f))
    return set()


def save_seen(seen: set[str]) -> None:
    with open(SEEN_FILE, "w", encoding="utf-8") as f:
        json.dump(list(seen)[-500:], f, ensure_ascii=False, indent=2)


def mark_link_seen(link: str) -> None:
    if not link:
        return
    seen = load_seen()
    seen.add(link)
    save_seen(seen)


def load_scheduled_disk() -> dict[str, dict]:
    if not os.path.exists(SCHEDULE_FILE):
        return {}
    try:
        with open(SCHEDULE_FILE, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            return {}
        restored: dict[str, dict] = {}
        for job_id, item in raw.items():
            run_at_iso = item.get("run_at")
            if not run_at_iso:
                continue
            dt = datetime.fromisoformat(run_at_iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=TASHKENT_TZ)
            else:
                dt = dt.astimezone(TASHKENT_TZ)
            restored[job_id] = {
                "id": item.get("id", job_id),
                "title": item.get("title", "Post"),
                "post": item.get("post", ""),
                "photo_id": item.get("photo_id", ""),
                "run_at": dt,
            }
        return restored
    except Exception:
        return {}


def save_scheduled_disk(store: dict[str, dict]) -> None:
    serializable = {}
    for job_id, item in store.items():
        run_at = item.get("run_at")
        serializable[job_id] = {
            "id": item.get("id", job_id),
            "title": item.get("title", "Post"),
            "post": item.get("post", ""),
            "photo_id": item.get("photo_id", ""),
            "run_at": run_at.isoformat() if isinstance(run_at, datetime) else str(run_at),
        }
    with open(SCHEDULE_FILE, "w", encoding="utf-8") as f:
        json.dump(serializable, f, ensure_ascii=False, indent=2)


def fetch_new_article() -> dict[str, str] | None:
    seen = load_seen()
    for url in RSS_FEEDS:
        feed = feedparser.parse(url)
        for entry in feed.entries[:15]:
            link = entry.get("link", "").strip()
            if not link or link in seen:
                continue
            title = entry.get("title", "").strip()
            summary = entry.get("summary", "").strip()
            return {"title": title, "summary": summary, "link": link}
    return None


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


def _build_preview_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Hoziroq joylash", callback_data="publish_post")],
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


async def publish_payload_to_channel(bot, photo_id: str, post_text: str) -> tuple[bool, str]:
    try:
        await bot.send_photo(
            chat_id=CHANNEL_ID,
            photo=photo_id,
            caption=post_text,
            parse_mode="HTML",
        )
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

    save_scheduled_disk(store)

    ok, err = await publish_payload_to_channel(context.bot, item["photo_id"], item["post"])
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
        "photo_id": draft["photo_id"],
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
            changed = True
            continue

        if run_at <= now:
            store.pop(job_id, None)
            changed = True
            ok, err = await publish_payload_to_channel(app.bot, item["photo_id"], item["post"])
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
Quyidagi inglizcha yangilik asosida ikkita narsa tayyorla:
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
- Mavzuga aniq bog'liq vizual sahna tasvirla (masalan: futuristik laboratoriya, kod yozayotgan odam, neyrotarmoq vizualizatsiyasi va h.k. - mavzuga qarab).
- Yorug'lik, kamera burchagi, uslub va sifatni aniq ko'rsat (masalan: editorial tech photography, cinematic lighting, depth of field, 8k, ultra-detailed, minimalist aesthetic).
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


async def send_draft_to_admin(bot, chat_id: int, context: ContextTypes.DEFAULT_TYPE) -> None:
    article = await asyncio.to_thread(fetch_new_article)
    if not article:
        await bot.send_message(chat_id=chat_id, text="Hozircha yangi o'qilmagan xabar topilmadi.")
        return

    try:
        data = await asyncio.to_thread(generate_post_and_flow_prompt, article)
    except Exception as e:
        await bot.send_message(
            chat_id=chat_id,
            text=f"⚠️ Gemini vaqtincha band yoki xatolik berdi, xabar saqlab qolindi. Qayta `/new` bosing.\n\nTafsilot: {e}",
        )
        return

    # Faqat muvaffaqiyatli yaratilgandan keyin ko'rilgan deb belgilaymiz
    await asyncio.to_thread(mark_link_seen, article["link"])

    post_text = data["post"]
    flow_prompt = data["image_prompt"]

    context.user_data["pending_draft"] = {
        "post": post_text,
        "photo_id": None,
        "awaiting_photo": True,
        "awaiting_time": False,
    }

    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("Boshqa yangilik ber", callback_data="next_post")]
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
            f"👉 Endi ushbu promptni olib, Flow'da rasm qilib oling va menga tashang."
        ),
        parse_mode="HTML",
        reply_markup=keyboard,
    )


async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_admin(update):
        return

    draft = context.user_data.get("pending_draft")
    if not draft or not draft.get("awaiting_photo"):
        return

    photo = update.effective_message.photo[-1]
    draft["photo_id"] = photo.file_id
    draft["awaiting_photo"] = False
    draft["awaiting_time"] = False

    await update.effective_message.reply_text(
        f"👀 <b>Ko‘rib chiqish:</b> hoziroq joylang yoki vaqt belgilang.\n"
        f"Kanal: <code>{CHANNEL_ID}</code>",
        parse_mode="HTML",
    )

    await context.bot.send_photo(
        chat_id=ADMIN_ID,
        photo=draft["photo_id"],
        caption=draft["post"],
        parse_mode="HTML",
        reply_markup=_build_preview_keyboard(),
    )


async def handle_text_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_admin(update):
        return
    if not update.effective_message or not update.effective_message.text:
        return

    draft = context.user_data.get("pending_draft")
    if not draft or not draft.get("awaiting_time") or not draft.get("photo_id"):
        return

    raw_time = update.effective_message.text.strip()
    target_dt = _parse_hhmm_to_tashkent(raw_time)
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

    elif data == "publish_post":
        draft = context.user_data.get("pending_draft")
        if not draft or not draft.get("photo_id"):
            await context.bot.send_message(
                chat_id=ADMIN_ID,
                text="Joylanadigan rasm yoki post topilmadi. Avval rasm yuboring.",
            )
            return

        ok, err = await publish_payload_to_channel(context.bot, draft["photo_id"], draft["post"])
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
        if not draft or not draft.get("photo_id"):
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
        if not draft or not draft.get("photo_id"):
            await context.bot.send_message(
                chat_id=ADMIN_ID,
                text="Avval tayyor post uchun rasm yuboring.",
            )
            return

        draft["awaiting_time"] = True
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
        save_scheduled_disk(store)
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
    app.add_handler(CommandHandler("start", cmd_new))
    app.add_handler(CommandHandler("new", cmd_new))
    app.add_handler(CommandHandler("queue", cmd_queue))
    app.add_handler(MessageHandler(filters.PHOTO, handle_photo))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text_message))
    app.add_handler(CallbackQueryHandler(handle_callback))

    app.job_queue.run_repeating(auto_check_job, interval=CHECK_INTERVAL_SECONDS, first=10)

    print("Web Service va Telegram bot ishga tushdi...")
    app.run_polling(stop_signals=None)


if __name__ == "__main__":
    main()
