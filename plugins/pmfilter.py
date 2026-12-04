import asyncio
import logging
import math
import random
import re
from datetime import datetime

import pytz
from pyrogram import Client, filters, enums
from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton, CallbackQuery
from pyrogram.errors import MessageNotModified

from info import *
from Script import script
from database.config_db import mdb
from database.ia_filterdb import get_search_results, get_file_details
from database.users_chats_db import db
from utils import (
    get_settings, save_group_settings, get_size, clean_filename,
    get_cap, clean_search_text, temp, is_check_admin, get_time,
    group_setting_buttons
)

logger = logging.getLogger(__name__)
logger.setLevel(logging.ERROR)

TIMEZONE = "Asia/Kolkata"
FRESH = {}
BUTTONS = {}
SEARCH_CACHE = {}


def _search_key(chat_id, user_id, query):
    # Keep callback_data short and avoid putting the full query in Telegram buttons.
    import hashlib
    raw = f"{chat_id}:{user_id}:{query}".encode("utf-8")
    return hashlib.sha1(raw).hexdigest()[:12]


def _page_size(settings):
    try:
        return 10 if settings.get("max_btn") or ULTRA_FAST_MODE else max(1, int(MAX_B_TN))
    except Exception:
        return 10


def _result_keyboard(files, key, user_id, offset, next_offset, total, settings):
    rows = []
    if settings.get("button", True):
        for item in files:
            name = clean_filename(item.file_name)
            rows.append([InlineKeyboardButton(
                f"📁 {get_size(item.file_size)} • {name}"[:60],
                callback_data=f"file#{item.file_id}"
            )])
    rows.insert(0, [
        InlineKeyboardButton("Quality", callback_data=f"qualities#{key}"),
        InlineKeyboardButton("Language", callback_data=f"languages#{key}"),
        InlineKeyboardButton("Season", callback_data=f"seasons#{key}")
    ])
    rows.insert(0, [
        InlineKeyboardButton("Send All", callback_data=f"sendfiles#{key}")
    ])

    size = _page_size(settings)
    current_page = offset // size + 1
    total_pages = max(1, math.ceil(total / size))
    nav = []
    if offset > 0:
        nav.append(InlineKeyboardButton(
            "‹ Back", callback_data=f"next_{user_id}_{key}_{max(0, offset-size)}"
        ))
    nav.append(InlineKeyboardButton(
        f"{current_page}/{total_pages}", callback_data="pages"
    ))
    if next_offset not in (None, "", 0):
        nav.append(InlineKeyboardButton(
            "Next ›", callback_data=f"next_{user_id}_{key}_{next_offset}"
        ))
    if nav:
        rows.append(nav)
    return InlineKeyboardMarkup(rows)


async def _show_results(client, message, query_text, search_tuple=None):
    chat_id = message.chat.id
    user_id = message.from_user.id if message.from_user else 0
    settings = await get_settings(chat_id)
    size = _page_size(settings)

    if search_tuple:
        files, next_offset, total = search_tuple
    else:
        files, next_offset, total = await get_search_results(
            chat_id=chat_id, query=query_text, max_results=size,
            offset=0, filter=True
        )

    if not files:
        if NO_RESULTS_MSG:
            try:
                await message.reply_text(
                    "❌ कोई matching file नहीं मिली। नाम या spelling बदलकर फिर search करें।"
                )
            except Exception:
                logger.exception("Could not send no-results message")
        return

    key = _search_key(chat_id, user_id, query_text)
    FRESH[key] = query_text
    BUTTONS[key] = query_text
    SEARCH_CACHE[key] = {
        "chat_id": chat_id, "user_id": user_id, "query": query_text,
        "files": files
    }
    temp.GETALL[key] = files
    temp.SHORT[user_id] = chat_id

    title = clean_search_text(query_text)
    caption = (
        f"🔎 <b>Search:</b> <code>{title}</code>\n"
        f"📂 <b>Files found:</b> {total}\n"
        f"👇 <b>अपनी file चुनें:</b>"
    )
    markup = _result_keyboard(files, key, user_id, 0, next_offset, total, settings)
    await message.reply_text(
        caption, reply_markup=markup,
        disable_web_page_preview=True, parse_mode=enums.ParseMode.HTML
    )


