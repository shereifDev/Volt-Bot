import asyncio
import os
from threading import Thread
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import inspect
import logging
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from telegram import Update, ChatPermissions
from telegram.ext import Application, CommandHandler, ConversationHandler, MessageHandler, ContextTypes, filters

from config import BOT_TOKEN, TIMEZONE, LOCK_TIME, UNLOCK_TIME, OWNER_IDS
from database import (
    init_db, register_group, set_group_committee, get_groups, get_groups_detailed,
    list_committee_names, add_global_reply, delete_global_reply,
    edit_global_reply, list_global_replies, set_reply_enabled,
    get_saved_permissions, save_permissions, clear_saved_permissions,
    get_phase, set_phase, unregister_group,
    add_event, list_events, delete_event, mark_event_reminder, prune_events,
    bump_activity, activity_summary, prune_activity,
    activity_points, add_point_adjustment, point_adjustment_totals,
    prune_point_adjustments
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("el_nazer")
TZ = ZoneInfo(TIMEZONE)


def is_bot_owner(user_id):
    return user_id in OWNER_IDS


async def owner_private_only(update):
    user, chat = update.effective_user, update.effective_chat
    if not user or not chat or chat.type != "private" or not is_bot_owner(user.id):
        await update.effective_message.reply_text("الأمر ده متاح لمدير البوت من الخاص فقط.")
        return False
    return True


# Errors that mean the bot is not in the group any more, so its registration is dead.
_LEFT_MARKERS = (
    "chat not found",
    "bot was kicked",
    "bot is not a member",
    "not a member of the group chat",
    "group chat was deleted",
    "chat_write_forbidden",
)


def _bot_left_group(exc):
    text = str(exc).lower()
    return any(marker in text for marker in _LEFT_MARKERS)


async def guard_added(update, context):
    """Only the bot owner may add the bot to a group; anyone else gets an immediate exit."""
    msg = update.effective_message
    chat = update.effective_chat
    if not msg or not chat or not msg.new_chat_members:
        return
    if not any(member.id == context.bot.id for member in msg.new_chat_members):
        return
    adder = msg.from_user
    if adder is not None and is_bot_owner(adder.id):
        await msg.reply_text(
            "✅ البوت اتضاف بواسطة صاحب البوت.\n"
            "نفّذ /setup اسم_الكوميتي عشان يتسجل ويشتغل هنا."
        )
        return
    who = f"@{adder.username}" if adder is not None and adder.username else (
        str(adder.id) if adder is not None else "مجهول")
    log.info("Leaving %s (%s): added by %s, who is not the bot owner", chat.title, chat.id, who)
    try:
        await msg.reply_text("🚫 البوت ده بيتضاف من صاحب البوت بس، فهخرج من الجروب دلوقتي.")
    except Exception:
        log.exception("Could not explain the leave in %s", chat.id)
    unregister_group(chat.id)
    try:
        await context.bot.leave_chat(chat.id)
    except Exception:
        log.exception("Could not leave %s", chat.id)


async def groups_cmd(update, context):
    """/groups — registered groups and their ids (bot owner, private chat)."""
    if not await owner_private_only(update):
        return
    rows = get_groups_detailed()
    if not rows:
        await update.effective_message.reply_text("مفيش جروبات متسجلة.")
        return
    lines = ["الجروبات المتسجلة:"]
    for chat_id, title, committee in rows:
        extra = f" — {committee}" if committee else ""
        lines.append(f"• {title or chat_id}{extra}\n  {chat_id}")
    lines.append("لو عايز تشيل جروب من التسجيل: /forget ID")
    await update.effective_message.reply_text("\n".join(lines))


async def forget_cmd(update, context):
    """/forget <chat_id> — unregister a group and leave it if the bot is still in it."""
    if not await owner_private_only(update):
        return
    args = context.args or []
    if not args:
        await update.effective_message.reply_text("استخدم: /forget ID_الجروب (تشوفه من /groups)")
        return
    try:
        chat_id = int(args[0])
    except ValueError:
        await update.effective_message.reply_text("الـ ID لازم يكون رقم.")
        return
    existed = unregister_group(chat_id)
    left = False
    try:
        await context.bot.leave_chat(chat_id)
        left = True
    except Exception:
        log.exception("Could not leave %s", chat_id)
    if existed:
        await update.effective_message.reply_text(
            "✅ شلت الجروب من التسجيل." + (" وخارج منه كمان." if left else "")
        )
    else:
        await update.effective_message.reply_text(
            "الجروب ده مش متسجل." + (" بس خرجت منه." if left else "")
        )


async def group_admin_or_creator(update, context):
    """Both Telegram group administrators and the group creator may use group controls."""
    chat, user = update.effective_chat, update.effective_user
    if not chat or chat.type not in ("group", "supergroup") or not user:
        await update.effective_message.reply_text("استخدم الأمر داخل الجروب.")
        return False
    try:
        member = await context.bot.get_chat_member(chat.id, user.id)
        allowed = member.status in ("administrator", "creator")
    except Exception:
        allowed = False
    if not allowed:
        await update.effective_message.reply_text("الأمر ده متاح لأدمن الجروب أو الـ Owner فقط.")
    return allowed


def split_pair(value):
    if "|" not in value:
        return None, None
    keyword, response = value.split("|", 1)
    return keyword.strip(), response.strip()


async def start(update, context):
    user, chat = update.effective_user, update.effective_chat
    if chat.type == "private" and user and is_bot_owner(user.id):
        await update.effective_message.reply_text(
            "أهلاً بيك في لوحة تحكم El Nazer Bot 🤖\n\n"
            "رد نصي عام:\n/addreply keyword | response\n\n"
            "رد بصورة/فيديو/صوت:\n"
            "ابعت الميديا في الخاص واكتب في الـ Caption:\n"
            "keyword | caption اختياري\n\n"
            "إدارة الردود:\n"
            "/editreply old_keyword | new_keyword | new_text_response\n"
            "/delreply keyword\n/replies\n/enable keyword\n/disable keyword\n\n"
            "كل الردود بتشتغل في كل الجروبات.\n\n"
            "📢 برودكاست للجروبات:\n/broadcast\n\n"
            "📅 مواعيد الكورسات والمحاضرات:\n"
            "/addevent الكوميتي | العنوان | 2026-12-10 18:00\n"
            "/events — المواعيد الجاية\n"
            "/delevent رقم — حذف ميعاد\n"
            "التذكير بيتبعت قبل الميعاد بيوم وقبلها بساعة.\n\n"
            "📊 تقرير النشاط:\n/report — آخر 7 أيام، أو /report 30\n"
            "بيتبعت لوحده كل أسبوع برضه.\n\n"
            "🏆 ليدربورد النقط:\n"
            "/top — ترتيب اللجان والأعضاء (آخر 7 أيام)، /top 30، /top all\n"
            "/givepoints 5 — ردّ على رسالة عضو في جروب اللجنة (أو -3 للخصم)\n"
            "/givepoints 123456789 5 Python — من الخاص\n"
            "/resetpoints — بداية جديدة للليدربورد\n"
            "بيتبعت لوحده في كل جروب كل أسبوع برضه.\n\n"
            "🔎 حالة الجروبات:\n/status"
        )
    else:
        await update.effective_message.reply_text(
            "أنا El Nazer Bot 🤖\nضيفني لجروب IEEE Al-Azhar كأدمن وبعدها نفّذ /setup."
        )


# ---------- Global text replies: owner private chat ----------

async def addreply(update, context):
    if not await owner_private_only(update):
        return
    keyword, response = split_pair(" ".join(context.args))
    if not keyword or not response:
        await update.effective_message.reply_text("الصيغة: /addreply keyword | response")
        return
    add_global_reply(keyword, "text", None, response)
    await update.effective_message.reply_text(f"✅ اتضاف الرد النصي: {keyword}\nالنطاق: كل الجروبات")


async def delreply(update, context):
    if not await owner_private_only(update):
        return
    keyword = " ".join(context.args).strip()
    if not keyword:
        await update.effective_message.reply_text("استخدم: /delreply keyword")
        return
    await update.effective_message.reply_text(
        "🗑️ تم حذف الرد." if delete_global_reply(keyword) else "الكلمة دي مش موجودة."
    )


async def editreply(update, context):
    if not await owner_private_only(update):
        return
    parts = [x.strip() for x in " ".join(context.args).split("|")]
    if len(parts) != 3 or not all(parts):
        await update.effective_message.reply_text(
            "الصيغة: /editreply old_keyword | new_keyword | new_text_response"
        )
        return
    if edit_global_reply(parts[0], parts[1], "text", None, parts[2]):
        await update.effective_message.reply_text("✏️ تم تعديل الرد وتحويله إلى رد نصي.")
    else:
        await update.effective_message.reply_text("الكلمة القديمة مش موجودة.")


async def media_reply_upload(update, context):
    """Owner sends media in private chat with caption: keyword | optional caption."""
    if not await owner_private_only(update):
        return

    message = update.effective_message
    keyword, caption = split_pair(message.caption or "")
    if not keyword:
        await message.reply_text(
            "لازم تضيف Caption بالشكل ده:\nkeyword | caption اختياري\n\n"
            "مثال: deadline | آخر موعد للتسليم الخميس"
        )
        return

    media_type, file_id = None, None
    if message.photo:
        media_type, file_id = "photo", message.photo[-1].file_id
    elif message.video:
        media_type, file_id = "video", message.video.file_id
    elif message.audio:
        media_type, file_id = "audio", message.audio.file_id
    elif message.voice:
        media_type, file_id = "voice", message.voice.file_id

    if not media_type or not file_id:
        await message.reply_text("نوع الملف ده مش مدعوم حاليًا. ابعت صورة أو فيديو أو Audio أو Voice.")
        return

    add_global_reply(keyword, media_type, file_id, caption or None)
    await message.reply_text(
        f"✅ تم حفظ الرد بنجاح!\nالكلمة: {keyword}\nالنوع: {media_type}\nالنطاق: كل الجروبات"
    )


async def replies(update, context):
    if not await owner_private_only(update):
        return
    rows = list_global_replies()
    if not rows:
        await update.effective_message.reply_text("مفيش ردود عامة مضافة لسه.")
        return
    lines = ["📚 الردود العامة:"]
    for keyword, media_type, file_id, caption, enabled in rows:
        state = "🟢 شغال" if enabled else "⚪ متوقف"
        preview = (caption or "").replace("\n", " ")[:55]
        lines.append(f"{state} | {keyword} | {media_type} | {preview}")
    await update.effective_message.reply_text("\n".join(lines))


async def toggle_reply(update, context, enabled):
    if not await owner_private_only(update):
        return
    keyword = " ".join(context.args).strip()
    if not keyword:
        await update.effective_message.reply_text("اكتب الكلمة بعد الأمر.")
        return
    ok = set_reply_enabled(keyword, enabled)
    if not ok:
        await update.effective_message.reply_text("الكلمة دي مش موجودة.")
    else:
        await update.effective_message.reply_text("🟢 تم التفعيل." if enabled else "⚪ تم الإيقاف.")


async def enable(update, context):
    await toggle_reply(update, context, True)


async def disable(update, context):
    await toggle_reply(update, context, False)


# ---------- Group permissions and schedule ----------

OPEN_KEYS = (
    "can_send_messages", "can_send_audios", "can_send_documents", "can_send_photos",
    "can_send_videos", "can_send_video_notes", "can_send_voice_notes", "can_send_polls",
    "can_send_other_messages", "can_add_web_page_previews",
)
RECONCILE_SECONDS = 300
# Scheduled lock/unlock posts nothing in the group unless ANNOUNCE_LOCK=1.
ANNOUNCE_LOCK = os.getenv("ANNOUNCE_LOCK", "0") == "1"

# Reminders: checked every minute, fired a day before and an hour before the event.
REMINDER_CHECK_SECONDS = 60
DAY_BEFORE = timedelta(hours=24)
HOUR_BEFORE = timedelta(hours=1)

# Weekly activity report (owner DM). Override with WEEKLY_REPORT_DAY / WEEKLY_REPORT_TIME.
WEEKLY_REPORT_DAYS = int(os.getenv("WEEKLY_REPORT_DAYS", "7"))
ACTIVITY_KEEP_DAYS = 60
AR_WEEKDAYS = ("الاثنين", "الثلاثاء", "الأربعاء", "الخميس", "الجمعة", "السبت", "الأحد")


def schedule_group(app, chat_id):
    # The periodic reconcile job covers every registered group, so nothing to do per group.
    pass


def _hm(value):
    h, m = map(int, value.split(":"))
    return time(h, m)


def desired_phase(now=None):
    """'locked' between LOCK_TIME and UNLOCK_TIME (Cairo time), else 'open'."""
    now = (now or datetime.now(TZ)).timetz().replace(tzinfo=None)
    lock_t, unlock_t = _hm(LOCK_TIME), _hm(UNLOCK_TIME)
    if lock_t == unlock_t:
        return "open"
    if lock_t < unlock_t:
        return "locked" if lock_t <= now < unlock_t else "open"
    return "locked" if (now >= lock_t or now < unlock_t) else "open"


def _is_locked(perms):
    return perms is not None and perms.can_send_messages is False


def _clean_saved(saved):
    allowed = set(inspect.signature(ChatPermissions.__init__).parameters) - {"self", "api_kwargs"}
    return {k: v for k, v in saved.items() if k in allowed and isinstance(v, bool)}


async def lock_group(bot, chat_id):
    chat = await bot.get_chat(chat_id)
    saved = get_saved_permissions(chat_id)
    # Only snapshot permissions that are really "open". Never overwrite a good
    # snapshot with an already-locked state.
    if chat.permissions is not None and not _is_locked(chat.permissions):
        save_permissions(chat_id, chat.permissions.to_dict())
    elif saved is None:
        pass  # nothing good to save; unlock will fall back to full open permissions

    blocked = ChatPermissions(**{k: False for k in OPEN_KEYS})
    await bot.set_chat_permissions(chat_id, blocked)


async def unlock_group(bot, chat_id):
    saved = get_saved_permissions(chat_id)
    cleaned = _clean_saved(saved) if saved else {}
    # A snapshot that is itself locked (or empty) must never be restored.
    if cleaned and cleaned.get("can_send_messages") is not False:
        try:
            await bot.set_chat_permissions(chat_id, ChatPermissions(**cleaned))
            clear_saved_permissions(chat_id)
            return
        except Exception:
            log.exception("Restoring saved permissions failed for %s, opening with defaults", chat_id)
    await bot.set_chat_permissions(chat_id, ChatPermissions(**{k: True for k in OPEN_KEYS}))
    clear_saved_permissions(chat_id)


async def notify_owners(bot, text):
    for owner_id in OWNER_IDS:
        try:
            await bot.send_message(owner_id, text)
        except Exception:
            log.exception("Could not notify owner %s", owner_id)


_failing = {}  # chat_id -> last error text already reported


async def reconcile_job(context):
    """Make every group match the schedule. Safe to run any time and repeatedly."""
    phase = desired_phase()
    for chat_id in get_groups():
        if get_phase(chat_id) == phase:
            _failing.pop(chat_id, None)
            continue
        try:
            if phase == "locked":
                await lock_group(context.bot, chat_id)
            else:
                await unlock_group(context.bot, chat_id)
            set_phase(chat_id, phase)
            _failing.pop(chat_id, None)
            if ANNOUNCE_LOCK:
                try:
                    text = ("🌙 الجروب اتقفل لحد الساعة 8 صباحًا." if phase == "locked"
                            else "☀️ صباح الخير! الجروب اتفتح.")
                    await context.bot.send_message(chat_id, text)
                except Exception:
                    log.exception("Could not post announcement in %s", chat_id)
        except Exception as exc:
            log.exception("Scheduled %s failed for %s", phase, chat_id)
            err = f"{type(exc).__name__}: {exc}"
            title = next((t for c, t, _ in get_groups_detailed() if c == chat_id), chat_id)
            if _bot_left_group(exc):
                unregister_group(chat_id)
                _failing.pop(chat_id, None)
                await notify_owners(
                    context.bot,
                    f"ℹ️ البوت مش موجود في جروب «{title}» ({chat_id})، فشيلته من التسجيل ووقف الجدول فيه."
                )
                continue
            if _failing.get(chat_id) != err:
                _failing[chat_id] = err
                await notify_owners(
                    context.bot,
                    f"⚠️ فشل {'القفل' if phase == 'locked' else 'الفتح'} في جروب «{title}» ({chat_id}).\n"
                    f"الخطأ: {err}\n"
                    "غالبًا البوت مش Admin أو مفيش معاه Restrict Members. هحاول تاني كل 5 دقايق."
                )


async def status_cmd(update, context):
    if not await owner_private_only(update):
        return
    phase = desired_phase()
    lines = [f"الوقت دلوقتي بالقاهرة: {datetime.now(TZ):%Y-%m-%d %H:%M}",
             f"المفروض الجروبات: {'مقفولة 🔒' if phase == 'locked' else 'مفتوحة 🔓'}", ""]
    me = await context.bot.get_me()
    for chat_id, title, committee in get_groups_detailed():
        try:
            chat = await context.bot.get_chat(chat_id)
            actual = "مقفول" if _is_locked(chat.permissions) else "مفتوح"
            member = await context.bot.get_chat_member(chat_id, me.id)
            is_admin = member.status in ("administrator", "creator")
            can_restrict = getattr(member, "can_restrict_members", None) or member.status == "creator"
            rights = "أدمن ✅" if is_admin else "مش أدمن ❌"
            rights += " | تقييد الأعضاء ✅" if can_restrict else " | تقييد الأعضاء ❌"
            lines.append(f"• {title} ({committee or 'بدون كوميتي'}): فعليًا {actual} | {rights} | آخر حالة اتطبقت: {get_phase(chat_id) or 'لسه'}")
        except Exception as exc:
            lines.append(f"• {title}: مقدرتش أقرأ الحالة ({type(exc).__name__}: {exc})")
    if len(lines) == 3:
        lines.append("مفيش جروبات متسجلة.")
    await update.effective_message.reply_text("\n".join(lines))


# ---------- Course / lecture reminders + weekly activity report ----------

ALL_EVENT_WORDS = {"الكل", "كل", "all", "كل الجروبات", "الكل الجروبات", "الكل جروبات"}
WEEKDAY_BY_NAME = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}


