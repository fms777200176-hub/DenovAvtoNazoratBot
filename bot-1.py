import asyncio
import logging
import os
import time
import sqlite3

from html import escape

from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ChatPermissions,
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

CHANNEL_ID = os.getenv(
    "CHANNEL_ID", "@denov_avto_savdo"
).strip()

CHANNEL_URL = os.getenv(
    "CHANNEL_URL", "https://t.me/denov_avto_savdo"
).strip()

GROUP_ID = int(os.getenv("GROUP_ID", "-1003945847242"))

NOTICE_COOLDOWN = 30
INVITE_TARGET = 3

EXEMPT_USER_IDS = {
    6571641901,
    5257275610,
}

DB_PATH = os.getenv(
    "DB_PATH", "denov_avto_nazorat.sqlite3"
)

BOT_NOTICE_TTL = 60
SUCCESS_NOTICE_TTL = 5 * 60

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)

log = logging.getLogger("denov-avto-nazorat")


# ---------------- STATUSLAR ----------------

ACTIVE_STATUSES = {
    ChatMemberStatus.MEMBER,
    ChatMemberStatus.ADMINISTRATOR,
    ChatMemberStatus.OWNER
    if hasattr(ChatMemberStatus, "OWNER")
    else ChatMemberStatus.CREATOR,
}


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


# ---------------- DATABASE ----------------

def init_db():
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

        con.execute("""
            CREATE INDEX IF NOT EXISTS idx_inviter
            ON invite_joins(inviter_user_id)
        """)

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

        # Kanal postlarining muhokama guruhidagi
        # avtomatik uzatilgan xabarlari ID raqamlarini saqlash.
        con.execute("""
            CREATE TABLE IF NOT EXISTS discussion_roots (
                message_id INTEGER PRIMARY KEY,
                saved_at INTEGER NOT NULL
            )
        """)

        # Eski bazadagi muvaffaqiyatli foydalanuvchilarni saqlash.
        con.execute("""
            INSERT OR IGNORE INTO permanent_unlocks(
                user_id, unlocked_at
            )
            SELECT inviter_user_id, ?
            FROM invite_joins
            GROUP BY inviter_user_id
            HAVING COUNT(*) >= ?
        """, (int(time.time()), INVITE_TARGET))

        con.execute("""
            INSERT OR IGNORE INTO permanent_unlocks(
                user_id, unlocked_at
            )
            SELECT user_id, sent_at
            FROM success_notices
        """)


# ---------------- TAKLIFLAR ----------------

def get_invite_link(user_id):
    with sqlite3.connect(DB_PATH) as con:
        row = con.execute(
            "SELECT invite_link FROM invite_links WHERE user_id=?",
            (user_id,),
        ).fetchone()

        return row[0] if row else None


def save_invite_link(user_id, link):
    with sqlite3.connect(DB_PATH) as con:
        con.execute(
            """
            INSERT OR REPLACE INTO invite_links(
                user_id, invite_link
            ) VALUES(?, ?)
            """,
            (user_id, link),
        )


def invite_count(user_id):
    with sqlite3.connect(DB_PATH) as con:
        row = con.execute(
            """
            SELECT COUNT(*)
            FROM invite_joins
            WHERE inviter_user_id=?
            """,
            (user_id,),
        ).fetchone()

        return int(row[0])


def record_invite_join(inviter_id, invited_id):
    if inviter_id == invited_id:
        return

    with sqlite3.connect(DB_PATH) as con:
        con.execute(
            """
            INSERT OR REPLACE INTO invite_joins(
                invited_user_id,
                inviter_user_id,
                joined_at
            ) VALUES(?, ?, ?)
            """,
            (invited_id, inviter_id, int(time.time())),
        )


def remove_invited_member(invited_id):
    with sqlite3.connect(DB_PATH) as con:
        con.execute(
            "DELETE FROM invite_joins WHERE invited_user_id=?",
            (invited_id,),
        )


def has_permanent_unlock(user_id):
    with sqlite3.connect(DB_PATH) as con:
        row = con.execute(
            """
            SELECT 1
            FROM permanent_unlocks
            WHERE user_id=?
            """,
            (user_id,),
        ).fetchone()

        return row is not None


def grant_permanent_unlock(user_id):
    with sqlite3.connect(DB_PATH) as con:
        con.execute(
            """
            INSERT OR IGNORE INTO permanent_unlocks(
                user_id, unlocked_at
            ) VALUES(?, ?)
            """,
            (user_id, int(time.time())),
        )