async def auto_filter(client, message, spoll=False):
    """Search across all configured MEDIA_MODELS through ia_filterdb."""
    try:
        if spoll and isinstance(spoll, tuple):
            query_text, files, next_offset, total = spoll
            await _show_results(client, message, query_text, (files, next_offset, total))
            return

        query_text = (message.text or "").strip()
        if not query_text:
            return
        # Do not search links, commands, or very short fragments.
        if query_text.startswith("/") or re.search(r"https?://|www\.|t\.me/", query_text, re.I):
            return
        await _show_results(client, message, query_text)
    except Exception:
        logger.exception("auto_filter failed")
        try:
            await message.reply_text("Search में समस्या आई। थोड़ी देर बाद दोबारा कोशिश करें।")
        except Exception:
            logger.exception("Unable to report search error")


@Client.on_message(filters.group & filters.text & filters.incoming)
async def give_filter(client, message):
    if not message.from_user or not message.text:
        return
    try:
        await mdb.update_top_messages(message.from_user.id, message.text)
    except Exception:
        logger.exception("Could not update top-search statistics")

    if message.chat.id == SUPPORT_CHAT_ID:
        try:
            _, _, total = await get_search_results(
                chat_id=message.chat.id, query=message.text.strip(),
                offset=0, filter=True
            )
            if total:
                await message.reply_text(
                    f"यहाँ {total} matching files उपलब्ध हैं। Search करने के लिए Movie Group खोलें।",
                    reply_markup=InlineKeyboardMarkup([[
                        InlineKeyboardButton("🔎 Movie Group", url=GRP_LNK)
                    ]])
                )
        except Exception:
            logger.exception("Support-group search check failed")
        return

    try:
        settings = await get_settings(message.chat.id)
        if not settings.get("auto_ffilter", False):
            return
        if re.search(r"https?://\S+|www\.\S+|t\.me/\S+", message.text, re.I):
            if not await is_check_admin(client, message.chat.id, message.from_user.id):
                await message.delete()
            return
        await auto_filter(client, message)
    except Exception:
        logger.exception("Group auto-filter failed")


@Client.on_message(filters.private & filters.text & filters.incoming & ~filters.regex(r"^/"))
async def pm_text(bot, message):
    if not message.from_user or not message.text:
        return
    content = message.text.strip()
    if content.startswith("#"):
        return
    try:
        try:
            await mdb.update_top_messages(message.from_user.id, content)
        except Exception:
            logger.exception("Could not update private search statistics")

        pm_search = await db.pm_search_status(bot.me.id)
        if pm_search:
            await auto_filter(bot, message)
            return

        await message.reply_text(
            "आप केवल हमारे Movie Group में movie search कर सकते हैं। "
            "नीचे दिए गए बटन से group join करें।",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("📝 Request Here", url=GRP_LNK)
            ]])
        )
    except Exception:
        logger.exception("Private search failed")
        await message.reply_text("Search में समस्या आई। कृपया थोड़ी देर बाद कोशिश करें।")


