import asyncio
import html
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Optional

from aiohttp import web
from aiogram import Bot, Dispatcher, F, types
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import CommandStart
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.webhook.aiohttp_server import SimpleRequestHandler, setup_application
from supabase import Client, create_client

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger("MoviluxBot")

# ================= MUHIT O'ZGARUVCHILARI =================
BOT_TOKEN = os.environ["BOT_TOKEN"].strip()
ADMIN_ID = int(os.environ["ADMIN_ID"].strip())
BAZA_KANAL_ID = int(os.environ["BAZA_KANAL_ID"].strip())
SUPABASE_URL = os.environ["SUPABASE_URL"].strip()
SUPABASE_SERVICE_ROLE_KEY = os.environ["SUPABASE_SERVICE_ROLE_KEY"].strip()
WEBHOOK_SECRET = os.environ["WEBHOOK_SECRET"].strip()
PAYMENT_CARD = os.environ.get("PAYMENT_CARD", "Admin bilan bog'laning").strip()

RENDER_EXTERNAL_URL = os.environ.get("RENDER_EXTERNAL_URL", "").rstrip("/")
PORT = int(os.environ.get("PORT", "10000"))
WEBHOOK_PATH = "/webhook"
UZ_TZ = timezone(timedelta(hours=5))
EPISODES_PER_PAGE = 20
# =========================================================

supabase: Client = create_client(SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY)
bot = Bot(
    token=BOT_TOKEN,
    default=DefaultBotProperties(parse_mode=ParseMode.HTML),
)
dp = Dispatcher()


def esc(text: Optional[str]) -> str:
    return html.escape(str(text or ""))


def format_uz_time(dt: Optional[datetime]) -> str:
    if not dt:
        return "—"
    return dt.astimezone(UZ_TZ).strftime("%d.%m.%Y %H:%M") + " (Toshkent)"


def parse_iso_dt(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


async def safe_send_message(chat_id: int, text: str, reply_markup: Optional[InlineKeyboardMarkup] = None) -> bool:
    try:
        await bot.send_message(chat_id=chat_id, text=text, reply_markup=reply_markup)
        return True
    except TelegramAPIError as exc:
        logger.warning("Xabar yuborilmadi (chat_id=%s): %s", chat_id, exc)
        return False


def parse_channel_post(message: types.Message) -> tuple[str, str, Optional[int]]:
    raw_caption = (message.caption or "").strip()
    if raw_caption:
        first_line = raw_caption.splitlines()[0].strip()
    elif message.video and message.video.file_name:
        first_line = os.path.splitext(message.video.file_name)[0]
    elif message.document and message.document.file_name:
        first_line = os.path.splitext(message.document.file_name)[0]
    elif message.audio and message.audio.title:
        first_line = message.audio.title
    else:
        first_line = f"Material #{message.message_id}"

    full_text = f"{raw_caption} {first_line}"
    match = re.search(r"#(?:serial|series)_(\d+)", full_text, flags=re.IGNORECASE)
    target_series_code = int(match.group(1)) if match else None

    is_series = bool(target_series_code) or bool(re.search(r"#(?:serial|series)\b", full_text, flags=re.IGNORECASE))
    content_type = "series" if is_series else "movie"

    # Sarlavhadan #serial / #series teglarini tozalash
    clean_title = re.sub(r"#(?:serial|series)(?:_\d+)?", "", first_line, flags=re.IGNORECASE).strip()
    clean_title = re.sub(r"\s{2,}", " ", clean_title)[:120] or f"Material #{message.message_id}"

    return clean_title, content_type, target_series_code


def build_episodes_keyboard(movie_id: str, episodes: list[dict], page: int = 0) -> InlineKeyboardMarkup:
    total = len(episodes)
    total_pages = max(1, (total + EPISODES_PER_PAGE - 1) // EPISODES_PER_PAGE)
    page = max(0, min(page, total_pages - 1))

    start = page * EPISODES_PER_PAGE
    chunk = episodes[start : start + EPISODES_PER_PAGE]

    buttons = [
        InlineKeyboardButton(
            text=f"{ep['episode_number']}-qism",
            callback_data=f"ep:{movie_id}:{ep['episode_number']}",
        )
        for ep in chunk
    ]
    rows = [buttons[i : i + 4] for i in range(0, len(buttons), 4)]

    if total_pages > 1:
        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton(text="⬅️ Oldingi", callback_data=f"ep_pg:{movie_id}:{page - 1}"))
        nav.append(InlineKeyboardButton(text=f"{page + 1}/{total_pages}", callback_data="noop"))
        if page < total_pages - 1:
            nav.append(InlineKeyboardButton(text="Keyingi ➡️", callback_data=f"ep_pg:{movie_id}:{page + 1}"))
        rows.append(nav)

    return InlineKeyboardMarkup(inline_keyboard=rows)


def payment_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="💳 To‘lov chekini yuborish (10 000 so‘m)", callback_data="pay:info")]
        ]
    )


