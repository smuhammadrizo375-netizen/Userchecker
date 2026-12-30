import asyncio
import html
import os
import re
import time

import aiohttp
from aiohttp import web
from telethon import TelegramClient, errors
from telethon.sessions import StringSession
from telethon.tl.functions.contacts import ResolveUsernameRequest

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
BOT_TOKEN = os.environ["BOT_TOKEN"]
API = f"https://api.telegram.org/bot{BOT_TOKEN}/"

NAME_RE = re.compile(r"^[a-z][a-z0-9_]{3,31}$")
STATUS_RE = re.compile(r'tm-section-header-status[^"]*">\s*([^<]+?)\s*<')
CACHE = {}  # username -> (vaqt, natija)

tg = TelegramClient(StringSession(), API_ID, API_HASH, flood_sleep_threshold=0)
http: aiohttp.ClientSession


async def call(method, **data):
    async with http.post(API + method, json=data) as r:
        res = await r.json()
    if not res.get("ok"):
        print(method, "xato:", res.get("description"))
    return res


async def fragment_status(name):
    """Fragmentdagi holat: 'for sale', 'on auction', 'sold', ... yoki None."""
    try:
        async with http.get(
            f"https://fragment.com/username/{name}",
            allow_redirects=False,
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=aiohttp.ClientTimeout(total=5),
        ) as r:
            if r.status != 200:
                return None
            found = STATUS_RE.search(await r.text())
            return found.group(1).lower() if found else None
    except (aiohttp.ClientError, asyncio.TimeoutError):
        return None


async def telegram_taken(name):
    """True - band, False - topilmadi, None - tekshirib bo'lmadi."""
    try:
        await tg(ResolveUsernameRequest(name))
        return True
    except errors.UsernameNotOccupiedError:
        return False
    except errors.FloodWaitError as e:
        print("FloodWait:", e.seconds)
        return None
    except Exception as e:
        print("Telegram xato:", type(e).__name__)
        return None


async def check(name):
    hit = CACHE.get(name)
    if hit and time.time() - hit[0] < 120:
        return hit[1]

    frag, taken = await asyncio.gather(fragment_status(name), telegram_taken(name))

    if frag in ("for sale", "on auction", "available"):
        result = ("sale", taken is True)
    elif taken:
        result = ("taken", True)
    elif frag in ("sold", "taken"):
        result = ("taken", False)
    elif taken is None:
        # Telegram cheklov qo'ysa, t.me sahifasi orqali tekshiramiz
        _, state = await web_check(name, asyncio.Semaphore(1))
        if state == "error":
            return ("error", False)
        result = (state, state == "taken")
    elif len(name) < 5:
        result = ("closed", False)
    else:
        result = ("free", False)

    if len(CACHE) > 5000:
        CACHE.clear()
    CACHE[name] = (time.time(), result)
    return result


def keyboard(name, state, has_owner):
    rows = []
    if has_owner:
        rows.append([{"text": "👤 Egasini ko‘rish", "url": f"https://t.me/{name}", "style": "danger"}])
    if state == "sale":
        rows.append([{"text": "💎 Fragmentda ko‘rish", "url": f"https://fragment.com/username/{name}", "style": "primary"}])
    rows.append([{"text": "🔍 Boshqa username qidirish", "callback_data": "again", "style": "success"}])
    return {"inline_keyboard": rows}


TEXTS = {
    "free": "✅ <b>BO‘SH</b>\n\nBu username’ni olishga urinib ko‘rishingiz mumkin.",
    "taken": "⛔️ <b>BAND</b>\n\nBu username egallangan.",
    "sale": "💎 <b>SOTUVDA</b>\n\nBu username Fragment’da sotilmoqda.",
    "closed": "🔒 <b>OLIB BO‘LMAYDI</b>\n\n4 belgili username’lar faqat Fragment orqali beriladi.",
    "error": "⚠️ Hozir tekshirib bo‘lmadi. Birozdan keyin qayta urinib ko‘ring.",
}


MAX_LIST = 200
BUSY = set()  # hozir ro'yxati tekshirilayotgan chatlar


async def web_check(name, limit):
    """Ro'yxat uchun: Telegram limitiga tegmaslik uchun t.me va Fragment sahifalari."""
    async with limit:
        frag = await fragment_status(name)
        await asyncio.sleep(0.3)
        if frag in ("for sale", "on auction", "available"):
            return name, "sale"
        if frag in ("sold", "taken"):
            return name, "taken"
        try:
            async with http.get(f"https://t.me/{name}", timeout=aiohttp.ClientTimeout(total=8)) as r:
                if r.status != 200:
                    return name, "error"
                page = await r.text()
        except (aiohttp.ClientError, asyncio.TimeoutError):
            return name, "error"
    if 'class="tgme_page_title"' in page:
        return name, "taken"
    return name, "closed" if len(name) < 5 else "free"


