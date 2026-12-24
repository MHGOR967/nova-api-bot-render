import os
import re
import uuid
import sqlite3
import asyncio
from datetime import datetime
from typing import Optional

from telethon import TelegramClient, events
from telethon.sessions import StringSession
from telethon.errors import (
    SessionPasswordNeededError,
    PhoneCodeInvalidError,
    PhoneCodeExpiredError,
    PasswordHashInvalidError,
)

# ==============================================================================
# 1. إعدادات أساسية (قم بتعديلها لتطابق إعدادات بوتك)
# ==============================================================================
API_ID = int(os.getenv("API_ID", "2693063"))          # ضع API_ID الخاص بك
API_HASH = os.getenv("API_HASH", "73cce4a5374520f41053e6a2d49b99fb")    # ضع API_HASH الخاص بك
BOT_USERNAME = "arqsmmbot"                           # يوزر البوت بدون @
BOT_CHANNEL = "@KHAIN3"                         # قناة البوت للتنبيه عند نفاد الرقم
ADMIN_IDS = [5653088167]                              # آيدي الأدمن
DB_PATH = "gift_numbers.db"                          # مسار قاعدة البيانات

# تخزين مؤقت لجلسات تسجيل الدخول الجارية من طرف الأدمن
# الهيكل: {admin_id: {"client": TelegramClient, "phone": str, "phone_code_hash": str, "step": str}}
pending_admin_logins = {}

# تخزين الكلاينتات النشطة للمراقبة التلقائية للكود
# الهيكل: {token: TelegramClient}
active_watchers = {}


# ==============================================================================
# 2. قاعدة البيانات (SQLite) لحفظ الأرقام المخصصة وقائمة المنتظرين
# ==============================================================================
def init_gift_db():
    """إنشاء الجداول المطلوبة لميزة الرقم المخصص."""
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    # جدول الأرقام المضافة من الأدمن
    c.execute("""
        CREATE TABLE IF NOT EXISTS gift_numbers (
            token TEXT PRIMARY KEY,
            phone TEXT NOT NULL,
            session_string TEXT NOT NULL,
            status TEXT DEFAULT 'available',   -- available | claimed
            captured_code TEXT DEFAULT NULL,
            created_at TEXT
        )
    """)
    # جدول المستخدمين الذين ضغطوا "الحصول عليه" قبل وصول الكود
    c.execute("""
        CREATE TABLE IF NOT EXISTS gift_waitlist (
            token TEXT,
            user_id INTEGER,
            joined_at TEXT,
            PRIMARY KEY (token, user_id)
        )
    """)
    conn.commit()
    conn.close()


def save_gift_number(token: str, phone: str, session_string: str):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute(
        "INSERT INTO gift_numbers (token, phone, session_string, status, created_at) VALUES (?, ?, ?, 'available', ?)",
        (token, phone, session_string, datetime.utcnow().isoformat()),
    )
    conn.commit()
    conn.close()


def get_gift_number(token: str) -> Optional[dict]:
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute(
        "SELECT token, phone, session_string, status, captured_code FROM gift_numbers WHERE token = ?",
        (token,),
    )
    row = c.fetchone()
    conn.close()
    if not row:
        return None
    return {
        "token": row[0],
        "phone": row[1],
        "session_string": row[2],
        "status": row[3],
        "captured_code": row[4],
    }


def add_user_to_waitlist(token: str, user_id: int):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute(
        "INSERT OR IGNORE INTO gift_waitlist (token, user_id, joined_at) VALUES (?, ?, ?)",
        (token, user_id, datetime.utcnow().isoformat()),
    )
    conn.commit()
    conn.close()


def get_waitlist_users(token: str) -> list:
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT user_id FROM gift_waitlist WHERE token = ?", (token,))
    users = [r[0] for r in c.fetchall()]
    conn.close()
    return users