# ================= ASINXRON DB FUNKSIYALARI =================
async def db_get_or_create_user(tg_id: int, full_name: str, username: Optional[str]) -> tuple[dict, bool]:
    def _query():
        res = supabase.table("users").select("*").eq("telegram_id", tg_id).limit(1).execute()
        if res.data:
            return res.data[0], False

        now = datetime.now(timezone.utc)
        trial_end = now + timedelta(days=5)
        payload = {
            "telegram_id": tg_id,
            "full_name": full_name,
            "username": username,
            "created_at": now.isoformat(),
            "trial_expires_at": trial_end.isoformat(),
            "subscription_status": "trial",
            "payment_amount": 0,
            "subscription_expires_at": None,
        }
        ins = supabase.table("users").upsert(payload, on_conflict="telegram_id").execute()
        return ins.data[0], True

    return await asyncio.to_thread(_query)


async def check_and_sync_user_access(tg_id: int) -> tuple[bool, Optional[dict]]:
    def _query():
        res = supabase.table("users").select("*").eq("telegram_id", tg_id).limit(1).execute()
        return res.data[0] if res.data else None

    user = await asyncio.to_thread(_query)
    if not user:
        return False, None

    now = datetime.now(timezone.utc)
    trial_exp = parse_iso_dt(user.get("trial_expires_at"))
    sub_exp = parse_iso_dt(user.get("subscription_expires_at"))
    status = user.get("subscription_status", "trial")

    if sub_exp and sub_exp >= now:
        if status != "active":
            await asyncio.to_thread(
                lambda: supabase.table("users").update({"subscription_status": "active"}).eq("id", user["id"]).execute()
            )
            user["subscription_status"] = "active"
        return True, user

    if trial_exp and trial_exp >= now:
        return True, user

    if status != "expired":
        await asyncio.to_thread(
            lambda: supabase.table("users").update({"subscription_status": "expired"}).eq("id", user["id"]).execute()
        )
        user["subscription_status"] = "expired"

    return False, user