@Client.on_callback_query(filters.regex(r"^next_"))
async def next_page(client, query):
    try:
        _, request_user, key, offset = query.data.split("_", 3)
        request_user = int(request_user)
        if request_user not in (0, query.from_user.id):
            return await query.answer(
                script.ALRT_TXT.format(query.from_user.first_name), show_alert=True
            )
        data = SEARCH_CACHE.get(key)
        if not data:
            return await query.answer(
                script.OLD_ALRT_TXT.format(query.from_user.first_name), show_alert=True
            )
        chat_id = query.message.chat.id
        settings = await get_settings(chat_id)
        offset = max(0, int(offset))
        size = _page_size(settings)
        files, next_offset, total = await get_search_results(
            chat_id=chat_id, query=data["query"], max_results=size,
            offset=offset, filter=True
        )
        if not files:
            return await query.answer("इस page पर कोई file नहीं मिली।", show_alert=True)
        temp.GETALL[key] = files
        markup = _result_keyboard(
            files, key, request_user, offset, next_offset, total, settings
        )
        caption = (
            f"🔎 <b>Search:</b> <code>{clean_search_text(data['query'])}</code>\n"
            f"📂 <b>Files found:</b> {total}\n👇 <b>अपनी file चुनें:</b>"
        )
        try:
            await query.message.edit_text(
                caption, reply_markup=markup,
                disable_web_page_preview=True, parse_mode=enums.ParseMode.HTML
            )
        except MessageNotModified:
            pass
        await query.answer()
    except Exception:
        logger.exception("Pagination failed")
        await query.answer("Page load नहीं हो पाया।", show_alert=True)


async def _build_caption(file_item, chat_id):
    title = clean_filename(file_item.file_name)
    size = get_size(file_item.file_size)
    f_caption = file_item.caption
    try:
        settings = await get_settings(chat_id)
        template = settings.get('caption', CUSTOM_FILE_CAPTION)
    except Exception:
        template = CUSTOM_FILE_CAPTION
    if template:
        try:
            f_caption = template.format(
                file_name='' if title is None else title,
                file_size='' if size is None else size,
                file_caption='' if f_caption is None else f_caption,
            )
        except Exception as e:
            logger.exception(e)
    if f_caption is None:
        f_caption = f"{title}"
    return f_caption


async def _delete_later(client, chat_id, msg_ids, notice_id=None):
    await asyncio.sleep(DELETE_TIME)
    for mid in msg_ids:
        try:
            await client.delete_messages(chat_id, mid)
        except Exception:
            pass
    if notice_id:
        try:
            await client.edit_message_text(
                chat_id, notice_id,
                "<b>ʏᴏᴜʀ ᴠɪᴅᴇᴏ / ꜰɪʟᴇ ɪꜱ ꜱᴜᴄᴄᴇꜱꜱꜰᴜʟʟʏ ᴅᴇʟᴇᴛᴇᴅ !!</b>",
                parse_mode=enums.ParseMode.HTML,
            )
        except Exception:
            pass


@Client.on_callback_query(filters.regex(r"^file#"))
async def send_single_file(client, query):
    file_id = query.data.split("#", 1)[1]
    try:
        details = await get_file_details(file_id)
        if not details:
            await query.answer("File reference नहीं मिली।", show_alert=True)
            return
        item = details[0]
        caption = await _build_caption(item, query.message.chat.id)
        sent = await client.send_cached_media(
            chat_id=query.from_user.id,
            file_id=item.file_id,
            caption=caption,
            parse_mode=enums.ParseMode.HTML,
        )
        notice = await client.send_message(
            query.from_user.id,
            script.DEL_MSG.format(get_time(DELETE_TIME)),
            parse_mode=enums.ParseMode.HTML,
        )
        await query.answer("File भेज दी गई।")
        asyncio.create_task(
            _delete_later(client, query.from_user.id, [sent.id], notice.id)
        )
    except Exception:
        logger.exception("Single file delivery failed")
        await query.answer("File भेजने में समस्या आई।", show_alert=True)


