import asyncio
import logging
import os
import sqlite3
import time
from html import escape

from telegram import (
    ChatPermissions,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
)
from telegram.constants import ChatMemberStatus
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    ChatMemberHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# ---------------- SOZLAMALAR ----------------

BOT_TOKEN = os.environ["BOT_TOKEN"]

CHANNEL_ID = os.getenv("CHANNEL_ID", "@denov_avto_savdo").strip()
CHANNEL_URL = os.getenv(
    "CHANNEL_URL", "https://t.me/denov_avto_savdo"
).strip()

GROUP_ID = int(os.getenv("GROUP_ID", "-1003945847242"))

# Bir foydalanuvchiga takroriy obuna xabari yuborish oralig'i
NOTICE_COOLDOWN = 30
INVITE_TARGET = 3

# Ushbu foydalanuvchilar barcha obuna/taklif cheklovlaridan ozod.
EXEMPT_USER_IDS = {
    8935032812,
    6571641901,
    7093915273,
    345087337,
    6108945823,
    7271541706,
    7507978709,
    5413823420,
    8823238994,
    6509093942,
    7010606168,
}

DB_PATH = os.getenv("DB_PATH", "denov_avto_nazorat.sqlite3")

BOT_NOTICE_TTL = 60
SUCCESS_NOTICE_TTL = 5 * 60

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
log = logging.getLogger("denov-avto-nazorat")

# Kanalda obunachi hisoblanadigan holatlar
ACTIVE_STATUSES = {
    ChatMemberStatus.MEMBER,
    ChatMemberStatus.ADMINISTRATOR,
    ChatMemberStatus.OWNER
    if hasattr(ChatMemberStatus, "OWNER")
    else ChatMemberStatus.CREATOR,
}

# Oldin bot cheklagan obunachining guruhda yozish huquqini tiklash
FULL_PERMISSIONS = ChatPermissions(
    can_send_messages=True,
    can_send_audios=True,
    can_send_documents=True,
    can_send_photos=True,
    can_send_videos=True,
    can_send_video_notes=True,
    can_send_voice_notes=True,
    can_send_polls=True,
    can_send_other_messages=True,
    can_add_web_page_previews=True,
)


# ---------------- YORDAMCHI FUNKSIYALAR ----------------

async def is_subscribed(
    context: ContextTypes.DEFAULT_TYPE, user_id: int
) -> bool:
    """Foydalanuvchining asosiy kanalga obunasini tekshiradi."""
    try:
        member = await context.bot.get_chat_member(CHANNEL_ID, user_id)
        return member.status in ACTIVE_STATUSES
    except TelegramError:
        log.exception("Obunani tekshirishda xato. user_id=%s", user_id)
        return False


async def restore_group_permissions(
    context: ContextTypes.DEFAULT_TYPE, user_id: int
) -> None:
    """Avval cheklangan foydalanuvchining yozish huquqini tiklaydi."""
    await context.bot.restrict_chat_member(
        chat_id=GROUP_ID,
        user_id=user_id,
        permissions=FULL_PERMISSIONS,
    )


def user_display_name(user) -> str:
    """Ismni xavfsiz HTML ko'rinishida tayyorlaydi."""
    name = user.full_name or "Foydalanuvchi"
    return escape(name)


# ---------------- TAKLIFLAR HISOBI (DOIMIY SQLITE) ----------------

def init_db() -> None:
    """Taklif havolalari, amaldagi takliflar va kanal postlarini saqlaydi."""
    with sqlite3.connect(DB_PATH) as con:
        con.execute("""
            CREATE TABLE IF NOT EXISTS invite_links (
                user_id INTEGER PRIMARY KEY,
                invite_link TEXT NOT NULL UNIQUE
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS invite_joins (
                invited_user_id INTEGER PRIMARY KEY,
                inviter_user_id INTEGER NOT NULL,
                joined_at INTEGER NOT NULL
            )
        """)
        con.execute(
            "CREATE INDEX IF NOT EXISTS idx_inviter ON invite_joins(inviter_user_id)"
        )
        con.execute("""
            CREATE TABLE IF NOT EXISTS success_notices (
                user_id INTEGER PRIMARY KEY,
                sent_at INTEGER NOT NULL
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS permanent_unlocks (
                user_id INTEGER PRIMARY KEY,
                unlocked_at INTEGER NOT NULL
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS invite_progress (
                user_id INTEGER PRIMARY KEY,
                last_count INTEGER NOT NULL DEFAULT 0
            )
        """)
        con.execute("""
            CREATE TABLE IF NOT EXISTS discussion_roots (
                message_id INTEGER PRIMARY KEY,
                saved_at INTEGER NOT NULL
            )
        """)
        con.execute(
            """
            INSERT OR IGNORE INTO permanent_unlocks(user_id, unlocked_at)
            SELECT inviter_user_id, ? FROM invite_joins
            GROUP BY inviter_user_id
            HAVING COUNT(*) >= ?
            """,
            (int(time.time()), INVITE_TARGET),
        )
        con.execute("""
            INSERT OR IGNORE INTO permanent_unlocks(user_id, unlocked_at)
            SELECT user_id, sent_at FROM success_notices
        """)


