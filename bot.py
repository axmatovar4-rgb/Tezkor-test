import asyncio
import base64
import io
import json
import os
import random
import sqlite3
import threading
import time
from pathlib import Path

from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import CommandStart
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
import docx
from flask import Flask
from google import genai
from openpyxl import load_workbook
from pypdf import PdfReader

TELEGRAM_TOKEN = os.environ["TELEGRAM_TOKEN"]
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
MODEL_NAME = os.environ.get("GEMINI_MODEL", "gemini-3.6-flash-lite")
DB_PATH = os.environ.get("DB_PATH", "quiz_duel.db")

CHANNEL_ID_RAW = os.environ.get("REQUIRED_CHANNEL_ID", "5690919505").strip()
CHANNEL_URL = os.environ.get("REQUIRED_CHANNEL_URL", "https://t.me/+52y1_iiF6rU0YzAy").strip()

bot = Bot(token=TELEGRAM_TOKEN)
dp = Dispatcher()
client = genai.Client(api_key=GEMINI_API_KEY)

app = Flask(__name__)


@app.get("/")
def health():
    return "OK", 200


def run_flask():
    port = int(os.environ.get("PORT", "10000"))
    app.run(host="0.0.0.0", port=port, use_reloader=False)


# --- Baza ---
def init_db():
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS users (
            user_id INTEGER PRIMARY KEY,
            username TEXT,
            full_name TEXT,
            state TEXT DEFAULT 'idle',
            draft_quiz_id INTEGER,
            draft_duel_id INTEGER,
            pending_start_arg TEXT
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS quizzes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            creator_id INTEGER NOT NULL,
            source_name TEXT NOT NULL,
            questions_json TEXT NOT NULL,
            created_at INTEGER NOT NULL
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS duels (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            quiz_id INTEGER NOT NULL,
            creator_id INTEGER NOT NULL,
            opponent_id INTEGER,
            opponent_ref TEXT,
            time_limit INTEGER NOT NULL DEFAULT 30,
            status TEXT NOT NULL DEFAULT 'pending_opponent',
            creator_score INTEGER,
            creator_time REAL,
            opponent_score INTEGER,
            opponent_time REAL,
            created_at INTEGER NOT NULL
        )
        """
    )
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS solo_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            quiz_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            time_limit INTEGER NOT NULL DEFAULT 0,
            score INTEGER NOT NULL DEFAULT 0,
            total INTEGER NOT NULL DEFAULT 0,
            started_at INTEGER NOT NULL,
            finished_at INTEGER
        )
        """
    )
    conn.commit()
    conn.close()


def db_exec(query: str, params: tuple = (), fetchone: bool = False):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(query, params)
    row = cur.fetchone() if fetchone else None
    last_id = cur.lastrowid
    conn.commit()
    conn.close()
    return row if fetchone else last_id