def has_success_notice(user_id):
    with sqlite3.connect(DB_PATH) as con:
        row = con.execute(
            """
            SELECT 1
            FROM success_notices
            WHERE user_id=?
            """,
            (user_id,),
        ).fetchone()

        return row is not None


def mark_success_notice(user_id):
    with sqlite3.connect(DB_PATH) as con:
        con.execute(
            """
            INSERT OR REPLACE INTO success_notices(
                user_id, sent_at
            ) VALUES(?, ?)
            """,
            (user_id, int(time.time())),
        )


def last_notified_invite_count(user_id):
    with sqlite3.connect(DB_PATH) as con:
        row = con.execute(
            """
            SELECT last_count
            FROM invite_progress
            WHERE user_id=?
            """,
            (user_id,),
        ).fetchone()

        return int(row[0]) if row else 0


def mark_invite_progress(user_id, count):
    with sqlite3.connect(DB_PATH) as con:
        con.execute(
            """
            INSERT OR REPLACE INTO invite_progress(
                user_id, last_count
            ) VALUES(?, ?)
            """,
            (user_id, count),
        )


async def ensure_personal_invite_link(context, user_id):
    link = get_invite_link(user_id)

    if link:
        return link

    invite = await context.bot.create_chat_invite_link(
        chat_id=GROUP_ID,
        name=f"3-taklif-{user_id}",
        creates_join_request=False,
    )

    save_invite_link(user_id, invite.invite_link)

    return invite.invite_link


# ---------------- KOMMENTLARNI ANIQLASH ----------------

def save_discussion_root(message_id):
    with sqlite3.connect(DB_PATH) as con:
        con.execute(
            """
            INSERT OR IGNORE INTO discussion_roots(
                message_id, saved_at
            ) VALUES(?, ?)
            """,
            (message_id, int(time.time())),
        )


def is_saved_discussion_root(message_id):
    with sqlite3.connect(DB_PATH) as con:
        row = con.execute(
            """
            SELECT 1
            FROM discussion_roots
            WHERE message_id=?
            """,
            (message_id,),
        ).fetchone()

        return row is not None


def is_channel_discussion_message(message):
    """
    Kanal postining avtomatik nusxasi va unga yozilgan
    kommentlar hamda kommentlarga berilgan javoblarni aniqlaydi.

    Bunday xabarlarga moderatsiya qo'llanmaydi.
    """

    current = message

    # Telegram javob xabarlaridagi bog'lanishni tekshiramiz.
    for _ in range(10):

        if current is None:
            break

        # Kanal postining muhokama guruhiga avtomatik nusxasi.
        if getattr(current, "is_automatic_forward", False):
            save_discussion_root(current.message_id)
            return True

        parent = getattr(current, "reply_to_message", None)

        if parent is None:
            break

        # Avval saqlangan kanal postining ID raqamini tekshirish.
        if is_saved_discussion_root(parent.message_id):
            return True

        current = parent

    return False


# ---------------- YORDAMCHI FUNKSIYALAR ----------------

async def is_subscribed(context, user_id):
    try:
        member = await context.bot.get_chat_member(
            CHANNEL_ID, user_id
        )

        return member.status in ACTIVE_STATUSES

    except TelegramError:
        log.exception(
            "Obunani tekshirishda xato. user_id=%s",
            user_id,
        )
        return False


async def restore_group_permissions(context, user_id):
    await context.bot.restrict_chat_member(
        chat_id=GROUP_ID,
        user_id=user_id,
        permissions=FULL_PERMISSIONS,
    )


def user_display_name(user):
    return escape(user.full_name or "Foydalanuvchi")


# ---------------- VAQTINCHALIK XABARLAR ----------------

async def send_temporary_group_message(
    context,
    ttl=BOT_NOTICE_TTL,
    **kwargs,
):
    sent = await context.bot.send_message(
        chat_id=GROUP_ID,
        **kwargs,
    )

    async def delete_later():
        await asyncio.sleep(ttl)

        try:
            await sent.delete()

        except TelegramError:
            log.info(
                "Vaqtinchalik xabar o'chirilmadi: %s",
                sent.message_id,
            )

    asyncio.create_task(delete_later())

    return sent


# ---------------- TAKLIF HISOBOTI ----------------