# ================= A. /START BUYRUQ (FAQAT SHAXSIY CHAT) =================
@dp.message(CommandStart(), F.chat.type == "private")
async def cmd_start(message: types.Message) -> None:
    if not message.from_user:
        return

    tg_id = message.from_user.id
    full_name = message.from_user.full_name or "Foydalanuvchi"
    username = message.from_user.username

    user, is_new = await db_get_or_create_user(tg_id, full_name, username)

    if is_new:
        trial_dt = parse_iso_dt(user.get("trial_expires_at"))
        await message.answer(
            f"🎬 <b>Movilux Premium botiga xush kelibsiz, {esc(full_name)}!</b>\n\n"
            f"🎁 Sizga avtomatik ravishda <b>5 kunlik bepul sinov</b> muddati berildi.\n"
            f"⏳ Sinov muddati tugashi: <b>{format_uz_time(trial_dt)}</b>\n\n"
            f"🔢 Kino yoki serial kodini yuboring (masalan: <code>1</code>):",
        )
        return

    has_access, synced_user = await check_and_sync_user_access(tg_id)
    if not has_access and tg_id != ADMIN_ID:
        await message.answer(
            f"🎬 <b>Movilux Premium botiga qaytganingizdan xursandmiz, {esc(full_name)}!</b>\n\n"
            "⏳ <b>Bepul sinov yoki oylik obuna muddatingiz tugagan.</b>\n"
            "💳 Oylik obuna narxi: <b>10 000 so‘m / 30 kun</b>",
            reply_markup=payment_keyboard(),
        )
        return

    status_label = (
        "Faol (Pullik obuna)"
        if synced_user and synced_user.get("subscription_status") == "active"
        else "Bepul sinov davri"
    )
    await message.answer(
        f"🎬 <b>Movilux Premium botiga qaytganingizdan xursandmiz, {esc(full_name)}!</b>\n\n"
        f"📊 Obuna holatingiz: <b>{status_label}</b>\n"
        f"🔢 Kino yoki serial kodini yuboring:",
    )


# ================= B. KANALGA KINO/SERIAL TASHLANGANDA =================
@dp.channel_post(F.chat.id == BAZA_KANAL_ID)
async def channel_media_handler(message: types.Message) -> None:
    if not any([message.video, message.document, message.animation, message.audio]):
        return

    title, content_type, target_series_code = parse_channel_post(message)

    try:
        # 1. Mavjud serialga qism biriktirish (#serial_5)
        if target_series_code is not None:
            def _attach():
                res = supabase.rpc(
                    "attach_episode_atomic",
                    {
                        "p_series_code": target_series_code,
                        "p_telegram_message_id": message.message_id,
                    },
                ).execute()
                return res.data[0] if res.data else None

            att = await asyncio.to_thread(_attach)
            if not att or att["status"] == "duplicate":
                return

            if att["status"] == "not_found":
                await safe_send_message(
                    ADMIN_ID,
                    f"⚠️ <b>Xatolik:</b> <code>{target_series_code}</code> kodli serial bazada topilmadi "
                    f"(Xabar ID: <code>{message.message_id}</code>). Yangi kino yaratilmadi.",
                )
                return

            if att["status"] == "not_series":
                await safe_send_message(
                    ADMIN_ID,
                    f"⚠️ <b>Xatolik:</b> <code>{target_series_code}</code> kodi (<b>{esc(att['series_title'])}</b>) "
                    f"serial emas, oddiy kino sifatida saqlangan. Unga qism biriktirib bo‘lmaydi.",
                )
                return

            await safe_send_message(
                ADMIN_ID,
                f"✅ <b>Serialga yangi qism biriktirildi!</b>\n\n"
                f"🎬 Serial: <b>{esc(att['series_title'])}</b> (Kod: <code>{target_series_code}</code>)\n"
                f"🎞 Qo‘shilgan qism: <b>{att['episode_num']}-qism</b>",
            )
            return

        # 2. Yangi kino yoki serial 1-qismini atomar saqlash
        def _insert_movie():
            res = supabase.rpc(
                "add_movie_atomic",
                {
                    "p_telegram_message_id": message.message_id,
                    "p_title": title,
                    "p_content_type": content_type,
                },
            ).execute()
            return res.data[0] if res.data else None

        created = await asyncio.to_thread(_insert_movie)
        if not created or created["is_duplicate"]:
            return

        code = created["movie_code"]
        type_info = (
            f"Serial (1-qism saqlandi. Keyingi qismlar izohiga <code>#serial_{code}</code> yozing)"
            if content_type == "series"
            else "Kino"
        )
        await safe_send_message(
            ADMIN_ID,
            f"✅ <b>Yangi material Supabase bazasiga saqlandi!</b>\n\n"
            f"🎬 Nomi: <b>{esc(title)}</b>\n"
            f"📁 Turi: {type_info}\n"
            f"🔢 Kino kodi: <code>{code}</code>",
        )
    except Exception as exc:
        logger.exception("Kanal postini saqlashda xatolik: %s", exc)
        await safe_send_message(
            ADMIN_ID,
            f"⚠️ Bazaga saqlashda xatolik (Xabar ID: {message.message_id}):\n<code>{esc(str(exc))}</code>",
        )


