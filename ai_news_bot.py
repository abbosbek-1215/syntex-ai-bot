import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import threading
import feedparser
from google import genai
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, ContextTypes

BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.environ.get("ADMIN_ID", "0"))
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
PORT = int(os.environ.get("PORT", "10000"))

CHECK_INTERVAL_SECONDS = 3 * 60 * 60
SEEN_FILE = "seen_links.json"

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
- Tuzilmasi:
  1-qator: ⚡ <b>Qisqa, kuchli va qiziqarli sarlavha</b>
  Keyin 2-3 ta qisqa xatboshi (yangilikning eng muhim faktlari).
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
    raw = (response.text or "").strip()
    if raw.startswith("```"):
        raw = raw.split("\n", 1)[1].rsplit("```", 1)[0].strip()
    return json.loads(raw)


async def send_draft_to_admin(bot, chat_id: int) -> None:
    article = await asyncio.to_thread(fetch_new_article)
    if not article:
        await bot.send_message(chat_id=chat_id, text="Hozircha yangi o'qilmagan xabar topilmadi.")
        return

    try:
        data = await asyncio.to_thread(generate_post_and_flow_prompt, article)
    except Exception as e:
        await bot.send_message(chat_id=chat_id, text=f"Xatolik: {e}")
        return

    post_text = f"{data['post']}\n\n🔗 Manba: {article['link']}"
    flow_prompt = data["image_prompt"]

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
        text=f"<b>Google Flow rasm prompti</b>:\n\n<code>{flow_prompt}</code>",
        parse_mode="HTML",
        reply_markup=keyboard,
    )


async def cmd_new(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id != ADMIN_ID:
        return
    await update.effective_message.reply_text("Yangi xabar va prompt tayyorlanmoqda...")
    await send_draft_to_admin(context.bot, ADMIN_ID)


async def auto_check_job(context: ContextTypes.DEFAULT_TYPE) -> None:
    await send_draft_to_admin(context.bot, ADMIN_ID)


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query.from_user.id != ADMIN_ID:
        await query.answer("Ruxsat yo'q", show_alert=True)
        return

    await query.answer()
    if query.data == "next_post":
        await context.bot.send_message(chat_id=ADMIN_ID, text="Boshqa yangilik tayyorlanmoqda...")
        await send_draft_to_admin(context.bot, ADMIN_ID)


def main() -> None:
    if not BOT_TOKEN or not ADMIN_ID or not GEMINI_API_KEY:
        raise ValueError("BOT_TOKEN, ADMIN_ID va GEMINI_API_KEY muhit ozgaruvchilarini kiriting!")

    start_health_server()

    app = Application.builder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", cmd_new))
    app.add_handler(CommandHandler("new", cmd_new))
    app.add_handler(CallbackQueryHandler(handle_callback))

    app.job_queue.run_repeating(auto_check_job, interval=CHECK_INTERVAL_SECONDS, first=10)

    print("Web Service va Telegram bot ishga tushdi...")
    app.run_polling(stop_signals=None)


if __name__ == "__main__":
    main()