def mark_gift_claimed(token: str, code: str) -> bool:
    """
    تحديث حالة الرقم إلى 'claimed' وحفظ أول كود.
    تُرجع True فقط إذا تم التحديث لأول مرة (لمنع التكرار).
    """
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute(
        "UPDATE gift_numbers SET status = 'claimed', captured_code = ? WHERE token = ? AND status = 'available'",
        (code, token),
    )
    updated = c.rowcount > 0
    conn.commit()
    conn.close()
    return updated


# ==============================================================================
# 3. دوال استخراج كود التحقق والمراقبة التلقائية من حساب تيليجرام الرسمي (777000)
# ==============================================================================
def extract_telegram_code(text: str) -> Optional[str]:
    """استخراج كود تسجيل الدخول (عادة 5 أرقام) من رسالة تيليجرام الرسمية."""
    if not text:
        return None
    match = re.search(r"\b(\d{5})\b", text)
    return match.group(1) if match else None


async def fetch_latest_code_from_session(session_string: str) -> Optional[str]:
    """فحص آخر رسالة من بوت تيليجرام الرسمي 777000 (يُستخدم مع زر تحديث الطلب)."""
    client = TelegramClient(StringSession(session_string), API_ID, API_HASH)
    try:
        await client.connect()
        if not await client.is_user_authorized():
            return None
        messages = await client.get_messages(777000, limit=3)
        for msg in messages:
            if msg and msg.text:
                code = extract_telegram_code(msg.text)
                if code:
                    return code
    except Exception as e:
        print(f"[Error fetching code]: {e}")
    finally:
        await client.disconnect()
    return None


async def broadcast_code_and_close(token: str, code: str, send_message_func):
    """
    إرسال أول كود تحقق يصل إلى جميع المستخدمين الذين ضغطوا 'الحصول عليه'
    قبل وصول الكود، ثم إغلاق الطلب وإشعار الأدمن.
    """
    # نضمن تنفيذ الإرسال مرة واحدة فقط عند أول كود
    first_time = mark_gift_claimed(token, code)
    if not first_time:
        return

    gift = get_gift_number(token)
    phone = gift["phone"] if gift else "غير معروف"
    waiters = get_waitlist_users(token)

    # إرسال الكود لكل منتظر
    msg_text = (
        f"🎉 **وصل كود التحقق الخاص بالرقم!**\n\n"
        f"📱 الرقم: `{phone}`\n"
        f"🔐 الكود: `{code}`\n\n"
        f"سجّل دخولك بسرعة، بالتوفيق!"
    )
    for uid in waiters:
        try:
            await send_message_func(uid, msg_text)
        except Exception as e:
            print(f"[Error sending code to {uid}]: {e}")

    # إشعار الأدمن
    admin_text = (
        f"✅ **تم تسليم كود الرقم المخصص وإغلاق الرابط بنجاح**\n\n"
        f"📱 الرقم: `{phone}`\n"
        f"🔐 أول كود وصل: `{code}`\n"
        f"👥 عدد المستخدمين الذين استلموا الكود: `{len(waiters)}`"
    )
    for admin_id in ADMIN_IDS:
        try:
            await send_message_func(admin_id, admin_text)
        except Exception as e:
            print(f"[Error notifying admin {admin_id}]: {e}")

    # إيقاف المراقب وإغلاق الجلسة
    watcher = active_watchers.pop(token, None)
    if watcher:
        try:
            await watcher.disconnect()
        except Exception:
            pass


async def start_code_watcher(token: str, session_string: str, send_message_func):
    """تشغيل مراقب في الخلفية لالتقاط أول كود يصل من 777000 تلقائياً."""
    if token in active_watchers:
        return

    client = TelegramClient(StringSession(session_string), API_ID, API_HASH)
    active_watchers[token] = client

    @client.on(events.NewMessage(from_users=777000))
    async def handler(event):
        code = extract_telegram_code(event.raw_text)
        if code:
            await broadcast_code_and_close(token, code, send_message_func)

    try:
        await client.connect()
        if await client.is_user_authorized():
            asyncio.create_task(client.run_until_disconnected())
    except Exception as e:
        print(f"[Watcher Error]: {e}")