def chunk_text(text, limit=3800):
    """Split a long message on line breaks so Telegram's 4096 limit is never hit."""
    chunks, current = [], ""
    for line in text.split("\n"):
        if current and len(current) + len(line) + 1 > limit:
            chunks.append(current)
            current = line
        else:
            current = f"{current}\n{line}" if current else line
    if current:
        chunks.append(current)
    return chunks


async def reply_chunks(message, text):
    for chunk in chunk_text(text):
        await message.reply_text(chunk)


def ar_time(moment):
    hour12 = moment.hour % 12 or 12
    return f"{hour12}:{moment.minute:02d} {'ص' if moment.hour < 12 else 'م'}"


def ar_plural(count, one, two, few, many):
    """Arabic counting: 1 -> one, 2 -> two, 3-10 -> few, otherwise many."""
    if count == 1:
        return one
    if count == 2:
        return two
    if 3 <= count % 100 <= 10:
        return few
    return many


def ar_day_label(moment, now):
    days_left = (moment.date() - now.date()).days
    if days_left == 0:
        return "النهاردة"
    if days_left == 1:
        return "بكرة"
    if 1 < days_left < 7:
        return "يوم " + AR_WEEKDAYS[moment.weekday()]
    return f"{moment:%d/%m/%Y}"


def parse_event_datetime(raw):
    """Cairo local time. Accepts 2026-12-10 18:00, 10/12/2026 18:00 or 2026-12-10T18:00."""
    text = " ".join(raw.split())
    for fmt in ("%Y-%m-%d %H:%M", "%d/%m/%Y %H:%M", "%Y-%m-%dT%H:%M",
                "%Y-%m-%d %H:%M:%S", "%d/%m/%Y %H:%M:%S"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=TZ)
        except ValueError:
            continue
    return None