async def check_list(chat, words):
    names = list(dict.fromkeys(
        re.sub(r"^(https?://)?(t\.me/)?@?", "", w.lower()).rstrip("/") for w in words))
    good = [n for n in names if NAME_RE.match(n)]
    bad = len(names) - len(good)
    if not good:
        await call("sendMessage", chat_id=chat, text="❗️ Ro‘yxatda to‘g‘ri username yo‘q.")
        return
    if chat in BUSY:
        await call("sendMessage", chat_id=chat, text="⏳ Oldingi ro‘yxat hali tekshirilmoqda.")
        return
    BUSY.add(chat)
    try:
        extra = max(0, len(good) - MAX_LIST)
        good = good[:MAX_LIST]
        await call("sendMessage", chat_id=chat, text=f"⏳ {len(good)} ta username tekshirilmoqda...")
        limit = asyncio.Semaphore(5)
        results = await asyncio.gather(*(web_check(n, limit) for n in good))

        parts = []
        for state, title in (("free", "✅ BO‘SH (ehtimol)"), ("sale", "💎 SOTUVDA"),
                             ("taken", "⛔️ BAND"), ("closed", "🔒 OLIB BO‘LMAYDI"),
                             ("error", "⚠️ TEKSHIRILMADI")):
            found = [f"@{n}" for n, st in results if st == state]
            if found:
                parts += ["", f"{title}: {len(found)}", *found]
        if bad:
            parts += ["", f"Noto‘g‘ri yozilgan: {bad}"]
        if extra:
            parts += ["", f"Limitdan ortiq, tekshirilmadi: {extra}"]

        chunks, chunk = [], ""
        for line in parts:
            if len(chunk) + len(line) > 3800:
                chunks.append(chunk)
                chunk = ""
            chunk += line + "\n"
        chunks.append(chunk)
        for i, chunk in enumerate(chunks):
            data = {"chat_id": chat, "text": chunk}
            if i == len(chunks) - 1:
                data["reply_markup"] = keyboard("", "list", False)
            await call("sendMessage", **data)
    finally:
        BUSY.discard(chat)


async def read_txt(doc):
    if not doc.get("file_name", "").lower().endswith(".txt") or doc.get("file_size", 0) > 100_000:
        return None
    info = await call("getFile", file_id=doc["file_id"])
    if not info.get("ok"):
        return None
    url = f"https://api.telegram.org/file/bot{BOT_TOKEN}/{info['result']['file_path']}"
    async with http.get(url) as r:
        return (await r.read()).decode("utf-8", errors="ignore")


async def handle(update):
    if cb := update.get("callback_query"):
        await call("answerCallbackQuery", callback_query_id=cb["id"])
        if msg := cb.get("message"):
            await call("sendMessage", chat_id=msg["chat"]["id"], text="✍️ Username yuboring:")
        return

    msg = update.get("message")
    if not msg or msg["chat"]["type"] != "private":
        return
    chat = msg["chat"]["id"]
    if "document" in msg:
        content = await read_txt(msg["document"])
        if content is None:
            await call("sendMessage", chat_id=chat, text="❗️ Kichik .txt fayl yuboring.")
        else:
            await check_list(chat, [w for w in re.split(r"[\s,;]+", content) if w])
        return
    if "text" not in msg:
        return
    text = msg["text"].strip()

    if text.startswith("/"):
        await call("sendMessage", chat_id=chat, parse_mode="HTML",
                   text="👋 <b>Username tekshiruvchi bot</b>\n\n"
                        "Username yuboring, men uning bo‘sh, band yoki sotuvda ekanini aytaman.\n\n"
                        "Masalan: <code>@angel</code>\n\n"
                        "📋 Ro‘yxat (200 tagacha): har birini yangi qatorga yozing yoki .txt fayl yuboring.")
        return

    words = [w for w in re.split(r"[\s,;]+", text) if w]
    if len(words) > 1:
        await check_list(chat, words)
        return

    name = re.sub(r"^(https?://)?(t\.me/)?@?", "", text.lower()).rstrip("/")
    if not NAME_RE.match(name):
        await call("sendMessage", chat_id=chat,
                   text="❗️ Noto‘g‘ri username. 4–32 belgi: lotin harflari, raqam va _ (harf bilan boshlanadi).")
        return

    await call("sendChatAction", chat_id=chat, action="typing")
    state, has_owner = await check(name)
    await call("sendMessage", chat_id=chat, parse_mode="HTML",
               text=f"🔎 <b>@{html.escape(name)}</b>\n\n{TEXTS[state]}",
               reply_markup=keyboard(name, state, has_owner))


async def main():
    global http
    http = aiohttp.ClientSession()

    # Render uchun kichik web-server
    app = web.Application()
    app.router.add_get("/", lambda r: web.Response(text="OK"))
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", int(os.getenv("PORT", 10000))).start()

    await tg.start(bot_token=BOT_TOKEN)
    await call("deleteWebhook")
    print("Bot ishga tushdi")

    offset, tasks = 0, set()
    while True:
        try:
            res = await call("getUpdates", offset=offset, timeout=30)
            if not res.get("ok"):
                await asyncio.sleep(3)
            for update in res.get("result", []):
                offset = update["update_id"] + 1
                task = asyncio.create_task(handle(update))
                tasks.add(task)
                task.add_done_callback(tasks.discard)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
            print("Tarmoq xatosi:", type(e).__name__)
            await asyncio.sleep(3)


if __name__ == "__main__":
    asyncio.run(main())