async def notify_invite_progress(context, user_id, count):

    if count <= last_notified_invite_count(user_id):
        return

    if count >= INVITE_TARGET:
        mark_invite_progress(user_id, count)
        return

    try:
        member = await context.bot.get_chat_member(
            GROUP_ID, user_id
        )

        mention = (
            f'<a href="tg://user?id={user_id}">'
            f'{user_display_name(member.user)}</a>'
        )

    except TelegramError:
        mention = "Foydalanuvchi"

    remaining = max(0, INVITE_TARGET - count)

    try:
        await send_temporary_group_message(
            context,
            text=(
                f"👋 <b>Assalomu alaykum, hurmatli {mention}!</b>\n\n"
                "🚘 Guruhda erkin yozish uchun yana "
                f"<b>{remaining} nafar</b> yangi a’zo qo‘shing.\n\n"
                f"👥 <b>Natijangiz: {count}/{INVITE_TARGET}</b>\n"
                "🎉 3 nafar a’zo qo‘shganingizdan so‘ng "
                "yozish huquqingiz avtomatik ochiladi.\n\n"
                "🤝 Faolligingiz uchun rahmat!"
            ),
            parse_mode="HTML",
            disable_web_page_preview=True,
        )

        mark_invite_progress(user_id, count)

    except TelegramError:
        log.exception(
            "Taklif xabari yuborilmadi. user_id=%s",
            user_id,
        )


# ---------------- RUXSAT OCHISH ----------------

async def unlock_if_eligible(context, user_id):

    if user_id in EXEMPT_USER_IDS:
        try:
            await restore_group_permissions(
                context, user_id
            )
            return True

        except TelegramError:
            log.exception(
                "Istisno ruxsatini tiklashda xato."
            )
            return False

    if invite_count(user_id) >= INVITE_TARGET:
        grant_permanent_unlock(user_id)

    if not has_permanent_unlock(user_id):
        return False

    if not await is_subscribed(context, user_id):
        return False

    try:
        await restore_group_permissions(
            context, user_id
        )

    except TelegramError:
        log.exception(
            "Yozish huquqini ochib bo'lmadi: %s",
            user_id,
        )
        return False

    if not has_success_notice(user_id):

        try:
            member = await context.bot.get_chat_member(
                GROUP_ID, user_id
            )
            name = user_display_name(member.user)

        except TelegramError:
            name = "Foydalanuvchi"

        mention = (
            f'<a href="tg://user?id={user_id}">{name}</a>'
        )

        count = max(
            INVITE_TARGET,
            invite_count(user_id),
        )

        try:
            await send_temporary_group_message(
                context,
                ttl=SUCCESS_NOTICE_TTL,
                text=(
                    f"🎉 <b>Assalomu alaykum, {mention}!</b>\n\n"
                    f"Siz guruhimizga <b>{count} nafar</b> "
                    "yangi a’zo qo‘shdingiz!\n\n"
                    "✅ Endi guruhda bemalol yozishingiz mumkin.\n\n"
                    "🤝 <i>Denov Avto Savdo jamoasi.</i>"
                ),
                parse_mode="HTML",
                disable_web_page_preview=True,
            )

            mark_success_notice(user_id)

        except TelegramError:
            log.exception(
                "Tabrik xabari yuborilmadi: %s",
                user_id,
            )

    log.info("Yozish huquqi ochildi: %s", user_id)

    return True


# ---------------- OBUNA XABARI ----------------

async def send_subscription_prompt(context, user):

    now = time.monotonic()

    last_notice = context.application.bot_data.setdefault(
        "last_notice", {}
    )

    if now - last_notice.get(user.id, 0) < NOTICE_COOLDOWN:
        return

    name = user_display_name(user)

    mention = (
        f'<a href="tg://user?id={user.id}">{name}</a>'
    )

    count = invite_count(user.id)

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
            "Siz 3 ta odam qo‘shish shartini avval bajargansiz.\n"
            "Qayta odam qo‘shishingiz shart emas.\n\n"
            "Guruhda yozish uchun kanalimizga obuna bo‘ling."
        )

    else:

        prompt_text = (
            f"📣 <b>Hurmatli {mention}!</b>\n\n"
            "Guruhda yozish uchun kanalga obuna bo‘ling "
            f"va {INVITE_TARGET} ta yangi odam qo‘shing.\n\n"
            f"👥 Qo‘shgan odamlaringiz: "
            f"<b>{count}/{INVITE_TARGET}</b>"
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
        log.exception(
            "Obuna xabari yuborilmadi: %s",
            user.id,
        )


# ---------------- OBUNANI TEKSHIRISH TUGMASI ----------------

async def check_subscription_callback(update, context):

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
            "✅ Sizga guruhda yozish ruxsati berilgan.",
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
            "❌ Siz hali kanalga obuna bo‘lmadingiz. Avval kanalga obuna bo‘lib, keyin qayta tekshiring.",
            show_alert=True,
        )
        return

    if not permanently_unlocked:
        remaining = max(0, INVITE_TARGET - invited)
        await query.answer(
            f"ℹ️ Kanal obunasi tasdiqlandi, lekin guruhga yana {remaining} nafar a’zo qo‘shishingiz kerak ({invited}/{INVITE_TARGET}).",
            show_alert=True,
        )
        return

    unlocked = await unlock_if_eligible(context, user.id)

    if unlocked:
        await query.answer(
            "✅ Tabriklaymiz! Shartlar bajarildi, endi guruhda yozishingiz mumkin.",
            show_alert=True,
        )
    else:
        await query.answer(
            "⚠️ Ruxsatni tiklashda vaqtinchalik xatolik bo‘ldi, birozdan so‘ng qayta urinib ko‘ring.",
            show_alert=True,
        )