def match_committee(raw):
    """(True, None) for every group, (True, name) for a known committee, (False, None) if unknown."""
    text = raw.strip()
    if text.casefold() in ALL_EVENT_WORDS:
        return True, None
    for name in list_committee_names():
        if name.casefold() == text.casefold():
            return True, name
    return False, None


def groups_for_committee(committee):
    detailed = get_groups_detailed()
    if committee is None:
        return detailed
    wanted = committee.casefold()
    return [row for row in detailed if (row[2] or "").casefold() == wanted]


def committee_help_text():
    names = list_committee_names()
    return "الكوميتيز المتاحة: " + ("، ".join(names) if names else "لسه مفيش — استخدم /setname في الجروبات")


async def addevent(update, context):
    if not await owner_private_only(update):
        return
    parts = [part.strip() for part in " ".join(context.args).split("|")]
    if len(parts) != 3 or not all(parts):
        await update.effective_message.reply_text(
            "الصيغة:\n/addevent الكوميتي | العنوان | التاريخ والوقت\n\n"
            "أمثلة:\n"
            "/addevent Python | محاضرة OOP | 2026-12-10 18:00\n"
            "/addevent Python | محاضرة OOP | 10/12/2026 18:00\n"
            "/addevent الكل | اجتماع عام | 12/12/2026 20:00\n\n"
            "التوقيت بتوقيت القاهرة. التذكير بيتبعت قبلها بيوم وقبلها بساعة."
        )
        return
    committee_raw, title, when_raw = parts
    when = parse_event_datetime(when_raw)
    if when is None:
        await update.effective_message.reply_text(
            "مش فاهم التاريخ. اكتبه بالشكل ده: 2026-12-10 18:00 أو 10/12/2026 18:00"
        )
        return
    now = datetime.now(TZ)
    if when <= now:
        await update.effective_message.reply_text("الميعاد ده عدّى. ابعت ميعاد في المستقبل.")
        return
    ok, committee = match_committee(committee_raw)
    if not ok:
        await update.effective_message.reply_text(
            f"مش لاقي الكوميتي «{committee_raw}».\n{committee_help_text()}\n"
            "أو اكتب «الكل» لو التذكير لكل الجروبات."
        )
        return
    event_id = add_event(committee, title, when.astimezone(timezone.utc).isoformat(), now.isoformat())
    targets = groups_for_committee(committee)
    scope = "كل الجروبات" if committee is None else f"كوميتي {committee}"
    warning = "" if targets else "\n⚠️ مفيش جروب متسجل للنطاق ده، فالتذكير هيتحوّل ليك في الخاص."
    await update.effective_message.reply_text(
        f"✅ اتضاف الميعاد #{event_id}\n"
        f"العنوان: {title}\n"
        f"الميعاد: {ar_day_label(when, now)} — {ar_time(when)} بتوقيت القاهرة\n"
        f"النطاق: {scope} ({len(targets)} جروب){warning}\n\n"
        "التذكير: قبلها بيوم وقبلها بساعة."
    )