def get_invite_link(user_id: int):
    with sqlite3.connect(DB_PATH) as con:
        row = con.execute(
            "SELECT invite_link FROM invite_links WHERE user_id=?", (user_id,)
        ).fetchone()
        return row[0] if row else None


def save_invite_link(user_id: int, link: str) -> None:
    with sqlite3.connect(DB_PATH) as con:
        con.execute(
            "INSERT OR REPLACE INTO invite_links(user_id, invite_link) VALUES(?, ?)",
            (user_id, link),
        )


def invite_count(user_id: int) -> int:
    with sqlite3.connect(DB_PATH) as con:
        row = con.execute(
            "SELECT COUNT(*) FROM invite_joins WHERE inviter_user_id=?", (user_id,)
        ).fetchone()
        return int(row[0])


def record_invite_join(inviter_id: int, invited_id: int) -> None:
    if inviter_id == invited_id:
        return
    with sqlite3.connect(DB_PATH) as con:
        con.execute(
            "INSERT OR REPLACE INTO invite_joins(invited_user_id, inviter_user_id, joined_at) "
            "VALUES(?, ?, ?)",
            (invited_id, inviter_id, int(time.time())),
        )


def remove_invited_member(invited_id: int) -> None:
    with sqlite3.connect(DB_PATH) as con:
        con.execute(
            "DELETE FROM invite_joins WHERE invited_user_id=?", (invited_id,)
        )


def has_permanent_unlock(user_id: int) -> bool:
    with sqlite3.connect(DB_PATH) as con:
        row = con.execute(
            "SELECT 1 FROM permanent_unlocks WHERE user_id=?", (user_id,)
        ).fetchone()
        return row is not None


def grant_permanent_unlock(user_id: int) -> None:
    with sqlite3.connect(DB_PATH) as con:
        con.execute(
            "INSERT OR IGNORE INTO permanent_unlocks(user_id, unlocked_at) VALUES(?, ?)",
            (user_id, int(time.time())),
        )


def has_success_notice(user_id: int) -> bool:
    with sqlite3.connect(DB_PATH) as con:
        row = con.execute(
            "SELECT 1 FROM success_notices WHERE user_id=?", (user_id,)
        ).fetchone()
        return row is not None


def mark_success_notice(user_id: int) -> None:
    with sqlite3.connect(DB_PATH) as con:
        con.execute(
            "INSERT OR REPLACE INTO success_notices(user_id, sent_at) VALUES(?, ?)",
            (user_id, int(time.time())),
        )


def mark_invite_progress(user_id: int, count: int) -> None:
    with sqlite3.connect(DB_PATH) as con:
        con.execute(
            "INSERT OR REPLACE INTO invite_progress(user_id, last_count) VALUES(?, ?)",
            (user_id, count),
        )


# ---------------- KOMMENTLARNI ANIQLASH ----------------

def save_discussion_root(message_id: int) -> None:
    with sqlite3.connect(DB_PATH) as con:
        con.execute(
            "INSERT OR IGNORE INTO discussion_roots(message_id, saved_at) VALUES(?, ?)",
            (message_id, int(time.time())),
        )


def is_saved_discussion_root(message_id: int) -> bool:
    with sqlite3.connect(DB_PATH) as con:
        row = con.execute(
            "SELECT 1 FROM discussion_roots WHERE message_id=?",
            (message_id,),
        ).fetchone()
        return row is not None