# ==============================================================================
# 4. خطوات إضافة رقم مخصص من لوحة الأدمن
# ==============================================================================
async def admin_start_add_number(admin_id: int) -> str:
    """الخطوة 1: عند ضغط الأدمن على زر (إضافة رقم مخصص)."""
    pending_admin_logins[admin_id] = {"step": "await_phone"}
    return "📱 **أرسل الآن الرقم مع رمز الدولة**\nمثال: `+9665XXXXXXXX`"


async def admin_handle_phone(admin_id: int, phone: str) -> str:
    """الخطوة 2: استلام الرقم وإرسال كود التحقق."""
    phone = phone.strip().replace(" ", "")
    client = TelegramClient(StringSession(), API_ID, API_HASH)
    await client.connect()

    try:
        sent = await client.send_code_request(phone)
        pending_admin_logins[admin_id] = {
            "step": "await_code",
            "client": client,
            "phone": phone,
            "phone_code_hash": sent.phone_code_hash,
        }
        return (
            f"✅ تم إرسال كود التحقق إلى `{phone}`.\n\n"
            f"📩 **أرسل الآن كود التحقق** (يفضل وضع مسافة بين الأرقام أو إرساله مباشرة):"
        )
    except Exception as e:
        await client.disconnect()
        pending_admin_logins.pop(admin_id, None)
        return f"❌ فشل إرسال الكود:\n`{e}`"


async def admin_handle_code(admin_id: int, code: str, send_message_func) -> str:
    """الخطوة 3: استلام كود التحقق ومحاولة تسجيل الدخول."""
    state = pending_admin_logins.get(admin_id)
    if not state:
        return "⚠️ لا توجد عملية تسجيل دخول نشطة."

    client: TelegramClient = state["client"]
    phone: str = state["phone"]
    phone_code_hash: str = state["phone_code_hash"]
    clean_code = code.strip().replace(" ", "").replace("-", "")

    try:
        await client.sign_in(phone=phone, code=clean_code, phone_code_hash=phone_code_hash)
        return await _finalize_admin_login(admin_id, client, phone, send_message_func)

    except SessionPasswordNeededError:
        state["step"] = "await_2fa"
        return "🔐 هذا الحساب محمي بـ **التحقق بخطوتين (2FA)**.\nأرسل كلمة المرور الآن:"

    except (PhoneCodeInvalidError, PhoneCodeExpiredError):
        return "❌ الكود غير صحيح أو منتهي الصلاحية. حاول إرسال الكود مرة أخرى."

    except Exception as e:
        await client.disconnect()
        pending_admin_logins.pop(admin_id, None)
        return f"❌ حدث خطأ أثناء تسجيل الدخول:\n`{e}`"


async def admin_handle_2fa(admin_id: int, password: str, send_message_func) -> str:
    """الخطوة 4 (اختيارية): استلام باسوورد التحقق بخطوتين."""
    state = pending_admin_logins.get(admin_id)
    if not state:
        return "⚠️ لا توجد عملية تسجيل دخول نشطة."

    client: TelegramClient = state["client"]
    phone: str = state["phone"]

    try:
        await client.sign_in(password=password.strip())
        return await _finalize_admin_login(admin_id, client, phone, send_message_func)
    except PasswordHashInvalidError:
        return "❌ كلمة المرور غير صحيحة، حاول مرة أخرى:"
    except Exception as e:
        await client.disconnect()
        pending_admin_logins.pop(admin_id, None)
        return f"❌ فشل تسجيل الدخول:\n`{e}`"