async def events_cmd(update, context):
    if not await owner_private_only(update):
        return
    now = datetime.now(TZ)
    rows = list_events(now.astimezone(timezone.utc).isoformat())
    if not rows:
        await update.effective_message.reply_text("مفيش مواعيد مسجلة. ضيف واحد بـ /addevent.")
        return
    lines = ["📅 المواعيد الجاية:"]
    for event_id, committee, title, event_at_iso, day_sent, hour_sent in rows:
        try:
            when = datetime.fromisoformat(event_at_iso).astimezone(TZ)
        except ValueError:
            log.warning("Event %s has an unreadable time: %r", event_id, event_at_iso)
            continue
        sent_marks = []
        if day_sent:
            sent_marks.append("تذكير اليوم ✅")
        if hour_sent:
            sent_marks.append("تذكير الساعة ✅")
        suffix = " | " + " • ".join(sent_marks) if sent_marks else ""
        lines.append(
            f"#{event_id} — {ar_day_label(when, now)} {ar_time(when)} | {title} | "
            f"{committee or 'كل الجروبات'}{suffix}"
        )
    lines.append("\n/delevent رقم — لحذف ميعاد")
    await reply_chunks(update.effective_message, "\n".join(lines))


async def delevent(update, context):
    if not await owner_private_only(update):
        return
    raw = " ".join(context.args).strip().lstrip("#")
    if not raw.isdigit():
        await update.effective_message.reply_text(
            "استخدم: /delevent رقم الميعاد (الرقم موجود في /events)"
        )
        return
    await update.effective_message.reply_text(
        "🗑️ اتشال الميعاد." if delete_event(int(raw)) else "مفيش ميعاد بالرقم ده."
    )


def reminder_text(committee, title, when, now, kind):
    label = ar_day_label(when, now)
    head = "⏰ تذكير بميعاد: " if kind == "day" else "⏰ فاضل ساعة على: "
    text = f"{head}{title}\n{label} — {ar_time(when)} بتوقيت القاهرة."
    if committee:
        text += f"\nالكوميتي: {committee}"
    return text


async def deliver_event_reminder(bot, committee, title, when, now, kind):
    """Post one reminder in the committee's groups. Returns (sent_count, failures)."""
    text = reminder_text(committee, title, when, now, kind)
    targets = groups_for_committee(committee)
    if not targets:
        await notify_owners(bot, "⚠️ مفيش جروب متسجل للنطاق ده، فالتذكير جالك هنا:\n\n" + text)
        return 1, []
    sent, failures = 0, []
    for chat_id, group_title, _ in targets:
        try:
            await bot.send_message(chat_id, text)
            sent += 1
        except Exception as exc:
            log.exception("Reminder %r failed in %s", title, chat_id)
            failures.append(f"{group_title or chat_id}: {type(exc).__name__}")
    return sent, failures


_reminder_failing = {}


def _new_reminder_failure(event_id, kind, failures):
    """True only the first time a given event fails the same way, so the owner isn't spammed."""
    key = (event_id, kind)
    summary = "، ".join(failures)
    if _reminder_failing.get(key) == summary:
        return False
    _reminder_failing[key] = summary
    return True


async def reminder_job(context):
    now = datetime.now(TZ)
    for event_id, committee, title, event_at_iso, day_sent, hour_sent in list_events(
            now.astimezone(timezone.utc).isoformat()):
        try:
            when = datetime.fromisoformat(event_at_iso).astimezone(TZ)
        except ValueError:
            log.warning("Event %s has an unreadable time: %r", event_id, event_at_iso)
            continue
        left = when - now
        if left <= timedelta(0):
            continue
        if not hour_sent and left <= HOUR_BEFORE:
            kind = "hour"
        elif not day_sent and left <= DAY_BEFORE:
            kind = "day"
        else:
            continue
        sent, failures = await deliver_event_reminder(context.bot, committee, title, when, now, kind)
        if sent:
            mark_event_reminder(event_id, kind)
            _reminder_failing.pop((event_id, kind), None)
            if kind == "hour" and not day_sent:
                # The event is already this close; a "tomorrow" reminder would be wrong.
                mark_event_reminder(event_id, "day")
        if failures and _new_reminder_failure(event_id, kind, failures):
            await notify_owners(
                context.bot,
                f"⚠️ تذكير «{title}» موصلش لـ: {'، '.join(failures)}\nهحاول تاني كل دقيقة."
            )


def build_activity_report(days=WEEKLY_REPORT_DAYS, now=None):
    now = now or datetime.now(TZ)
    days = max(1, min(int(days), 90))
    since = (now.date() - timedelta(days=days - 1)).isoformat()
    totals = {chat_id: (int(messages), int(active))
              for chat_id, messages, active in activity_summary(since)}
    entries = []
    for chat_id, title, committee in get_groups_detailed():
        messages, active = totals.pop(chat_id, (0, 0))
        entries.append((committee or "بدون كوميتي", title or str(chat_id), messages, active))
    for chat_id, (messages, active) in totals.items():
        entries.append(("جروب مش متسجل", f"جروب {chat_id}", messages, active))
    entries.sort(key=lambda row: (-row[2], row[0].casefold()))

    lines = [f"📊 تقرير نشاط اللجان — آخر {days} يوم",
             f"من {since[8:10]}/{since[5:7]} لـ {now:%d/%m}", ""]
    if not entries:
        lines.append("مفيش جروبات متسجلة لسه.")
        return "\n".join(lines)
    for committee, title, messages, active in entries:
        name = title if committee.casefold() in title.casefold() else f"{committee} — {title}"
        lines.append(f"• {name}: {messages} {ar_plural(messages, 'رسالة', 'رسالتين', 'رسائل', 'رسالة')}"
                     f" | {active} {ar_plural(active, 'عضو نشط', 'عضوين نشطين', 'أعضاء نشطين', 'عضو نشط')}")
    total_messages = sum(row[2] for row in entries)
    total_active = sum(row[3] for row in entries)
    lines.append("")
    lines.append(f"الإجمالي: {total_messages} {ar_plural(total_messages, 'رسالة', 'رسالتين', 'رسائل', 'رسالة')}"
                 f" | {total_active} {ar_plural(total_active, 'عضو نشط', 'عضوين نشطين', 'أعضاء نشطين', 'عضو نشط')} "
                 "(العضو اللي في أكتر من جروب بيتحسب في كل واحد)")
    busiest = max(entries, key=lambda row: row[2])
    if busiest[2]:
        lines.append(f"أنشط لجنة: {busiest[0]} ({busiest[2]} رسالة)")
    quiet = [row[0] for row in entries if row[2] == 0]
    if quiet:
        lines.append("لجان مفيهاش نشاط: " + "، ".join(quiet[:10]))
    return "\n".join(lines)


async def report_cmd(update, context):
    if not await owner_private_only(update):
        return
    raw = " ".join(context.args).strip()
    days = WEEKLY_REPORT_DAYS
    if raw:
        if not raw.isdigit() or not 1 <= int(raw) <= 90:
            await update.effective_message.reply_text("استخدم: /report أو /report عدد_الأيام (من 1 لـ 90)")
            return
        days = int(raw)
    await reply_chunks(update.effective_message, build_activity_report(days))