@Client.on_callback_query(filters.regex(r"^sendfiles#"))
async def send_all_files(client, query):
    key = query.data.split("#", 1)[1]
    data = SEARCH_CACHE.get(key)
    if not data:
        return await query.answer("यह search expire हो गई है। फिर से search करें।", show_alert=True)
    if query.from_user.id != data["user_id"]:
        return await query.answer("यह किसी और की search है।", show_alert=True)
    files = data.get("files") or []
    if not files:
        return await query.answer("कोई file उपलब्ध नहीं है।", show_alert=True)
    await query.answer("Files भेजी जा रही हैं…")
    sent_ids = []
    for item in files:
        try:
            caption = await _build_caption(item, query.message.chat.id)
            m = await client.send_cached_media(
                chat_id=query.from_user.id,
                file_id=item.file_id,
                caption=caption,
                parse_mode=enums.ParseMode.HTML,
            )
            sent_ids.append(m.id)
            await asyncio.sleep(0.15)
        except Exception:
            logger.exception("Bulk file delivery failed for one item")
    notice_id = None
    try:
        notice = await client.send_message(
            query.from_user.id,
            f"इस page से {len(sent_ids)}/{len(files)} files भेजी गईं।\n\n"
            + script.DEL_MSG.format(get_time(DELETE_TIME)),
            parse_mode=enums.ParseMode.HTML,
        )
        notice_id = notice.id
    except Exception:
        pass
    if sent_ids:
        asyncio.create_task(
            _delete_later(client, query.from_user.id, sent_ids, notice_id)
        )


def _get_query(key):
    return FRESH.get(key) or BUTTONS.get(key) or (SEARCH_CACHE.get(key) or {}).get("query")


async def _apply_name_filter(client, query, key, pattern, label):
    base = _get_query(key)
    if not base:
        return await query.answer("Search expire हो गई है।", show_alert=True)
    search_terms = [base, pattern]
    try:
        # Use the shared multi-database search API for consistent paging.
        results, next_offset, total = await get_search_results(
            chat_id=query.message.chat.id,
            query=" ".join(search_terms),
            offset=0, filter=True
        )
        if not results:
            return await query.answer(f"{label} में कोई file नहीं मिली।", show_alert=True)
        settings = await get_settings(query.message.chat.id)
        new_key = _search_key(query.message.chat.id, query.from_user.id, " ".join(search_terms))
        FRESH[new_key] = " ".join(search_terms)
        SEARCH_CACHE[new_key] = {
            "chat_id": query.message.chat.id, "user_id": query.from_user.id,
            "query": " ".join(search_terms), "files": results
        }
        markup = _result_keyboard(results, new_key, query.from_user.id, 0, next_offset, total, settings)
        caption = f"🔎 <b>{label}</b>\n📂 <b>Files found:</b> {total}"
        await query.message.edit_text(
            caption, reply_markup=markup,
            disable_web_page_preview=True, parse_mode=enums.ParseMode.HTML
        )
        await query.answer()
    except Exception:
        logger.exception("Name filter failed")
        await query.answer("Filter apply नहीं हो पाया।", show_alert=True)


@Client.on_callback_query(filters.regex(r"^qualities#"))
async def qualities_cb_handler(client: Client, query: CallbackQuery):
    key = query.data.split("#", 1)[1]
    rows = []
    qualities = list(QUALITIES)
    for index in range(0, len(qualities), 2):
        row = [InlineKeyboardButton(
            qualities[index], callback_data=f"fq#{qualities[index]}#{key}"
        )]
        if index + 1 < len(qualities):
            row.append(InlineKeyboardButton(
                qualities[index + 1], callback_data=f"fq#{qualities[index + 1]}#{key}"
            ))
        rows.append(row)
    rows.append([InlineKeyboardButton("↩ Back", callback_data=f"home#{key}")])
    await query.message.edit_reply_markup(InlineKeyboardMarkup(rows))
    await query.answer()


@Client.on_callback_query(filters.regex(r"^fq#"))
async def filter_qualities_cb_handler(client: Client, query: CallbackQuery):
    _, quality, key = query.data.split("#", 2)
    if quality == "homepage":
        return await _restore_results(client, query, key)
    await _apply_name_filter(client, query, key, quality, f"Quality: {quality}")


@Client.on_callback_query(filters.regex(r"^languages#"))
async def languages_cb_handler(client: Client, query: CallbackQuery):
    key = query.data.split("#", 1)[1]
    rows = []
    for label, code in LANGUAGES.items():
        rows.append([InlineKeyboardButton(label, callback_data=f"fl#{code}#{key}")])
    rows.append([InlineKeyboardButton("↩ Back", callback_data=f"home#{key}")])
    await query.message.edit_reply_markup(InlineKeyboardMarkup(rows))
    await query.answer()


