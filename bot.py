import os, json, hmac, hashlib, re, time, base64, asyncio, logging
from io import BytesIO
from urllib.parse import parse_qsl

import aiohttp, aiosqlite
from aiohttp import web
from aiogram import Bot, Dispatcher, F
from aiogram.filters import CommandStart, Command
from aiogram.types import (Message, WebAppInfo, InlineKeyboardMarkup,
                           InlineKeyboardButton, MenuButtonWebApp, FSInputFile)

logging.basicConfig(level=logging.INFO)
TOKEN = os.environ["BOT_TOKEN"]
GKEY = os.environ["GEMINI_API_KEY"]
MODEL = os.getenv("GEMINI_MODEL", "gemini-2.5-flash")
WEBAPP = os.getenv("WEBAPP_URL", "").rstrip("/")
DB = os.getenv("DB_PATH", "/data/aiko.db" if os.path.isdir("/data") else "aiko.db")
PORT = int(os.getenv("PORT", "8080"))
HERE = os.path.dirname(os.path.abspath(__file__))

EMOTIONS = ["happy", "calm", "curious", "surprised", "thoughtful", "sad", "playful"]
ANIMS = ["none", "head_tilt", "nod", "shake", "bounce", "laugh"]
DEFAULT_CFG = {"memory": True, "intensity": 2, "lang": "auto", "voice": True,
               "auto": False, "rate": 1.0, "hair": "blue", "bg": "night", "char": "aiko"}
SENSITIVE = re.compile(r"(parol|password|пароль|cvv|cvc|karta raqam|card number|"
                       r"\b\d{12,19}\b|\bpin\b|iban|passport|pasport)", re.I)

try:
    with open(os.path.join(HERE, "characters.json"), encoding="utf-8") as f:
        CHARS = {c["id"]: c for c in json.load(f)}
except Exception:
    logging.exception("characters.json o'qilmadi")
    CHARS = {"aiko": {"id": "aiko", "name": "Aiko", "kind": "svg", "pitch": 1.2,
                      "intro": "Salom! Men Aiko.",
                      "persona": "Sen Aiko'san: do'stona anime yordamchi qiz."}}


def cid_of(cfg):
    return cfg["char"] if cfg["char"] in CHARS else next(iter(CHARS))


SYSTEM = """{persona}
Robotdek emas, tabiiy gapir. Qisqa va aniq javob ber
(odatda 1-4 gap), foydalanuvchi so'ramasa uzun yozma.
Til: {lang}. Xarakter kuchi (1=sokin, 3=juda jonli va o'ynoqi): {intensity}.
Foydalanuvchi xotirasi (kerak bo'lsa tabiiy ishlat, takrorlayverma):
{memories}
Parol, karta raqami, pasport va boshqa maxfiy ma'lumotlarni "remember"ga YOZMA.
Faqat JSON qaytar, boshqa hech narsa yozma:
{{"heard": "ovozli xabar bo'lsa, eshitganing; aks holda bo'sh",
 "response": "javob matni",
 "lang": "uz|ru|en (javob tili)",
 "emotion": "{emotions}",
 "animation": "{anims}",
 "remember": ["foydalanuvchi haqida uzoq muddat foydali yangi fakt (bo'lmasa bo'sh ro'yxat)"]}}"""


# ---------- database ----------
async def q(sql, a=(), rows=False):
    async with aiosqlite.connect(DB) as d:
        d.row_factory = aiosqlite.Row
        c = await d.execute(sql, a)
        out = [dict(r) for r in await c.fetchall()] if rows else c.lastrowid
        await d.commit()
        return out


async def init_db():
    os.makedirs(os.path.dirname(os.path.abspath(DB)), exist_ok=True)
    async with aiosqlite.connect(DB) as d:
        await d.executescript("""
        CREATE TABLE IF NOT EXISTS msgs(id INTEGER PRIMARY KEY, uid INT, role TEXT,
            text TEXT, emotion TEXT, ts INT);
        CREATE TABLE IF NOT EXISTS mem(id INTEGER PRIMARY KEY, uid INT, text TEXT, ts INT);
        CREATE TABLE IF NOT EXISTS cfg(uid INT PRIMARY KEY, data TEXT);
        CREATE INDEX IF NOT EXISTS i_msgs ON msgs(uid, id);
        CREATE INDEX IF NOT EXISTS i_mem ON mem(uid, id);""")
        try:
            await d.execute("ALTER TABLE msgs ADD COLUMN cid TEXT DEFAULT 'aiko'")
        except Exception:
            pass
        await d.commit()


async def get_cfg(uid):
    r = await q("SELECT data FROM cfg WHERE uid=?", (uid,), rows=True)
    cfg = dict(DEFAULT_CFG)
    if r:
        cfg.update(json.loads(r[0]["data"]))
    return cfg