async def track_activity(update, context):
    """Count every real group message per member per day (feeds the weekly report)."""
    message, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not message or not chat or not user or getattr(user, "is_bot", False):
        return
    if chat.type not in ("group", "supergroup"):
        return
    try:
        bump_activity(chat.id, user.id, datetime.now(TZ).date().isoformat(),
                      (getattr(user, "full_name", None) or "")[:64] or None)
    except Exception:
        log.exception("Could not record activity in %s", chat.id)


def weekly_report_day():
    raw = os.getenv("WEEKLY_REPORT_DAY", "sun").strip().lower()[:3]
    return WEEKDAY_BY_NAME.get(raw, 6)


def weekly_report_time():
    raw = os.getenv("WEEKLY_REPORT_TIME", "10:00").strip()
    try:
        hour, minute = (int(part) for part in raw.split(":"))
        return time(hour, minute)
    except Exception:
        return time(10, 0)


async def weekly_report_job(context):
    text = build_activity_report(WEEKLY_REPORT_DAYS)
    for owner_id in OWNER_IDS:
        try:
            for chunk in chunk_text(text):
                await context.bot.send_message(owner_id, chunk)
        except Exception:
            log.exception("Weekly report to owner %s failed", owner_id)
    now = datetime.now(TZ)
    prune_activity((now.date() - timedelta(days=ACTIVITY_KEEP_DAYS)).isoformat())
    prune_events((now - timedelta(days=30)).astimezone(timezone.utc).isoformat())
    # Season baselines go away with the activity days they cancelled out.
    prune_point_adjustments((now.date() - timedelta(days=ACTIVITY_KEEP_DAYS)).isoformat())


# ---------- Points leaderboard (weekly buzz for the committee groups) ----------
# Every real group message is worth one point, capped per member per group per
# day so spamming cannot win. Owner adjustments sit on top of that, and a new
# season writes a negative baseline for each member so the board restarts at
# zero without touching the activity data the weekly report is built from.

POINTS_DAILY_CAP = max(1, int(os.getenv("POINTS_DAILY_CAP", "10")))
LEADERBOARD_TOP_N = max(1, int(os.getenv("LEADERBOARD_TOP_N", "10")))
LEADERBOARD_DAYS = max(1, min(int(os.getenv("LEADERBOARD_DAYS", "7")), 90))
GROUP_TOP_COOLDOWN_SECONDS = 60
_group_top_last = {}
MEDALS = ("🥇", "🥈", "🥉")
ARABIC_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789")
RESET_WORDS = {"تأكيد", "اكيد", "أكيد", "نعم", "confirm", "yes"}


def normalize_digits(raw):
    return (raw or "").translate(ARABIC_DIGITS)


def points_word(count):
    return ar_plural(abs(int(count)), "نقطة", "نقطتين", "نقط", "نقطة")


def parse_points_delta(raw):
    text = normalize_digits(" ".join(str(raw or "").split())).replace("+", "")
    if not text or not (text.lstrip("-").isdigit()):
        return None
    return int(text)


def parse_leaderboard_window(raw):
    """(ok, days or None for everything, label)."""
    text = normalize_digits(" ".join((raw or "").split()))
    if not text:
        return True, LEADERBOARD_DAYS, f"آخر {LEADERBOARD_DAYS} أيام"
    if text.casefold() in {"all", "كل", "الكل", "total"}:
        return True, None, f"من البداية (آخر {ACTIVITY_KEEP_DAYS} يوم متاح)"
    if text.isdigit() and 1 <= int(text) <= 90:
        days = int(text)
        return True, days, f"آخر {days} يوم"
    return False, None, None


def leaderboard_floor(days, now=None):
    """Earliest ISO day that counts: the window start, or everything stored."""
    if not days:
        return None
    return ((now or datetime.now(TZ)).date() - timedelta(days=int(days) - 1)).isoformat()


def collect_leaderboard(days=LEADERBOARD_DAYS, now=None):
    """Points per member per group plus committee totals for the window."""
    floor = leaderboard_floor(days, now)
    members = {}
    for chat_id, user_id, points, name, messages in activity_points(floor, POINTS_DAILY_CAP):
        members[(chat_id, user_id)] = [points, name, messages]
    for chat_id, user_id, delta, name in point_adjustment_totals(floor):
        row = members.setdefault((chat_id, user_id), [0, None, 0])
        row[0] += delta
        row[1] = row[1] or name

    groups = {}
    for chat_id, title, committee in get_groups_detailed():
        groups[chat_id] = {"title": title or str(chat_id), "committee": committee,
                           "members": [], "total": 0}
    for (chat_id, user_id), (points, name, messages) in members.items():
        entry = groups.setdefault(chat_id, {"title": f"جروب {chat_id}", "committee": None,
                                            "members": [], "total": 0})
        entry["members"].append((user_id, name or str(user_id), int(points), int(messages)))
    for entry in groups.values():
        # Capped points decide the rank; the uncapped message count breaks ties.
        entry["members"].sort(key=lambda row: (-row[2], -row[3], row[1].casefold()))
        entry["total"] = max(0, sum(row[2] for row in entry["members"]))

    committees = {}
    for entry in groups.values():
        name = entry["committee"] or "بدون كوميتي"
        item = committees.setdefault(name, {"name": name, "total": 0, "groups": [], "active": 0})
        item["total"] += entry["total"]
        item["groups"].append(entry["title"])
        item["active"] += sum(1 for row in entry["members"] if row[2] > 0)
    committee_rows = sorted(committees.values(), key=lambda c: (-c["total"], c["name"].casefold()))

    overall = {}
    for (chat_id, user_id), (points, name, messages) in members.items():
        item = overall.setdefault(user_id, {"user_id": user_id, "name": name or str(user_id),
                                            "points": 0, "messages": 0})
        item["points"] += int(points)
        item["messages"] += int(messages)
        if name and item["name"] == str(user_id):
            item["name"] = name
    member_rows = sorted((row for row in overall.values() if row["points"] > 0),
                         key=lambda row: (-row["points"], -row["messages"], row["name"].casefold()))

    return {"groups": groups, "committees": committee_rows, "members": member_rows,
            "since_day": floor}


def add_ranked_lines(lines, rows, limit):
    for index, (name, points) in enumerate(rows[:limit], start=1):
        medal = MEDALS[index - 1] if index <= len(MEDALS) else f"{index}."
        lines.append(f"{medal} {name} — {points} {points_word(points)}")


def build_group_leaderboard(chat_id, data, window_label, top_n=LEADERBOARD_TOP_N):
    entry = data["groups"].get(chat_id) or {"title": str(chat_id), "committee": None,
                                            "members": [], "total": 0}
    committee_name = entry["committee"] or "بدون كوميتي"
    lines = [f"🏆 ليدربورد لجنة {committee_name} — {window_label}", ""]
    scored = [(row[1], row[2]) for row in entry["members"] if row[2] > 0]
    if scored:
        lines.append("👥 أحسن الأعضاء:")
        add_ranked_lines(lines, scored, top_n)
    else:
        lines.append("👥 لسه مفيش نقط في اللجنة دي.")
        lines.append("يلا نبدأ، خلّي اللجنة تطلع في الترتيب 🔥")

    ranking = data["committees"]
    if ranking:
        lines.append("")
        lines.append("🏅 ترتيب اللجان:")
        for index, item in enumerate(ranking[:top_n], start=1):
            lines.append(f"{index}. {item['name']} — {item['total']} {points_word(item['total'])}")
        position = next((index for index, item in enumerate(ranking, start=1)
                         if item["name"] == committee_name), None)
        if position:
            lines.append("")
            lines.append(f"لجنتك في المركز {position} من {len(ranking)} 🎯")
    lines.append("")
    lines.append("الترتيب بيتحسب على " + window_label + "، فبيرجع من الأول كل أسبوع.")
    lines.append(f"كل رسالة = نقطة، بحد أقصى {POINTS_DAILY_CAP} في اليوم للعضو، "
                 "ولو النقط متساوية الأكثر رسايل بيطلع الأول.")
    return "\n".join(lines)