@Client.on_callback_query(filters.regex(r"^fl#"))
async def filter_languages_cb_handler(client: Client, query: CallbackQuery):
    _, language, key = query.data.split("#", 2)
    await _apply_name_filter(client, query, key, language, f"Language: {language}")


@Client.on_callback_query(filters.regex(r"^seasons#"))
async def seasons_cb_handler(client: Client, query: CallbackQuery):
    key = query.data.split("#", 1)[1]
    rows = []
    seasons = list(SEASONS)
    for index in range(0, len(seasons), 3):
        rows.append([
            InlineKeyboardButton(item, callback_data=f"fs#{item}#{key}")
            for item in seasons[index:index + 3]
        ])
    rows.append([InlineKeyboardButton("↩ Back", callback_data=f"home#{key}")])
    await query.message.edit_reply_markup(InlineKeyboardMarkup(rows))
    await query.answer()


@Client.on_callback_query(filters.regex(r"^fs#"))
async def filter_seasons_cb_handler(client: Client, query: CallbackQuery):
    _, season, key = query.data.split("#", 2)
    await _apply_name_filter(client, query, key, season, f"Season: {season}")


async def _restore_results(client, query, key):
    data = SEARCH_CACHE.get(key)
    if not data:
        return await query.answer("Search expire हो गई है।", show_alert=True)
    settings = await get_settings(query.message.chat.id)
    files, next_offset, total = await get_search_results(
        chat_id=query.message.chat.id, query=data["query"],
        max_results=_page_size(settings), offset=0, filter=True
    )
    markup = _result_keyboard(files, key, data["user_id"], 0, next_offset, total, settings)
    await query.message.edit_reply_markup(markup)
    await query.answer()


@Client.on_callback_query(filters.regex(r"^home#"))
async def filter_home(client, query):
    key = query.data.split("#", 1)[1]
    await _restore_results(client, query, key)


@Client.on_callback_query(filters.regex(r"^spol#"))
async def advantage_spoll_choker(client, query):
    try:
        _, movie_id, user_id = query.data.split("#", 2)
        if int(user_id) not in (0, query.from_user.id):
            return await query.answer(
                script.ALRT_TXT.format(query.from_user.first_name), show_alert=True
            )
        from utils import get_poster, get_posterx
        movie = await (get_posterx(movie_id, id=True) if TMDB_ON_SEARCH else get_poster(movie_id, id=True))
        title = (movie or {}).get("title")
        if not title:
            return await query.answer("Movie title नहीं मिला।", show_alert=True)
        await _show_results(client, query.message, title)
    except Exception:
        logger.exception("Spelling suggestion callback failed")
        await query.answer("Search suggestion open नहीं हो पाई।", show_alert=True)


# ============================================================
# GROUP SETTINGS CALLBACKS (restored: settings menu + Verify toggle)
# ============================================================

async def _settings_admin_ok(client, grp_id, user_id):
    try:
        st = await client.get_chat_member(int(grp_id), user_id)
        if st.status in (enums.ChatMemberStatus.ADMINISTRATOR, enums.ChatMemberStatus.OWNER):
            return True
    except Exception:
        pass
    return str(user_id) in [str(a) for a in ADMINS]


@Client.on_callback_query(filters.regex(r"^opnsetgrp#"))
async def open_settings_here(client, query):
    _, grp_id = query.data.split("#", 1)
    userid = query.from_user.id if query.from_user else None
    if not await _settings_admin_ok(client, grp_id, userid):
        return await query.answer("You don't have rights to do this!", show_alert=True)
    title = query.message.chat.title
    settings = await get_settings(int(grp_id))
    if settings is not None:
        btn = await group_setting_buttons(int(grp_id))
        await query.message.edit_text(
            text=f"<b>Change your settings for {title} as you wish ⚙</b>",
            reply_markup=InlineKeyboardMarkup(btn),
            disable_web_page_preview=True,
            parse_mode=enums.ParseMode.HTML
        )