# ---------------- GURUHGA A'ZO QO'SHILISHI ----------------

async def track_group_member(update, context):

    change = update.chat_member

    if not change or change.chat.id != GROUP_ID:
        return

    member = change.new_chat_member.user

    if member.is_bot:
        return

    old_status = change.old_chat_member.status
    new_status = change.new_chat_member.status

    joined = (
        old_status not in ACTIVE_STATUSES
        and new_status in ACTIVE_STATUSES
    )

    left = (
        old_status in ACTIVE_STATUSES
        and new_status not in ACTIVE_STATUSES
    )

    if joined:

        actor = change.from_user

        if actor and actor.id != member.id and not actor.is_bot:

            if actor.id in EXEMPT_USER_IDS:
                return

            record_invite_join(
                actor.id,
                member.id,
            )

            count = invite_count(actor.id)

            log.info(
                "Yangi a'zo hisoblandi. inviter=%s invited=%s count=%s",
                actor.id,
                member.id,
                count,
            )

            await notify_invite_progress(
                context,
                actor.id,
                count,
            )

            await unlock_if_eligible(
                context,
                actor.id,
            )

    elif left:

        remove_invited_member(member.id)

        log.info(
            "A'zo chiqdi, taklif hisobidan ayrildi: %s",
            member.id,
        )


# ---------------- XIZMAT XABARLARI ----------------

async def clean_service_messages(update, context):

    message = update.effective_message
    chat = update.effective_chat

    if not message or not chat or chat.id != GROUP_ID:
        return

    try:
        await message.delete()

    except TelegramError:
        log.exception(
            "Guruh xizmat xabarini o'chirib bo'lmadi"
        )


# ---------------- ASOSIY MODERATSIYA ----------------

async def moderate_group_message(update, context):

    message = update.effective_message
    chat = update.effective_chat

    if not message or not chat or chat.id != GROUP_ID:
        return

    # MUHIM:
    # Kanal postining avtomatik nusxasi,
    # uning kommentlari va kommentlarga javoblar
    # moderatsiyadan butunlay chiqariladi.
    if is_channel_discussion_message(message):

        log.info(
            "Kanal kommenti aniqlandi. Moderatsiya o'tkazib yuborildi. "
            "message_id=%s",
            message.message_id,
        )

        return

    user = update.effective_user

    if not user or user.is_bot:
        return

    # Maxsus foydalanuvchilar.
    if user.id in EXEMPT_USER_IDS:

        try:
            await restore_group_permissions(
                context, user.id
            )

        except TelegramError:
            log.exception(
                "Maxsus foydalanuvchi ruxsatini tiklab bo'lmadi."
            )

        return

    # Buyruqlarga tegmaymiz.
    if message.text and message.text.startswith("/"):
        return

    invited = invite_count(user.id)

    permanently_unlocked = has_permanent_unlock(
        user.id
    )

    if invited >= INVITE_TARGET and not permanently_unlocked:

        grant_permanent_unlock(user.id)

        permanently_unlocked = True

    subscribed = await is_subscribed(
        context, user.id
    )

    # Doimiy ruxsat va kanal obunasi mavjud bo'lsa,
    # foydalanuvchi bemalol yozadi.
    if permanently_unlocked and subscribed:

        await unlock_if_eligible(
            context, user.id
        )

        return

    # Shartlardan biri bajarilmasa xabar o'chiriladi.
    try:
        await message.delete()

    except TelegramError:
        log.exception(
            "Xabarni o'chirib bo'lmadi. "
            "Bot adminligi va delete_messages huquqini tekshiring. "
            "user_id=%s",
            user.id,
        )

    # Kanalga obuna bo'lmagan bo'lsa.
    if not subscribed:

        await send_subscription_prompt(
            context, user
        )

        return

    # Obuna bor, lekin 3 ta odam qo'shmagan.
    now = time.monotonic()

    last_notice = context.application.bot_data.setdefault(
        "last_notice", {}
    )

    if now - last_notice.get(user.id, 0) >= NOTICE_COOLDOWN:

        try:
            mention = (
                f'<a href="tg://user?id={user.id}">'
                f'{user_display_name(user)}</a>'
            )

            remaining = max(
                0,
                INVITE_TARGET - invited,
            )

            await send_temporary_group_message(
                context,
                text=(
                    f"👋 <b>Assalomu alaykum, {mention}!</b>\n\n"
                    "🚘 Guruhda erkin yozish uchun yana "
                    f"<b>{remaining} nafar</b> yangi a’zo qo‘shing.\n\n"
                    f"👥 <b>Natijangiz: "
                    f"{invited}/{INVITE_TARGET}</b>\n"
                    "🎉 3 nafar a’zo qo‘shganingizdan so‘ng "
                    "yozish huquqingiz avtomatik ochiladi.\n\n"
                    "🤝 Faolligingiz uchun rahmat!"
                ),
                parse_mode="HTML",
                disable_web_page_preview=True,
            )

            last_notice[user.id] = now

        except TelegramError:
            log.exception(
                "Taklif eslatmasini yuborishda xato."
            )