def build_owner_leaderboard(data, window_label, top_n=15):
    lines = [f"🏆 ليدربورد النقط — {window_label}", ""]
    committees = data["committees"]
    if committees:
        lines.append("🏅 ترتيب اللجان:")
        for index, item in enumerate(committees[:top_n], start=1):
            lines.append(f"{index}. {item['name']} — {item['total']} {points_word(item['total'])}"
                         f" | {item['active']} عضو نشط")
    else:
        lines.append("مفيش جروبات متسجلة لسه.")
    members = data["members"]
    if members:
        lines.append("")
        lines.append("👥 أحسن الأعضاء على مستوى كل اللجان:")
        add_ranked_lines(lines, [(row["name"], row["points"]) for row in members], top_n)
    quiet = [item["name"] for item in committees if item["total"] == 0]
    if quiet:
        lines.append("")
        lines.append("لجان مفيهاش نقط: " + "، ".join(quiet[:10]))
    lines.append("")
    lines.append(f"النقط: كل رسالة = نقطة، بحد أقصى {POINTS_DAILY_CAP} في اليوم للعضو في الجروب. "
                 "/givepoints لزيادة أو خصم نقط، و/resetpoints لبداية جديدة.")
    return "\n".join(lines)


def member_points_in_group(chat_id, user_id, days=LEADERBOARD_DAYS):
    entry = collect_leaderboard(days)["groups"].get(chat_id) or {"members": []}
    for row in entry["members"]:
        if row[0] == user_id:
            return row[2]
    return 0


async def top_cmd(update, context):
    """Owner: the full board in DM. Members: their own committee's board in the group."""
    chat = update.effective_chat
    raw = " ".join(context.args)
    ok, days, label = parse_leaderboard_window(raw)
    if not ok:
        await update.effective_message.reply_text(
            "استخدم: /top — آخر 7 أيام | /top 30 | /top all"
        )
        return
    if chat.type == "private":
        if not await owner_private_only(update):
            return
        await reply_chunks(update.effective_message,
                           build_owner_leaderboard(collect_leaderboard(days), label))
        return
    if chat.id not in {row[0] for row in get_groups_detailed()}:
        await update.effective_message.reply_text("الجروب ده مش متسجل. نفّذ /setup الأول.")
        return
    # One /top per group per minute keeps the command from flooding the group.
    now = datetime.now(TZ)
    last = _group_top_last.get(chat.id)
    if last and (now - last).total_seconds() < GROUP_TOP_COOLDOWN_SECONDS:
        return
    _group_top_last[chat.id] = now
    await reply_chunks(update.effective_message,
                       build_group_leaderboard(chat.id, collect_leaderboard(days), label))


async def givepoints(update, context):
    """Owner only: adjust a member's points, in a group by reply or in DM by user id."""
    chat, user, message = update.effective_chat, update.effective_user, update.effective_message
    now = datetime.now(TZ)
    if chat.type in ("group", "supergroup"):
        if not is_bot_owner(user.id):
            await message.reply_text("الأمر ده لصاحب البوت بس.")
            return
        target = message.reply_to_message
        if not target or not getattr(target, "from_user", None):
            await message.reply_text(
                "ردّ على رسالة العضو واكتب: /givepoints 5\nأو /givepoints -3 للخصم."
            )
            return
        if getattr(target.from_user, "is_bot", False):
            await message.reply_text("ده مش عضو، ده بوت.")
            return
        delta = parse_points_delta(" ".join(context.args))
        if delta is None or delta == 0:
            await message.reply_text("اكتب رقم بعد الأمر، مثال: /givepoints 5 أو /givepoints -3")
            return
        name = (getattr(target.from_user, "full_name", None) or "")[:64] or None
        add_point_adjustment(chat.id, target.from_user.id, delta, name,
                             now.date().isoformat(), now.isoformat())
        total = member_points_in_group(chat.id, target.from_user.id)
        await message.reply_text(
            f"✅ {delta:+d} نقطة لـ {name or target.from_user.id}.\n"
            f"نقطه في اللجنة (آخر {LEADERBOARD_DAYS} أيام): {total} {points_word(total)}"
        )
        return

    if not await owner_private_only(update):
        return
    parts = " ".join(context.args).split()
    if len(parts) < 3:
        await update.effective_message.reply_text(
            "من الخاص: /givepoints user_id رقم الكوميتي\n"
            "مثال: /givepoints 123456789 5 Python\n\n"
            "أو الأسهل: من جروب اللجنة ردّ على رسالة العضو واكتب /givepoints 5\n\n"
            + committee_help_text()
        )
        return
    user_raw, delta_raw, committee_raw = parts[0], parts[1], " ".join(parts[2:])
    user_id = normalize_digits(user_raw)
    if not user_id.isdigit():
        await update.effective_message.reply_text("الـ user_id لازم يكون أرقام بس.")
        return
    delta = parse_points_delta(delta_raw)
    if delta is None or delta == 0:
        await update.effective_message.reply_text(
            "اكتب رقم النقط بعد الـ user_id، مثال: /givepoints 123456789 5 Python"
        )
        return
    ok, committee = match_committee(committee_raw)
    if not ok or committee is None:
        await update.effective_message.reply_text(
            "حدد كوميتي واحدة بالاسم.\n" + committee_help_text()
        )
        return
    targets = groups_for_committee(committee)
    if not targets:
        await update.effective_message.reply_text(f"مفيش جروب متسجل لكوميتي {committee}.")
        return
    chat_id, title, _ = targets[0]
    add_point_adjustment(chat_id, int(user_id), delta, None,
                         now.date().isoformat(), now.isoformat())
    extra = ""
    if len(targets) > 1:
        extra = f"\nالكوميتي فيها {len(targets)} جروب، والنقط اتحسبت على جروب «{title}»."
    await update.effective_message.reply_text(
        f"✅ {delta:+d} نقطة للعضو {user_id} في كوميتي {committee} (جروب «{title}»).{extra}"
    )


def zero_leaderboard(now=None):
    """Start a new season: cancel every current total with a baseline row."""
    now = now or datetime.now(TZ)
    day = now.date().isoformat()
    written = 0
    for chat_id, entry in collect_leaderboard(None)["groups"].items():
        for user_id, name, points, _ in entry["members"]:
            if points:
                add_point_adjustment(chat_id, user_id, -points, name, day,
                                     now.isoformat(), kind="reset")
                written += 1
    return written


async def resetpoints(update, context):
    if not await owner_private_only(update):
        return
    raw = " ".join(context.args).strip().casefold()
    if raw not in RESET_WORDS:
        await update.effective_message.reply_text(
            "ده هيخلي الليدربورد يبدأ من الصفر من دلوقتي، والنقط الجديدة بتتحسب عادي.\n"
            "تقرير النشاط مش هيتأثر.\n\n"
            "للتأكيد ابعت: /resetpoints تأكيد"
        )
        return
    written = zero_leaderboard()
    await update.effective_message.reply_text(
        f"✅ الليدربورد اتصفّر ({written} عضو). تقرير النشاط زي ما هو، والنقط بتبدأ تتحسب من دلوقتي."
    )


def leaderboard_day():
    raw = os.getenv("LEADERBOARD_DAY", os.getenv("WEEKLY_REPORT_DAY", "sun")).strip().lower()[:3]
    return WEEKDAY_BY_NAME.get(raw, 6)