async def set_cfg(uid, new):
    cfg = await get_cfg(uid)
    for k, v in new.items():
        if k == "char" and v not in CHARS:
            continue
        if k in DEFAULT_CFG and type(v) == type(DEFAULT_CFG[k]):
            cfg[k] = v
    await q("INSERT OR REPLACE INTO cfg(uid,data) VALUES(?,?)", (uid, json.dumps(cfg)))
    return cfg


# ---------- AI ----------
async def gemini(contents, system):
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{MODEL}:generateContent"
    body = {"systemInstruction": {"parts": [{"text": system}]}, "contents": contents,
            "generationConfig": {"responseMimeType": "application/json", "temperature": 0.9}}
    try:
        async with aiohttp.ClientSession() as s:
            async with s.post(url, json=body, headers={"x-goog-api-key": GKEY},
                              timeout=aiohttp.ClientTimeout(total=60)) as r:
                data = await r.json()
        return json.loads(data["candidates"][0]["content"]["parts"][0]["text"])
    except Exception:
        logging.exception("gemini failed")
        return None


async def aiko_reply(uid, text=None, audio=None, regenerate=False):
    cfg = await get_cfg(uid)
    cid = cid_of(cfg)
    now = int(time.time())
    if regenerate:
        last = await q("SELECT id FROM msgs WHERE uid=? AND cid=? AND role='model' ORDER BY id DESC LIMIT 1",
                       (uid, cid), rows=True)
        if last:
            await q("DELETE FROM msgs WHERE id=?", (last[0]["id"],))
    elif text:
        await q("INSERT INTO msgs(uid,cid,role,text,ts) VALUES(?,?,?,?,?)", (uid, cid, "user", text, now))

    hist = await q("SELECT role,text FROM msgs WHERE uid=? AND cid=? ORDER BY id DESC LIMIT 24",
                   (uid, cid), rows=True)
    contents = [{"role": h["role"], "parts": [{"text": h["text"]}]} for h in reversed(hist)]
    if audio:
        contents.append({"role": "user", "parts": [
            {"inline_data": {"mime_type": "audio/ogg", "data": base64.b64encode(audio).decode()}},
            {"text": "(Ovozli xabar. Eshitganingni 'heard' maydoniga yoz va unga javob ber.)"}]})

    mems = await q("SELECT text FROM mem WHERE uid=? ORDER BY id DESC LIMIT 40", (uid,), rows=True) \
        if cfg["memory"] else []
    lang = {"auto": "foydalanuvchi qaysi tilda yozsa, o'sha tilda (o'zbek, rus yoki ingliz); "
                    "til noaniq bo'lsa o'zbekcha",
            "uz": "o'zbek", "ru": "rus", "en": "ingliz"}[cfg["lang"]]
    system = SYSTEM.format(persona=CHARS[cid]["persona"], lang=lang, intensity=cfg["intensity"], emotions="|".join(EMOTIONS),
                           anims="|".join(ANIMS),
                           memories="\n".join("- " + m["text"] for m in mems) or "(hozircha bo'sh)")
    out = await gemini(contents, system)
    if not out or not str(out.get("response", "")).strip():
        return {"response": "Kechir, hozir javob bera olmadim. Birozdan keyin yana urinib ko'r.",
                "emotion": "sad", "animation": "none", "lang": "uz", "heard": "",
                "ts": now, "error": True}
    emotion = out.get("emotion") if out.get("emotion") in EMOTIONS else "calm"
    anim = out.get("animation") if out.get("animation") in ANIMS else "none"
    heard = str(out.get("heard") or "").strip() if audio else ""
    if audio and heard:
        await q("INSERT INTO msgs(uid,cid,role,text,ts) VALUES(?,?,?,?,?)", (uid, cid, "user", heard, now))
    ts = int(time.time())
    await q("INSERT INTO msgs(uid,cid,role,text,emotion,ts) VALUES(?,?,?,?,?,?)",
            (uid, cid, "model", out["response"], emotion, ts))
    if cfg["memory"]:
        have = {m["text"].lower() for m in mems}
        for f in (out.get("remember") or [])[:3]:
            f = str(f).strip()[:200]
            if f and f.lower() not in have and not SENSITIVE.search(f):
                await q("INSERT INTO mem(uid,text,ts) VALUES(?,?,?)", (uid, f, ts))
    return {"response": out["response"], "emotion": emotion, "animation": anim,
            "lang": out.get("lang") if out.get("lang") in ("uz", "ru", "en") else "uz",
            "heard": heard, "ts": ts}


# ---------- Mini App API ----------
def auth(req):
    p = dict(parse_qsl(req.headers.get("X-Init", "")))
    h = p.pop("hash", None)
    if not h:
        raise web.HTTPUnauthorized()
    chk = "\n".join(f"{k}={v}" for k, v in sorted(p.items()))
    sec = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    if not hmac.compare_digest(hmac.new(sec, chk.encode(), hashlib.sha256).hexdigest(), h):
        raise web.HTTPUnauthorized()
    if time.time() - int(p.get("auth_date", 0)) > 7 * 86400:
        raise web.HTTPUnauthorized()
    return json.loads(p["user"])["id"]