async def _finalize_admin_login(admin_id: int, client: TelegramClient, phone: str, send_message_func) -> str:
    """حفظ الجلسة وتوليد رابط الهدية وبدء مراقبة الكود."""
    session_string = client.session.save()
    await client.disconnect()
    pending_admin_logins.pop(admin_id, None)

    token = f"gift_{uuid.uuid4().hex[:8]}"
    save_gift_number(token, phone, session_string)

    # بدء مراقبة الحساب في الخلفية لالتقاط أول كود تلقائياً
    await start_code_watcher(token, session_string, send_message_func)

    gift_link = f"https://t.me/{BOT_USERNAME}?start={token}"
    return (
        f"🎉 **تم تسجيل الدخول وإضافة الرقم بنجاح!**\n\n"
        f"📱 الرقم: `{phone}`\n"
        f"🔗 **رابط الهدية / السلعة:**\n`{gift_link}`\n\n"
        f"💡 أي شخص يدخل من الرابط ويضغط **الحصول عليه** قبل وصول الكود سيصله أول كود تلقائياً، "
        f"وبعدها يُغلق الرابط مباشرة."
    )


# ==============================================================================
# 5. منطق المستخدم (عند الدخول من الرابط / الضغط على "الحصول عليه" / "تحديث الطلب")
# ==============================================================================
def build_gift_landing_response(token: str) -> dict:
    """ما يراه المستخدم بمجرد فتح رابط https://t.me/arqsmmbot?start=gift_XXXX"""
    gift = get_gift_number(token)
    if not gift:
        return {"text": "❌ هذا الرابط غير صالح أو منتهي.", "buttons": []}

    if gift["status"] == "claimed":
        return {
            "text": (
                "⚠️ **تم أخذ الرقم من قبل مستخدم آخر.**\n\n"
                "انتظر في وقت لاحق، وترقب قناة البوت للحصول على أرقام جديدة:\n"
                f"📢 {BOT_CHANNEL}"
            ),
            "buttons": [],
        }

    return {
        "text": (
            "🎁 **رقم هدية مجاني متاح الآن!**\n\n"
            "اضغط على زر **الحصول عليه** بالأسفل ليظهر لك الرقم، "
            "وبعدها اطلب كود التحقق وسيرسله لك البوت تلقائياً."
        ),
        "buttons": [
            [{"text": "🎁 الحصول عليه", "callback_data": f"gift_claim:{token}"}]
        ],
    }


def user_press_claim(token: str, user_id: int) -> dict:
    """عند ضغط المستخدم على زر (الحصول عليه)."""
    gift = get_gift_number(token)
    if not gift:
        return {"text": "❌ الطلب غير موجود.", "buttons": []}

    if gift["status"] == "claimed":
        return {
            "text": (
                "⚠️ **تم أخذ الرقم من قبل مستخدم آخر.**\n\n"
                "انتظر في وقت لاحق، وترقب قناة البوت:\n"
                f"📢 {BOT_CHANNEL}"
            ),
            "buttons": [],
        }

    # إضافة المستخدم لقائمة الذين سيصلهم أول كود
    add_user_to_waitlist(token, user_id)

    return {
        "text": (
            f"✅ **تم حجز دورك في استلام الكود!**\n\n"
            f"📱 الرقم: `{gift['phone']}`\n\n"
            f"الآن اذهب لتطبيق تيليجرام واطلب كود التحقق لهذا الرقم.\n"
            f"• سيصلك الكود هنا **تلقائياً** بمجرد وصوله.\n"
            f"• وإذا تأخر، اضغط على زر **تحديث الطلب** بالأسفل."
        ),
        "buttons": [
            [{"text": "🔄 تحديث الطلب", "callback_data": f"gift_refresh:{token}"}]
        ],
    }


async def user_press_refresh(token: str, user_id: int, send_message_func) -> str:
    """عند ضغط المستخدم على زر (تحديث الطلب) لفحص وصول الكود يدوياً."""
    gift = get_gift_number(token)
    if not gift:
        return "❌ الطلب غير موجود."

    if gift["status"] == "claimed":
        return f"⚠️ تم أخذ الرقم وإغلاق الطلب مسبقاً.\nترقب قناة البوت: {BOT_CHANNEL}"

    code = await fetch_latest_code_from_session(gift["session_string"])
    if code:
        await broadcast_code_and_close(token, code, send_message_func)
        return f"🎉 تم العثور على الكود وإرساله لك!\n🔐 الكود: `{code}`"

    return "⏳ لم يصل كود التحقق بعد، يرجى المحاولة بعد قليل."