@Client.on_callback_query(filters.regex(r"^opnsetpm#"))
async def open_settings_pm(client, query):
    _, grp_id = query.data.split("#", 1)
    userid = query.from_user.id if query.from_user else None
    if not await _settings_admin_ok(client, grp_id, userid):
        return await query.answer("You don't have sufficient rights to do this!", show_alert=True)
    title = query.message.chat.title
    settings = await get_settings(int(grp_id))
    await query.message.edit_text(
        f"<b>Your settings menu for {title} has been sent to you by DM.</b>",
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton("Check my DM 🗳️", url=f"telegram.me/{temp.U_NAME}")
        ]])
    )
    if settings is not None:
        btn = await group_setting_buttons(int(grp_id))
        await client.send_message(
            chat_id=userid,
            text=f"<b>Change your settings for {title} as you wish ⚙</b>",
            reply_markup=InlineKeyboardMarkup(btn),
            disable_web_page_preview=True,
            parse_mode=enums.ParseMode.HTML
        )


@Client.on_callback_query(filters.regex(r"^grp_pm#"))
async def open_group_from_pm(client, query):
    _, grp_id = query.data.split("#", 1)
    user_id = query.from_user.id if query.from_user else None
    if not await is_check_admin(client, int(grp_id), user_id):
        return await query.answer(script.NT_ADMIN_ALRT_TXT, show_alert=True)
    btn = await group_setting_buttons(int(grp_id))
    chat = await client.get_chat(int(grp_id))
    await query.message.edit(
        text=f"<b>Change your group settings ✅\nGroup name - '{chat.title}'</b> ⚙",
        reply_markup=InlineKeyboardMarkup(btn)
    )


@Client.on_callback_query(filters.regex(r"^removegrp#"))
async def remove_group_connection(client, query):
    user_id = query.from_user.id
    grp_id = int(query.data.split("#")[1])
    if not await is_check_admin(client, grp_id, user_id):
        return await query.answer(script.NT_ADMIN_ALRT_TXT, show_alert=True)
    await db.remove_group_connection(grp_id, user_id)
    await query.answer("Group removed from your connections.", show_alert=True)
    connected_groups = await db.get_connected_grps(user_id)
    if not connected_groups:
        return await query.edit_message_text("No Connected Groups Found.")
    group_list = []
    for group in connected_groups:
        try:
            chat = await client.get_chat(group)
            group_list.append([InlineKeyboardButton(text=chat.title, callback_data=f"grp_pm#{chat.id}")])
        except Exception as e:
            print(f"Error In PM Settings Button - {e}")
    await query.edit_message_text(
        "⚠️ Select the group whose settings you want to change.\n\n"
        "If your group is not showing here, use /reload in that group and it will appear here.",
        reply_markup=InlineKeyboardMarkup(group_list)
    )


@Client.on_callback_query(filters.regex(r"^setgs#"))
async def toggle_group_setting(client, query):
    _, set_type, status, grp_id = query.data.split("#")
    userid = query.from_user.id if query.from_user else None
    if not await is_check_admin(client, int(grp_id), userid):
        return await query.answer(script.NT_ADMIN_ALRT_TXT, show_alert=True)
    if status == "True":
        await save_group_settings(int(grp_id), set_type, False)
        await query.answer("OFF ✗")
    else:
        await save_group_settings(int(grp_id), set_type, True)
        await query.answer("ON ✓")
    settings = await get_settings(int(grp_id))
    if settings is not None:
        btn = await group_setting_buttons(int(grp_id))
        try:
            await query.message.edit_reply_markup(InlineKeyboardMarkup(btn))
        except MessageNotModified:
            pass


@Client.on_callback_query(filters.regex(r"^close_data$"))
async def close_data_cb(client, query):
    try:
        await query.message.delete()
    except Exception:
        pass
    try:
        await query.answer()
    except Exception:
        pass


@Client.on_callback_query(filters.regex(r"^pages$"))
async def pages_cb(client, query):
    await query.answer("Page number", show_alert=False)