def is_channel_discussion_message(message) -> bool:
    """
    Kanal postining muhokama guruhiga avtomatik uzatilgan nusxasi,
    unga yozilgan kommentlar va kommentlarga javoblarni aniqlaydi.
    Bunday xabarlarga moderatsiya qo'llanmaydi.
    """
    current = message

    for _ in range(15):
        if current is None:
            break

        if getattr(current, "is_automatic_forward", False):
            save_discussion_root(current.message_id)
            return True

        forward_origin = getattr(current, "forward_origin", None)
        if (
            forward_origin is not None
            and getattr(forward_origin, "type", None) == "channel"
        ):
            save_discussion_root(current.message_id)
            return True

        if (
            getattr(current, "sender_chat", None) is not None
            and getattr(current, "from_user", None) is None
        ):
            save_discussion_root(current.message_id)
            return True

        parent = getattr(current, "reply_to_message", None)
        if parent is None:
            break

        if getattr(parent, "is_automatic_forward", False) or is_saved_discussion_root(
            parent.message_id
        ):
            save_discussion_root(parent.message_id)
            return True

        current = parent

    return False


# ---------------- GURUHGA A'ZO QO'SHILISHI ----------------

async def track_group_member(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Guruhga odamni bevosita qo'shgan a'zoni Telegram update orqali hisoblaydi."""
    change = update.chat_member
    if not change or change.chat.id != GROUP_ID:
        return

    member = change.new_chat_member.user
    if member.is_bot:
        return

    old_status = change.old_chat_member.status
    new_status = change.new_chat_member.status
    joined = old_status not in ACTIVE_STATUSES and new_status in ACTIVE_STATUSES
    left = old_status in ACTIVE_STATUSES and new_status not in ACTIVE_STATUSES

    if joined:
        actor = change.from_user
        if actor and actor.id != member.id and not actor.is_bot:
            if actor.id in EXEMPT_USER_IDS:
                return
            record_invite_join(actor.id, member.id)
            count = invite_count(actor.id)
            log.info(
                "Yangi a'zo hisoblandi. inviter=%s invited=%s count=%s",
                actor.id,
                member.id,
                count,
            )
            await notify_invite_progress(context, actor.id, count)
            await unlock_if_eligible(context, actor.id)
    elif left:
        remove_invited_member(member.id)
        log.info("A'zo chiqdi, taklif hisobi ayrildi. user_id=%s", member.id)


async def send_temporary_group_message(
    context: ContextTypes.DEFAULT_TYPE,
    ttl: int = BOT_NOTICE_TTL,
    **kwargs,
):
    """Bot xabarini belgilangan vaqtdan keyin o'chiradi (odatda 60 soniya)."""
    sent = await context.bot.send_message(chat_id=GROUP_ID, **kwargs)

    async def delete_later():
        await asyncio.sleep(ttl)
        try:
            await sent.delete()
        except TelegramError:
            log.info(
                "Vaqtinchalik bot xabari o'chirilmadi: message_id=%s", sent.message_id
            )

    asyncio.create_task(delete_later())
    return sent


async def notify_invite_progress(
    context: ContextTypes.DEFAULT_TYPE, user_id: int, count: int
) -> None:
    """Har bir yangi qo'shilgan odamdan keyin guruhga hisobni chiqaradi."""
    mark_invite_progress(user_id, count)

    try:
        member = await context.bot.get_chat_member(GROUP_ID, user_id)
        mention = (
            f'<a href="tg://user?id={user_id}">{user_display_name(member.user)}</a>'
        )
    except TelegramError:
        mention = "Foydalanuvchi"

    remaining = max(0, INVITE_TARGET - count)

    if remaining > 0:
        progress_text = (
            f"Siz <b>{count} ta</b> odam qo‘shdingiz, "
            f"yana <b>{remaining} ta</b> odam qo‘shishingiz kerak."
        )
    else:
        progress_text = (
            f"Siz <b>{count} ta</b> odam qo‘shdingiz — "
            "3 ta odam qo‘shish sharti bajarildi!"
        )

    try:
        await send_temporary_group_message(
            context,
            text=(
                f"👋 <b>Assalomu alaykum, hurmatli {mention}!</b>\n\n"
                f"🚘 {progress_text}\n\n"
                f"👥 <b>Sizning natijangiz: {count}/{INVITE_TARGET}</b>\n"
                "🎉 3 nafar a’zo qo‘shib, kanalga obuna bo‘lganingizdan so‘ng "
                "yozish huquqingiz avtomatik ochiladi."
            ),
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
    except TelegramError:
        log.exception("Taklif hisobini guruhga yuborib bo'lmadi. user_id=%s", user_id)


async def unlock_if_eligible(
    context: ContextTypes.DEFAULT_TYPE,
    user_id: int,
) -> bool:
    """3 ta odam qo'shgan va kanalga obuna bo'lgan foydalanuvchini darhol ochadi."""
    if user_id in EXEMPT_USER_IDS:
        try:
            await restore_group_permissions(context, user_id)
            return True
        except TelegramError:
            log.exception(
                "Istisno foydalanuvchi ruxsatini tiklab bo'lmadi. user_id=%s", user_id
            )
            return False

    if invite_count(user_id) >= INVITE_TARGET:
        grant_permanent_unlock(user_id)

    if not has_permanent_unlock(user_id):
        return False

    if not await is_subscribed(context, user_id):
        return False

    try:
        await restore_group_permissions(context, user_id)
    except TelegramError:
        log.exception("Yozish huquqini ochib bo'lmadi. user_id=%s", user_id)
        return False

    if not has_success_notice(user_id):
        try:
            member = await context.bot.get_chat_member(GROUP_ID, user_id)
            name = user_display_name(member.user)
        except TelegramError:
            name = "Foydalanuvchi"
            log.exception("Foydalanuvchi ismini olishda xato. user_id=%s", user_id)

        mention = f'<a href="tg://user?id={user_id}">{name}</a>'
        count = max(INVITE_TARGET, invite_count(user_id))

        try:
            await send_temporary_group_message(
                context,
                ttl=SUCCESS_NOTICE_TTL,
                text=(
                    f"🎉 <b>Assalomu alaykum, hurmatli {mention}!</b>\n\n"
                    f"Siz guruhimizga <b>{count} nafar</b> yangi a’zo qo‘shdingiz!\n\n"
                    "✅ Endi guruhda bemalol yozishingiz va avtomobil e’lonlarini joylashtirishingiz mumkin.\n\n"
                    "🤝 <i>Faolligingiz uchun rahmat! Denov Avto Savdo jamoasi.</i>"
                ),
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
            mark_success_notice(user_id)
        except TelegramError:
            log.exception("Tabrik xabarini yuborib bo'lmadi. user_id=%s", user_id)

    log.info("Yozish huquqi ochildi: user_id=%s", user_id)
    return True


# ---------------- OBUNA TUGMALARI ----------------

async def send_subscription_prompt(
    context: ContextTypes.DEFAULT_TYPE,
    user,
) -> None:
    """Kanalga obuna bo'lmagan foydalanuvchiga obuna havolasini ko'rsatadi."""
    now = time.monotonic()
    last_notice = context.application.bot_data.setdefault("last_notice", {})
    if now - last_notice.get(user.id, 0) < NOTICE_COOLDOWN:
        return

    name = user_display_name(user)
    mention = f'<a href="tg://user?id={user.id}">{name}</a>'
    count = invite_count(user.id)
    remaining = max(0, INVITE_TARGET - count)
    already_unlocked = has_permanent_unlock(user.id)

    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "📢 DENOV AVTO SAVDO KANALIGA OBUNA BO‘LISH",
                url=CHANNEL_URL,
            )
        ],
        [
            InlineKeyboardButton(
                "✅ OBUNANI TEKSHIRISH",
                callback_data="check_sub",
            )
        ],
    ])

    if already_unlocked:
        prompt_text = (
            f"📣 <b>Hurmatli {mention}!</b>\n\n"
            f"Siz <b>{count} ta</b> odam qo‘shish shartini avval bajargansiz. "
            "Qayta odam qo‘shishingiz shart emas.\n\n"
            "Guruhda yozish uchun kanalimizga obuna bo‘ling va «✅ OBUNANI TEKSHIRISH» tugmasini bosing."
        )
    else:
        prompt_text = (
            f"📣 <b>Hurmatli {mention}!</b>\n\n"
            "Guruhda yozish uchun avval kanalimizga obuna bo‘ling va kontaktlaringizdan "
            f"{INVITE_TARGET} ta yangi odamni guruhga qo‘shing.\n\n"
            f"Siz <b>{count} ta</b> odam qo‘shdingiz, "
            f"yana <b>{remaining} ta</b> odam qo‘shishingiz kerak."
        )

    try:
        await send_temporary_group_message(
            context,
            text=prompt_text,
            parse_mode="HTML",
            reply_markup=keyboard,
            disable_web_page_preview=True,
        )
        last_notice[user.id] = now
    except TelegramError:
        log.exception("Obuna xabarini yuborib bo'lmadi. user_id=%s", user.id)