def register_user(user: types.User):
    uname = (user.username or "").lower()
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO users (user_id, username, full_name)
        VALUES (?, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET
            username = excluded.username,
            full_name = excluded.full_name
        """,
        (user.id, uname, user.full_name),
    )
    conn.commit()
    conn.close()


def find_user_by_ref(ref: str) -> tuple[int, str | None, str | None] | None:
    cleaned = ref.strip()
    if cleaned.isdigit():
        row = db_exec(
            "SELECT user_id, username, full_name FROM users WHERE user_id = ?",
            (int(cleaned),),
            fetchone=True,
        )
        if row:
            return row
        return (int(cleaned), None, f"ID {cleaned}")

    uname = cleaned.lstrip("@").lower()
    return db_exec(
        "SELECT user_id, username, full_name FROM users WHERE username = ?",
        (uname,),
        fetchone=True,
    )


def user_label(user_id: int) -> str:
    row = db_exec(
        "SELECT username, full_name FROM users WHERE user_id = ?",
        (user_id,),
        fetchone=True,
    )
    if row:
        uname, name = row
        if uname:
            return f"{name or 'Foydalanuvchi'} (@{uname})"
        return name or f"ID:{user_id}"
    return f"ID:{user_id}"


# --- Majburiy obuna ---
def _channel_chat_id() -> int | str | None:
    if not CHANNEL_ID_RAW:
        return None
    cleaned = CHANNEL_ID_RAW.strip()
    if cleaned.startswith("@"):
        return cleaned
    if cleaned.isdigit():
        return int(f"-100{cleaned}")
    if cleaned.lstrip("-").isdigit():
        return int(cleaned)
    return f"@{cleaned}"


async def is_subscribed(user_id: int) -> bool:
    chat_id = _channel_chat_id()
    if chat_id is None:
        return True
    try:
        member = await bot.get_chat_member(chat_id=chat_id, user_id=user_id)
        return member.status in {"member", "administrator", "creator"}
    except Exception as e:
        print("SUB CHECK ERROR:", repr(e), flush=True)
        return False


def subscribe_keyboard() -> InlineKeyboardMarkup:
    rows = []
    if CHANNEL_URL:
        rows.append([InlineKeyboardButton(text="📢 Kanalga a’zo bo‘lish", url=CHANNEL_URL)])
    rows.append([InlineKeyboardButton(text="✅ A’zo bo‘ldim", callback_data="check_sub")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def require_subscription(event: types.Message | types.CallbackQuery) -> bool:
    user_id = event.from_user.id
    if await is_subscribed(user_id):
        return True

    text = (
        "Botdan foydalanish uchun avval bizning yangiliklar kanalimizga a’zo bo‘ling:\n"
        f"👉 {CHANNEL_URL}\n\n"
        "A’zo bo‘lgach, <b>«A’zo bo‘ldim»</b> tugmasini bosing."
    )
    if isinstance(event, types.Message):
        await event.answer(text, parse_mode="HTML", reply_markup=subscribe_keyboard())
    else:
        await event.message.answer(text, parse_mode="HTML", reply_markup=subscribe_keyboard())
        await event.answer()
    return False


# --- Klaviaturalar ---
def mode_keyboard(quiz_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="👥 Do‘stingiz bilan raqobat",
                    callback_data=f"mode:duel:{quiz_id}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="👤 1 o‘zim yechaman",
                    callback_data=f"mode:solo:{quiz_id}",
                )
            ],
        ]
    )


def time_keyboard(context: str, entity_id: int, include_no_time: bool) -> InlineKeyboardMarkup:
    seconds_list = [10, 15, 30, 40, 50, 60]
    rows = []
    for i in range(0, len(seconds_list), 3):
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"⏱ {s} sek",
                    callback_data=f"time:{context}:{entity_id}:{s}",
                )
                for s in seconds_list[i : i + 3]
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                text="⏱ 1 minut (60 sek)",
                callback_data=f"time:{context}:{entity_id}:60",
            )
        ]
    )
    if include_no_time:
        rows.append(
            [
                InlineKeyboardButton(
                    text="♾ Vaqt kerak emas",
                    callback_data=f"time:{context}:{entity_id}:0",
                )
            ]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def question_keyboard(kind: str, run_id: int, q_idx: int, options: list[str]) -> InlineKeyboardMarkup:
    letters = ["A", "B", "C", "D"]
    rows = []
    for idx, opt in enumerate(options[:4]):
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{letters[idx]}) {opt[:60]}",
                    callback_data=f"ans:{kind}:{run_id}:{q_idx}:{idx}",
                )
            ]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


# --- Gemini & Fayllar ---
def _call_gemini_with_retry(payload, retries: int = 3) -> str:
    last_err = None
    for attempt in range(retries):
        try:
            resp = client.models.generate_content(model=MODEL_NAME, contents=payload)
            return resp.text or ""
        except Exception as e:
            last_err = e
            msg = str(e).lower()
            if ("503" in msg or "unavailable" in msg or "429" in msg) and attempt < retries - 1:
                time.sleep(2 * (attempt + 1))
                continue
            raise
    raise last_err


async def extract_from_image(data: bytes, mime_type: str) -> str:
    def _call():
        b64 = base64.b64encode(data).decode("utf-8")
        payload = [
            "Ushbu rasmdagi barcha test savollari, matn va ma'lumotlarni aniq chiqarib bering.",
            types.Part.from_bytes(data=data, mime_type=mime_type)
            if hasattr(types, "Part")
            else {"inline_data": {"data": b64, "mime_type": mime_type}},
        ]
        try:
            return _call_gemini_with_retry(payload)
        except Exception:
            fallback_payload = [
                "Ushbu rasmdagi barcha test savollari va matnni chiqarib bering.",
                {"inline_data": {"data": b64, "mime_type": mime_type}},
            ]
            return _call_gemini_with_retry(fallback_payload)

    return await asyncio.to_thread(_call)


def extract_text_from_bytes(filename: str, data: bytes) -> str:
    ext = Path(filename).suffix.lower()
    if ext == ".pdf":
        reader = PdfReader(io.BytesIO(data))
        text = "\n\n".join((p.extract_text() or "").strip() for p in reader.pages)
        return text or f"PDF fayl: {filename}"
    if ext == ".docx":
        doc = docx.Document(io.BytesIO(data))
        text = "\n".join(p.text.strip() for p in doc.paragraphs if p.text.strip())
        return text or f"DOCX fayl: {filename}"
    if ext in {".xlsx", ".xls"}:
        wb = load_workbook(io.BytesIO(data), data_only=True)
        lines = []
        for ws in wb.worksheets[:3]:
            for row in ws.iter_rows(values_only=True, max_row=60):
                vals = [str(v).strip() for v in row if v is not None and str(v).strip()]
                if vals:
                    lines.append(" | ".join(vals))
        return "\n".join(lines) or f"Excel fayl: {filename}"
    if ext in {".txt", ".md", ".csv", ".json"}:
        return data.decode("utf-8", errors="ignore").strip()
    return f"Fayl: {filename} ({len(data)} bayt)"


def _shuffle_question_options(q_text: str, options: list[str], answer_idx: int) -> dict:
    items = [(opt, idx == answer_idx) for idx, opt in enumerate(options[:4])]
    random.shuffle(items)
    return {
        "q": q_text.strip(),
        "options": [text for text, _ in items],
        "answer": next(idx for idx, (_, is_ok) in enumerate(items) if is_ok),
    }


def _fallback_questions(content: str, count: int = 5) -> list[dict]:
    lines = [ln.strip() for ln in content.splitlines() if len(ln.strip()) > 15]
    qs = []
    for i in range(count):
        snippet = lines[i % len(lines)][:120] if lines else "Berilgan mavzu asosiy qoidasi"
        raw_opts = [
            "Asosiy mazmun to‘g‘ri aks ettirilgan",
            "Matnga zid ma’lumot",
            "Faqat taxminiy xulosa",
            "Hech qaysi javob mos emas",
        ]
        qs.append(_shuffle_question_options(f"{i + 1}-savol: «{snippet}» bo‘yicha to‘g‘ri fikrni toping.", raw_opts, 0))
    return qs


async def generate_quiz_questions(source_name: str, content: str, count: int = 6) -> list[dict]:
    trimmed = content[:14000]
    prompt = f"""
Quyidagi material asosida o'zbek tilida {count} ta ko'p tanlovli (4 variantli) test savoli tuzing.
Javobni FAQAT JSON massiv ko'rinishida qaytaring, ``` belgilarini ishlatmang:
[
  {{
    "q": "Savol matni?",
    "options": ["Variant A", "Variant B", "Variant C", "Variant D"],
    "answer": 0
  }}
]
Eslatma: "answer" 0 dan 3 gacha bo'lgan butun son bo'lsin.

Manba: {source_name}
Material:
{trimmed}
"""
    try:
        raw = await asyncio.to_thread(_call_gemini_with_retry, prompt)
        clean = (
            raw.strip()
            .removeprefix("```json")
            .removeprefix("```")
            .removesuffix("```")
            .strip()
        )
        data = json.loads(clean)
        valid = []
        for item in data:
            opts = item.get("options")
            ans = item.get("answer")
            q_text = item.get("q")
            if (
                isinstance(q_text, str)
                and q_text.strip()
                and isinstance(opts, list)
                and len(opts) == 4
                and isinstance(ans, int)
                and 0 <= ans <= 3
            ):
                valid.append(_shuffle_question_options(q_text, [str(o).strip() for o in opts], ans))
        if valid:
            return valid[:10]
    except Exception as e:
        print("QUIZ GEN ERROR:", repr(e), flush=True)
    return _fallback_questions(trimmed, count=count)


# --- Start & Duel Deep-link ---
async def _continue_start(user_id: int, start_arg: str | None):
    if start_arg and start_arg.startswith("duel_"):
        try:
            duel_id = int(start_arg.replace("duel_", "", 1))
        except ValueError:
            duel_id = None
        if duel_id:
            row = db_exec(
                "SELECT quiz_id, creator_id, opponent_id, time_limit FROM duels WHERE id = ?",
                (duel_id,),
                fetchone=True,
            )
            if row:
                quiz_id, creator_id, opponent_id, time_limit = row
                if opponent_id is None or opponent_id == user_id:
                    db_exec(
                        "UPDATE duels SET opponent_id = ?, status = 'ready' WHERE id = ?",
                        (user_id, duel_id),
                    )
                    await bot.send_message(
                        user_id,
                        f"⚔️ Siz <b>{user_label(creator_id)}</b> bilan duelga ulandingiz!\n"
                        f"Har bir savolga vaqt: <b>{time_limit} soniya</b>.\n"
                        f"Testni boshlaymiz!",
                        parse_mode="HTML",
                    )
                    await send_question(user_id, "duel_o", duel_id, 0)
                    return

    db_exec("UPDATE users SET state = 'waiting_material' WHERE user_id = ?", (user_id,))
    await bot.send_message(
        user_id,
        "Assalomu alaykum! 🎯\n\n"
        "Test rasmini, faylini (PDF, DOCX, XLSX, TXT, JSON, MD), matnini yoki boshqa materialni yuboring — "
        "men undan darhol test tayyorlab beraman.",
    )


@dp.message(CommandStart())
async def cmd_start(message: types.Message):
    register_user(message.from_user)
    args = (message.text or "").split(maxsplit=1)
    start_arg = args[1].strip() if len(args) == 2 else None

    if not await is_subscribed(message.from_user.id):
        db_exec(
            "UPDATE users SET pending_start_arg = ? WHERE user_id = ?",
            (start_arg, message.from_user.id),
        )
        await require_subscription(message)
        return

    db_exec("UPDATE users SET pending_start_arg = NULL WHERE user_id = ?", (message.from_user.id,))
    await _continue_start(message.from_user.id, start_arg)


@dp.callback_query(F.data == "check_sub")
async def cb_check_sub(callback: types.CallbackQuery):
    user_id = callback.from_user.id
    register_user(callback.from_user)
    if not await is_subscribed(user_id):
        await callback.answer("Hali kanalga a’zo bo‘lmagansiz!", show_alert=True)
        return

    row = db_exec(
        "SELECT pending_start_arg FROM users WHERE user_id = ?",
        (user_id,),
        fetchone=True,
    )
    pending_arg = row[0] if row else None
    db_exec("UPDATE users SET pending_start_arg = NULL WHERE user_id = ?", (user_id,))

    try:
        await callback.message.delete()
    except Exception:
        pass
    await callback.answer("Obuna tasdiqlandi!")
    await _continue_start(user_id, pending_arg)


# --- Material qabul qilish ---
async def handle_material_and_ask_mode(message: types.Message, source_name: str, content: str):
    register_user(message.from_user)
    wait_msg = await message.answer("⏳ Material qabul qilindi, test savollari tayyorlanmoqda...")

    questions = await generate_quiz_questions(source_name, content, count=6)
    quiz_id = db_exec(
        "INSERT INTO quizzes (creator_id, source_name, questions_json, created_at) VALUES (?, ?, ?, ?)",
        (message.from_user.id, source_name, json.dumps(questions, ensure_ascii=False), int(time.time())),
    )
    db_exec(
        "UPDATE users SET state = 'choosing_mode', draft_quiz_id = ? WHERE user_id = ?",
        (quiz_id, message.from_user.id),
    )

    try:
        await wait_msg.delete()
    except Exception:
        pass

    await message.answer(
        f"✅ <b>{len(questions)} ta</b> test savoli tayyor!\n\n"
        "Test boshlanishidan oldin tanlang: do‘stingiz bilan birga raqobat qilasizmi yoki 1 o‘zingiz yechasizmi?",
        parse_mode="HTML",
        reply_markup=mode_keyboard(quiz_id),
    )


@dp.message(F.photo)
async def on_photo(message: types.Message):
    if not await require_subscription(message):
        return
    photo = message.photo[-1]
    buf = io.BytesIO()
    await bot.download(photo, destination=buf)
    text = await extract_from_image(buf.getvalue(), "image/jpeg")
    await handle_material_and_ask_mode(message, "rasm.jpg", text)


@dp.message(F.document)
async def on_document(message: types.Message):
    if not await require_subscription(message):
        return
    doc = message.document
    buf = io.BytesIO()
    await bot.download(doc, destination=buf)
    name = doc.file_name or "fayl"
    ext = Path(name).suffix.lower()
    if ext in {".png", ".jpg", ".jpeg", ".webp"}:
        text = await extract_from_image(buf.getvalue(), doc.mime_type or "image/jpeg")
    else:
        text = extract_text_from_bytes(name, buf.getvalue())
    await handle_material_and_ask_mode(message, name, text)


@dp.message(F.video | F.audio | F.voice | F.video_note | F.animation)
async def on_media(message: types.Message):
    if not await require_subscription(message):
        return
    media = (
        message.video
        or message.audio
        or message.voice
        or message.video_note
        or message.animation
    )
    name = getattr(media, "file_name", None) or f"{message.content_type}.bin"
    size = getattr(media, "file_size", 0) or 0
    await handle_material_and_ask_mode(message, name, f"Media: {message.content_type}, {name}, {size} bayt")


@dp.message(F.text)
async def on_text(message: types.Message):
    if not await require_subscription(message):
        return
    user_id = message.from_user.id
    register_user(message.from_user)
    row = db_exec("SELECT state, draft_quiz_id FROM users WHERE user_id = ?", (user_id,), fetchone=True)
    state, draft_quiz_id = row if row else ("idle", None)

    if state == "waiting_friend" and draft_quiz_id:
        ref = message.text.strip()
        target = find_user_by_ref(ref)
        if not target:
            await message.answer(
                "Bu @username yoki ID bo‘yicha foydalanuvchi topilmadi. Qayta yuboring (masalan: @username yoki 123456789):"
            )
            return
        opponent_id, _, _ = target
        if opponent_id == user_id:
            await message.answer("O‘zingiz bilan duel qilib bo‘lmaydi. Boshqa do‘stingizning @username yoki ID’sini kiriting:")
            return

        duel_id = db_exec(
            """
            INSERT INTO duels (quiz_id, creator_id, opponent_id, opponent_ref, status, created_at)
            VALUES (?, ?, ?, ?, 'choosing_time', ?)
            """,
            (draft_quiz_id, user_id, opponent_id, ref, int(time.time())),
        )
        db_exec(
            "UPDATE users SET state = 'choosing_duel_time', draft_duel_id = ? WHERE user_id = ?",
            (duel_id, user_id),
        )
        await message.answer(
            f"🔗 Do‘stingiz <b>{user_label(opponent_id)}</b> bilan ulandi!\n"
            "Endi testda vaqt bo‘lsinmi — qulay variantni tanlang:",
            parse_mode="HTML",
            reply_markup=time_keyboard("duel", duel_id, include_no_time=False),
        )
        return

    await handle_material_and_ask_mode(message, "matn.txt", message.text)


# --- Rejim & Vaqt ---
@dp.callback_query(F.data.startswith("mode:"))
async def cb_mode(callback: types.CallbackQuery):
    if not await require_subscription(callback):
        return
    _, mode, quiz_id_str = callback.data.split(":")
    quiz_id = int(quiz_id_str)
    user_id = callback.from_user.id

    if mode == "duel":
        db_exec(
            "UPDATE users SET state = 'waiting_friend', draft_quiz_id = ? WHERE user_id = ?",
            (quiz_id, user_id),
        )
        await callback.message.answer(
            "👥 Do‘stingizning <b>@username</b> yoki <b>ID</b> raqamini yuboring:\n"
            "<i>Eslatma: do‘stingiz avval botga /start bosgan bo‘lishi kerak.</i>",
            parse_mode="HTML",
        )
    else:
        run_id = db_exec(
            "INSERT INTO solo_runs (quiz_id, user_id, started_at) VALUES (?, ?, ?)",
            (quiz_id, user_id, int(time.time())),
        )
        await callback.message.answer(
            "👤 1 kishilik rejim tanlandi.\n"
            "Test vaqtini belgilang yoki <b>«Vaqt kerak emas»</b> tugmasini bosing:",
            parse_mode="HTML",
            reply_markup=time_keyboard("solo", run_id, include_no_time=True),
        )
    await callback.answer()


@dp.callback_query(F.data.startswith("time:"))
async def cb_time(callback: types.CallbackQuery):
    if not await require_subscription(callback):
        return
    _, context, entity_id_str, sec_str = callback.data.split(":")
    entity_id = int(entity_id_str)
    seconds = int(sec_str)
    user_id = callback.from_user.id

    if context == "solo":
        db_exec(
            "UPDATE solo_runs SET time_limit = ?, started_at = ? WHERE id = ? AND user_id = ?",
            (seconds, int(time.time()), entity_id, user_id),
        )
        await callback.message.answer(
            "🚀 Test boshlandi! " + (f"Har bir savolga <b>{seconds} soniya</b>." if seconds > 0 else "Vaqt cheklovisiz."),
            parse_mode="HTML",
        )
        await send_question(user_id, "solo", entity_id, 0)
    else:
        row = db_exec(
            "SELECT quiz_id, creator_id, opponent_id FROM duels WHERE id = ?",
            (entity_id,),
            fetchone=True,
        )
        if not row:
            await callback.answer("Duel topilmadi.", show_alert=True)
            return
        _, creator_id, opponent_id = row
        db_exec(
            "UPDATE duels SET time_limit = ?, status = 'in_progress' WHERE id = ?",
            (seconds, entity_id),
        )
        bot_info = await bot.get_me()
        invite_link = f"https://t.me/{bot_info.username}?start=duel_{entity_id}"

        await callback.message.answer(
            f"⚔️ Duel vaqti: <b>{seconds} soniya</b> (har bir savolga).\nSizning testingiz boshlandi!",
            parse_mode="HTML",
        )
        await send_question(creator_id, "duel_c", entity_id, 0)

        if opponent_id:
            try:
                await bot.send_message(
                    opponent_id,
                    f"⚔️ <b>{user_label(creator_id)}</b> sizni test dueliga chorladi!\n"
                    f"Har bir savolga vaqt: <b>{seconds} soniya</b>.\n"
                    f"Boshlash uchun bosing: {invite_link}",
                    parse_mode="HTML",
                )
            except Exception:
                await callback.message.answer(
                    f"Do‘stingizga to‘g‘ridan-to‘g‘ri yozib bo‘lmadi. Unga shu havolani yuboring:\n{invite_link}"
                )
    await callback.answer()


# --- Savollar & Natijalar ---
answered_tracker: set[tuple[str, int, int]] = set()
run_scores: dict[tuple[str, int], int] = {}
run_start_ts: dict[tuple[str, int], float] = {}


async def send_question(user_id: int, kind: str, run_id: int, q_idx: int):
    if kind == "solo":
        row = db_exec("SELECT quiz_id, time_limit FROM solo_runs WHERE id = ?", (run_id,), fetchone=True)
    else:
        row = db_exec("SELECT quiz_id, time_limit FROM duels WHERE id = ?", (run_id,), fetchone=True)
    if not row:
        return

    quiz_id, time_limit = row
    q_row = db_exec("SELECT questions_json FROM quizzes WHERE id = ?", (quiz_id,), fetchone=True)
    questions = json.loads(q_row[0]) if q_row else []
    if q_idx >= len(questions):
        return

    q = questions[q_idx]
    timer_note = f" | ⏱ {time_limit}s" if time_limit > 0 else ""
    msg = await bot.send_message(
        user_id,
        f"<b>Savol {q_idx + 1}/{len(questions)}</b>{timer_note}\n\n{q['q']}",
        parse_mode="HTML",
        reply_markup=question_keyboard(kind, run_id, q_idx, q["options"]),
    )
    if time_limit > 0:
        asyncio.create_task(_question_timeout(user_id, kind, run_id, q_idx, msg.message_id, time_limit))


async def _question_timeout(user_id: int, kind: str, run_id: int, q_idx: int, message_id: int, seconds: int):
    await asyncio.sleep(seconds)
    key = (kind, run_id, q_idx)
    if key in answered_tracker:
        return
    answered_tracker.add(key)
    try:
        await bot.edit_message_reply_markup(chat_id=user_id, message_id=message_id, reply_markup=None)
    except Exception:
        pass
    await bot.send_message(user_id, f"⏰ {q_idx + 1}-savol vaqti tugadi!")
    await _advance_after_answer(user_id, kind, run_id, q_idx)


@dp.callback_query(F.data.startswith("ans:"))
async def cb_answer(callback: types.CallbackQuery):
    _, kind, run_id_str, q_idx_str, opt_idx_str = callback.data.split(":")
    run_id, q_idx, opt_idx = int(run_id_str), int(q_idx_str), int(opt_idx_str)
    user_id = callback.from_user.id

    key = (kind, run_id, q_idx)
    if key in answered_tracker:
        await callback.answer("Bu savol yakunlangan.")
        return
    answered_tracker.add(key)

    run_key = (kind, run_id)
    if run_key not in run_start_ts:
        run_start_ts[run_key] = time.monotonic()

    row = db_exec(
        "SELECT quiz_id FROM solo_runs WHERE id = ?" if kind == "solo" else "SELECT quiz_id FROM duels WHERE id = ?",
        (run_id,),
        fetchone=True,
    )
    q_row = db_exec("SELECT questions_json FROM quizzes WHERE id = ?", (row[0],), fetchone=True)
    q = json.loads(q_row[0])[q_idx]

    is_correct = opt_idx == q["answer"]
    if is_correct:
        run_scores[run_key] = run_scores.get(run_key, 0) + 1

    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass

    letters = ["A", "B", "C", "D"]
    if is_correct:
        await callback.answer("✅ To‘g‘ri!")
    else:
        await callback.answer(f"❌ Noto‘g‘ri. To‘g‘risi: {letters[q['answer']]}", show_alert=True)

    await _advance_after_answer(user_id, kind, run_id, q_idx)


async def _advance_after_answer(user_id: int, kind: str, run_id: int, q_idx: int):
    row = db_exec(
        "SELECT quiz_id FROM solo_runs WHERE id = ?" if kind == "solo" else "SELECT quiz_id FROM duels WHERE id = ?",
        (run_id,),
        fetchone=True,
    )
    if not row:
        return
    q_row = db_exec("SELECT questions_json FROM quizzes WHERE id = ?", (row[0],), fetchone=True)
    questions = json.loads(q_row[0])
    next_idx = q_idx + 1

    if next_idx < len(questions):
        await send_question(user_id, kind, run_id, next_idx)
        return

    run_key = (kind, run_id)
    score = run_scores.get(run_key, 0)
    elapsed = round(time.monotonic() - run_start_ts.get(run_key, time.monotonic()), 1)
    total = len(questions)

    if kind == "solo":
        db_exec(
            "UPDATE solo_runs SET score = ?, total = ?, finished_at = ? WHERE id = ?",
            (score, total, int(time.time()), run_id),
        )
        await bot.send_message(
            user_id,
            f"🏁 <b>Test yakunlandi!</b>\nNatija: <b>{score} / {total}</b>\nVaqt: <b>{elapsed}s</b>",
            parse_mode="HTML",
        )
        return

    if kind == "duel_c":
        db_exec("UPDATE duels SET creator_score = ?, creator_time = ? WHERE id = ?", (score, elapsed, run_id))
    else:
        db_exec("UPDATE duels SET opponent_score = ?, opponent_time = ? WHERE id = ?", (score, elapsed, run_id))

    d_row = db_exec(
        "SELECT creator_id, opponent_id, creator_score, creator_time, opponent_score, opponent_time FROM duels WHERE id = ?",
        (run_id,),
        fetchone=True,
    )
    if not d_row:
        return
    c_id, o_id, c_score, c_time, o_score, o_time = d_row
    if c_score is None or o_score is None:
        await bot.send_message(
            user_id,
            f"✅ Natijangiz: <b>{score}/{total}</b> ({elapsed}s). Raqibingiz tugatishini kutyapmiz!",
            parse_mode="HTML",
        )
        return

    participants = sorted(
        [(c_id, c_score, c_time or 9999.0), (o_id, o_score, o_time or 9999.0)],
        key=lambda x: (-x[1], x[2]),
    )
    p1, p2 = participants[0], participants[1]
    if p1[1] == p2[1] and p1[2] == p2[2]:
        summary = (
            f"🤝 <b>Durang!</b>\n"
            f"1-o‘rin: {user_label(p1[0])} — <b>{p1[1]}/{total}</b> ({p1[2]}s)\n"
            f"1-o‘rin: {user_label(p2[0])} — <b>{p2[1]}/{total}</b> ({p2[2]}s)"
        )
    else:
        summary = (
            f"🏆 <b>Duel natijalari!</b>\n"
            f"🥇 <b>1-o‘rin:</b> {user_label(p1[0])} — <b>{p1[1]}/{total}</b> ({p1[2]}s)\n"
            f"🥈 <b>2-o‘rin:</b> {user_label(p2[0])} — <b>{p2[1]}/{total}</b> ({p2[2]}s)"
        )
    for uid in (c_id, o_id):
        if uid:
            try:
                await bot.send_message(uid, summary, parse_mode="HTML")
            except Exception:
                pass


async def main():
    init_db()
    threading.Thread(target=run_flask, daemon=True).start()
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