# ================= C. HOLATSIZ (STATELESS) TO'LOV TIZIMI =================
@dp.callback_query(F.data == "pay:info")
async def callback_payment_info(callback: types.CallbackQuery) -> None:
    await callback.answer()
    if callback.message:
        await callback.message.answer(
            "💳 <b>Oylik obuna uchun to‘lov (10 000 so‘m / 30 kun)</b>\n\n"
            f"📌 Karta raqami: <code>{esc(PAYMENT_CARD)}</code>\n\n"
            "To‘lovni amalga oshirgach, <b>to‘lov cheki (rasm yoki PDF)</b>ni to‘g‘ridan-to‘g‘ri shu chatga yuboring:",
        )


@dp.message(F.chat.type == "private", F.photo | F.document)
async def handle_stateless_receipt(message: types.Message) -> None:
    if not message.from_user or message.from_user.id == ADMIN_ID:
        return

    tg_id = message.from_user.id
    full_name = message.from_user.full_name or "Foydalanuvchi"
    user, _ = await db_get_or_create_user(tg_id, full_name, message.from_user.username)

    try:
        def _create_payment():
            # Bir foydalanuvchida allaqachon pending chek bo'lsa, qayta yaratmaslik
            pending = (
                supabase.table("payments")
                .select("id")
                .eq("user_id", user["id"])
                .eq("status", "pending")
                .limit(1)
                .execute()
            )
            if pending.data:
                return pending.data[0]["id"], True

            ins = (
                supabase.table("payments")
                .insert({"user_id": user["id"], "amount": 10000, "status": "pending"})
                .execute()
            )
            return ins.data[0]["id"], False

        payment_id, already_pending = await asyncio.to_thread(_create_payment)
        if already_pending:
            await message.answer("⏳ Sizning avval yuborgan chekingiz hali ko‘rib chiqilmoqda. Iltimos, kuting.")
            return

        admin_kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="✅ Tasdiqlash (30 kun)", callback_data=f"pay_ok:{payment_id}"),
                    InlineKeyboardButton(text="❌ Rad etish", callback_data=f"pay_no:{payment_id}"),
                ]
            ]
        )

        await bot.forward_message(chat_id=ADMIN_ID, from_chat_id=message.chat.id, message_id=message.message_id)
        await safe_send_message(
            ADMIN_ID,
            f"💰 <b>Yangi to‘lov cheki keldi!</b>\n\n"
            f"👤 Foydalanuvchi: <b>{esc(full_name)}</b>\n"
            f"🆔 Telegram ID: <code>{tg_id}</code>\n"
            f"💵 Summa: <b>10 000 so‘m</b>",
            reply_markup=admin_kb,
        )
        await message.answer("✅ To‘lov chekingiz adminga yuborildi. Tasdiqlangach obunangiz avtomatik faollashadi.")
    except Exception as exc:
        logger.exception("Chekni qayta ishlashda xatolik: %s", exc)
        await message.answer("⚠️ Chekni yuborishda xatolik yuz berdi. Birozdan so‘ng qayta urinib ko‘ring.")


