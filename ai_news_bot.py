import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
import threading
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
ADMIN_ID = int(os.environ.get("ADMIN_ID", "0"))
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
CHANNEL_ID_RAW = os.environ.get("CHANNEL_ID", "-1006032988044").strip()
CHANNEL_ID: int | str = int(CHANNEL_ID_RAW) if CHANNEL_ID_RAW.lstrip("-").isdigit() else CHANNEL_ID_RAW
PORT = int(os.environ.get("PORT", "10000"))

CHECK_INTERVAL_SECONDS = 3 * 60 * 60
SEEN_FILE = "seen_links.json"
MAX_CAPTION_LENGTH = 1024

RSS_FEEDS = [
    "https://techcrunch.com/category/artificial-intelligence/feed/",
    "https://www.theverge.com/rss/ai-artificial-intelligence/index.xml",
    "https://venturebeat.com/category/ai/feed/",
]

client = genai.Client(api_key=GEMINI_API_KEY)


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


def fetch_new_article() -> dict[str, str] | None:
    seen = load_seen()
    for url in RSS_FEEDS:
        feed = feedparser.parse(url)
        for entry in feed.entries[:10]:
            link = entry.get("link", "").strip()
            if not link or link in seen:
                continue
            title = entry.get("title", "").strip()
            summary = entry.get("summary", "").strip()
            seen.add(link)
            save_seen(seen)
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
    # Oxirgi qatorni (odatda heshteglarni) saqlab qolishga harakat qilamiz
    parts = text.rsplit("\n\n", 1)
    if len(parts) == 2 and len(parts[1]) < 150:
        footer = "\n\n" + parts[1]
        available = limit - len(footer) - 3
        if available > 100:
            return parts[0][:available].rstrip() + "..." + footer
    return text[: limit - 3].rstrip() + "..."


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


async def send_draft_to_admin(bot, chat_id: int, context: ContextTypes.DEFAULT_TYPE) -> None:
    article = await asyncio.to_thread(fetch_new_article)
    if not article:
        await bot.send_message(chat_id=chat_id, text="Hozircha yangi o'qilmagan xabar topilmadi.")
        return

    try:
        data = await asyncio.to_thread(generate_post_and_flow_prompt, article)
    except Exception as e:
        await bot.send_message(chat_id=chat_id, text=f"Xatolik: {e}")
        return

    post_text = data["post"]
    flow_prompt = data["image_prompt"]

    context.user_data["pending_draft"] = {
        "post": post_text,
        "photo_id": None,
        "awaiting_photo": True,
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
    if not update.effective_user or update.effective_user.id != ADMIN_ID:
        return

    draft = context.user_data.get("pending_draft")
    if not draft or not draft.get("awaiting_photo"):
        await update.effective_message.reply_text(
            "Hozir rasm kutilmayapti. Avval /new bosing yoki yangi post tayyorlang."
        )
        return

    photo = update.effective_message.photo[-1]
    draft["photo_id"] = photo.file_id
    draft["awaiting_photo"] = False

    preview_keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✅ Kanalga joylash", callback_data="publish_post"),
            InlineKeyboardButton("🔄 Boshqa yangilik ber", callback_data="next_post"),
        ]
    ])

    await update.effective_message.reply_text(
        f"👀 <b>Ko‘rib chiqish (kanalga chiqadigan ko‘rinish):</b>\n\n"
        f"Manzil: <code>{CHANNEL_ID}</code>",
        parse_mode="HTML",
    )

    await context.bot.send_photo(
        chat_id=ADMIN_ID,
        photo=draft["photo_id"],
        caption=draft["post"],
        parse_mode="HTML",
        reply_markup=preview_keyboard,
    )


async def cmd_new(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or update.effective_user.id != ADMIN_ID:
        return
    await update.effective_message.reply_text("Yangi xabar va prompt tayyorlanmoqda...")
    await send_draft_to_admin(context.bot, ADMIN_ID, context)


async def auto_check_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    await send_draft_to_admin(context.bot, ADMIN_ID, context)


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query.from_user or query.from_user.id != ADMIN_ID:
        await query.answer("Ruxsat yo'q", show_alert=True)
        return

    await query.answer()

    if query.data == "next_post":
        await context.bot.send_message(chat_id=ADMIN_ID, text="Boshqa yangilik tayyorlanmoqda...")
        await send_draft_to_admin(context.bot, ADMIN_ID, context)

    elif query.data == "publish_post":
        draft = context.user_data.get("pending_draft")
        if not draft or not draft.get("photo_id"):
            await context.bot.send_message(
                chat_id=ADMIN_ID,
                text="Joylanadigan rasm yoki post topilmadi. Avval rasm yuboring.",
            )
            return

        try:
            await context.bot.send_photo(
                chat_id=CHANNEL_ID,
                photo=draft["photo_id"],
                caption=draft["post"],
                parse_mode="HTML",
            )
            context.user_data.pop("pending_draft", None)
            await context.bot.send_message(
                chat_id=ADMIN_ID,
                text=f"✅ Post <code>{CHANNEL_ID}</code> kanaliga muvaffaqiyatli joylandi!",
                parse_mode="HTML",
            )
        except Exception as e:
            await context.bot.send_message(
                chat_id=ADMIN_ID,
                text=(
                    f"❌ Kanalga joylashda xatolik: {e}\n\n"
                    f"Bot <code>{CHANNEL_ID}</code> kanaliga Admin qilinganini "
                    f"va <b>Post Messages</b> huquqi yoqilganini tekshiring."
                ),
                parse_mode="HTML",
            )


def main() -> None:
    if not BOT_TOKEN or not ADMIN_ID or not GEMINI_API_KEY:
        raise ValueError("BOT_TOKEN, ADMIN_ID va GEMINI_API_KEY muhit ozgaruvchilarini kiriting!")

    start_health_server()

    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_new))
    app.add_handler(CommandHandler("new", cmd_new))
    app.add_handler(MessageHandler(filters.PHOTO, handle_photo))
    app.add_handler(CallbackQueryHandler(handle_callback))

    app.job_queue.run_repeating(auto_check_job, interval=CHECK_INTERVAL_SECONDS, first=10)

    print("Web Service va Telegram bot ishga tushdi...")
    app.run_polling(stop_signals=None)


if __name__ == "__main__":
    main()