def leaderboard_time():
    raw = os.getenv("LEADERBOARD_TIME", "10:00").strip()
    try:
        hour, minute = (int(part) for part in raw.split(":"))
        return time(hour, minute)
    except Exception:
        return time(10, 0)


async def weekly_leaderboard_job(context):
    data = collect_leaderboard(LEADERBOARD_DAYS)
    label = f"آخر {LEADERBOARD_DAYS} أيام"
    failures = []
    for chat_id, title, _ in get_groups_detailed():
        try:
            for chunk in chunk_text(build_group_leaderboard(chat_id, data, label)):
                await context.bot.send_message(chat_id, chunk)
        except Exception as exc:
            log.exception("Weekly leaderboard to %s failed", chat_id)
            failures.append(f"{title or chat_id}: {type(exc).__name__}")
        await asyncio.sleep(BROADCAST_DELAY_SECONDS)
    if failures:
        await notify_owners(context.bot, "⚠️ الليدربورد الأسبوعي موصلش لـ: " + "، ".join(failures))



async def setup(update, context):
    if not await group_admin_or_creator(update, context):
        return
    chat = update.effective_chat
    committee_name = " ".join(context.args).strip() or None
    register_group(chat.id, chat.title or str(chat.id), committee_name)
    name_line = f"الكوميتي: {committee_name}\n" if committee_name else "تقدر تحدد اسم الكوميتي بـ /setname.\n"
    schedule_group(context.application, chat.id)
    await update.effective_message.reply_text(
        "✅ اتسجل الجروب.\n" + name_line +
        "الردود العامة شغالة هنا تلقائيًا.\n"
        "القفل 12 منتصف الليل والفتح 8 صباحًا بتوقيت القاهرة."
    )


async def setname(update, context):
    if not await group_admin_or_creator(update, context):
        return
    committee_name = " ".join(context.args).strip()
    if not committee_name:
        await update.effective_message.reply_text("استخدم: /setname اسم_الكوميتي\nمثال: /setname Python")
        return
    if set_group_committee(update.effective_chat.id, committee_name):
        await update.effective_message.reply_text(f"✅ الجروب اتربط بكوميتي: {committee_name}")
    else:
        await update.effective_message.reply_text("الجروب ده مش متسجل. نفّذ /setup الأول.")


async def lock_cmd(update, context):
    if not await group_admin_or_creator(update, context):
        return
    try:
        await lock_group(context.bot, update.effective_chat.id)
        await update.effective_message.reply_text("🔒 تم قفل الجروب.")
    except Exception:
        log.exception("Manual lock failed")
        await update.effective_message.reply_text("فشل القفل. تأكد إن البوت Admin ومعاه Restrict Members.")


async def unlock_cmd(update, context):
    if not await group_admin_or_creator(update, context):
        return
    try:
        await unlock_group(context.bot, update.effective_chat.id)
        await update.effective_message.reply_text("🔓 تم فتح الجروب.")
    except Exception:
        log.exception("Manual unlock failed")
        await update.effective_message.reply_text("فشل الفتح. راجع صلاحيات البوت.")


async def help_cmd(update, context):
    await update.effective_message.reply_text(
        "🤖 El Nazer Bot | IEEE Al-Azhar\n"
        "/setup اسم_الكوميتي — تسجيل الجروب وتفعيل الجدول (اسم الكوميتي اختياري)\n"
        "/setname اسم_الكوميتي — تحديد أو تغيير كوميتي الجروب\n"
        "/lock — قفل الآن\n/unlock — فتح الآن\n"
        "/top — ليدربورد نقاط اللجنة\n/help — المساعدة\n"
        "الأوامر الإدارية متاحة لأدمن الجروب والـ Owner (Creator)."
    )



# ---------- Broadcast to groups: owner private chat ----------

BROADCAST_TARGET, BROADCAST_CONTENT, BROADCAST_CONFIRM = range(3)
CONFIRM_WORDS = {"نعم", "ايوه", "أيوه", "اه", "أه", "تمام", "أكيد", "اكيد", "yes", "y", "ok"}
CANCEL_WORDS = {"إلغاء", "الغاء", "cancel"}
ALL_WORDS = {"الكل", "كل", "all", "الكل الجروبات", "كل الجروبات"}
BROADCAST_DELAY_SECONDS = 0.4


def _clear_broadcast(user_data):
    user_data.pop("broadcast_targets", None)
    user_data.pop("broadcast_content", None)


async def broadcast_start(update, context):
    if not await owner_private_only(update):
        return ConversationHandler.END
    committees = list_committee_names()
    total = len(get_groups())
    if total == 0:
        await update.effective_message.reply_text("مفيش جروبات متسجلة لسه. سجّل جروب بـ /setup الأول.")
        return ConversationHandler.END
    lines = ["📢 البرودكاست يروح لمين؟", "", "• ابعت: الكل — لكل الجروبات"]
    if committees:
        lines.append("• أو اسم كوميتي واحدة، أو أكتر من كوميتي مفصولين بفاصلة:")
        lines.append("  " + "، ".join(committees))
    lines.append("")
    lines.append("ابعت /cancel أو «إلغاء» في أي وقت للإلغاء.")
    await update.effective_message.reply_text("\n".join(lines))
    return BROADCAST_TARGET


async def broadcast_target(update, context):
    text = (update.effective_message.text or "").strip()
    if text.casefold() in CANCEL_WORDS:
        return await broadcast_cancel(update, context)

    detailed = get_groups_detailed()
    if text.casefold() in ALL_WORDS:
        targets = detailed
    else:
        wanted = [part.strip() for part in text.replace("،", ",").split(",") if part.strip()]
        known = {name.casefold(): name for name in list_committee_names()}
        unknown = [name for name in wanted if name.casefold() not in known]
        if unknown:
            committees = list_committee_names()
            await update.effective_message.reply_text(
                "مش لاقي الكوميتي دي: " + "، ".join(unknown) +
                "\nالكوميتيز المتاحة: " + ("، ".join(committees) if committees else "لسه مفيش — استخدم /setname في الجروبات") +
                "\nحاول تاني أو ابعت: الكل"
            )
            return BROADCAST_TARGET
        wanted_cf = {name.casefold() for name in wanted}
        targets = [row for row in detailed if (row[2] or "").casefold() in wanted_cf]

    if not targets:
        await update.effective_message.reply_text("مفيش جروبات مطابقة للاختيار ده. حاول تاني.")
        return BROADCAST_TARGET

    context.user_data["broadcast_targets"] = targets
    names = "، ".join(title or str(chat_id) for chat_id, title, _ in targets)
    await update.effective_message.reply_text(
        f"🎯 المستهدف: {len(targets)} جروب ({names})\n\n"
        "ابعت الرسالة دلوقتي: نص أو صورة أو فيديو أو صوت أو Voice."
    )
    return BROADCAST_CONTENT


async def broadcast_content(update, context):
    message = update.effective_message
    if message.text and message.text.strip().casefold() in CANCEL_WORDS:
        return await broadcast_cancel(update, context)
    media_type, file_id, text = None, None, None
    if message.text:
        media_type, text = "text", message.text
    elif message.photo:
        media_type, file_id = "photo", message.photo[-1].file_id
    elif message.video:
        media_type, file_id = "video", message.video.file_id
    elif message.audio:
        media_type, file_id = "audio", message.audio.file_id
    elif message.voice:
        media_type, file_id = "voice", message.voice.file_id

    if not media_type:
        await message.reply_text("النوع ده مش مدعوم. ابعت نص أو صورة أو فيديو أو Audio أو Voice.")
        return BROADCAST_CONTENT

    context.user_data["broadcast_content"] = (media_type, file_id, text if text is not None else message.caption)
    targets = context.user_data.get("broadcast_targets", [])
    names = "، ".join(title or str(chat_id) for chat_id, title, _ in targets)

    await message.reply_text("👀 دي معاينة الرسالة اللي هتتبعت:")
    await send_reply(
        context.bot, message.chat_id,
        context.user_data["broadcast_content"][0],
        context.user_data["broadcast_content"][1],
        context.user_data["broadcast_content"][2]
    )
    await message.reply_text(
        f"هتتبعت لـ {len(targets)} جروب: {names}\n\n"
        "ابعت «نعم» للتأكيد أو «إلغاء» للإلغاء."
    )
    return BROADCAST_CONFIRM