@dp.callback_query(F.data.startswith(("pay_ok:", "pay_no:")))
async def callback_admin_payment_decision(callback: types.CallbackQuery) -> None:
    if not callback.from_user or callback.from_user.id != ADMIN_ID or not callback.message:
        await callback.answer("Ruxsat yo‘q.", show_alert=True)
        return

    action, payment_id = callback.data.split(":", 1)

    try:
        if action == "pay_ok":
            def _approve():
                res = supabase.rpc("approve_payment_atomic", {"p_payment_id": payment_id}).execute()
                return res.data[0] if res.data else None

            res = await asyncio.to_thread(_approve)
            if not res or res["status"] == "not_found":
                await callback.answer("To‘lov topilmadi.", show_alert=True)
                return

            if res["status"] == "already_processed":
                await callback.answer("Bu to‘lov allaqachon ko‘rib chiqilgan!", show_alert=True)
                return

            exp_dt = parse_iso_dt(res.get("new_expiry"))
            await callback.message.edit_text(
                f"{callback.message.html_text}\n\n✅ <b>TASDIQLANDI ({format_uz_time(exp_dt)} gacha)</b>",
            )
            await safe_send_message(
                res["user_telegram_id"],
                "🎉 <b>To‘lovingiz tasdiqlandi!</b>\n\n"
                f"✅ Sizga <b>30 kunlik</b> Movilux Premium obunasi faollashtirildi.\n"
                f"⏳ Amal qilish muddati: <b>{format_uz_time(exp_dt)}</b>\n\n"
                "Endi istalgan kino yoki serial kodini yuborishingiz mumkin!",
            )
        else:
            def _reject():
                pay = supabase.table("payments").select("status, user_id").eq("id", payment_id).limit(1).execute()
                if not pay.data or pay.data[0]["status"] != "pending":
                    return None
                supabase.table("payments").update({"status": "rejected"}).eq("id", payment_id).execute()
                u = supabase.table("users").select("telegram_id").eq("id", pay.data[0]["user_id"]).limit(1).execute()
                return u.data[0]["telegram_id"] if u.data else None

            user_tg_id = await asyncio.to_thread(_reject)
            if not user_tg_id:
                await callback.answer("Bu to‘lov allaqachon ko‘rib chiqilgan!", show_alert=True)
                return

            await callback.message.edit_text(f"{callback.message.html_text}\n\n❌ <b>RAD ETILDI</b>")
            await safe_send_message(
                user_tg_id,
                "❌ Kechirasiz, yuborilgan to‘lov cheki tasdiqlanmadi. Ma’lumotlarni tekshirib qayta yuboring.",
            )

        await callback.answer()
    except Exception as exc:
        logger.exception("To'lov qarorida xatolik: %s", exc)
        await callback.answer("Xatolik yuz berdi, loglarni tekshiring.", show_alert=True)


# ================= D. SERIAL QISMLARI VA SAHIFALASH =================
@dp.callback_query(F.data == "noop")
async def callback_noop(callback: types.CallbackQuery) -> None:
    await callback.answer()


@dp.callback_query(F.data.startswith("ep_pg:"))
async def callback_episode_page(callback: types.CallbackQuery) -> None:
    if not callback.message:
        return
    _, movie_id, page_str = callback.data.split(":")
    page = int(page_str)

    def _get_eps():
        res = (
            supabase.table("series_episodes")
            .select("episode_number, telegram_message_id")
            .eq("movie_id", movie_id)
            .order("episode_number")
            .execute()
        )
        return res.data or []

    episodes = await asyncio.to_thread(_get_eps)
    if episodes:
        await callback.message.edit_reply_markup(reply_markup=build_episodes_keyboard(movie_id, episodes, page))
    await callback.answer()


@dp.callback_query(F.data.startswith("ep:"))
async def callback_send_episode(callback: types.CallbackQuery) -> None:
    if not callback.from_user:
        return

    tg_id = callback.from_user.id
    if tg_id != ADMIN_ID:
        has_access, _ = await check_and_sync_user_access(tg_id)
        if not has_access:
            await callback.answer("⏳ Obuna muddatingiz tugagan!", show_alert=True)
            return

    _, movie_id, ep_num_str = callback.data.split(":")
    ep_num = int(ep_num_str)

    def _get_ep():
        res = (
            supabase.table("series_episodes")
            .select("telegram_message_id")
            .eq("movie_id", movie_id)
            .eq("episode_number", ep_num)
 