# ---------------- KANAL OBUNASI O'ZGARISHI ----------------

async def channel_membership_changed(update, context):

    change = update.chat_member

    if not change:
        return

    channel_id = context.application.bot_data.get(
        "channel_id"
    )

    if channel_id is None or change.chat.id != channel_id:
        return

    user = change.new_chat_member.user

    if user.is_bot:
        return

    if user.id in EXEMPT_USER_IDS:

        await unlock_if_eligible(
            context, user.id
        )

        return

    was_subscribed = (
        change.old_chat_member.status in ACTIVE_STATUSES
    )

    is_now_subscribed = (
        change.new_chat_member.status in ACTIVE_STATUSES
    )

    if was_subscribed == is_now_subscribed:
        return

    if is_now_subscribed:

        log.info(
            "Kanalga obuna bo'ldi: %s",
            user.id,
        )

        await unlock_if_eligible(
            context, user.id
        )

    else:

        log.info(
            "Kanal obunasidan chiqdi: %s",
            user.id,
        )


# ---------------- ISHGA TUSHIRISH ----------------

async def post_init(application):

    try:
        channel = await application.bot.get_chat(
            CHANNEL_ID
        )

        application.bot_data["channel_id"] = channel.id

        log.info(
            "Kanal topildi: %s (%s)",
            channel.title,
            channel.id,
        )

    except TelegramError:

        log.exception(
            "Kanalga ulanib bo'lmadi. "
            "CHANNEL_ID va bot adminligini tekshiring."
        )

    # Maxsus foydalanuvchilarning huquqini tiklash.
    for user_id in EXEMPT_USER_IDS:

        try:
            await restore_group_permissions(
                application, user_id
            )

            log.info(
                "Maxsus ruxsat tiklandi: %s",
                user_id,
            )

        except TelegramError:

            log.exception(
                "Maxsus ruxsatni tiklab bo'lmadi: %s",
                user_id,
            )


def main():

    init_db()

    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .build()
    )

    # Kanal obunasi o'zgarishini kuzatish.
    app.add_handler(
        ChatMemberHandler(
            channel_membership_changed,
            ChatMemberHandler.CHAT_MEMBER,
        )
    )

    # Guruhga kirgan va chiqqan a'zolarni kuzatish.
    app.add_handler(
        ChatMemberHandler(
            track_group_member,
            ChatMemberHandler.CHAT_MEMBER,
        ),
        group=-1,
    )

    # Tugma bosilishini (obunani tekshirish) kuzatish.
    app.add_handler(
        CallbackQueryHandler(
            check_subscription_callback,
            pattern="^check_sub$",
        )
    )

    # Yangi a'zo va chiqib ketish xizmat xabarlarini tozalash.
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

    # Guruh xabarlarini tekshirish.
    # Kanal kommentlari yuqoridagi funksiya orqali
    # avtomatik ravishda moderatsiyadan chiqariladi.
    app.add_handler(
        MessageHandler(
            filters.Chat(GROUP_ID)
            & ~filters.COMMAND
            & ~filters.StatusUpdate.ALL,
            moderate_group_message,
        )
    )

    log.info(
        "Denov Avto Nazorat Bot ishga tushmoqda. "
        "Kanal kommentlari himoyalangan. "
        "3 taklif = doimiy ruxsat. "
        "Maxsus istisnolar faol."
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