async def broadcast_confirm(update, context):
    text = (update.effective_message.text or "").strip().casefold()
    if text in CANCEL_WORDS:
        return await broadcast_cancel(update, context)
    if text not in CONFIRM_WORDS:
        await update.effective_message.reply_text("ابعت «نعم» للتأكيد أو «إلغاء» للإلغاء.")
        return BROADCAST_CONFIRM

    targets = context.user_data.get("broadcast_targets", [])
    media_type, file_id, caption = context.user_data.get("broadcast_content", (None, None, None))
    sent, failed = [], []
    for chat_id, title, _ in targets:
        try:
            await send_reply(context.bot, chat_id, media_type, file_id, caption)
            sent.append(title or str(chat_id))
        except Exception as exc:
            log.exception("Broadcast to %s failed", chat_id)
            failed.append((title or str(chat_id), type(exc).__name__))
        await asyncio.sleep(BROADCAST_DELAY_SECONDS)

    lines = [f"📢 البرودكاست خلص: اتبعت لـ {len(sent)} من {len(targets)} جروب."]
    for title, error in failed:
        lines.append(f"❌ {title} — {error}")
    _clear_broadcast(context.user_data)
    await update.effective_message.reply_text("\n".join(lines))
    return ConversationHandler.END


async def broadcast_cancel(update, context):
    _clear_broadcast(context.user_data)
    await update.effective_message.reply_text("اتلغى البرودكاست.")
    return ConversationHandler.END


# ---------- Send saved media/text into any group ----------

async def send_reply(bot, chat_id, media_type, file_id, caption):
    if media_type == "text":
        await bot.send_message(chat_id=chat_id, text=caption or "")
    elif media_type == "photo":
        await bot.send_photo(chat_id=chat_id, photo=file_id, caption=caption)
    elif media_type == "video":
        await bot.send_video(chat_id=chat_id, video=file_id, caption=caption)
    elif media_type == "audio":
        await bot.send_audio(chat_id=chat_id, audio=file_id, caption=caption)
    elif media_type == "voice":
        await bot.send_voice(chat_id=chat_id, voice=file_id, caption=caption)


async def auto_reply(update, context):
    message, chat, user = update.effective_message, update.effective_chat, update.effective_user
    if not message or not message.text or not chat or chat.type not in ("group", "supergroup"):
        return
    if message.text.startswith("/") or (user and user.is_bot):
        return

    text_lower = message.text.casefold()
    for keyword, media_type, file_id, caption, enabled in list_global_replies():
        if enabled and keyword.casefold() in text_lower:
            try:
                await send_reply(context.bot, chat.id, media_type, file_id, caption)
            except Exception:
                log.exception("Could not send global reply for keyword %s", keyword)
            return


async def post_init(app):
    init_db()
    app.job_queue.run_repeating(reconcile_job, interval=RECONCILE_SECONDS, first=5, name="reconcile")
    app.job_queue.run_repeating(reminder_job, interval=REMINDER_CHECK_SECONDS, first=15, name="reminders")
    app.job_queue.run_daily(
        weekly_report_job,
        time=weekly_report_time().replace(tzinfo=TZ),
        days=(weekly_report_day(),),
        name="weekly_report",
    )
    app.job_queue.run_daily(
        weekly_leaderboard_job,
        time=leaderboard_time().replace(tzinfo=TZ),
        days=(leaderboard_day(),),
        name="weekly_leaderboard",
    )
    log.info("El Nazer Bot started. Scheduled groups: %s", len(get_groups()))



class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path in ("/", "/health"):
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"Alive")
        else:
            self.send_error(404)

    def log_message(self, format, *args):
        pass


def start_health_server():
    port = int(os.environ.get("PORT", "10000"))
    server = ThreadingHTTPServer(("0.0.0.0", port), HealthHandler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    log.info("Health server listening on port %s", port)


def main():
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN is missing in .env")
    if not OWNER_IDS:
        raise RuntimeError("Set OWNER_IDS in .env before starting.")

    start_health_server()

    app = Application.builder().token(BOT_TOKEN).post_init(post_init).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("status", status_cmd, filters=filters.ChatType.PRIVATE))
    private = filters.ChatType.PRIVATE

    # Registered before the private media handler so media inside a
    # broadcast conversation goes to the conversation, not to reply uploads.
    broadcast_conversation = ConversationHandler(
        entry_points=[CommandHandler("broadcast", broadcast_start, filters=private)],
        states={
            BROADCAST_TARGET: [
                MessageHandler(private & filters.TEXT & ~filters.COMMAND, broadcast_target)
            ],
            BROADCAST_CONTENT: [
                MessageHandler(
                    private & (filters.TEXT | filters.PHOTO | filters.VIDEO | filters.AUDIO | filters.VOICE)
                    & ~filters.COMMAND,
                    broadcast_content
                )
            ],
            BROADCAST_CONFIRM: [
                MessageHandler(private & filters.TEXT & ~filters.COMMAND, broadcast_confirm)
            ],
        },
        fallbacks=[CommandHandler("cancel", broadcast_cancel)],
    )
    app.add_handler(broadcast_conversation)

    for command, handler in [
        ("addreply", addreply), ("delreply", delreply), ("editreply", editreply),
        ("replies", replies), ("enable", enable), ("disable", disable),
        ("addevent", addevent), ("events", events_cmd), ("delevent", delevent),
        ("report", report_cmd)
    ]:
        app.add_handler(CommandHandler(command, handler, filters=private))

    # /top and /givepoints work in groups too, so they are registered without a chat filter.
    for command, handler in [("top", top_cmd), ("leaderboard", top_cmd),
                             ("givepoints", givepoints)]:
        app.add_handler(CommandHandler(command, handler))
    app.add_handler(CommandHandler("resetpoints", resetpoints, filters=private))
    app.add_handler(CommandHandler("groups", groups_cmd, filters=private))
    app.add_handler(CommandHandler("forget", forget_cmd, filters=private))
    # Only the bot owner may add the bot to a group; anyone else gets an immediate exit.
    app.add_handler(MessageHandler(filters.StatusUpdate.NEW_CHAT_MEMBERS, guard_added))

    media_filter = filters.PHOTO | filters.VIDEO | filters.AUDIO | filters.VOICE
    app.add_handler(MessageHandler(private & media_filter, media_reply_upload))

    groups = filters.ChatType.GROUPS
    app.add_handler(CommandHandler("setup", setup, filters=groups))
    app.add_handler(CommandHandler("setname", setname, filters=groups))
    app.add_handler(CommandHandler("lock", lock_cmd, filters=groups))
    app.add_handler(CommandHandler("unlock", unlock_cmd, filters=groups))
    app.add_handler(CommandHandler("help", help_cmd))
    # Counts every group message for the weekly activity report; group -1 so it
    # runs alongside the reply handlers and never swallows a message.
    app.add_handler(
        MessageHandler(filters.ChatType.GROUPS & ~filters.StatusUpdate.ALL & ~filters.COMMAND, track_activity),
        group=-1,
    )
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, auto_reply))
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()