# ---------------- OBUNANI TEKSHIRISH TUGMASI ----------------

async def check_subscription_callback(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """«OBUNANI TEKSHIRISH» tugmasi bosilganda obuna va taklif holatini tekshiradi."""
    query = update.callback_query
    if not query or query.data != "check_sub":
        return

    user = query.from_user
    if not user:
        return

    if query.message and query.message.chat_id != GROUP_ID:
        await query.answer()
        return

    if user.id in EXEMPT_USER_IDS:
        await unlock_if_eligible(context, user.id)
        await query.answer(
            "✅ Sizga guruhda doimiy yozish ruxsati berilgan.",
            show_alert=True,
        )
        return

    invited = invite_count(user.id)
    permanently_unlocked = has_permanent_unlock(user.id)

    if invited >= INVITE_TARGET and not permanently_unlocked:
        grant_permanent_unlock(user.id)
        permanently_unlocked = True

    subscribed = await is_subscribed(context, user.id)

    if not subscribed:
        await query.answer(
            "❌ Siz hali @denov_avto_savdo kanaliga obuna bo‘lmadingiz. Avval kanalga obuna bo‘lib, keyin qayta tekshiring.",
            show_alert=True,
        )
        return

    if not permanently_unlocked:
        remaining = max(0, INVITE_TARGET - invited)
        await query.answer(
            f"ℹ️ Obuna tasdiqlandi! Siz {invited} ta odam qo‘shdingiz, yana {remaining} ta odam qo‘shishingiz kerak.",
            show_alert=True,
        )
        return

    unlocked = await unlock_if_eligible(context, user.id)
    if unlocked:
        await query.answer(
            "✅ Tabriklaymiz! Barcha shartlar bajarildi, endi guruhda bemalol yozishingiz mumkin.",
            show_alert=True,
        )
    else:
        await query.answer(
            "⚠️ Ruxsatni tiklashda vaqtinchalik xatolik bo‘ldi, birozdan so‘ng qayta urinib ko‘ring.",
            show_alert=True,
        )


# ---------------- GURUH XABARLARINI TEKSHIRISH ----------------

async def moderate_group_message(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    message = update.effective_message
    chat = update.effective_chat

    if not message or not chat or chat.id != GROUP_ID:
        return

    # Kanal postining avtomatik nusxasi, unga yozilgan kommentlar va javoblarga tegmaymiz.
    if is_channel_discussion_message(message):
        log.info(
            "Kanal kommenti aniqlandi. Moderatsiya o'tkazib yuborildi. message_id=%s",
            message.message_id,
        )
        return

    user = update.effective_user
    if not user or user.is_bot:
        return

    # Maxsus foydalanuvchilar: bot cheklovlaridan ozod.
    if user.id in EXEMPT_USER_IDS:
        try:
            await restore_group_permissions(context, user.id)
        except TelegramError:
            log.exception(
                "Maxsus foydalanuvchi ruxsatini tiklab bo'lmadi. user_id=%s", user.id
            )
        return

    # Buyruqlarni o'chirmaymiz (masalan /help).
    if message.text and message.text.startswith("/"):
        return

    invited = invite_count(user.id)
    permanently_unlocked = has_permanent_unlock(user.id)

    if invited >= INVITE_TARGET and not permanently_unlocked:
        grant_permanent_unlock(user.id)
        permanently_unlocked = True

    subscribed = await is_subscribed(context, user.id)

    if permanently_unlocked and subscribed:
        await unlock_if_eligible(context, user.id)
        return

    # Shartlardan biri bajarilmagan bo'lsa, foydalanuvchi xabarini o'chiramiz.
    try:
        await message.delete()
    except TelegramError:
        log.exception(
            "Foydalanuvchi xabarini o'chirib bo'lmadi. Bot adminmi va delete_messages huquqi bormi? user_id=%s",
            user.id,
        )

    if not subscribed:
        await send_subscription_prompt(context, user)
        return

    now = time.monotonic()
    last_notice = context.application.bot_data.setdefault("last_notice", {})
    if now - last_notice.get(user.id, 0) >= NOTICE_COOLDOWN:
        try:
            mention = f'<a href="tg://user?id={user.id}">{user_display_name(user)}</a>'
            remaining = max(0, INVITE_TARGET - invited)
            await send_temporary_group_message(
                context,
                text=(
                    f"👋 <b>Assalomu alaykum, hurmatli {mention}!</b>\n\n"
                    f"🚘 Siz <b>{invited} ta</b> odam qo‘shdingiz, "
                    f"yana <b>{remaining} ta</b> odam qo‘shishingiz kerak.\n\n"
                    f"👥 <b>Sizning natijangiz: {invited}/{INVITE_TARGET}</b>\n"
                    "🎉 3 nafar a’zo qo‘shganingizdan so‘ng yozish huquqingiz avtomatik ochiladi.\n\n"
                    "🤝 Faolligingiz uchun rahmat!"
                ),
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
            last_notice[user.id] = now
        except TelegramError:
            log.exception("Taklif eslatmasini yuborishda xato. user_id=%s", user.id)


async def clean_service_messages(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    """Guruhga qo'shilish/chiqish haqidagi avtomatik xizmat xabarlarini o'chiradi."""
    message = update.effective_message
    chat = update.effective_chat

    if not message or not chat or chat.id != GROUP_ID:
        return

    try:
        await message.delete()
    except TelegramError:
        log.exception("Guruh xizmat xabarini o'chirib bo'lmadi")


# ---------------- KANAL OBUNASI O'ZGARISHI ----------------

async def channel_membership_changed(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
) -> None:
    change = update.chat_member
    if not change:
        return

    channel_id = context.application.bot_data.get("channel_id")
    if channel_id is None or change.chat.id != channel_id:
        return

    user = change.new_chat_member.user
    if user.is_bot:
        return

    if user.id in EXEMPT_USER_IDS:
        await unlock_if_eligible(context, user.id)
        return

    was_subscribed = change.old_chat_member.status in ACTIVE_STATUSES
    is_now_subscribed = change.new_chat_member.status in ACTIVE_STATUSES

    if was_subscribed == is_now_subscribed:
        return

    if is_now_subscribed:
        log.info("Kanalga obuna bo'ldi. user_id=%s", user.id)
        await unlock_if_eligible(context, user.id)
    else:
        log.info("Kanal obunasidan chiqdi. user_id=%s", user.id)


# ---------------- ISHGA TUSHIRISH ----------------

async def post_init(application: Application) -> None:
    try:
        channel = await application.bot.get_chat(CHANNEL_ID)
        application.bot_data["channel_id"] = channel.id
        log.info("Kanal topildi: %s (%s)", channel.title, channel.id)
    except TelegramError:
        log.exception(
            "Kanalga ulanib bo'lmadi. CHANNEL_ID/CHANNEL_URL va "
            "botning kanaldagi adminligini tekshiring."
        )

    for exempt_user_id in EXEMPT_USER_IDS:
        try:
            await restore_group_permissions(application, exempt_user_id)
            log.info(
                "Maxsus foydalanuvchi uchun yozish huquqi tiklandi: %s", exempt_user_id
            )
        except TelegramError:
            log.exception(
                "Maxsus foydalanuvchi ruxsatini tiklashda xato: %s", exempt_user_id
            )


def main() -> None:
    init_db()
    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .build()
    )

    # Kanal obunasi o'zgarganini kuzatadi.
    app.add_handler(
        ChatMemberHandler(
            channel_membership_changed,
            ChatMemberHandler.CHAT_MEMBER,
        )
    )

    # Guruhga kim qo'shilganini va kim chiqib ketganini kuzatadi.
    app.add_handler(
        ChatMemberHandler(track_group_member, ChatMemberHandler.CHAT_MEMBER),
        group=-1,
    )

    # «OBUNANI TEKSHIRISH» tugmasi bosilishini kuzatadi.
    app.add_handler(
        CallbackQueryHandler(
            check_subscription_callback,
            pattern="^check_sub$",
        )
    )

    # Yangi a'zo / chiqib ketgan a'zo xizmat xabarlarini tozalaydi.
    app.add_handler(
        MessageHandler(
            filters.Chat(GROUP_ID)
            & (
                filters.StatusUpdate.NEW_CHAT_MEMBERS
                | filters.StatusUpdate.LEFT_CHAT_MEMBER
            ),
            clean_service_messages,
        )
    )

    # Guruhdagi oddiy xabarlarni tekshiradi (kanal kommentlari himoyalangan).
    app.add_handler(
        MessageHandler(
            filters.Chat(GROUP_ID)
            & ~filters.COMMAND
            & ~filters.StatusUpdate.ALL,
            moderate_group_message,
        )
    )

    log.info(
        "Denov Avto Savdo Nazorat Bot ishga tushmoqda... "
        "(kanal kommentlari himoyalangan; 3 taklif = doimiy ruxsat; 11 ta maxsus istisno faol)"
    )

    app.run_polling(
        allowed_updates=[
            "message",
            "callback_query",
            "chat_member",
            "my_chat_member",
        ],
        drop_pending_updates=True,
    )


if __name__ == "__main__":
    main()