async def r_index(req):
    return web.FileResponse(os.path.join(HERE, "static", "index.html"))


async def r_state(req):
    uid = auth(req)
    cfg = await get_cfg(uid)
    msgs = await q("SELECT role,text,emotion,ts FROM msgs WHERE uid=? AND cid=? ORDER BY id DESC LIMIT 60",
                   (uid, cid_of(cfg)), rows=True)
    mem = await q("SELECT id,text FROM mem WHERE uid=? ORDER BY id DESC", (uid,), rows=True)
    chars = [{k: v for k, v in c.items() if k != "persona"} for c in CHARS.values()]
    return web.json_response({"msgs": msgs[::-1], "mem": mem, "cfg": cfg, "chars": chars})


async def r_chat(req):
    uid = auth(req)
    text = str((await req.json()).get("text", "")).strip()[:2000]
    if not text:
        raise web.HTTPBadRequest()
    return web.json_response(await aiko_reply(uid, text=text))


async def r_regen(req):
    uid = auth(req)
    return web.json_response(await aiko_reply(uid, regenerate=True))


async def r_mem(req):
    uid = auth(req)
    b = await req.json()
    op, text = b.get("op"), str(b.get("text", "")).strip()[:200]
    if op == "add" and text and not SENSITIVE.search(text):
        await q("INSERT INTO mem(uid,text,ts) VALUES(?,?,?)", (uid, text, int(time.time())))
    elif op == "edit" and text and not SENSITIVE.search(text):
        await q("UPDATE mem SET text=? WHERE id=? AND uid=?", (text, b.get("id"), uid))
    elif op == "del":
        await q("DELETE FROM mem WHERE id=? AND uid=?", (b.get("id"), uid))
    elif op == "clear":
        await q("DELETE FROM mem WHERE uid=?", (uid,))
    return web.json_response(
        {"mem": await q("SELECT id,text FROM mem WHERE uid=? ORDER BY id DESC", (uid,), rows=True)})


async def r_cfg(req):
    uid = auth(req)
    return web.json_response(await set_cfg(uid, await req.json()))


async def r_clear(req):
    uid = auth(req)
    await q("DELETE FROM msgs WHERE uid=? AND cid=?", (uid, cid_of(await get_cfg(uid))))
    return web.json_response({"ok": True})


# ---------- Telegram bot (text + voice messages) ----------
bot = Bot(TOKEN)
dp = Dispatcher()


@dp.message(CommandStart())
async def start(m: Message):
    kb = None
    if WEBAPP:
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
            text="Aiko bilan uchrashish", web_app=WebAppInfo(url=WEBAPP))]])
    await m.answer("Salom! Shu yerning o'ziga yozing yoki ovozli xabar yuboring. "
                   "Personaj almashtirish: /char", reply_markup=kb)


@dp.message(Command("char"))
async def on_char(m: Message):
    parts = (m.text or "").split(maxsplit=1)
    arg = parts[1].strip().lower() if len(parts) > 1 else ""
    if arg not in CHARS:
        names = "\n".join(f"/char {c['id']} - {c['name']}" for c in CHARS.values())
        await m.answer("Personajni tanlang:\n" + names)
        return
    await set_cfg(m.from_user.id, {"char": arg})
    c = CHARS[arg]
    path = os.path.join(HERE, c["image"].lstrip("/")) if c.get("image") else None
    if path and os.path.exists(path):
        await m.answer_photo(FSInputFile(path), caption=c.get("intro", ""))
    else:
        await m.answer(c.get("intro") or c["name"])


@dp.message(F.text & ~F.text.startswith("/"))
async def on_text(m: Message):
    await bot.send_chat_action(m.chat.id, "typing")
    r = await aiko_reply(m.from_user.id, text=m.text)
    await m.answer(r["response"])


@dp.message(F.voice)
async def on_voice(m: Message):
    await bot.send_chat_action(m.chat.id, "typing")
    buf = BytesIO()
    await bot.download(m.voice, destination=buf)
    r = await aiko_reply(m.from_user.id, audio=buf.getvalue())
    await m.answer(r["response"])


async def main():
    await init_db()
    app = web.Application()
    app.add_routes([web.get("/", r_index), web.get("/api/state", r_state),
                    web.post("/api/chat", r_chat), web.post("/api/regen", r_regen),
                    web.post("/api/mem", r_mem), web.post("/api/cfg", r_cfg),
                    web.post("/api/clear", r_clear)])
    if os.path.isdir(os.path.join(HERE, "static")):
        app.router.add_static("/static", os.path.join(HERE, "static"))
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", PORT).start()
    await bot.delete_webhook(drop_pending_updates=True)
    if WEBAPP:
        await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(
            text="Aiko", web_app=WebAppInfo(url=WEBAPP)))
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
