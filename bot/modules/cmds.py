from asyncio import sleep as asleep, gather
from pyrogram.filters import command, private, user
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto
from pyrogram.errors import FloodWait, MessageNotModified
from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import CallbackContext, CommandHandler
from pyrogram import filters, Client
from pyrogram.types import Message
import subprocess
from bot import bot, bot_loop, Var, ani_cache
from bot.core.auto_animes import get_animes, process_manga_chapter, process_batch_anime, send_sticker_to_channel, build_anime_soul_poster, build_main_channel_announcement_caption, build_anime_watch_markup, get_or_create_anime_channel, resolve_upload_destination, extract_release_episode, extract_base_anime_name, normalize_anime_name_for_search, clean_anime_title, AUTO_UPLOAD_PRIORITY_LOCK, AUTO_UPLOAD_PRIORITY_PENDING, MANUAL_SEARCH_HOLD
from bot.core.text_utils import TextEditor
from bot.core.database import db
from bot.core.func_utils import decode, is_fsubbed, get_fsubs, editMessage, sendMessage, new_task, convertTime, getfeed, getfeeds, encode, get_message_id, get_messages 
from bot.core.auto_animes import get_animes
from bot.core.gdrive import gdrive
import glob
from bot.core.reporter import rep
import time
from pyrogram.types import Message
from motor.motor_asyncio import AsyncIOMotorClient
import datetime
import os
from os import getenv
from pyrogram.enums import ParseMode
from bot import ani_cache
import sys
import psutil
import asyncio
from aiofiles import open as aiopen
from functools import wraps
from typing import Callable, Any
import re
import time
import psutil
import asyncio
from datetime import datetime
from functools import wraps
from aiofiles import open as aiopen
from typing import Callable, Any
import asyncio
from bot.core.auto_animes import get_all_possible_anime_names
from json import dumps as jdumps, loads as jloads
import random
import secrets

awaiting_manual_dub: dict[int, dict] = {}

# Manual /addtask jobs, keyed by a short ID shown in /canceltask.
ADD_TASK_JOBS: dict[str, dict] = {}
# RSS URLs pasted with /addtask, keyed by the admin who is choosing a destination.
PENDING_ADDTASK_BATCHES: dict[int, list[str]] = {}
# Dual-audio RSS releases are listed for admin review and uploaded only on selection.
PENDING_DUAL_AUDIO: dict[int, list[dict]] = {}

# Serialize complete manual /search batches across selected anime channels.
MANUAL_SEARCH_BATCH_LOCK = asyncio.Lock()


RANDOM_PIC = None

# Cache channel metadata and serialize lookups. Repeated get_chat calls for the
# same destination otherwise generate unnecessary GetFullChannel RPCs.
_CHAT_CACHE = {}
_CHAT_LOOKUP_LOCK = asyncio.Lock()

async def get_chat_cached(client, chat_id, ttl=900):
    chat_id = int(chat_id)
    cached = _CHAT_CACHE.get(chat_id)
    if cached and time.monotonic() - cached[0] < ttl:
        return cached[1]
    async with _CHAT_LOOKUP_LOCK:
        cached = _CHAT_CACHE.get(chat_id)
        if cached and time.monotonic() - cached[0] < ttl:
            return cached[1]
        for attempt in range(5):
            try:
                chat = await client.get_chat(chat_id)
                _CHAT_CACHE[chat_id] = (time.monotonic(), chat)
                return chat
            except FloodWait as flood:
                wait_seconds = max(1, int(flood.value) + 1)
                await rep.report(
                    f"Telegram channel lookup rate-limited; retrying in {wait_seconds}s.",
                    "warning",
                    log=False,
                )
                await asyncio.sleep(wait_seconds)
        raise RuntimeError(f"Telegram kept rate-limiting channel lookup for {chat_id}.")


async def resolve_manual_upload_destination(client, destination, source="selected channel"):
    """Validate bot posting rights and safely fall back to Main Channel."""
    main_id = int(Var.MAIN_CHANNEL)
    try:
        requested_id = int(destination)
    except (TypeError, ValueError):
        requested_id = main_id

    async def _can_post(channel_id):
        try:
            chat = await get_chat_cached(client, channel_id, ttl=0)
            me = await client.get_me()
            member = await client.get_chat_member(channel_id, me.id)
            status = str(getattr(member, "status", "")).casefold()
            is_admin = status.endswith("administrator") or status.endswith("owner") or status.endswith("creator")
            if not is_admin or getattr(member, "can_post_messages", True) is False:
                return None
            return chat
        except Exception:
            return None

    chat = await _can_post(requested_id)
    if chat:
        return requested_id, chat
    if requested_id == main_id:
        raise RuntimeError(
            f"Main Channel {main_id} is inaccessible or the bot cannot post there. "
            "Check MAIN_CHANNEL and grant the bot administrator/post permission."
        )
    main_chat = await _can_post(main_id)
    if not main_chat:
        raise RuntimeError(
            f"{source} {requested_id} is inaccessible, and Main Channel {main_id} "
            "is also inaccessible to the bot."
        )
    await rep.report(
        f"{source} {requested_id} is deleted/inaccessible; switched this batch to Main Channel {main_id}.",
        "warning",
    )
    return main_id, main_chat

async def publish_manual_search_batch_announcement(anime_name, queue, destination):
    """Publish one combined Main Channel card and its completion sticker per batch."""
    if not queue:
        raise RuntimeError("Cannot announce an empty selected-episode batch.")

    episode_info = TextEditor(queue[-1][0])
    await episode_info.load_info()

    selected_episode_numbers = []
    episode_patterns = (
        r"\bS\s*\d{1,2}\s*[-._ ]+\s*0*(\d{1,3})\b",
        r"\bS\s*\d{1,2}\s*E\s*0*(\d{1,3})\b",
        r"\b(?:EP|EPISODE)\s*[-._ ]*0*(\d{1,3})\b",
        r"(?:^|[-._])\s*0*(\d{1,3})(?=\s*(?:\(|\[|$))",
    )
    for selected_title, _ in queue:
        normalized_title = str(selected_title or "").replace("—", "-").replace("–", "-").replace("−", "-")
        for pattern in episode_patterns:
            match = re.search(pattern, normalized_title, re.IGNORECASE)
            if match:
                selected_episode_numbers.append(int(match.group(1)))
                break

    selected_episode_numbers = sorted(set(selected_episode_numbers))
    if selected_episode_numbers:
        contiguous = all(
            right == left + 1
            for left, right in zip(selected_episode_numbers, selected_episode_numbers[1:])
        )
        if len(selected_episode_numbers) == 1:
            episode_label = f"{selected_episode_numbers[0]:02d}"
        elif contiguous:
            episode_label = f"{selected_episode_numbers[0]:02d}-{selected_episode_numbers[-1]:02d}"
        else:
            episode_label = ", ".join(f"{number:02d}" for number in selected_episode_numbers)
    else:
        episode_label = f"01-{len(queue):02d}" if len(queue) > 1 else "01"

    announcement_caption = await build_main_channel_announcement_caption(
        episode_info, anime_name, episode_label, {}
    )
    watch_markup = await build_anime_watch_markup(destination)

    import tempfile
    poster_path = None
    try:
        with tempfile.NamedTemporaryFile(
            prefix="anime_soul_batch_", suffix=".jpg", delete=False
        ) as poster_file:
            poster_path = poster_file.name
        generated_poster = await build_anime_soul_poster(
            episode_info, anime_name, poster_path, episode_label=episode_label
        )
        if not generated_poster or not os.path.exists(generated_poster):
            raise RuntimeError("ANIME SOUL batch poster could not be generated.")
        with open(generated_poster, "rb") as poster_file:
            main_post = await bot.send_photo(
                int(Var.MAIN_CHANNEL), photo=poster_file,
                caption=announcement_caption, reply_markup=watch_markup
            )
    finally:
        if poster_path and os.path.exists(poster_path):
            try:
                os.remove(poster_path)
            except OSError:
                pass

    if not main_post or not getattr(main_post, "id", None):
        raise RuntimeError("Telegram did not confirm the combined Main Channel announcement.")

    # Sticker is sent only after the combined Main Channel post is confirmed.
    sticker_sent = await send_sticker_to_channel(
        int(Var.MAIN_CHANNEL), getattr(Var, "STICKER_ID", None)
    )
    if not sticker_sent:
        await rep.report(
            f"Combined Main Channel post sent for {anime_name}, but its completion sticker failed.",
            "warning"
        )
    return True


async def build_episode_announcement_thumbnail(
    poster_url, title, season, episodes, quality, audio, genres, status, year, studio
):
    """Create the landscape anime + episode-range card used in Main Channel."""
    import aiohttp
    from io import BytesIO
    from PIL import Image, ImageDraw, ImageFont, ImageOps

    width, height = 1280, 720
    canvas = Image.new("RGB", (width, height), (20, 22, 30))
    draw = ImageDraw.Draw(canvas)

    try:
        timeout = aiohttp.ClientTimeout(total=25)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(poster_url) as response:
                response.raise_for_status()
                raw = await response.read()
        poster = Image.open(BytesIO(raw)).convert("RGB")
        art = ImageOps.fit(poster, (560, height), method=Image.Resampling.LANCZOS)
        canvas.paste(art, (0, 0))
    except Exception as image_error:
        draw.rectangle((0, 0, 560, height), fill=(38, 42, 56))
        draw.text((45, 330), "ANIME SOUL", fill=(245, 245, 250))
        await rep.report(f"Announcement artwork fallback used: {image_error}", "warning")

    # Dark information panel with a clean streaming-card hierarchy.
    draw.rectangle((560, 0, width, height), fill=(242, 243, 246))
    try:
        regular = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 23)
        bold = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 34)
        small = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 18)
    except Exception:
        regular = bold = small = ImageFont.load_default()

    x, right = 610, 1230
    title_text = str(title or "Anime")
    words, lines, line = title_text.split(), [], ""
    for word in words:
        candidate = (line + " " + word).strip()
        if draw.textbbox((0, 0), candidate, font=bold)[2] <= right - x:
            line = candidate
        else:
            if line:
                lines.append(line)
            line = word
    if line:
        lines.append(line)
    y = 72
    for line in lines[:3]:
        draw.text((x, y), line, font=bold, fill=(25, 30, 42))
        y += 45

    draw.rectangle((x, y + 8, right, y + 14), fill=(47, 91, 160))
    y += 45
    rows = [
        ("SEASON", str(season)),
        ("EPISODES ADDED", str(episodes)),
        ("QUALITY", str(quality)),
        ("AUDIO", str(audio)),
    ]
    for label, value in rows:
        draw.rounded_rectangle((x, y, right, y + 72), radius=12, fill=(224, 228, 235))
        draw.text((x + 18, y + 9), label, font=small, fill=(76, 87, 106))
        draw.text((x + 18, y + 34), value[:42], font=regular, fill=(22, 29, 43))
        y += 88

    genre_line = str(genres or "Anime")
    if len(genre_line) > 54:
        genre_line = genre_line[:51] + "..."
    draw.text((x, height - 112), genre_line, font=small, fill=(72, 79, 94))
    footer = f"{str(year or '—')}  •  {str(studio or 'ANIME SOUL')[:28]}  •  {str(status or 'Releasing')}"
    draw.text((x, height - 72), footer, font=small, fill=(72, 79, 94))
    output = BytesIO()
    canvas.save(output, format="JPEG", quality=91, optimize=True)
    output.seek(0)
    output.name = "anime_soul_episode_update.jpg"
    return output

def get_random_pic():
    plist = getattr(Var, "PHOTO_LIST", None)
    if not plist:
        return None
    try:
        return random.choice(plist)
    except Exception:
        return plist[0] if len(plist) else None

async def send_with_pic(message, text: str, reply_markup=None):
    pic = get_random_pic()
    if pic:
        try:
            await message.reply_photo(photo=pic, caption=text, reply_markup=reply_markup)
            return
        except Exception:
            pass
    await message.reply(text, reply_markup=reply_markup, disable_web_page_preview=True)

async def edit_message_with_pic(message_obj, text: str, reply_markup=None):
    pic = get_random_pic()
    if pic:
        try:
            await message_obj.edit_media(
                media=InputMediaPhoto(media=pic, caption=text),
                reply_markup=reply_markup
            )
            return
        except Exception:
            pass
    await message_obj.edit_text(text, reply_markup=reply_markup, disable_web_page_preview=True)

async def edit_callback_with_pic(callback_query, text: str, reply_markup=None, answer=True):
    try:
        await edit_message_with_pic(callback_query.message, text, reply_markup)
    except Exception:
        try:
                await callback_query.edit_message_text(text, reply_markup=reply_markup)
        except Exception:
            pass
    if answer:
        try:
            await callback_query.answer()
        except Exception:
            pass

def rate_limit(seconds: int) -> Callable:
    def decorator(func: Callable) -> Callable:
        last_time: dict = {}
        
        @wraps(func)
        async def wrapper(client: Any, message: Message, *args: Any, **kwargs: Any) -> Any:
            user_id = message.from_user.id
            current_time = time.time()
            
            if user_id in last_time and current_time - last_time[user_id] < seconds:
                remaining = round(seconds - (current_time - last_time[user_id]), 1)
                await message.reply(f"<blockquote><b>Please wait {remaining}s before using this command again.</b></blockquote>")
                return None
                
            last_time[user_id] = current_time
            return await func(client, message, *args, **kwargs)
            
        return wrapper
    return decorator

DB_URI = Var.MONGO_URI

def get_readable_time(seconds: int) -> str:
    count = 0
    up_time = ""
    time_list = []
    time_suffix_list = ["s", "m", "h", "days"]
    while count < 4:
        count += 1
        remainder, result = divmod(seconds, 60) if count < 3 else divmod(seconds, 24)
        if seconds == 0 and remainder == 0:
            break
        time_list.append(int(result))
        seconds = int(remainder)
    hmm = len(time_list)
    for x in range(hmm):
        time_list[x] = str(time_list[x]) + time_suffix_list[x]
    if len(time_list) == 4:
        up_time += f"{time_list.pop()}, "
    time_list.reverse()
    up_time += ":".join(time_list)
    return up_time

async def get_db_response_time() -> float:
    try:
        start = time.time()
        await db._MongoDB__client.admin.command('ping')
        end = time.time()
        return round((end - start) * 1000, 2)
    except Exception as e:
        await rep.report(f"DB ping error: {str(e)}", "error")
        return 0

async def get_ping(bot_client) -> float:
    start = time.time()
    await bot_client.get_me()
    end = time.time()
    return round((end - start) * 1000, 2)

async def update_fsub_chats_var():
    Var.FSUB_CHATS = await db.list_fsubs()

@bot.on_message(filters.command('batchlink') & filters.private & filters.user(Var.ADMINS))
async def batch(client, message: Message):
    channel = f"<a href={Var.FILE_STORE_LINK}>Database</a>" 
    while True:
        try:
            first_message = await client.ask(text=f"<b><blockquote>Forward a the first file or post from my {channel}...</blockquote>\n<blockquote>or send the file link or post from my {channel}...</blockquote></b>", chat_id = message.from_user.id, filters=(filters.forwarded | (filters.text & ~filters.forwarded)), timeout=60, disable_web_page_preview=True)
        except:
            return
        f_msg_id = await get_message_id(client, first_message)
        if f_msg_id:
            break
        else:
            await first_message.reply(f"<b><blockquote>Error:</blockquote>\n<blockquote>Tʜɪs Fᴏʀᴡᴀʀᴅᴇᴅ ᴘᴏsᴛ ᴏʀ ᴍᴇssᴀɢᴇ ʟɪɴᴋ ɪs ɴᴏᴛ ғʀᴏᴍ ᴍʏ {channel}</blockquote></b>", quote = True, disable_web_page_preview=True)
            continue

    while True:
        try:
            second_message = await client.ask(text=f"<b><blockquote>Forward a the last file or post from my {channel}...</blockquote>\n<blockquote>or send the file link or post from my {channel}...</blockquote></b>", chat_id = message.from_user.id, filters=(filters.forwarded | (filters.text & ~filters.forwarded)), timeout=60, disable_web_page_preview=True)
        except:
            return
        s_msg_id = await get_message_id(client, second_message)
        if s_msg_id:
            break
        else:
            await second_message.reply(f"<b><blockquote>Error:</blockquote>\n<blockquote>Tʜɪs Fᴏʀᴡᴀʀᴅᴇᴅ ᴘᴏsᴛ ᴏʀ ᴍᴇssᴀɢᴇ ʟɪɴᴋ ɪs ɴᴏᴛ ғʀᴏᴍ ᴍʏ {channel}</blockquote></b>", quote=True, reply_markup=reply_markup, disable_web_page_preview=True)
            continue


    string = f"get-{f_msg_id * abs(Var.FILE_STORE)}-{s_msg_id * abs(Var.FILE_STORE)}"
    base64_string = await encode(string)
    link = f"https://t.me/{Var.FILE_SHARE_BOT_USERNAME}?start={base64_string}"
    await channel_message.reply_text(f"<blockquote><b>Here's your file link:</blockquote>\n<blockquote>{link}</blockquote></b>", quote=True, disable_web_page_preview=True)


@bot.on_message(filters.command('genlink') & filters.private & filters.user(Var.ADMINS))
async def link_generator(client, message: Message):
    channel = f"<a href={Var.FILE_STORE_LINK}>ᴅʙ ᴄʜᴀɴɴᴇʟ</a>"
    while True:
        try:
            channel_message = await client.ask(text =f"<b><blockquote>Forward a file or post from my {channel}...</blockquote>\n<blockquote>or send the file link or post from my {channel}...</blockquote></b>", chat_id = message.from_user.id, filters=(filters.forwarded | (filters.text & ~filters.forwarded)), timeout=60, disable_web_page_preview=True)
        except:
            return
        msg_id = await get_message_id(client, channel_message)
        if msg_id:
            break
        else:
            await channel_message.reply(f"<blockquote><b>Error:</blockquote>\n<blockquote>The file or post forwarded by you is not from my {channel}...</blockquote></b>", quote=True, disable_web_page_preview=True)
            continue

    base64_string = await encode(f"get-{msg_id * abs(Var.FILE_STORE)}")
    link = f"https://t.me/{Var.FILE_SHARE_BOT_USERNAME}?start={base64_string}"
    await channel_message.reply_text(f"<blockquote><b>Here's your file link:</blockquote>\n<blockquote>{link}</blockquote></b>", quote=True, disable_web_page_preview=True)

@bot.on_message(filters.command("forcetask") & filters.user(Var.ADMINS))
@new_task
@rate_limit(3)
async def force_custom_task(client, message: Message):
    try:
        text = message.text[len("/forcetask"):].strip()
        if not text:
            return await message.reply(
                "<b>Usage:</b> <code>/forcetask [anime|manga] &lt;rss_link&gt; [position]</code>\n"
                "<b>Example:</b> <code>/forcetask anime https://rss.link/feed 3</code>"
            )
        parts = text.split()
        if len(parts) < 2:
            return await message.reply(
                "<b>Usage:</b> <code>/forcetask [anime|manga] &lt;rss_link&gt; [position]</code>"
            )

        if parts[0].lower() in ("anime", "manga"):
            mode = parts[0].lower()
            rsslink = parts[1]
            position = int(parts[2]) - 1 if len(parts) > 2 and parts[2].isdigit() else 0
        else:
            rsslink = parts[0]
            position = int(parts[1]) - 1 if len(parts) > 1 and parts[1].isdigit() else 0
            mode = parts[2].lower() if len(parts) > 2 and parts[2].lower() in ("anime", "manga") else await db.get_mode()

        status_msg = await message.reply("<blockquote><b>Fetching RSS feed...</b></blockquote>")
        taskInfo = await getfeed(rsslink, position)
        if not taskInfo:
            return await status_msg.edit_text(
                "<blockquote><b><i>Failed to fetch RSS feed\n\n"
                "Possible reasons:\n"
                "• Invalid RSS URL\n"
                "• Feed number out of range\n"
                "• Feed server not responding</b></blockquote>"
            )

        await status_msg.edit_text(
            f"<blockquote><b><i>Adding Forced Task...</i>\n\n"
            f"<b>    • Task Name :</b> {taskInfo.title}\n"
            f"<b>    • Task Link :</b> {position + 1}\n"
            f"<b>    • Type :</b> {mode.capitalize()}</b></blockquote>"
        )

        if mode == "manga":
            from bot.core.auto_animes import process_manga_chapter
            job_id = secrets.token_hex(3)
            task = bot_loop.create_task(process_manga_chapter(taskInfo.title, taskInfo.link, manual=True))
            ADD_TASK_JOBS[job_id] = {
                "task": task, "title": taskInfo.title, "mode": mode,
                "user_id": message.from_user.id, "status_msg": status_msg
            }
            task.add_done_callback(lambda _task, jid=job_id: ADD_TASK_JOBS.pop(jid, None))
        else:
            from bot.core.auto_animes import get_animes
            job_id = secrets.token_hex(3)
            task = bot_loop.create_task(get_animes(taskInfo.title, taskInfo.link, force=True))
            ADD_TASK_JOBS[job_id] = {
                "task": task, "title": taskInfo.title, "mode": mode,
                "user_id": message.from_user.id, "status_msg": status_msg
            }
            task.add_done_callback(lambda _task, jid=job_id: ADD_TASK_JOBS.pop(jid, None))

        await status_msg.edit_text(
            f"<blockquote><b><i>Forced Task Added Successfully!</i>\n\n"
            f"<b>    • Type :</b> {mode.capitalize()}\n"
            f"<b>    • Task Name :</b> {taskInfo.title}\n"
            f"<b>    • Task Link :</b> {position + 1}</b></blockquote>"
        )

    except Exception as e:
        await message.reply(f"<b><blockquote>Error adding forced task:</b> {str(e)}</blockquote>")
        await rep.report(f"Forced task addition error: {str(e)}", "error")

@bot.on_message(filters.command("delallmangas") & filters.user(Var.ADMINS))
@new_task
async def del_all_manga_cmd(client, message: Message):
    try:
        await db.delete_all_manga_mappings()
        await message.reply("<blockquote><b>All manga mappings deleted!</b></blockquote>")
    except Exception as e:
        await message.reply(f"<blockquote><b>Error:</b> {str(e)}</blockquote>")

@bot.on_message(filters.command("delallmangabanners") & filters.user(Var.ADMINS))
@new_task
async def del_all_manga_banner_cmd(client, message: Message):
    try:
        await db.delete_all_manga_banners()
        await message.reply("<blockquote><b>All manga banners deleted!</b></blockquote>")
    except Exception as e:
        await message.reply(f"<blockquote><b>Error:</b> {str(e)}</blockquote>")

@bot.on_message(filters.command("listadmins") & filters.user(Var.ADMINS))
@new_task
async def list_admins_cmd(client, message: Message):
    try:
        admins = await db.get_admins()
        if not admins:
            return await message.reply("<blockquote><b>No admins set.</b></blockquote>")
        msg = "<blockquote><b>Admin IDs:</b></blockquote>\n"
        for admin_id in admins:
            msg += f"<code>{admin_id}</code>\n"
        await message.reply(msg)
    except Exception as e:
        await message.reply(f"<blockquote><b>Error: {str(e)}</b></blockquote>")

@bot.on_message(filters.command("deladmin") & filters.user(Var.ADMINS))
@new_task
async def del_admin_cmd(client, message: Message):
    try:
        args = message.text.split(maxsplit=1)
        if len(args) < 2:
            return await message.reply("<blockquote><b>Usage:</b> <code>/deladmin &lt;user_id&gt;</code></blockquote>")
        user_id = int(args[1].strip())
        await db.remove_admin(user_id)
        if user_id in Var.ADMINS:
            Var.ADMINS.remove(user_id)
        await message.reply(f"<blockquote><b>Admin removed:</b> <code>{user_id}</code></blockquote>")
    except Exception as e:
        await message.reply(f"<blockquote><b>Error: {str(e)}</b></blockquote>")

@bot.on_message(filters.command("gdrive") & filters.user(Var.ADMINS))
@new_task
async def gdrive_toggle_cmd(client, message: Message):
    try:
        args = message.text.split()
        if len(args) < 2 or args[1].lower() not in ["on", "off"]:
            status = await db.get_gdrive_upload()
            return await message.reply(f"<blockquote><b>GDrive upload is currently <code>{status}</code>.\nUsage: <code>/gdrive on</code> or <code>/gdrive off</code></b></blockquote>")

        status = args[1].lower()
        await db.set_gdrive_upload(status)
        
        log_msg = f"<blockquote><b>GDrive Upload Status Changed\nStatus: <code>{status}</code>\nChanged by: {message.from_user.mention}</b></blockquote>"
        await bot.send_message(Var.LOG_CHANNEL, log_msg)
        
        await message.reply(f"<blockquote><b>GDrive upload has been set to <code>{status}</code>.</b></blockquote>")

    except Exception as e:
        await message.reply(f"<blockquote><b>Error:</b> {str(e)}</blockquote>")

@bot.on_message(filters.command("fontchanger") & filters.user(Var.ADMINS))
@new_task
async def fontchanger_toggle_cmd(client, message: Message):
    try:
        args = message.text.split()
        if len(args) < 2 or args[1].lower() not in ["on", "off"]:
            status = await db.get_fontchanger()
            return await message.reply(f"<blockquote><b>Font changer is currently <code>{status}</code>.\nUsage: <code>/fontchanger on</code> or <code>/fontchanger off</code>\n\n<b>When enabled:</b> Post captions will have characters replaced with symbols to avoid copyright issues.</blockquote>")

        status = args[1].lower()
        await db.set_fontchanger(status)
        
        await message.reply(f"<blockquote><b>Font changer has been set to <code>{status}</code>.</b></blockquote>")

    except Exception as e:
        await message.reply(f"<blockquote><b>Error:</b> {str(e)}</blockquote>")

@bot.on_message(filters.command("addgdrive") & filters.user(Var.ADMINS))
@new_task
async def addgdrive_cmd(client, message: Message):
    try:
        command_text = message.text[len("/addgdrive"):].strip()
        if " - " not in command_text:
            usage = "<blockquote><b>Usage:</b>\n"
            usage += "<code>/addgdrive anime name - quality gdrive_link</code>\n\n"
            usage += "<b>Example:</b>\n"
            usage += "<code>/addgdrive One Piece - 1080 https://drive.google.com/...</code></blockquote>"
            return await message.reply(usage)

        anime_name, rest = command_text.split(" - ", 1)
        anime_name = anime_name.strip()

        rest_parts = rest.strip().split(" ", 1)
        if len(rest_parts) != 2:
            return await message.reply("<blockquote><b>Error:</b> Please provide both quality and Google Drive link</blockquote>")
            
        quality = rest_parts[0].strip().rstrip("p")
        quality = str(quality)
        gdrive_link = rest_parts[1].strip()
        
        if not quality:
            return await message.reply("<blockquote><b>Error:</b> Quality is required</blockquote>")
        
        valid_quals = set(Var.QUALS)
        if quality not in valid_quals:
            return await message.reply(
                f"<blockquote><b>Invalid quality:</b> <code>{quality}</code>\n"
                f"<b>Valid qualities are:</b> <code>{', '.join(valid_quals)}</code></blockquote>"
            )

        if not gdrive_link or not gdrive_link.startswith(("https://drive.google.com/", "https://docs.google.com/")):
            return await message.reply("<blockquote><b>Error:</b> Invalid Google Drive link</blockquote>")

        gdrive_status = await db.get_gdrive_upload()
        if gdrive_status != "on":
            return await message.reply("<blockquote><b>GDrive upload is currently <code>off</code>. Use <code>/gdrive on</code> to enable.</b></blockquote>")


        await db.add_gdrive_mapping(anime_name, quality, gdrive_link)

        await message.reply(
            f"<blockquote><i><b>GDrive mapping added</i>\n\n"
            f"    • Anime : {anime_name}\n"
            f"    • GDrive Link : {gdrive_link}\n"
            f"    • Quality : {quality}p</b></blockquote>"
        )

        log_msg = (
            f"GDrive mapping added: {anime_name} | {gdrive_link} | {quality}p"
        )
        await bot.send_message(Var.LOG_CHANNEL, log_msg)

    except Exception as e:
        await message.reply(f"<blockquote><b>Error:</b> {str(e)}</blockquote>")

@bot.on_message(filters.command(["listgdrive", "listgdrives"]) & filters.user(Var.ADMINS))
@new_task
async def list_gdrive_cmd(client, message: Message):
    try:
        page = int(message.text.split()[1]) if len(message.text.split()) > 1 else 1

        cursor = db._MongoDB__db.gdrive_mappings.find({})
        mappings = []
        async for doc in cursor:
            mappings.append(doc)

        if not mappings:
            return await message.reply("<blockquote><b>No GDrive mappings found.</b></blockquote>")

        grouped = {}
        for mapping in mappings:
            link = mapping["gdrive_link"]
            quality = mapping["quality"]
            name = mapping["anime_name"]
            added_at = mapping.get("added_at", "Unknown")
            key = (link, quality)
            if key not in grouped:
                grouped[key] = {"aliases": set(), "added_at": added_at}
            grouped[key]["aliases"].add(name)
            if isinstance(added_at, datetime) and (
                not isinstance(grouped[key]["added_at"], datetime) or added_at < grouped[key]["added_at"]
            ):
                grouped[key]["added_at"] = added_at

        items = sorted(grouped.items(), key=lambda x: list(x[1]["aliases"])[0].lower())
        items_per_page = 4
        total_items = len(items)
        total_pages = max(1, (total_items + items_per_page - 1) // items_per_page)
        page = max(1, min(page, total_pages))

        start_idx = (page - 1) * items_per_page
        end_idx = min(start_idx + items_per_page, total_items)
        current_items = items[start_idx:end_idx]

        msg = f"<blockquote><b>GDrive List (Page {page}/{total_pages})</b></blockquote>\n\n"
        for (link, quality), data in current_items:
            aliases = ", ".join(sorted(data["aliases"]))
            date_str = data["added_at"].strftime("%Y-%m-%d %H:%M") if isinstance(data["added_at"], datetime) else data["added_at"]
            msg += f"<blockquote expandable><b>Aliases:</b> <code>{aliases}</code>\n"
            msg += f"• <b>{quality}p:</b> <a href='{link}'>Link</a> (Added: {date_str})</blockquote expandable>\n"

        buttons = []
        row = []
        if page > 1:
            row.append(InlineKeyboardButton("«", callback_data=f"gdrive_list_{page-1}"))
        if page < total_pages:
            row.append(InlineKeyboardButton("»", callback_data=f"gdrive_list_{page+1}"))
        if row:
            buttons.append(row)

        markup = InlineKeyboardMarkup(buttons) if buttons else None

        await send_with_pic(message, msg, reply_markup=markup)

    except Exception as e:
        await message.reply(f"<blockquote><b>Error:</b> {str(e)}</blockquote>")
        
@bot.on_callback_query(filters.regex(r"^gdrive_list_(\d+)$"))
async def gdrive_list_callback(client, callback_query):
    try:
        page = int(callback_query.data.split("_")[2])

        cursor = db._MongoDB__db.gdrive_mappings.find({})
        mappings = []
        async for doc in cursor:
            mappings.append(doc)

        if not mappings:
            await callback_query.answer("No GDrive mappings found!", show_alert=True)
            return

        grouped = {}
        for mapping in mappings:
            link = mapping["gdrive_link"]
            quality = mapping["quality"]
            name = mapping["anime_name"]
            added_at = mapping.get("added_at", "Unknown")
            key = (link, quality)
            if key not in grouped:
                grouped[key] = {"aliases": set(), "added_at": added_at}
            grouped[key]["aliases"].add(name)
            if isinstance(added_at, datetime) and (
                not isinstance(grouped[key]["added_at"], datetime) or added_at < grouped[key]["added_at"]
            ):
                grouped[key]["added_at"] = added_at

        items = sorted(grouped.items(), key=lambda x: list(x[1]["aliases"])[0].lower())
        items_per_page = 4
        total_items = len(items)
        total_pages = max(1, (total_items + items_per_page - 1) // items_per_page)
        page = max(1, min(page, total_pages))

        start_idx = (page - 1) * items_per_page
        end_idx = min(start_idx + items_per_page, total_items)
        current_items = items[start_idx:end_idx]

        msg = f"<blockquote><b>GDrive List (Page {page}/{total_pages})</b></blockquote>\n\n"
        for (link, quality), data in current_items:
            aliases = ", ".join(sorted(data["aliases"]))
            date_str = data["added_at"].strftime("%Y-%m-%d %H:%M") if isinstance(data["added_at"], datetime) else data["added_at"]
            msg += f"<blockquote expandable><b>Aliases:</b> <code>{aliases}</code>\n"
            msg += f"• <b>{quality}p:</b> <a href='{link}'>Link</a> (Added: {date_str})</blockquote expandable>\n\n"

        buttons = []
        row = []
        if page > 1:
            row.append(InlineKeyboardButton("«", callback_data=f"gdrive_list_{page-1}"))
        if page < total_pages:
            row.append(InlineKeyboardButton("»", callback_data=f"gdrive_list_{page+1}"))
        if row:
            buttons.append(row)

        markup = InlineKeyboardMarkup(buttons) if buttons else None

        await edit_callback_with_pic(callback_query, msg, markup)

    except Exception as e:
        await callback_query.answer("Failed to update page.", show_alert=True)

@bot.on_message(filters.command("delgdrive") & filters.user(Var.ADMINS)) 
@new_task
async def del_gdrive_cmd(client, message: Message):
    try:
        command_text = message.text[len("/delgdrive"):].strip()
        if " - " not in command_text:
            usage = "<blockquote><b>Usage:</b>\n"
            usage += "<code>/delgdrive anime name - quality</code>\n\n"
            usage += "<b>Example:</b>\n"
            usage += "<code>/delgdrive One Piece - 1080</code></blockquote>"
            return await message.reply(usage)

        anime_name, quality = command_text.split(" - ", 1)
        anime_name = anime_name.strip()
        quality = quality.strip().rstrip("p")


        await db.delete_gdrive_mapping(anime_name, quality)

        await message.reply(
            f"<blockquote><b><i>GDrive mapping deleted for all title aliases</i>\n"
            f"    • Anime : {anime_name}\n"
            f"    • Quality : <code>{quality}p</b></blockquote>"
        )

    except Exception as e:
        await message.reply(f"<blockquote><b>Error:</b> {str(e)}</blockquote>")

@bot.on_message(filters.command("delalldrive") & filters.user(Var.ADMINS))
@new_task
async def del_all_gdrive_cmd(client, message: Message):
    try:
        await db._MongoDB__db.gdrive_mappings.delete_many({})
        
        await message.reply("<blockquote><b>All GDrive mappings deleted successfully.</b></blockquote>")

    except Exception as e:
        await message.reply(f"<blockquote><b>Error:</b> {str(e)}</blockquote>")

@bot.on_message(filters.command("addadmin") & filters.user(Var.ADMINS))
@new_task
async def add_admin_cmd(client, message: Message):
    try:
        args = message.text.split(maxsplit=1)
        if len(args) < 2:
            return await message.reply("<blockquote><b>Usage:</b> <code>/addadmin &lt;user_id or username&gt;</code></blockquote>")
        user = args[1].strip()
        if user.startswith("@"):
            try:
                user_obj = await client.get_users(user)
                user_id = user_obj.id
            except Exception:
                return await message.reply("<blockquote><b>Invalid username or user not found.</b></blockquote>")
        else:
            try:
                user_id = int(user)
            except Exception:
                return await message.reply("<blockquote><b>Invalid user ID.</b></blockquote>")
        await db.add_admin(user_id)
        if user_id not in Var.ADMINS:
            Var.ADMINS.append(user_id)
        await message.reply(f"<blockquote><b>Admin added:</b> <code>{user_id}</code></blockquote>")
    except Exception as e:
        await message.reply(f"<blockquote><b>Error:</b> {str(e)}</blockquote>")

@bot.on_message(filters.command("addbatch") & filters.user(Var.ADMINS))
@new_task
async def add_batch_cmd(client, message: Message):
    try:
        data = message.text[len("/addbatch"):].strip()
        sep = " - "
        if sep not in data:
            return await message.reply("<blockquote><b>Usage: /addbatch Anime Name - Torrent/Magnet Link</b></blockquote>")
        anime_name, torrent_url = map(str.strip, data.split(sep, 1))
        if not anime_name or not torrent_url:
            return await message.reply("<b><blockquote>Error: Both Anime Name and Torrent/Magnet Link are required.</b></blockquote>")

        ask_audio = await message.reply("<b><blockquote>Enter Audio (e.g. Japanese, English, Dual):</b></blockquote>")
        audio_msg = await bot.listen(
            chat_id=message.chat.id,
            filters=filters.text & filters.user(message.from_user.id),
            timeout=120
        )
        audio = audio_msg.text.strip() or "Japanese"

        await message.reply(
            f"<blockquote><b><i>Task Added Successfully!</i></b>\n\n"
            f"<b>    • Type :</b> Batch\n"
            f"<b>    • Task Name :</b> {anime_name}\n"
            f"<b>    • Audio :</b> {audio}</blockquote>"
        )

        await process_batch_anime(anime_name, torrent_url, audio)

    except Exception as e:
        await message.reply(f"<b>Error:</b> {e}")


@bot.on_message(filters.command("setffmpeg") & filters.user(Var.ADMINS))
@new_task
async def set_ffmpeg_cmd(client, message: Message):
    help_text = """
<b>Usage:</b> 
<code>/setffmpeg "Anime Name" - RESOLUTION_CONFIG ||| HDRIP_CONFIG</code>

<b>For resolution encoding, use these placeholders:</b>
• <code>{}</code> - Input file
• <code>{}</code> - Progress file
• <code>{}</code> - Resolution (will be auto-set)
• <code>{}</code> - Output file

<b>For HDRip, use these placeholders:</b>
• <code>{}</code> - Input file
• <code>{}</code> - Progress file
• <code>{}</code> - Output file

<b>Example with both configs:</b>
<code>/setffmpeg "Jujutsu Kaisen" - ffmpeg -i "{}" -progress "{}" -map 0:v -map 0:a -map 0:s -c:v libx264 -crf 24 -c:s copy -pix_fmt yuv420p -s {} -c:a libopus -preset veryfast -metadata title="YourTitle" "{}" -y ||| ffmpeg -i "{}" -progress "{}" -c copy -map 0:v -map 0:a -map 0:s -metadata title="YourTitle" "{}" -y</code>

<b>Note:</b> Use ||| to separate resolution and HDRip configs
"""

    try:
        text = message.text[len("/setffmpeg"):].strip()
        if " - " not in text:
            return await message.reply(help_text)

        anime_name, ffmpeg_configs = text.split(" - ", 1)
        anime_name = anime_name.strip()

        if "|||" in ffmpeg_configs:
            resolution_config, hdrip_config = ffmpeg_configs.split("|||", 1)
            resolution_config = resolution_config.strip()
            hdrip_config = hdrip_config.strip()

            if resolution_config.count("{}") != 4:
                return await message.reply("<b>Resolution config must have 4 placeholders {}</b>")
            if hdrip_config.count("{}") != 3:
                return await message.reply("<b>HDRip config must have 3 placeholders {}</b>")

            combined_config = f"{resolution_config} ||| {hdrip_config}"
        else:
            if ffmpeg_configs.count("{}") not in [3, 4]:
                return await message.reply("<b>Config must have 3 (HDRip) or 4 (Resolution) placeholders {}</b>")
            combined_config = ffmpeg_configs.strip()

        possible_names = await get_all_possible_anime_names(anime_name)
        for name in possible_names:
            await db.set_anime_ffmpeg(name, combined_config)
        await message.reply(
            f"<b>FFmpeg config set for:</b> <code>{anime_name}</code>\n"
            f"<b>Mapped variants:</b> <code>{', '.join(possible_names)}</code>\n"
            f"<b>Config:</b>\n<code>{combined_config}</code>"
        )
    except Exception as e:
        await message.reply(f"<b>Error:</b> {str(e)}")

@bot.on_message(filters.command("getffmpeg") & filters.user(Var.ADMINS))
@new_task
async def get_ffmpeg_cmd(client, message: Message):
    try:
        anime_name = message.text[len("/getffmpeg"):].strip()
        if not anime_name:
            return await message.reply(
                "<blockquote><b>Usage:</b>\n<code>/getffmpeg Anime Name</code></blockquote>"
            )

        possible_names = await get_all_possible_anime_names(anime_name)
        found = False
        reply_text = ""
        for name in possible_names:
            config = await db.get_anime_ffmpeg(name)
            if config:
                found = True
                reply_text += (
                    f"<blockquote><b>FFmpeg config for:</b> <code>{name}</code>\n\n"
                    f"<b>Config:</b>\n<code>{config}</code></blockquote>\n\n"
                )
        if not found:
            return await message.reply(
                f"<blockquote><b>No FFmpeg config found for:</b> <code>{anime_name}</code></blockquote>\n"
                f"<blockquote><b>Tried variants:</b> <code>{', '.join(possible_names)}</code></blockquote>"
            )
        reply_text += f"<blockquote><b>Tried variants:</b> <code>{', '.join(possible_names)}</code></blockquote>"
        await message.reply(reply_text)
    except Exception as e:
        await message.reply(f"<blockquote><b>Error:</b> {str(e)}</blockquote>")

@bot.on_message(filters.command("delffmpeg") & filters.user(Var.ADMINS))
@new_task
async def del_ffmpeg_cmd(client, message: Message):
    try:
        anime_name = message.text[len("/delffmpeg"):].strip()
        if not anime_name:
            return await message.reply(
                "<blockquote><b>Usage:</b>\n<code>/delffmpeg Anime Name</code></blockquote>"
            )

        possible_names = await get_all_possible_anime_names(anime_name)
        deleted = []
        for name in possible_names:
            result = await db.del_anime_ffmpeg(name)
            if result:
                deleted.append(name)
        if deleted:
            await message.reply(
                f"<blockquote><b>Deleted FFmpeg config for:</b> <code>{anime_name}</code></blockquote>\n"
                f"<blockquote><b>Mapped variants:</b> <code>{', '.join(deleted)}</code></blockquote>"
            )
        else:
            await message.reply(
                f"<blockquote><b>No FFmpeg config found for:</b> <code>{anime_name}</code></blockquote>\n"
                f"<blockquote><b>Tried variants:</b> <code>{', '.join(possible_names)}</code></blockquote>"
            )
    except Exception as e:
        await message.reply(f"<blockquote><b>Error:</b> {str(e)}</blockquote>")

@bot.on_message(filters.command("listffmpeg") & filters.user(Var.ADMINS))
@new_task
async def list_ffmpeg_cmd(client, message: Message):
    try:
        configs = await db.list_anime_ffmpeg()
        if not configs:
            return await message.reply(
                "<blockquote><b>No custom FFmpeg configs found.</b></blockquote>"
            )

        page = 1
        await send_ffmpeg_page(message, configs, page)

    except Exception as e:
        await message.reply(f"<blockquote><b>Error:</b> {str(e)}</blockquote>")


@bot.on_callback_query(filters.regex(r"^listffmpeg_(\d+)$"))
async def list_ffmpeg_callback(client, callback_query):
    try:
        page = int(callback_query.data.split("_")[1])
        configs = await db.list_anime_ffmpeg()
        if not configs:
            await callback_query.answer("No FFmpeg configs found!", show_alert=True)
            return

        await send_ffmpeg_page(callback_query.message, configs, page, is_callback=True)
        await callback_query.answer()
    except Exception as e:
        await callback_query.answer("Failed to update page.", show_alert=True)


async def send_ffmpeg_page(message, configs, page=1, is_callback=False):
    ITEMS_PER_PAGE = 5
    total_items = len(configs)
    total_pages = max(1, (total_items + ITEMS_PER_PAGE - 1) // ITEMS_PER_PAGE)
    page = max(1, min(page, total_pages))

    start_idx = (page - 1) * ITEMS_PER_PAGE
    end_idx = min(start_idx + ITEMS_PER_PAGE, total_items)
    current_items = configs[start_idx:end_idx]

    msg = f"<blockquote><b>Custom FFmpeg Configs (Page {page}/{total_pages}):</b></blockquote>\n\n"
    for name, config in current_items:
        msg += f"<blockquote>• <b>{name}</b>\n<code>{config}</code></blockquote>\n\n"

    buttons = []
    row = []
    if page > 1:
        row.append(InlineKeyboardButton("«", callback_data=f"listffmpeg_{page-1}"))
    if page < total_pages:
        row.append(InlineKeyboardButton("»", callback_data=f"listffmpeg_{page+1}"))
    if row:
        buttons.append(row)
    markup = InlineKeyboardMarkup(buttons) if buttons else None

    if is_callback:
        await edit_message_with_pic(message, msg, reply_markup=markup)
    else:
        await send_with_pic(message, msg, reply_markup=markup)

@bot.on_message(filters.command("setmangabanner") & filters.user(Var.ADMINS))
@new_task
async def set_manga_banner_cmd(client, message: Message):
    try:
        if message.reply_to_message and message.reply_to_message.photo:
            manga_name = message.text[len("/setmangabanner"):].strip()
            if not manga_name:
                return await message.reply("<blockquote><b>Usage when replying to photo:</b>\n<code>/setmangabanner Manga Name</code></blockquote>")

            banner_url = message.reply_to_message.photo.file_id
            
        else:
            text = message.text[len("/setmangabanner"):].strip()
            if " - " not in text:
                return await message.reply("<blockquote><b>Usage with URL:</b>\n<code>/setmangabanner Manga Name - Banner URL</code>\n\nOr reply to a photo with:\n<code>/setmangabanner Manga Name</code></blockquote>")

            manga_name, banner_url = text.split(" - ", 1)
            manga_name = manga_name.strip()
            banner_url = banner_url.strip()

        if not manga_name or not banner_url:
            return await message.reply("<blockquote><b>Please provide both the manga name and banner (URL or photo).</b></blockquote>")

        await db.set_manga_banner(manga_name, banner_url)

        if message.reply_to_message and message.reply_to_message.photo:
            await message.reply(f"<blockquote><b>Set banner for manga from replied photo:</b>\n<code>{manga_name}</code></blockquote>")
        else:
            await message.reply(f"<blockquote><b>Set banner for manga from URL:</b>\n<code>{manga_name}</code>\n\n<code>{banner_url}</code></blockquote>")
        
    except Exception as e:
        await message.reply(f"Error: {e}")

@bot.on_message(filters.command("viewmangabanner") & filters.user(Var.ADMINS))
@new_task
async def view_manga_banner_cmd(client, message: Message):
    try:
        manga_name = message.text[len("/viewmangabanner"):].strip()
        if not manga_name:
            return await message.reply("<blockquote><b>Usage: /viewmangabanner Manga Name</b></blockquote>")

        banner_url = await db.get_manga_banner(manga_name)
        if not banner_url:
            return await message.reply(f"<blockquote><b>No banner set for manga:</b> <code>{manga_name}</code></blockquote>")

        await message.reply_photo(
            photo=banner_url,
            caption=f"<blockquote><b>Banner for manga:</b> <code>{manga_name}</code></blockquote>"
        )
    except Exception as e:
        await message.reply(f"Error: {e}")

@bot.on_message(filters.command("delmangabanner") & filters.user(Var.ADMINS))
@new_task
async def del_manga_banner_cmd(client, message: Message):
    try:
        manga_name = message.text[len("/delmangabanner"):].strip()
        if not manga_name:
            return await message.reply("<blockquote><b>Usage: /delmangabanner Manga Name</b></blockquote>")

        await db.del_manga_banner(manga_name)
        await message.reply(f"<blockquote><b>Banner deleted for manga:</b> <code>{manga_name}</code></blockquote>")
    except Exception as e:
        await message.reply(f"Error: {e}")

@bot.on_message(filters.command("listmangabanners") & filters.user(Var.ADMINS))
@new_task
async def list_manga_banners_cmd(client, message: Message):
    try:
        banners = await db.list_manga_banners()
        if not banners:
            return await message.reply("<blockquote><b>No manga banners set.</b></blockquote>")

        msg = "<blockquote><b>Manga Banners:</b></blockquote>\n\n"
        for name, url in banners:
            msg += f"<blockquote>• <b>{name}</b>\n<code>{url}</code></blockquote>\n"

        await message.reply(msg, disable_web_page_preview=True)
    except Exception as e:
        await message.reply(f"Error: {e}")


@bot.on_message(filters.command(["addspecificmanga", "addspecifcmanga"]) & filters.user(Var.ADMINS))
@new_task
async def add_specific_manga_cmd(client, message: Message):
    try:
        text = message.text.split(maxsplit=1)
        if len(text) < 2 or not text[1].strip():
            return await message.reply("<blockquote><b>Usage:</b> <code>/addspecificmanga name1 | name2 | name3</code></blockquote>")

        names = [n.strip() for n in text[1].split('|') if n.strip()]
        if not names:
            return await message.reply("<blockquote><b>No valid manga names found.</b></blockquote>")

        added = []
        for nm in names:
            try:
                possible = await get_all_possible_anime_names(nm)
            except Exception:
                possible = [nm]
            for p in possible:
                await db.add_specific_manga(p)
            added.append(nm)

        await message.reply(
            f"<blockquote><b>Added to specific manga list:</b></blockquote>\n" + "\n".join([f"<blockquote>• <code>{a}</code></blockquote>" for a in added])
        )
        await db.set_manga_check_mode("specific_manga")
        await message.reply("<blockquote><b>Manga check mode set to: <code>specific_manga</code></b></blockquote>")

    except Exception as e:
        await message.reply(f"<blockquote><b>Error:</b> {str(e)}</b></blockquote>")


@bot.on_message(filters.command("listspecificmangas") & filters.user(Var.ADMINS))
@new_task
async def list_specific_mangas_cmd(client, message: Message):
    try:
        mangas = await db.list_specific_mangas()
        if not mangas:
            return await message.reply("<blockquote><b>No specific mangas set.</b></blockquote>")
        msg = "<blockquote><b>Specific Manga List:</b></blockquote>\n"
        for m in mangas:
            msg += f"<blockquote>• <code>{m}</code></blockquote>\n"
        await message.reply(msg)
    except Exception as e:
        await message.reply(f"<blockquote><b>Error:</b> {str(e)}</blockquote>")


@bot.on_message(filters.command("delspecificmanga") & filters.user(Var.ADMINS))
@new_task
async def del_specific_manga_cmd(client, message: Message):
    try:
        args = message.text.split(maxsplit=1)
        if len(args) < 2 or not args[1].strip():
            return await message.reply("<blockquote><b>Usage:</b> <code>/delspecificmanga Manga Name</code></blockquote>")
        name = args[1].strip()
        possible = await get_all_possible_anime_names(name)
        deleted = []
        for p in possible:
            await db.del_specific_manga(p)
            deleted.append(p)
        await message.reply(f"<blockquote><b>Deleted specific manga entries for:</b> <code>{name}</code></blockquote>\n<blockquote><b>Variants removed:</b> <code>{', '.join(deleted)}</code></blockquote>")
    except Exception as e:
        await message.reply(f"<blockquote><b>Error:</b> {str(e)}</blockquote>")


@bot.on_message(filters.command(["delallspecificmangas", "delallspecificmanga"]) & filters.user(Var.ADMINS))
@new_task
async def del_all_specific_mangas_cmd(client, message: Message):
    try:
        await db.delete_all_specific_mangas()
        await message.reply("<blockquote><b>All specific manga entries deleted.</b></blockquote>")
    except Exception as e:
        await message.reply(f"<blockquote><b>Error:</b> {str(e)}</blockquote>")

@bot.on_message(filters.command("setmanga") & filters.user(Var.ADMINS))
@new_task
async def set_manga_channel(client, message: Message):
    try:
        text = message.text[len("/setmanga"):].strip()
        if " - " not in text:
            return await message.reply("<blockquote><b>Usage: /setmanga <manga name> - <channel username or ID></b></blockquote>")

        manga_name, channel = text.split(" - ", 1)
        manga_name = manga_name.strip()
        channel = channel.strip()

        if not manga_name or not channel:
            return await message.reply("<blockquote><b>Please provide both the manga name and channel ID.</b></blockquote>")

        if channel.startswith("@"):
            final_channel = channel
        else:
            final_channel = int(channel)

        await db.add_manga_channel_mapping(manga_name, final_channel)
        await message.reply(f"<blockquote><b>Set channel for manga '{manga_name}' to '{channel}'</b></blockquote>")
        
    except Exception as e:
        await message.reply(f"Error: {e}")

@bot.on_message(filters.command("delmanga") & filters.user(Var.ADMINS))
@new_task
async def remove_manga_channel_cmd(client, message: Message):
    try:
        cmd_text = message.text.strip()
        if " - " in cmd_text:
            _, rest = cmd_text.split(maxsplit=1)
            manga_name, channel = map(str.strip, rest.split(" - ", 1))
        else:
            manga_name = cmd_text[len("/delmanga"):].strip()
            channel = None
        if not manga_name:
            return await message.reply("<blockquote><b>Usage: /delmanga manga name [- channel]</b></blockquote>")
        await db.remove_manga_channel_mapping(manga_name, channel)
        await message.reply(f"<blockquote><b>Removed mapping for manga '{manga_name}'{f' from {channel}' if channel else ''}</b></blockquote>")
    except Exception as e:
        await message.reply(f"Error: {e}")

@bot.on_message(filters.command("listmangas") & filters.user(Var.ADMINS))
@new_task
async def list_manga_channels(client, message: Message):
    try:
        manga_channels = await db.get_all_manga_channels()

        if not manga_channels:
            return await message.reply("<blockquote><b>No manga channels have been added yet.</blockquote></b>")

        response_text = "<blockquote><b>List of Manga Channels:</b></blockquote>\n\n"
        for manga, channel in manga_channels.items():
            response_text += f"<blockquote>• <b>{manga}</b> - <code>{channel}</code></blockquote>\n"

        await message.reply_text(response_text)

    except Exception as e:
        await message.reply(f"Error: {e}")


@bot.on_message(filters.command("sendanime") & filters.private & filters.user(Var.ADMINS))
@new_task
async def send_anime_to_main(client, message: Message):
    """Copy an already stored Telegram post to the currently configured main channel."""
    if not message.command or len(message.command) < 2:
        await message.reply_text(
            "<b>Usage:</b>\n<code>/sendanime https://t.me/c/CHANNEL_ID/MESSAGE_ID</code>\n\n"
            "Send a message link from the configured File Storage Channel."
        )
        return

    link = message.command[1].strip()
    match = re.fullmatch(
        r"(?:https?://)?t\.me/(?:c/(\d+)|([A-Za-z0-9_]{5,}))/(\d+)(?:\?.*)?",
        link
    )
    if not match:
        await message.reply_text(
            "Invalid Telegram message link.\n"
            "Example: <code>https://t.me/c/4389340053/599</code>"
        )
        return

    private_channel_id, public_username, raw_message_id = match.groups()
    message_id = int(raw_message_id)
    source_chat = int(f"-100{private_channel_id}") if private_channel_id else f"@{public_username}"

    try:
        status = await message.reply_text("Checking the storage post and destination channel...")
        source = await client.get_chat(source_chat)
        if int(source.id) != int(Var.FILE_STORE):
            await status.edit_text(
                "This link is not from the configured File Storage Channel.\n"
                f"Expected storage ID: <code>{Var.FILE_STORE}</code>\n"
                f"Received channel ID: <code>{source.id}</code>"
            )
            return

        stored_message = await client.get_messages(source.id, message_id)
        if not stored_message or getattr(stored_message, "empty", False):
            await status.edit_text("The storage message was not found. Check the message ID and bot access.")
            return

        if not any((
            stored_message.media,
            stored_message.text,
            stored_message.caption,
        )):
            await status.edit_text("The selected storage message has no copyable media or text.")
            return

        destination = int(Var.MAIN_CHANNEL)
        # copy_message validates the destination itself; avoid an extra GetFullChannel RPC.
        copied = await client.copy_message(
            chat_id=destination,
            from_chat_id=source.id,
            message_id=message_id
        )
        if not copied:
            await status.edit_text("Telegram did not confirm the copy. Check channel permissions.")
            return

        await status.edit_text(
            "<b>Anime copied successfully!</b>\n\n"
            f"Source: <code>{source.id}/{message_id}</code>\n"
            f"Destination: <code>{destination}</code>\n"
            "The existing stored post was copied without downloading or encoding."
        )
    except Exception as e:
        error_text = str(e)
        await message.reply_text(
            "<b>Could not copy the storage post.</b>\n"
            f"<code>{error_text[:900]}</code>\n\n"
            "Check that the bot can read the File Storage Channel and post in the Main Channel."
        )

@bot.on_message(filters.command("settings") & filters.user(Var.ADMINS))
@new_task
async def settings_cmd(client, message: Message):
    user_session = getattr(Var, "USER_SESSION", None)
    encoding = await db.get_encoding()
    low_end_rename = await db.get_low_end_rename()
    Var.LOW_END_RENAME = low_end_rename
    channel_creation = await db.get_channel_creation()
    mode = await db.get_mode()
    upload_mode = await db.get_upload_mode()
    low_end_rename = getattr(Var, "LOW_END_RENAME", False)
    manga_check_mode = await db.get_manga_check_mode()
    backup_channel = await db.get_backup_channel()
    backup_mode = await db.get_backup_mode()
    btns = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                f"Cʜᴀɴɴᴇʟ Cʀᴇᴀᴛɪᴏɴ {'Oɴ ✓' if channel_creation else 'Oғғ ✘'}",
                callback_data="toggle_channel_creation"
            ),
            InlineKeyboardButton(
                f"Eɴᴄᴏᴅɪɴɢ Sʏsᴛᴇᴍ {'Oɴ ✓' if encoding else 'Oғғ ✘'}",
                callback_data="toggle_encoding"
            )
        ],
        [
            InlineKeyboardButton(
                f"Lᴏᴡ-Eɴᴅ Rᴇɴᴀᴍᴇ {'Oɴ ✓' if low_end_rename else 'Oғғ ✘'}",
                callback_data="toggle_low_end_rename"
            ),
        ],
        [
            InlineKeyboardButton(
                f"Uᴘʟᴏᴀᴅ Mᴏᴅᴇ: {upload_mode.replace('_', ' ').title()}",
                callback_data="change_upload_mode"
            ),
            InlineKeyboardButton(
                f"Mᴏᴅᴇ: {mode.capitalize()}",
                callback_data="change_mode"
            ),
            InlineKeyboardButton(
                f"Manga Check: {manga_check_mode.replace('_', ' ').title()}",
                callback_data="change_manga_check_mode"
            )
        ],
        [InlineKeyboardButton(f"Backup Mode: {backup_mode.capitalize()}", callback_data="change_backup_mode")],
        [
            InlineKeyboardButton("Change Channels", callback_data="change_channels")
        ],
        [
        InlineKeyboardButton("FFᴍᴘᴇɢ Cᴏɴғɪɢs", callback_data="ffmpeg_configs")
        ]
    ])
    text = "<blockquote><b>Settings Panel</blockquote>\n<blockquote>Toggle features below:</b></blockquote>"
    if not user_session:
        text += "<blockquote><b>\n⚠️ <b>USER_SESSION not found!</b>\nPlease enter the user session in <code>config.env</code> to enable this option.</b></blockquote>"
    await send_with_pic(message, text, reply_markup=btns)
    
@bot.on_callback_query(filters.regex(r"^change_channels$"))
async def change_channels_cb(client, callback_query):
    try:
        main = await db.get_main_channel() or getattr(Var, "MAIN_CHANNEL", None)
    except Exception:
        main = getattr(Var, "MAIN_CHANNEL", None)
    try:
        backup = await db.get_backup_channel() or getattr(Var, "BACKUP_CHANNEL", None)
    except Exception:
        backup = getattr(Var, "BACKUP_CHANNEL", None)
    try:
        logc = await db.get_log_channel() or getattr(Var, "LOG_CHANNEL", None)
    except Exception:
        logc = getattr(Var, "LOG_CHANNEL", None)
    try:
        filestore = await db.get_file_store() or getattr(Var, "FILE_STORE", None)
    except Exception:
        filestore = getattr(Var, "FILE_STORE", None)
    try:
        backup_filestore = await db.get_backup_file_store() or getattr(Var, "BACKUP_FILE_STORE", None)
    except Exception:
        backup_filestore = getattr(Var, "BACKUP_FILE_STORE", None)

    def fmt(v):
        if v is None or v == "" or v == 0:
            return "<i>Not set</i>"
        return f"<code>{v}</code>"

    text = (
        "<b>Channel Settings</b>\n\n"
        f"• Main Channel: {fmt(main)}\n"
        f"• Backup Channel: {fmt(backup)}\n"
        f"• Log Channel: {fmt(logc)}\n"
        f"• File Store: {fmt(filestore)}\n"
        f"• Backup File Store: {fmt(backup_filestore)}\n\n"
        "Tap a button below to change the corresponding channel. You can forward any message from the channel or send its @username or numeric id when prompted."
    )

    btns = InlineKeyboardMarkup([
        [InlineKeyboardButton("Main", callback_data="set_channel_main"), InlineKeyboardButton("Backup", callback_data="set_channel_backup")],
        [InlineKeyboardButton("Log", callback_data="set_channel_log"), InlineKeyboardButton("File Store", callback_data="set_channel_filestore")],
        [InlineKeyboardButton("Backup File Store", callback_data="set_channel_backupfilestore")],
        [InlineKeyboardButton("« Back", callback_data="settings_back")]
    ])

    await edit_callback_with_pic(callback_query, text, btns)


@bot.on_callback_query(filters.regex(r"^set_channel_(main|backup|log|filestore|backupfilestore)$"))
async def set_channel_choice_cb(client, callback_query):
    target = callback_query.data.split("_")[-1]
    user_id = callback_query.from_user.id

    awaiting_manual_dub[user_id] = {"action": "set_channel", "target": target}

    text = (
        f"<b>Set {target.replace('backupfilestore', 'backup file store').replace('filestore','file store').title()}</b>\n\n"
        "Forward a message from the channel you want to set, or send the channel @username or numeric id (e.g. -1001234567890).\n\n"
        "Send <code>/cancel</code> to abort."
    )

    btns = InlineKeyboardMarkup([[InlineKeyboardButton("Cancel", callback_data="settings_back")]])
    try:
        await edit_callback_with_pic(callback_query, text, btns)
    except Exception:
        try:
            await callback_query.answer("Open your private chat and send the channel info.", show_alert=True)
        except Exception:
            pass
    
@bot.on_callback_query(filters.regex(r"^ffmpeg_configs$"))
async def ffmpeg_configs_cb(client, callback_query):
    config_keys = [
        "LOW_END_FFMPEG", "FFCODE_HDRi", "FFCODE_1080",
        "FFCODE_720", "FFCODE_480", "FFCODE_360", "FFCODE_240", "FFCODE_144"
    ]
    
    msg = "<blockquote><b>Click the button below to change your ffmpeg code:</b></blockquote>\n\n"
    for key in config_keys:
        db_val = await db.get_global_ffmpeg(key)
        val = db_val if db_val else getattr(Var, key, "Not Set")
        msg += f""

    btns = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("LOW END", callback_data="ffmpeg_edit_LOW_END_FFMPEG"), 
        ],
        [
            InlineKeyboardButton("144p", callback_data="ffmpeg_edit_FFCODE_144"),
            InlineKeyboardButton("240p", callback_data="ffmpeg_edit_FFCODE_240"),
            InlineKeyboardButton("360p", callback_data="ffmpeg_edit_FFCODE_360"),
        ],
        [
            InlineKeyboardButton("480p", callback_data="ffmpeg_edit_FFCODE_480"),
            InlineKeyboardButton("720p", callback_data="ffmpeg_edit_FFCODE_720"),
            InlineKeyboardButton("1080p", callback_data="ffmpeg_edit_FFCODE_1080"),
            InlineKeyboardButton("HDRi", callback_data="ffmpeg_edit_FFCODE_HDRi"),
        ],
        [InlineKeyboardButton("«", callback_data="settings_back")]
    ])
    
    await edit_callback_with_pic(callback_query, msg, btns)

@bot.on_callback_query(filters.regex(r"^ffmpeg_edit_(.+)$")) 
async def ffmpeg_edit_cb(client, callback_query):
    config_key = callback_query.data.split("_", 2)[2]
    
    db_val = await db.get_global_ffmpeg(config_key) 
    current_val = db_val if db_val else getattr(Var, config_key, "")
    user_id = callback_query.from_user.id
    
    await edit_callback_with_pic(
        callback_query,
        f"<blockquote><b>Send new FFmpeg config for <code>{config_key}</code>:</b></blockquote>\n\n<code>{current_val}</code>",
        None
    )

    try:
        response = await client.listen(
            chat_id=callback_query.message.chat.id,
            filters=filters.text & filters.user(user_id),
            timeout=60
        )

        if response:
            new_config = response.text.strip()
            
            await db.set_global_ffmpeg(config_key, new_config)
            setattr(Var, config_key, new_config)
            
            await client.send_message(
                chat_id=callback_query.message.chat.id,
                text=f"<blockquote><b>FFmpeg config for <code>{config_key}</code> updated!</b></blockquote>",
                reply_to_message_id=response.id
            )

            await ffmpeg_configs_cb(client, callback_query)

    except TimeoutError:
        await client.send_message(
            chat_id=callback_query.message.chat.id,
            text=f"<blockquote><b>FFmpeg config edit for <code>{config_key}</code> cancelled (timeout).</b></blockquote>"
        )

@bot.on_callback_query(filters.regex(r"^change_upload_mode$"))
async def change_upload_mode_cb(client, callback_query):
    upload_mode = await db.get_upload_mode()
    btns = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                "Hɪɢʜ Eɴᴅ" + (" ✓" if upload_mode == "high_end" else ""),
                callback_data="set_upload_high"
            ),
            InlineKeyboardButton(
                "Lᴏᴡ Eɴᴅ" + (" ✓" if upload_mode == "low_end" else ""),
                callback_data="set_upload_low"
            )
        ],
        [InlineKeyboardButton("« Bᴀᴄᴋ", callback_data="settings_back")]
    ])
    await edit_callback_with_pic(callback_query, "<blockquote><b>Select Upload Mode:</b></blockquote>\n\n<blockquote><b>High End:</b> Normal encoding process\n<b>Low End:</b> Multiple quality downloads without encoding</blockquote>", btns)


@bot.on_callback_query(filters.regex(r"^change_backup_mode$"))
async def change_backup_mode_cb(client, callback_query):
    try:
        current = await db.get_backup_mode()
    except Exception:
        current = getattr(Var, 'BACKUP_MODE', 'archive')
    btns = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("Archive" + (" ✓" if current == "archive" else ""), callback_data="set_backup_mode_archive"),
            InlineKeyboardButton("Sep" + (" ✓" if current == "sep" else ""), callback_data="set_backup_mode_sep"),
        ],
        [InlineKeyboardButton("« Back", callback_data="settings_back")]
    ])
    await edit_callback_with_pic(callback_query, "<blockquote><b>Select Backup Mode:</b></blockquote>", btns)


@bot.on_callback_query(filters.regex(r"^set_backup_mode_(archive|sep)$"))
async def set_backup_mode_cb(client, callback_query):
    mode = callback_query.data.split("_")[-1]
    try:
        await db.set_backup_mode(mode)
        await callback_query.answer(f"Backup mode set to {mode}", show_alert=True)
    except Exception as e:
        await callback_query.answer(f"Failed to set backup mode: {e}", show_alert=True)
    await settings_back_cb(client, callback_query)


@bot.on_callback_query(filters.regex(r"^change_manga_check_mode$"))
async def change_manga_check_mode_cb(client, callback_query):
    current = await db.get_manga_check_mode()
    btns = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("Latest" + (" ✓" if current == "latest" else ""), callback_data="set_manga_mode_latest"),
            InlineKeyboardButton("Specific Manga" + (" ✓" if current == "specific_manga" else ""), callback_data="set_manga_mode_specific")
        ],
        [InlineKeyboardButton("« Bᴀᴄᴋ", callback_data="settings_back")]
    ])
    await edit_callback_with_pic(callback_query, "<blockquote><b>Select Manga Check Mode:</b></blockquote>", btns)


@bot.on_callback_query(filters.regex(r"^set_manga_mode_(latest|specific)$"))
async def set_manga_mode_cb(client, callback_query):
    mode = callback_query.data.split("_")[-1]
    mode = "specific_manga" if mode == "specific" else "latest"
    await db.set_manga_check_mode(mode)
    await callback_query.answer(f"Manga check mode set to {mode.replace('_', ' ').title()}", show_alert=True)
    await settings_back_cb(client, callback_query)

@bot.on_callback_query(filters.regex(r"^toggle_low_end_rename$"))
async def toggle_low_end_rename_cb(client, callback_query):
    current = await db.get_low_end_rename()
    new_value = not current
    await db.set_low_end_rename(new_value)
    Var.LOW_END_RENAME = new_value

    encoding = await db.get_encoding()
    channel_creation = await db.get_channel_creation()
    mode = await db.get_mode()
    upload_mode = await db.get_upload_mode()
    user_session = getattr(Var, "USER_SESSION", None)
    manga_check_mode = await db.get_manga_check_mode()
    backup_mode = await db.get_backup_mode()
    backup_channel = await db.get_backup_channel()
    backup_mode = await db.get_backup_mode()
    
    btns = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                f"Cʜᴀɴɴᴇʟ Cʀᴇᴀᴛɪᴏɴ {'Oɴ ✓' if channel_creation else 'Oғғ ✘'}",
                callback_data="toggle_channel_creation"
            ),
            InlineKeyboardButton(
                f"Eɴᴄᴏᴅɪɴɢ Sʏsᴛᴇᴍ {'Oɴ ✓' if encoding else 'Oғғ ✘'}",
                callback_data="toggle_encoding"
            )
        ],
        [
            InlineKeyboardButton(
                f"Lᴏᴡ-Eɴᴅ Rᴇɴᴀᴍᴇ {'Oɴ ✓' if new_value else 'Oғғ ✘'}",
                callback_data="toggle_low_end_rename"
            ),
        ],
        [
            InlineKeyboardButton(
                f"Uᴘʟᴏᴀᴅ Mᴏᴅᴇ: {upload_mode.replace('_', ' ').title()}",
                callback_data="change_upload_mode"
            ),
            InlineKeyboardButton(
                f"Mᴏᴅᴇ: {mode.capitalize()}",
                callback_data="change_mode"
            ),
            InlineKeyboardButton(
                f"Manga Check: {manga_check_mode.replace('_', ' ').title()}",
                callback_data="change_manga_check_mode"
            )
        ],
        [InlineKeyboardButton(f"Backup Mode: {backup_mode.capitalize()}", callback_data="change_backup_mode")],
        [
            InlineKeyboardButton("Change Channels", callback_data="change_channels")
        ],
        [
        InlineKeyboardButton("FFᴍᴘᴇɢ Cᴏɴғɪɢs", callback_data="ffmpeg_configs")
        ]
    ])
    
    text = "<blockquote><b>Settings Panel</blockquote>\n<blockquote>Toggle features below:</b></blockquote>"
    if not user_session:
        text += "<blockquote><b>\n⚠️ <b>USER_SESSION not found!</b>\nPlease enter the user session in <code>config.env</code> to enable this option.</b></blockquote>"

    await edit_callback_with_pic(callback_query, text, btns)
    
    await callback_query.answer(
        f"Low-End Rename {'enabled' if new_value else 'disabled'}",
        show_alert=True
    )

@bot.on_callback_query(filters.regex(r"^set_upload_(high|low)$")) 
async def set_upload_mode_cb(client, callback_query):
    mode = callback_query.data.split("_")[-1]
    mode = f"{mode}_end"
    await db.set_upload_mode(mode)
    await callback_query.answer(f"Upload mode set to {mode.replace('_', ' ').title()}", show_alert=True)
    await settings_back_cb(client, callback_query)

@bot.on_callback_query(filters.regex(r"^toggle_encoding$"))
async def toggle_encoding_cb(client, callback_query):
    current = await db.get_encoding()
    new_value = not current
    await db.set_encoding(new_value)
    encoding = new_value
    user_session = getattr(Var, "USER_SESSION", None)
    encoding = await db.get_encoding()
    low_end_rename = await db.get_low_end_rename()
    Var.LOW_END_RENAME = low_end_rename
    channel_creation = await db.get_channel_creation()
    mode = await db.get_mode()
    upload_mode = await db.get_upload_mode()
    low_end_rename = getattr(Var, "LOW_END_RENAME", False)
    manga_check_mode = await db.get_manga_check_mode()
    backup_mode = await db.get_backup_mode()
    btns = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                f"Cʜᴀɴɴᴇʟ Cʀᴇᴀᴛɪᴏɴ {'Oɴ ✓' if channel_creation else 'Oғғ ✘'}",
                callback_data="toggle_channel_creation"
            ),
            InlineKeyboardButton(
                f"Eɴᴄᴏᴅɪɴɢ Sʏsᴛᴇᴍ {'Oɴ ✓' if encoding else 'Oғғ ✘'}",
                callback_data="toggle_encoding"
            )
        ],
        [
            InlineKeyboardButton(
                f"Lᴏᴡ-Eɴᴅ Rᴇɴᴀᴍᴇ {'Oɴ ✓' if low_end_rename else 'Oғғ ✘'}",
                callback_data="toggle_low_end_rename"
            ),
        ],
        [
            InlineKeyboardButton(
                f"Uᴘʟᴏᴀᴅ Mᴏᴅᴇ: {upload_mode.replace('_', ' ').title()}",
                callback_data="change_upload_mode"
            ),
            InlineKeyboardButton(
                f"Mᴏᴅᴇ: {mode.capitalize()}",
                callback_data="change_mode"
            ),
            InlineKeyboardButton(
                f"Manga Check: {manga_check_mode.replace('_', ' ').title()}",
                callback_data="change_manga_check_mode"
            )
        ],
        [InlineKeyboardButton(f"Backup Mode: {backup_mode.capitalize()}", callback_data="change_backup_mode")],
        [
            InlineKeyboardButton("Change Channels", callback_data="change_channels")
        ],
        [
        InlineKeyboardButton("FFᴍᴘᴇɢ Cᴏɴғɪɢs", callback_data="ffmpeg_configs")
        ]
    ])
    text = "<blockquote><b>Settings Panel</blockquote>\n<blockquote>Toggle features below:</b></blockquote>"
    user_session = getattr(Var, "USER_SESSION", None)
    if not user_session:
        text += "<blockquote><b>\n⚠️ <b>USER_SESSION not found!</b>\nPlease enter the user session in <code>config.env</code> to enable this option.</b></blockquote>"
    await edit_callback_with_pic(callback_query, text, btns)

@bot.on_callback_query(filters.regex(r"^change_mode$"))
async def change_mode_cb(client, callback_query):
    mode = await db.get_mode()
    btns = InlineKeyboardMarkup([
        [InlineKeyboardButton("Aɴɪᴍᴇ" + (" ✓" if mode == "anime" else ""), callback_data="set_mode_anime"),
        InlineKeyboardButton("Mᴀɴɢᴀ" + (" ✓" if mode == "manga" else ""), callback_data="set_mode_manga")],
        [InlineKeyboardButton("Bᴀᴄᴋ", callback_data="settings_back")]
    ])
    await edit_callback_with_pic(callback_query, "<b>Select Mode:</b>", btns)

@bot.on_callback_query(filters.regex(r"^set_mode_(anime|manga)$"))
async def set_mode_cb(client, callback_query):
    mode = callback_query.data.split("_")[-1]
    await db.set_mode(mode)
    user_session = getattr(Var, "USER_SESSION", None)
    encoding = await db.get_encoding()
    low_end_rename = await db.get_low_end_rename()
    Var.LOW_END_RENAME = low_end_rename
    channel_creation = await db.get_channel_creation()
    mode = await db.get_mode()
    upload_mode = await db.get_upload_mode()
    low_end_rename = getattr(Var, "LOW_END_RENAME", False)
    manga_check_mode = await db.get_manga_check_mode()
    backup_mode = await db.get_backup_mode()
    btns = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                f"Cʜᴀɴɴᴇʟ Cʀᴇᴀᴛɪᴏɴ {'Oɴ ✓' if channel_creation else 'Oғғ ✘'}",
                callback_data="toggle_channel_creation"
            ),
            InlineKeyboardButton(
                f"Eɴᴄᴏᴅɪɴɢ Sʏsᴛᴇᴍ {'Oɴ ✓' if encoding else 'Oғғ ✘'}",
                callback_data="toggle_encoding"
            )
        ],
        [
            InlineKeyboardButton(
                f"Lᴏᴡ-Eɴᴅ Rᴇɴᴀᴍᴇ {'Oɴ ✓' if low_end_rename else 'Oғғ ✘'}",
                callback_data="toggle_low_end_rename"
            ),
        ],
        [
            InlineKeyboardButton(
                f"Uᴘʟᴏᴀᴅ Mᴏᴅᴇ: {upload_mode.replace('_', ' ').title()}",
                callback_data="change_upload_mode"
            ),
            InlineKeyboardButton(
                f"Mᴏᴅᴇ: {mode.capitalize()}",
                callback_data="change_mode"
            ),
            InlineKeyboardButton(
                f"Manga Check: {manga_check_mode.replace('_', ' ').title()}",
                callback_data="change_manga_check_mode"
            )
        ],
        [InlineKeyboardButton(f"Backup Mode: {backup_mode.capitalize()}", callback_data="change_backup_mode")],
        [
            InlineKeyboardButton("Change Channels", callback_data="change_channels")
        ],
        [
        InlineKeyboardButton("FFᴍᴘᴇɢ Cᴏɴғɪɢs", callback_data="ffmpeg_configs")
        ]
    ])
    text = "<blockquote><b>Settings Panel</blockquote>\n<blockquote>Toggle features below:</b></blockquote>"
    await edit_callback_with_pic(callback_query, text, btns)

@bot.on_callback_query(filters.regex(r"^settings_back$"))
async def settings_back_cb(client, callback_query):
    user_session = getattr(Var, "USER_SESSION", None)
    encoding = await db.get_encoding()
    low_end_rename = await db.get_low_end_rename()
    Var.LOW_END_RENAME = low_end_rename
    channel_creation = await db.get_channel_creation()
    mode = await db.get_mode()
    upload_mode = await db.get_upload_mode()
    low_end_rename = getattr(Var, "LOW_END_RENAME", False)
    manga_check_mode = await db.get_manga_check_mode()
    backup_mode = await db.get_backup_mode()
    btns = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                f"Cʜᴀɴɴᴇʟ Cʀᴇᴀᴛɪᴏɴ {'Oɴ ✓' if channel_creation else 'Oғғ ✘'}",
                callback_data="toggle_channel_creation"
            ),
            InlineKeyboardButton(
                f"Eɴᴄᴏᴅɪɴɢ Sʏsᴛᴇᴍ {'Oɴ ✓' if encoding else 'Oғғ ✘'}",
                callback_data="toggle_encoding"
            )
        ],
        [
            InlineKeyboardButton(
                f"Lᴏᴡ-Eɴᴅ Rᴇɴᴀᴍᴇ {'Oɴ ✓' if low_end_rename else 'Oғғ ✘'}",
                callback_data="toggle_low_end_rename"
            ),
        ],
        [
            InlineKeyboardButton(
                f"Uᴘʟᴏᴀᴅ Mᴏᴅᴇ: {upload_mode.replace('_', ' ').title()}",
                callback_data="change_upload_mode"
            ),
            InlineKeyboardButton(
                f"Mᴏᴅᴇ: {mode.capitalize()}",
                callback_data="change_mode"
            ),
            InlineKeyboardButton(
                f"Manga Check: {manga_check_mode.replace('_', ' ').title()}",
                callback_data="change_manga_check_mode"
            )
        ],
        [InlineKeyboardButton(f"Backup Mode: {backup_mode.capitalize()}", callback_data="change_backup_mode")],
        [
            InlineKeyboardButton("Change Channels", callback_data="change_channels")
        ],
        [
        InlineKeyboardButton("FFᴍᴘᴇɢ Cᴏɴғɪɢs", callback_data="ffmpeg_configs")
        ]
    ])
    text = "<blockquote><b>Settings Panel</blockquote>\n<blockquote>Toggle features below:</b></blockquote>"
    user_session = getattr(Var, "USER_SESSION", None)
    if not user_session:
        text += "<blockquote><b>\n⚠️ <b>USER_SESSION not found!</b>\nPlease enter the user session in <code>config.env</code> to enable this option.</b></blockquote>"
    await edit_callback_with_pic(callback_query, text, btns)

@bot.on_callback_query(filters.regex(r"^change_mode$"))
async def change_mode_cb(client, callback_query):
    mode = await db.get_mode()
    btns = InlineKeyboardMarkup([
        [InlineKeyboardButton("Aɴɪᴍᴇ" + (" ✓" if mode == "anime" else ""), callback_data="set_mode_anime"),
         InlineKeyboardButton("Mᴀɴɢᴀ" + (" ✓" if mode == "manga" else ""), callback_data="set_mode_manga")],
        [InlineKeyboardButton("« Bᴀᴄᴋ", callback_data="settings_back")]
    ])
    await edit_callback_with_pic(callback_query, "<blockquote><b>Select Mode:</b></blockquote>", btns)

@bot.on_callback_query(filters.regex(r"^toggle_channel_creation$"))
async def toggle_channel_creation_cb(client, callback_query):
    user_session = getattr(Var, "USER_SESSION", None)
    if not user_session:
        await callback_query.answer(
            "USER_SESSION not found! Please enter the user session in config.env to enable this option.",
            show_alert=True
        )
        return
    current = await db.get_channel_creation()
    await db.set_channel_creation(not current)
    channel_creation = not current
    user_session = getattr(Var, "USER_SESSION", None)
    encoding = await db.get_encoding()
    low_end_rename = await db.get_low_end_rename()
    Var.LOW_END_RENAME = low_end_rename
    mode = await db.get_mode()
    upload_mode = await db.get_upload_mode()
    low_end_rename = getattr(Var, "LOW_END_RENAME", False)
    manga_check_mode = await db.get_manga_check_mode()
    backup_mode = await db.get_backup_mode()
    btns = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(
                f"Cʜᴀɴɴᴇʟ Cʀᴇᴀᴛɪᴏɴ {'Oɴ ✓' if channel_creation else 'Oғғ ✘'}",
                callback_data="toggle_channel_creation"
            ),
            InlineKeyboardButton(
                f"Eɴᴄᴏᴅɪɴɢ Sʏsᴛᴇᴍ {'Oɴ ✓' if encoding else 'Oғғ ✘'}",
                callback_data="toggle_encoding"
            )
        ],
        [
            InlineKeyboardButton(
                f"Lᴏᴡ-Eɴᴅ Rᴇɴᴀᴍᴇ {'Oɴ ✓' if low_end_rename else 'Oғғ ✘'}",
                callback_data="toggle_low_end_rename"
            ),
        ],
        [
            InlineKeyboardButton(
                f"Uᴘʟᴏᴀᴅ Mᴏᴅᴇ: {upload_mode.replace('_', ' ').title()}",
                callback_data="change_upload_mode"
            ),
            InlineKeyboardButton(
                f"Mᴏᴅᴇ: {mode.capitalize()}",
                callback_data="change_mode"
            ),
            InlineKeyboardButton(
                f"Manga Check: {manga_check_mode.replace('_', ' ').title()}",
                callback_data="change_manga_check_mode"
            )
        ],
        [InlineKeyboardButton(f"Backup Mode: {backup_mode.capitalize()}", callback_data="change_backup_mode")],
        [
            InlineKeyboardButton("Change Channels", callback_data="change_channels")
        ],
        [
        InlineKeyboardButton("FFᴍᴘᴇɢ Cᴏɴғɪɢs", callback_data="ffmpeg_configs")
        ]
    ])
    text = "<blockquote><b>Settings Panel</blockquote>\n<blockquote>Toggle features below:</b></blockquote>"
    if not user_session:
        text += "<blockquote><b>\n⚠️ <b>USER_SESSION not found!</b>\nPlease enter the user session in <code>config.env</code> to enable this option.</b></blockquote>"
    await edit_callback_with_pic(callback_query, text, btns)

@bot.on_message(filters.command("addfsub") & filters.user(Var.ADMINS))
@new_task
async def add_fsub_cmd(client, message: Message):
    args = message.text.split(maxsplit=1)
    if len(args) < 2:
        return await message.reply("<blockquote><b>Usage:</b> <code>/addfsub &lt;channel_id&gt;</code></blockquote>")
    try:
        channel_id = int(args[1])
        await db.add_fsub(channel_id)
        await update_fsub_chats_var()
        await message.reply(f"<blockquote><b>Force-sub channel added:</b> <code>{channel_id}</code></blockquote>")
    except Exception as e:
        await message.reply(f"Error: {e}")

@bot.on_message(filters.command("delfsub") & filters.user(Var.ADMINS))
@new_task
async def del_fsub_cmd(client, message: Message):
    args = message.text.split(maxsplit=1)
    if len(args) < 2:
        return await message.reply("<blockquote><b>Usage:</b> <code>/delfsub &lt;channel_id&gt;</code></blockquote>")
    try:
        channel_id = int(args[1])
        await db.del_fsub(channel_id)
        await update_fsub_chats_var()
        await message.reply(f"<blockquote><b>Force-sub channel removed:</b> <code>{channel_id}</code></blockquote>")
    except Exception as e:
        await message.reply(f"Error: {e}")

@bot.on_message(filters.command("listfsubs") & filters.user(Var.ADMINS))
@new_task
async def list_fsubs_cmd(client, message: Message):
    try:
        channels = await db.list_fsubs()
        if not channels:
            return await message.reply("<blockquote><b>No force-sub channels set.</b></blockquote>")
        msg = "<blockquote><b>Force-sub Channels:</b></blockquote>\n"
        for ch in channels:
            msg += f"<code>{ch}</code>\n"
        await message.reply(msg)
    except Exception as e:
        await message.reply(f"Error: {e}")


@bot.on_message(filters.command('ping') & user(Var.ADMINS))
@new_task
async def ping_cmd(client, message):
    now = datetime.now()
    try:
        uptime = get_readable_time((now - bot.start_time_helper.start_time).total_seconds())
    except Exception:
        uptime = "N/A"
    ping = await get_ping(bot)
    db_response_time = await get_db_response_time()
    stats_text = (
        f"<b><blockquote>Bot Uptime: {uptime}\n"
        f"Ping: {ping} ms\n"
        f"Database Response Time: {db_response_time} ms</blockquote></b>\n"
    )
    await message.reply(stats_text)


@bot.on_message(filters.command("delallffmpeg") & filters.user(Var.ADMINS))
@new_task
async def del_all_ffmpeg_cmd(client, message: Message):
    try:
        await db.delete_all_ffmpeg_configs()
        await message.reply("<blockquote><b>All FFmpeg configs deleted!</b></blockquote>")
    except Exception as e:
        await message.reply(f"<blockquote><b>Error:</b> {str(e)}</blockquote>")


@bot.on_message(filters.command("delallanimes") & filters.user(Var.ADMINS))
@new_task
async def del_all_anime_cmd(client, message: Message):
    try:
        await db.delete_all_anime_mappings()
        await message.reply("<blockquote><b>All anime mappings deleted!</b></blockquote>")
    except Exception as e:
        await message.reply(f"<blockquote><b>Error:</b> {str(e)}</blockquote>")


@bot.on_message(filters.command("delallbanners") & filters.user(Var.ADMINS))
@new_task
async def del_all_banner_cmd(client, message: Message):
    try:
        await db.delete_all_anime_banners()
        await message.reply("<blockquote><b>All anime banners deleted!</b></blockquote>")
    except Exception as e:
        await message.reply(f"<blockquote><b>Error:</b> {str(e)}</blockquote>")


@bot.on_message(filters.command("viewbanner") & filters.user(Var.ADMINS))
@new_task
async def view_banner_cmd(client, message: Message):
    anime_name = message.text[len("/viewbanner"):].strip()
    if not anime_name:
        return await message.reply("<blockquote><b>Usage: /viewbanner Anime Name</b></blockquote>")
    banner_url = await db.get_anime_banner(anime_name)
    if not banner_url:
        return await message.reply(f"<blockquote><b>No banner set for:</b> <code>{anime_name}</code></blockquote>")
    await message.reply_photo(photo=banner_url, caption=f"<blockquote><b>Banner for:</b> <code>{anime_name}</code></blockquote>")


@bot.on_message(filters.command("broadcast") & filters.user(Var.ADMINS))
@new_task
async def broadcast_cmd(client, message: Message):
    if not message.reply_to_message:
        return await message.reply("<blockquote><b>Reply to a message to broadcast it to all users.</b></blockquote>")
    try:
        users = await db.get_all_users() if hasattr(db, 'get_all_users') else []
        if not users:
            return await message.reply("<blockquote><b>No users found in database.</b></blockquote>")
        sent = 0
        failed = 0
        for user_id in users:
            try:
                await client.copy_message(chat_id=user_id, from_chat_id=message.chat.id, message_id=message.reply_to_message.id)
                sent += 1
            except Exception:
                failed += 1
        await message.reply(f"<blockquote><b>Broadcast finished!\nSent: {sent}\nFailed: {failed}</b></blockquote>")
    except Exception as e:
        await message.reply(f"<blockquote><b>Error:</b> {str(e)}</blockquote>")

@bot.on_message(filters.command("setschedule") & filters.user(Var.ADMINS))
@new_task
async def set_schedule_cmd(client, message: Message):
    from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton
    status = "Oɴ" if Var.SEND_SCHEDULE else "Oғғ"
    btns = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("Oɴ ✓" if Var.SEND_SCHEDULE else "Oɴ", callback_data="schedule_on"),
            InlineKeyboardButton("Oғғ ✘" if not Var.SEND_SCHEDULE else "Oғғ", callback_data="schedule_off"),
        ]
    ])
    await send_with_pic(message, f"<blockquote><b>Current Schedule Status: <code>{status}</code>\n\nChoose ON or OFF:</b></blockquote>", reply_markup=btns)

@bot.on_callback_query(filters.regex(r"^schedule_(on|off)$"))
async def schedule_callback(client, callback_query):
    if callback_query.data == "schedule_on":
        Var.SEND_SCHEDULE = True
        await db.set_send_schedule(True)
        await callback_query.answer("Schedule set to ON", show_alert=True)
        await edit_callback_with_pic(callback_query, "<blockquote><b>Schedule is now ON.</b></blockquote>")
    elif callback_query.data == "schedule_off":
        Var.SEND_SCHEDULE = False
        await db.set_send_schedule(False)
        await callback_query.answer("Schedule set to OFF", show_alert=True)
        await edit_callback_with_pic(callback_query, "<blockquote><b>Schedule is now OFF.</b></blockquote>")

@bot.on_message(filters.command("setstartpic") & filters.user(Var.ADMINS))
@new_task
async def set_start_pic_cmd(client, message: Message):
    try:
        if message.reply_to_message and message.reply_to_message.photo:
            photo = message.reply_to_message.photo
            Var.START_PHOTO = photo.file_id
            if hasattr(db, "set_start_photo"):
                await db.set_start_photo(photo.file_id)
            await message.reply("<blockquote><b>Start photo set from replied photo!</b></blockquote>")
        else:
            args = message.text.split(maxsplit=1)
            if len(args) < 2:
                return await message.reply("<blockquote><b>Reply to a photo or use:</b> <code>/setstartpic &lt;url&gt;</code></blockquote>")
            Var.START_PHOTO = args[1].strip()
            if hasattr(db, "set_start_photo"):
                await db.set_start_photo(Var.START_PHOTO)
            await message.reply("<blockquote><b>Start photo set from URL!</b></blockquote>")
    except Exception as e:
        await message.reply(f"Error: {e}")


@bot.on_message(filters.command("setschedulepic") & filters.user(Var.ADMINS))
@new_task
async def set_schedule_pic_cmd(client, message: Message):
    try:
        if message.reply_to_message and message.reply_to_message.photo:
            photo = message.reply_to_message.photo
            Var.SCHEDULE_PHOTO = photo.file_id
            if hasattr(db, "set_schedule_photo"):
                await db.set_schedule_photo(photo.file_id)
            await message.reply("<blockquote><b>Schedule photo set from replied photo!</b></blockquote>")
        else:
            args = message.text.split(maxsplit=1)
            if len(args) < 2:
                return await message.reply("<blockquote><b>Reply to a photo or use:</b> <code>/setschedulepic &lt;url&gt;</code></blockquote>")
            Var.SCHEDULE_PHOTO = args[1].strip()
            if hasattr(db, "set_schedule_photo"):
                await db.set_schedule_photo(Var.SCHEDULE_PHOTO)
            await message.reply("<blockquote><b>Schedule photo set from URL!</b></blockquote>")
    except Exception as e:
        await message.reply(f"Error: {e}")


@bot.on_message(filters.command("setforcepic") & filters.user(Var.ADMINS))
@new_task
async def set_force_pic_cmd(client, message: Message):
    try:
        if message.reply_to_message and message.reply_to_message.photo:
            photo = message.reply_to_message.photo
            Var.FORCE_PHOTO = photo.file_id
            if hasattr(db, "set_force_photo"):
                await db.set_force_photo(photo.file_id)
            await message.reply("<blockquote><b>Force photo set from replied photo!</b></blockquote>")
        else:
            args = message.text.split(maxsplit=1)
            if len(args) < 2:
                return await message.reply("<blockquote><b>Reply to a photo or use:</b> <code>/setforcepic &lt;url&gt;</code></blockquote>")
            Var.FORCE_PHOTO = args[1].strip()
            if hasattr(db, "set_force_photo"):
                await db.set_force_photo(Var.FORCE_PHOTO)
            await message.reply("<blockquote><b>Force photo set from URL!</b></blockquote>")
    except Exception as e:
        await message.reply(f"Error: {e}")

@bot.on_message(filters.command("setsticker") & filters.user(Var.ADMINS))
@new_task
async def set_sticker_cmd(client, message: Message):
    try:
        if message.reply_to_message and message.reply_to_message.sticker:
            sticker_id = message.reply_to_message.sticker.file_id
        else:
            args = message.text.split(maxsplit=1)
            if len(args) < 2:
                return await message.reply("<blockquote><b>Reply to a sticker or use:</b> <code>/setsticker &lt;sticker_id&gt;</code></blockquote>")
            sticker_id = args[1].strip()
        await db.set_sticker_id(sticker_id)
        Var.STICKER_ID = sticker_id
        await message.reply("<blockquote><b>Sticker set successfully!</b></blockquote>")
    except Exception as e:
        await message.reply(f"Error: {e}")

@bot.on_message(filters.command("viewsticker") & filters.user(Var.ADMINS))
@new_task
async def view_sticker_cmd(client, message: Message):
    try:
        sticker_id = await db.get_sticker_id()
        if not sticker_id:
            return await message.reply("<blockquote><b>No sticker set.</b></blockquote>")
        await message.reply_sticker(sticker_id)
    except Exception as e:
        await message.reply(f"Error: {e}")

@bot.on_message(filters.command("delsticker") & filters.user(Var.ADMINS))
@new_task
async def del_sticker_cmd(client, message: Message):
    try:
        await db.del_sticker_id()
        Var.STICKER_ID = ""
        await message.reply("<blockquote><b>Sticker deleted!</b></blockquote>")
    except Exception as e:
        await message.reply(f"Error: {e}")

@bot.on_message(filters.command("setthumb") & filters.user(Var.ADMINS))
@new_task
async def set_global_thumb_cmd(client, message: Message):
    try:
        if not message.reply_to_message or not message.reply_to_message.photo:
            return await message.reply("<blockquote><b>Reply to a photo with:</b> <code>/setthumb</code></blockquote>")
        photo = message.reply_to_message.photo
        file_id = photo.file_id
        await db.set_global_thumb(file_id)
        await client.download_media(photo, file_name=os.path.join(os.getcwd(), "thumb.jpg"))
        await message.reply("<blockquote><b>Global thumbnail set!</b></blockquote>")
    except Exception as e:
        await message.reply(f"Error: {e}")

@bot.on_message(filters.command("viewthumb") & filters.user(Var.ADMINS))
@new_task
async def view_global_thumb_cmd(client, message: Message):
    try:
        file_id = await db.get_global_thumb()
        if not file_id:
            return await message.reply("<blockquote><b>No global thumbnail set.</b></blockquote>")
        await message.reply_photo(file_id, caption="<b>Current global thumbnail:</b>")
    except Exception as e:
        await message.reply(f"Error: {e}")

@bot.on_message(filters.command("delthumb") & filters.user(Var.ADMINS))
@new_task
async def del_global_thumb_cmd(client, message: Message):
    try:
        await db.del_global_thumb()
        from os import remove
        try:
            remove("thumb.jpg")
        except FileNotFoundError:
            pass
        await message.reply("<blockquote><b>Global thumbnail deleted!</b></blockquote>")
    except Exception as e:
        await message.reply(f"Error: {e}")

@bot.on_message(filters.command("setbanner") & filters.user(Var.ADMINS))
@new_task
async def set_anime_banner_cmd(client, message: Message):
    try:
        if message.reply_to_message and message.reply_to_message.photo:
            anime_name = message.text[len("/setbanner"):].strip()
            if not anime_name:
                return await message.reply("<blockquote><b>Usage when replying to photo:</b>\n<code>/setbanner Anime Name</code></blockquote>")

            banner_url = message.reply_to_message.photo.file_id
        else:
            text = message.text[len("/setbanner"):].strip()
            if " - " not in text:
                return await message.reply("<blockquote><b>Usage: /setbanner Anime Name - Banner URL</b></blockquote>")
            anime_name, banner_url = text.split(" - ", 1)
            anime_name = anime_name.strip()
            banner_url = banner_url.strip()

        if not anime_name or not banner_url:
            return await message.reply("<blockquote><b>Please provide both the anime name and banner (URL or photo).</b></blockquote>")
        possible_names = await get_all_possible_anime_names(anime_name)
        for name in possible_names:
            await db.set_anime_banner(name, banner_url)
        if message.reply_to_message and message.reply_to_message.photo:
            await message.reply(f"<blockquote><b>Set banner for anime from replied photo:</b>\n<code>{anime_name}</code></blockquote>\n<blockquote><b>Mapped variants:</b> <code>{', '.join(possible_names)}</code></blockquote>")
        else:
            await message.reply(f"<blockquote><b>Set banner for anime from URL:</b>\n<code>{anime_name}</code>\n\n<code>{banner_url}</code></blockquote>\n<blockquote><b>Mapped variants:</b> <code>{', '.join(possible_names)}</code></blockquote>")
    except Exception as e:
        await message.reply(f"<blockquote><b>Error:</b> {str(e)}</blockquote>")


@bot.on_message(filters.command("delbanner") & filters.user(Var.ADMINS))
@new_task
async def del_anime_banner_cmd(client, message: Message):
    try:
        text = message.text[len("/delbanner"):].strip()
        if not text:
            return await message.reply("<blockquote><b>Usage:</b> <code>/delbanner Anime Name</code></blockquote>")
        possible_names = await get_all_possible_anime_names(text)
        for name in possible_names:
            await db.del_anime_banner(name)
        await message.reply(f"<blockquote><b>Banner deleted for:</b> <code>{text}</code></blockquote>\n<blockquote><b>Mapped variants:</b> <code>{', '.join(possible_names)}</code></blockquote>")
    except Exception as e:
        await message.reply(f"Error: {e}")

@bot.on_message(filters.command("listbanners") & filters.user(Var.ADMINS))
@new_task
async def list_anime_banners_cmd(client, message: Message):
    try:
        banners = await db.list_anime_banners()
        if not banners:
            return await message.reply("<blockquote><b>No banners set.</b></blockquote>")
        msg = "<blockquote><b>Custom Banners:</b></blockquote>\n"
        for name, url in banners:
            msg += f"<blockquote><code>{name}</code> - <a href='{url}'>Banner</a></blockquote>\n"
        await message.reply(msg, disable_web_page_preview=True)
    except Exception as e:
        await message.reply(f"Error: {e}")

@bot.on_message(filters.command("api") & filters.user(Var.ADMINS))
@new_task
async def api_select(client, message):
    current = await db.get_api_source()
    btns = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("AɴɪLɪsᴛ ✓" if current == "anilist" else "AɴɪLɪsᴛ", callback_data="api_anilist"),
            InlineKeyboardButton("AɴɪLɪsᴛ V2 ✓" if current == "v2" else "AɴɪLɪsᴛ V2", callback_data="api_v2"),
            InlineKeyboardButton("Jɪᴋᴀɴ ✓" if current == "jikan" else "Jɪᴋᴀɴ", callback_data="api_jikan"),
        ]
    ])
    await send_with_pic(message, "<blockquote><b>Current API: <code>{}</b> </code>\n<b>Choose API source:</blockquote></b>".format(current), reply_markup=btns)

@bot.on_callback_query(filters.regex(r"^api_(anilist|v2|jikan)$"))
async def api_callback(client, callback_query):
    if callback_query.data.startswith("api_"):
        api = callback_query.data.split("_", 1)[1]
        await db.set_api_source(api)
        api_display = "Anilist V2" if api == "v2" else api.capitalize()
        await callback_query.answer(f"API set to {api_display}", show_alert=True)
        btns = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("AɴɪLɪsᴛ ✓" if api == "anilist" else "AɴɪLɪsᴛ", callback_data="api_anilist"),
                InlineKeyboardButton("AɴɪLɪsᴛ V2 ✓" if api == "v2" else "AɴɪLɪsᴛ V2", callback_data="api_v2"),
                InlineKeyboardButton("Jɪᴋᴀɴ ✓" if api == "jikan" else "Jɪᴋᴀɴ", callback_data="api_jikan"),
            ]
        ])
    await edit_callback_with_pic(callback_query, f"<blockquote><b>API changed to: <code>{api_display}</code></blockquote></b>", btns)
    
@bot.on_message(filters.command("listanimes") & filters.user(Var.ADMINS))
@new_task
async def list_anime_channels(client, message: Message):
    try:
        try:
            page = int(message.text.split()[1]) if len(message.text.split()) > 1 else 1
        except (ValueError, IndexError):
            page = 1

        anime_channels = await db.get_all_anime_channels()

        if not anime_channels:
            await message.reply("<blockquote><b>No anime channels have been added yet.</b></blockquote>")
            return

        if isinstance(anime_channels, dict):
            items = sorted([(name, channel) for name, channel in anime_channels.items()],
                         key=lambda x: x[0].lower())
        else:
            await message.reply("<blockquote><b>Error: Invalid data format in database.</b></blockquote>")
            return

        items_per_page = 10
        total_items = len(items)
        total_pages = max(1, (total_items + items_per_page - 1) // items_per_page)
        page = max(1, min(page, total_pages))

        start_idx = (page - 1) * items_per_page
        end_idx = min(start_idx + items_per_page, total_items)
        current_items = items[start_idx:end_idx]

        text = f"<blockquote><b>Anime List (Page {page}/{total_pages})</b></blockquote>\n\n"
        for idx, (name, channel) in enumerate(current_items, start=start_idx + 1):
            text += f"<blockquote><b>{idx}.</b> <code>{name}</code>\n➥ <code>{channel}</code></blockquote>\n"

        buttons = []
        if total_pages > 1:
            row = []
            if page > 1:
                row.append(InlineKeyboardButton("« Pʀᴇᴠɪᴏᴜs ", callback_data=f"anime_list_{page-1}"))
            if page < total_pages:
                row.append(InlineKeyboardButton("Nᴇxᴛ »", callback_data=f"anime_list_{page+1}"))
            if row:
                buttons.append(row)

        markup = InlineKeyboardMarkup(buttons) if buttons else None

        try:
            await send_with_pic(message, text, reply_markup=markup)
        except MessageNotModified:
            pass
        except Exception as e:
            await rep.report(f"Error sending anime list: {str(e)}", "error")
            if isinstance(message, Message) and not hasattr(message, '_error_sent'):
                message._error_sent = True
                await send_with_pic(message, "<blockquote><b>Error displaying anime list. Please try again.</b></blockquote>")

    except Exception as e:
        await rep.report(f"Error in list_anime_channels: {str(e)}", "error")
        await message.reply("<blockquote><b>An error occurred while listing anime channels!</b></blockquote>")

@bot.on_callback_query(filters.regex(r"^anime_list_(\d+)$"))
async def anime_list_callback(client, callback_query):
    try:
        page = int(callback_query.data.split('_')[2])
        
        anime_channels = await db.get_all_anime_channels()
        
        if not anime_channels:
            await callback_query.answer("No anime channels found!", show_alert=True)
            return

        if isinstance(anime_channels, dict):
            items = sorted([(name, channel) for name, channel in anime_channels.items()],
                         key=lambda x: x[0].lower())
        else:
            await callback_query.answer("Invalid data format!", show_alert=True)
            return

        items_per_page = 10
        total_items = len(items)
        total_pages = max(1, (total_items + items_per_page - 1) // items_per_page)
        page = max(1, min(page, total_pages))

        start_idx = (page - 1) * items_per_page
        end_idx = min(start_idx + items_per_page, total_items)
        current_items = items[start_idx:end_idx]

        text = f"<blockquote><b>Anime List (Page {page}/{total_pages})</b></blockquote>\n\n"
        for idx, (name, channel) in enumerate(current_items, start=start_idx + 1):
            text += f"<blockquote><b>{idx}.</b> <code>{name}</code>\n➥ <code>{channel}</code></blockquote>\n"

        buttons = []
        if total_pages > 1:
            row = []
            if page > 1:
                row.append(InlineKeyboardButton("«", callback_data=f"anime_list_{page-1}"))
            if page < total_pages:
                row.append(InlineKeyboardButton("»", callback_data=f"anime_list_{page+1}"))
            if row:
                buttons.append(row)

        markup = InlineKeyboardMarkup(buttons) if buttons else None

        try:
            await edit_callback_with_pic(callback_query, text, markup)
        except MessageNotModified:
            await callback_query.answer("Already on this page!")
        except Exception as e:
            await rep.report(f"Error updating anime list: {str(e)}", "error")
            await callback_query.answer("Error updating list", show_alert=True)
            
    except Exception as e:
        error = str(e)
        await rep.report(f"Error in anime_list_callback: {str(e)}", "error")
        await callback_query.answer("Failed to change page", show_alert=True)

@bot.on_message(filters.command("setdel") & filters.user(Var.ADMINS))
@new_task
async def set_auto_delete_cmd(client, message: Message):
    from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton
    status = "Oɴ" if Var.AUTO_DEL else "Oғғ"
    btns = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("Oɴ ✓" if Var.AUTO_DEL else "Oɴ", callback_data="autodel_on"),
            InlineKeyboardButton("Oғғ ✘" if not Var.AUTO_DEL else "Oғғ", callback_data="autodel_off"),
        ]
    ])
    await message.reply(
        f"<blockquote><b>Current Auto Delete Status: <code>{status}</code>\n\nChoose ON or OFF:</b></blockquote>",
        reply_markup=btns
    )

@bot.on_callback_query(filters.regex(r"^autodel_(on|off)$"))
async def autodel_callback(client, callback_query):
    if callback_query.data == "autodel_on":
        Var.AUTO_DEL = True
        await db.set_auto_del(True)
        await callback_query.answer("Auto Delete set to ON", show_alert=True)
        await edit_callback_with_pic(callback_query, "<blockquote><b>Auto Delete is now ON.</b></blockquote>")
    elif callback_query.data == "autodel_off":
        Var.AUTO_DEL = False
        await db.set_auto_del(False)
        await callback_query.answer("Auto Delete set to OFF", show_alert=True)
        await edit_callback_with_pic(callback_query, "<blockquote><b>Auto Delete is now OFF.</b></blockquote>")

@bot.on_message(filters.command("setdeltimer") & filters.user(Var.ADMINS))
@new_task
async def set_auto_delete_timer_cmd(client, message: Message):
    args = message.text.split(maxsplit=1)
    current_minutes = Var.DEL_TIMER // 60
    if len(args) < 2 or not args[1].isdigit():
        return await message.reply(
            f"<blockquote><b>Usage: <code>/setdeltimer &lt;minutes&gt;</code></b>\n"
            f"<b>Current Auto Delete Timer: <code>{current_minutes} minutes</code></blockquote></b>"
        )
    Var.DEL_TIMER = int(args[1]) * 60
    await db.set_del_timer(Var.DEL_TIMER)
    await message.reply(f"<blockquote><b>Auto Delete Timer set to: <code>{args[1]} minutes</code></blockquote></b>")

@bot.on_message(filters.command("episode_history"))
async def episode_history(client, message: Message):
    try:
        anime_name = message.text.split(" ", 1)[1].strip().lower()

        anime_data = await db.getAnime(anime_name)

        if not anime_data:
            return await message.reply("<blockquote><b>No data found for this anime.</b></blockquote>")

        uploaded_episodes = []
        missing_episodes = []
        current_episode = 1

        while True:
            episode_key = f"ep{current_episode}"
            episode_data = anime_data.get(episode_key, None)

            if episode_data:
                uploaded_episodes.append(
                    f"<blockquote><b>Episode {current_episode}: Uploaded on {episode_data['timestamp'].strftime('%Y-%m-%d %H:%M:%S')}</b></blockquote>")
            else:
                missing_episodes.append(f"<blockquote><b>Episode {current_episode}</b></blockquote>")
            
            current_episode += 1

            if current_episode > 100:
                break

        if uploaded_episodes:
            uploaded_text = "\n".join(uploaded_episodes)
        else:
            uploaded_text = "<blockquote><b>No episodes uploaded yet.</b></blockquote>"

        if missing_episodes:
            missing_text = "\n".join(missing_episodes)
        else:
            missing_text = "<blockquote><b>No episodes are missing.</b></blockquote>"

        reply_text = f"<blockquote><b>Episode History for '{anime_name.capitalize()}':<b></blockquote>\n\n<blockquote><b>Uploaded Episodes:</b>\n{uploaded_text}\n\n<b>Missing Episodes:</b>\n{missing_text}</blockquote>"

        await message.reply_text(reply_text)

    except Exception as e:
        await message.reply_text(f"Error: {str(e)}")
    
@bot.on_message(filters.command("addanime") & filters.user(Var.ADMINS))
@new_task
async def set_anime_channel(client, message: Message):
    try:
        command_text = message.text.split(None, 1)[1].strip() if len(message.text.split(None, 1)) > 1 else ""
        anime_name = ""
        final_channel = None

        # Private invite links (https://t.me/+...) cannot be used as channel IDs.
        # For private channels, reply to a forwarded post from that channel:
        # /addanime Anime Name
        if " - " in command_text:
            anime_name, channel_value = command_text.split(" - ", 1)
            anime_name = anime_name.strip()
            channel_value = channel_value.strip()

            if channel_value.startswith("https://t.me/+") or channel_value.startswith("https://t.me/joinchat/") or channel_value.startswith("t.me/+") or channel_value.startswith("t.me/joinchat/"):
                return await message.reply(
                    "<blockquote><b>This is a private invite link, not a channel ID.</b> "
                    "Forward a post from that private channel to this bot, reply to the forwarded post, "
                    "and send <code>/addanime Anime Name</code>.</blockquote>"
                )

            if channel_value.startswith("@"):
                final_channel = channel_value
            else:
                try:
                    final_channel = int(channel_value)
                except ValueError:
                    return await message.reply(
                        "<blockquote><b>Invalid channel.</b> Use @ChannelUsername, a numeric -100 channel ID, "
                        "or reply to a forwarded post from your private channel.</blockquote>"
                    )
        else:
            anime_name = command_text
            replied = message.reply_to_message
            forwarded_chat = getattr(replied, "forward_from_chat", None) if replied else None

            # Newer Pyrogram builds may expose the source via forward_origin.
            if not forwarded_chat and replied:
                origin = getattr(replied, "forward_origin", None)
                forwarded_chat = getattr(origin, "chat", None) if origin else None

            if forwarded_chat:
                final_channel = forwarded_chat.id
            elif replied and getattr(replied, "chat", None) and getattr(replied.chat, "type", None) == "channel":
                final_channel = replied.chat.id

        if not anime_name:
            return await message.reply(
                "<blockquote><b>Usage:</b> <code>/addanime Anime Name - @ChannelUsername</code> "
                "or reply to a forwarded private-channel post with <code>/addanime Anime Name</code>.</blockquote>"
            )

        if final_channel is None:
            return await message.reply(
                "<blockquote><b>Private channel setup:</b> Forward any post from your private anime channel to this bot, "
                "then reply to that forwarded post with <code>/addanime Anime Name</code>. "
                "Make sure the bot is already an administrator in the private channel.</blockquote>"
            )

        try:
            chat = await client.get_chat(final_channel)
        except Exception as e:
            return await message.reply(
                f"<blockquote><b>Cannot access that channel.</b> Add this bot as an administrator first, "
                f"then try again. Details: <code>{str(e)[:250]}</code></blockquote>"
            )

        possible_names = await get_all_possible_anime_names(anime_name)
        names_to_save = possible_names or [anime_name]
        for name in names_to_save:
            await db.add_anime_channel_mapping(name, final_channel)

        channel_label = f"@{chat.username}" if getattr(chat, "username", None) else str(chat.id)
        await message.reply(
            f"<blockquote><b>Anime channel saved successfully!</b></blockquote>\n"
            f"<blockquote><b>Anime:</b> <code>{anime_name}</code>\n"
            f"<b>Channel:</b> <code>{channel_label}</code>\n"
            f"<b>Mapped variants:</b> <code>{', '.join(names_to_save)}</code></blockquote>"
        )

    except Exception as e:
        print(f"Error occurred while processing the /addanime command: {e}")
        await message.reply(f"<blockquote><b>Error occurred:</b> <code>{str(e)[:300]}</code></blockquote>")


@bot.on_message(filters.command("delanime") & filters.user(Var.ADMINS))
@new_task
async def remove_anime_channel_cmd(client, message: Message):
    try:
        cmd_text = message.text.strip()
        if " - " in cmd_text:
            _, rest = cmd_text.split(maxsplit=1)
            anime_name, channel = map(str.strip, rest.split(" - ", 1))
        else:
            anime_name = cmd_text[len("/delanime"):].strip()
            channel = None
        if not anime_name:
            return await message.reply("<blockquote><b>Usage: /delanime anime name [- channel]</b></blockquote>")
        possible_names = await get_all_possible_anime_names(anime_name)
        for name in possible_names:
            await db.remove_anime_channel_mapping(name, channel)
        
        await message.reply(f"<blockquote><b>Removed mapping for '{anime_name}'{f' from {channel}' if channel else ''}</b></blockquote>")
    except Exception as e:
        await message.reply(f"Error: {e}")

@bot.on_message(command('shell') & private & user(Var.ADMINS))
@new_task
async def shell(client, message):
    cmd = message.text.split(" ", 1)
    if len(cmd) == 1:
        message.reply_text("<blockquote>No command to execute was given.</blockquote>")
        return
    cmd = cmd[1]
    process = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, shell=True
    )
    stdout, stderr = process.communicate()
    reply = ""
    stderr = stderr.decode()
    stdout = stdout.decode()
    if stdout:
        reply += f"*ᴘᴀʀᴀᴅᴏx \n stdout*\n`{stdout}`\n"
        LOGGER.info(f"Shell - {cmd} - {stdout}")
    if stderr:
        reply += f"*ᴘᴀʀᴀᴅᴏx \n stdou*\n`{stderr}`\n"
        LOGGER.error(f"Shell - {cmd} - {stderr}")
    if len(reply) > 3000:
        with open("shell_output.txt", "w") as file:
            file.write(reply)
        with open("shell_output.txt", "rb") as doc:
            context.bot.send_document(
                document=doc,
                filename=doc.name,
                reply_to_message_id=message.message_id,
                chat_id=message.chat_id,
            )
    else:
        message.reply_text(reply, parse_mode=ParseMode.MARKDOWN)


@bot.on_message(command('start') & private)
@new_task
async def start_msg(client, message):
    uid = message.from_user.id
    from_user = message.from_user
    txtargs = message.text.split()
    try:
        await db.add_user(uid)
    except Exception:
        pass
    temp = await sendMessage(message, "<blockquote><i>Connecting...</i></blockquote>")
    if not await is_fsubbed(uid):
        txt, btns = await get_fsubs(uid, txtargs)

        force_photo = getattr(Var, 'FORCE_PHOTO', None)
        use_force = bool(force_photo and str(force_photo).strip() and str(force_photo).strip() != '0')
        if use_force:
            try:
                await message.reply_photo(force_photo, caption=txt, reply_markup=InlineKeyboardMarkup(btns))
                if hasattr(temp, 'delete'):
                    await temp.delete()
                return
            except Exception:
                pass
        return await editMessage(temp, txt, InlineKeyboardMarkup(btns))
    if len(txtargs) <= 1:
        if hasattr(temp, 'delete'):
            await temp.delete()
        btns = []
        for elem in Var.START_BUTTONS.split():
            try:
                bt, link = elem.split('|', maxsplit=1)
            except:
                continue
            if len(btns) != 0 and len(btns[-1]) == 1:
                btns[-1].insert(1, InlineKeyboardButton(bt, url=link))
            else:
                btns.append([InlineKeyboardButton(bt, url=link)])
        smsg = Var.START_MSG.format(first_name=from_user.first_name,
                                    last_name=from_user.first_name,
                                    mention=from_user.mention, 
                                    user_id=from_user.id)
        if Var.START_PHOTO:
            await message.reply_photo(
                photo=Var.START_PHOTO, 
                caption=smsg,
                reply_markup=InlineKeyboardMarkup(btns) if len(btns) != 0 else None
            )
        else:
            await sendMessage(message, smsg, InlineKeyboardMarkup(btns) if len(btns) != 0 else None)
        return
    try:
        arg = (await decode(txtargs[1])).split('-')
    except Exception as e:
        await rep.report(f"User : {uid} | Error : {str(e)}", "error")
        await editMessage(temp, "<blockquote><b>Input Link Code Decode Failed !</b></blockquote>")
        return

    def wrap_blockquote(text):
        return "\n".join([f"<blockquote><b>{line}</b></blockquote>" for line in text.splitlines() if line.strip()])

    if len(arg) == 2 and arg[0] == 'getbatch':
        token = arg[1]
        if not re.fullmatch(r"[a-f0-9]{24}", token):
            return await editMessage(temp, "<blockquote><b>Batch file link is invalid.</b></blockquote>")
        file_ids = await db.get_batch_file_link(token)
        if not file_ids or len(file_ids) > 200:
            return await editMessage(temp, "<blockquote><b>Batch files are unavailable.</b></blockquote>")

        copied = 0
        sent_messages = []
        for file_id in file_ids:
            try:
                stored_message = await client.get_messages(
                    Var.FILE_STORE, message_ids=int(file_id)
                )
                if not stored_message or getattr(stored_message, "empty", False):
                    continue
                delivered = await stored_message.copy(chat_id=message.chat.id)
                copied += 1
                if delivered and Var.AUTO_DEL:
                    sent_messages.append(delivered)
            except Exception as copy_error:
                await rep.report(
                    f"Batch file delivery failed for storage message {file_id}: {copy_error}",
                    "warning",
                    log=False,
                )
        if hasattr(temp, "delete"):
            await temp.delete()
        if copied == 0:
            return await message.reply("<blockquote><b>No files were available in this batch.</b></blockquote>")
        if copied < len(file_ids):
            await message.reply(
                f"<blockquote><b>Batch delivered: {copied}/{len(file_ids)} files. "
                "Some storage messages were unavailable.</b></blockquote>"
            )
        if sent_messages and Var.AUTO_DEL:
            minutes = Var.DEL_TIMER // 60
            await sendMessage(
                message,
                f"<blockquote><b>⚠️ These batch files will be deleted automatically in {minutes} minutes. Forward them to keep them.</b></blockquote>"
            )

            async def auto_delete_batch(messages, timer):
                await asleep(timer)
                for delivered_message in messages:
                    try:
                        await delivered_message.delete()
                    except Exception:
                        pass

            bot_loop.create_task(auto_delete_batch(sent_messages, Var.DEL_TIMER))
        return

    if len(arg) == 2 and arg[0] == 'getlist':
        try:
            scaled_ids = [int(value) for value in arg[1].split(",") if value]
            if not scaled_ids or len(scaled_ids) > 200:
                raise ValueError("Invalid file list")
            file_ids = [int(value) // abs(int(Var.FILE_STORE)) for value in scaled_ids]
        except Exception:
            return await editMessage(temp, "<blockquote><b>Batch file link is invalid.</b></blockquote>")

        copied = 0
        sent_messages = []
        for file_id in file_ids:
            try:
                stored_message = await client.get_messages(
                    Var.FILE_STORE, message_ids=file_id
                )
                if not stored_message or getattr(stored_message, "empty", False):
                    continue
                delivered = await stored_message.copy(chat_id=message.chat.id)
                copied += 1
                if delivered and Var.AUTO_DEL:
                    sent_messages.append(delivered)
            except Exception as copy_error:
                await rep.report(
                    f"Batch file delivery failed for storage message {file_id}: {copy_error}",
                    "warning",
                    log=False,
                )
        if hasattr(temp, "delete"):
            await temp.delete()
        if copied == 0:
            return await message.reply("<blockquote><b>No files were available in this batch.</b></blockquote>")
        if copied < len(file_ids):
            await message.reply(
                f"<blockquote><b>Batch delivered: {copied}/{len(file_ids)} files. "
                "Some storage messages were unavailable.</b></blockquote>"
            )
        if sent_messages and Var.AUTO_DEL:
            minutes = Var.DEL_TIMER // 60
            await sendMessage(
                message,
                f"<blockquote><b>⚠️ These batch files will be deleted automatically in {minutes} minutes. Forward them to keep them.</b></blockquote>"
            )

            async def auto_delete_batch(messages, timer):
                await asleep(timer)
                for delivered_message in messages:
                    try:
                        await delivered_message.delete()
                    except Exception:
                        pass

            bot_loop.create_task(auto_delete_batch(sent_messages, Var.DEL_TIMER))
        return

    if len(arg) == 3 and arg[0] == 'get':
        try:
            first = int(int(arg[1]) / abs(int(Var.FILE_STORE)))
            last = int(int(arg[2]) / abs(int(Var.FILE_STORE)))
            if first > last:
                first, last = last, first
            minutes = Var.DEL_TIMER // 60
            sent_msgs = []
            for mid in range(first, last + 1):
                msg = await client.get_messages(Var.FILE_STORE, message_ids=mid)
                if msg.empty:
                    continue
                nmsg = None
                if msg.text:
                    text = msg.text
                    if msg.reply_markup:
                        text = wrap_blockquote(text)
                    nmsg = await client.send_message(
                        chat_id=message.chat.id,
                        text=text,
                        reply_markup=msg.reply_markup if msg.reply_markup else None,
                        parse_mode=ParseMode.HTML
                    )
                elif msg.caption and msg.photo:
                    caption = msg.caption
                    if msg.reply_markup:
                        caption = wrap_blockquote(caption)
                    nmsg = await client.send_photo(
                        chat_id=message.chat.id,
                        photo=msg.photo.file_id,
                        caption=caption,
                        reply_markup=msg.reply_markup if msg.reply_markup else None,
                        parse_mode=ParseMode.HTML
                    )
                else:
                    nmsg = await msg.copy(
                        chat_id=message.chat.id,
                        reply_markup=msg.reply_markup if msg.reply_markup else None
                    )
                if nmsg and Var.AUTO_DEL:
                    sent_msgs.append(nmsg)
            if hasattr(temp, 'delete'):
                await temp.delete()
            if sent_msgs and Var.AUTO_DEL:
                async def auto_del(msgs, timer):
                    await asleep(timer)
                    for m in msgs:
                        try:
                            await m.delete()
                        except Exception:
                            pass
                await sendMessage(
                    message,
                    f'<blockquote><b>⚠️ Wᴀʀɴɪɴɢ ⚠️\n\nTʜᴇsᴇ Fɪʟᴇs Wɪʟʟ Bᴇ Dᴇʟᴇᴛᴇᴅ Aᴜᴛᴏᴍᴀᴛɪᴄᴀʟʟʏ Iɴ {minutes} Mɪɴ. Fᴏʀᴡᴀʀᴅ Tʜᴇsᴇ Mᴇssᴀɢᴇs...!</b></blockquote>'
                )
                bot_loop.create_task(auto_del(sent_msgs, Var.DEL_TIMER))
            return
        except Exception as e:
            await message.reply(f"Error: {e}")
            if hasattr(temp, 'delete'):
                await temp.delete()
            return

    if len(arg) == 2 and arg[0] == 'get':
        try:
            fid = int(int(arg[1]) / abs(int(Var.FILE_STORE)))
        except Exception as e:
            await rep.report(f"User : {uid} | Error : {str(e)}", "error")
            await editMessage(temp, "<blockquote><b>Input Link Code is Invalid !</b></blockquote>")
            return
        try:
            msg = await client.get_messages(Var.FILE_STORE, message_ids=fid)
            if msg.empty:
                return await editMessage(temp, "<blockquote><b>File Not Found !</b></blockquote>")
            if msg.text:
                text = msg.text
                if msg.reply_markup:
                    text = wrap_blockquote(text)
                nmsg = await client.send_message(
                    chat_id=message.chat.id,
                    text=text,
                    reply_markup=msg.reply_markup if msg.reply_markup else None,
                    parse_mode=ParseMode.HTML
                )
            elif msg.caption and msg.photo:
                caption = msg.caption
                if msg.reply_markup:
                    caption = wrap_blockquote(caption)
                nmsg = await client.send_photo(
                    chat_id=message.chat.id,
                    photo=msg.photo.file_id,
                    caption=caption,
                    reply_markup=msg.reply_markup if msg.reply_markup else None,
                    parse_mode=ParseMode.HTML
                )
            else:
                nmsg = await msg.copy(
                    message.chat.id,
                    reply_markup=msg.reply_markup if msg.reply_markup else None
                )
            if hasattr(temp, 'delete'):
                await temp.delete()
            if Var.AUTO_DEL:
                async def auto_del(msg, timer):
                    await asleep(timer)
                    await msg.delete()
                minutes = Var.DEL_TIMER // 60
                await sendMessage(
                    message,
                    f'<blockquote><b>⚠️ Wᴀʀɴɪɴɢ ⚠️\n\nTʜᴇsᴇ Fɪʟᴇs Wɪʟʟ Bᴇ Dᴇʟᴇᴛᴇᴅ Aᴜᴛᴏᴍᴀᴛɪᴄᴀʟʟʏ Iɴ {minutes} Mɪɴ. Fᴏʀᴡᴀʀᴅ Tʜᴇsᴇ Mᴇssᴀɢᴇs...!</b></blockquote>'
                )
                bot_loop.create_task(auto_del(nmsg, Var.DEL_TIMER))
        except Exception as e:
            await rep.report(f"User : {uid} | Error : {str(e)}", "error")
            await editMessage(temp, "<blockquote><b>File Not Found !</b></blockquote>")
    else:
        await editMessage(temp, "<blockquote><b>Input Link is Invalid for Usage !</b></blockquote>")
    
@bot.on_message(command('pause') & private & user(Var.ADMINS))
async def pause_fetch(client, message):
    ani_cache['global_pause'] = True
    await sendMessage(message, "<blockquote><b>EMERGENCY PAUSE enabled.</b> New fetching is stopped. Active encoding is terminated and active Telegram uploads are cancelled. The interrupted quality will be retried after /resume; already checkpointed qualities are kept.</blockquote>")

@bot.on_message(command('resume') & private & user(Var.ADMINS))
async def resume_fetch(client, message):
    ani_cache['global_pause'] = False
    await sendMessage(message, "<blockquote><b>Resume enabled.</b> Automatic fetching and processing may continue. Previously checkpointed qualities will be reused.</blockquote>")

@bot.on_message(command('log') & private & user(Var.ADMINS))
@new_task
async def _log(client, message):
    await message.reply_document("log.txt", quote=True)

@bot.on_message(filters.command("addlink") & filters.user(Var.ADMINS))
@new_task
async def add_link_cmd(client, message: Message):
    try:
        args = message.text.split()
        if len(args) < 3:
            return await message.reply(
                "<blockquote><b>Usage:\n"
                "/addlink anime [rss_link ...]\n"
                "/addlink manga [rss_link ...]\n"
                "/addlink lowend [quality] [rss_link ...]</b></blockquote>"
            )
        link_type = args[1].lower()
        links_to_save = []
        if link_type == "lowend":
            if len(args) < 4:
                return await message.reply("<blockquote><b>Usage: /addlink lowend [quality] [rss_link ...]</b></blockquote>")
            quality = args[2]
            rss_links = args[3:]
            for rss_link in rss_links:
                if not hasattr(Var, "RSS_LOW_END") or Var.RSS_LOW_END is None:
                    Var.RSS_LOW_END = {}
                if quality not in Var.RSS_LOW_END:
                    links_to_save.append({"type": "lowend", "link": rss_link, "quality": quality})
                    Var.RSS_LOW_END[quality] = rss_link
            if links_to_save:
                await db.save_rss_links_bulk(links_to_save)
                await message.reply(f"<blockquote><b>Low-End RSS link(s) for {quality}p added and saved to database.</b></blockquote>")
            else:
                await message.reply(f"<blockquote><b>Low-End RSS link(s) for {quality}p already exist.</b></blockquote>")
        elif link_type in ("anime", "manga"):
            rss_links = args[2:]
            for rss_link in rss_links:
                if link_type == "anime":
                    if rss_link not in Var.RSS_ITEMS_ANIME:
                        links_to_save.append({"type": link_type, "link": rss_link})
                        Var.RSS_ITEMS_ANIME.append(rss_link)
                elif link_type == "manga":
                    if rss_link not in Var.RSS_ITEMS_MANGA:
                        links_to_save.append({"type": link_type, "link": rss_link})
                        Var.RSS_ITEMS_MANGA.append(rss_link)
            if links_to_save:
                await db.save_rss_links_bulk(links_to_save)
                await message.reply(f"<blockquote><b>{link_type.capitalize()} RSS link(s) added and saved to database.</b></blockquote>")
            else:
                await message.reply(f"<blockquote><b>{link_type.capitalize()} RSS link(s) already exist.</b></blockquote>")
        else:
            await message.reply("<blockquote><b>Unknown link type. Use anime, manga, or lowend.</b></blockquote>")
    except Exception as e:
        await message.reply(f"<blockquote><b>Error: {str(e)}</b></blockquote>")

@bot.on_message(filters.command("listlinks") & filters.user(Var.ADMINS))
@new_task
async def list_links_cmd(client, message: Message):
    try:
        msg = "<blockquote><b>RSS Feed Links:</b></blockquote>\n\n"
        
        if Var.RSS_ITEMS_ANIME:
            msg += "<blockquote><b>Anime RSS:</b></blockquote>\n"
            for i, link in enumerate(Var.RSS_ITEMS_ANIME, 1):
                msg += f"<blockquote>{i}. <code>{link}</code></blockquote>\n"
        else:
            msg += "<blockquote><b>No anime RSS links set.</b></blockquote>\n"
            
        msg += "\n"
        
        if Var.RSS_ITEMS_MANGA:
            msg += "<blockquote><b>Manga RSS:</b></blockquote>\n"
            for i, link in enumerate(Var.RSS_ITEMS_MANGA, 1):
                msg += f"<blockquote>{i}. <code>{link}</code></blockquote>\n"
        else:
            msg += "<blockquote><b>No manga RSS links set.</b></blockquote>\n"

        msg += "\n"

        if hasattr(Var, "RSS_LOW_END") and Var.RSS_LOW_END:
            msg += "<blockquote><b>Low-End RSS:</b></blockquote>\n"
            for qual, link in Var.RSS_LOW_END.items():
                msg += f"<blockquote>{qual}p: <code>{link}</code></blockquote>\n"
        else:
            msg += "<blockquote><b>No low-end RSS links set.</b></blockquote>"

        await message.reply(msg)
        
    except Exception as e:
        await message.reply(f"<blockquote><b>Error:</b> {str(e)}</blockquote>")

@bot.on_message(filters.command("dellink") & filters.user(Var.ADMINS))
@new_task
async def del_link_cmd(client, message: Message):
    try:
        args = message.text.split(maxsplit=2)
        if len(args) < 3 or args[1] not in ['anime', 'manga']:
            return await message.reply(
                "<blockquote><b>Usage:</b>\n"
                "<code>/dellink anime &lt;rss_link&gt;</code> or\n"
                "<code>/dellink manga &lt;rss_link&gt;</code></blockquote>"
            )
            
        link_type = args[1]
        link = args[2].strip()
        
        if link_type == 'anime':
            if link not in Var.RSS_ITEMS_ANIME:
                return await message.reply("<blockquote><b>This anime RSS link doesn't exist!</b></blockquote>")
            Var.RSS_ITEMS_ANIME.remove(link)
        else:
            if link not in Var.RSS_ITEMS_MANGA:
                return await message.reply("<blockquote><b>This manga RSS link doesn't exist!</b></blockquote>")
            Var.RSS_ITEMS_MANGA.remove(link)
        await db.delete_rss_link(link_type, link)
        await message.reply(f"<blockquote><b>Removed {link_type} RSS link:</b>\n<code>{link}</code></blockquote>")
    except Exception as e:
        await message.reply(f"<blockquote><b>Error: {str(e)}</b></blockquote>")

# Only /retry tasks use this lock; normal RSS/manual uploads are unaffected.
_retry_replace_lock = asyncio.Lock()


async def run_retry_for_date(client, status, target_date, anime_filter=None):
    """Run the newest requested date retry; a new /retry replaces the prior one."""
    current_retry = asyncio.current_task()
    async with _retry_replace_lock:
        previous_retry = ani_cache.get("_retry_task")
        if previous_retry is not None and previous_retry is not current_retry and not previous_retry.done():
            previous_status = ani_cache.get("_retry_status")
            if previous_status is not None:
                try:
                    await previous_status.edit_text(
                        "<b>Previous /retry cancelled.</b>\n"
                        "<i>A newer retry request replaced its remaining queue.</i>"
                    )
                except Exception:
                    pass
            previous_event = ani_cache.get('_retry_cancel_event')
            if previous_event is not None:
                previous_event.set()
            previous_retry.cancel()
            await asyncio.gather(previous_retry, return_exceptions=True)

        ani_cache["_retry_sessions"] = {}
        ani_cache["_retry_task"] = current_retry
        ani_cache["_retry_status"] = status
        ani_cache["retry_queue_running"] = True
    try:
        mode = await db.get_mode()
        if mode != "anime":
            return await status.edit_text("<b>Switch bot mode to anime before using /retry.</b>")

        upload_mode = await db.get_upload_mode()
        required_qualities = ("480", "720", "1080") if upload_mode == "low_end" else tuple(Var.QUALS)

        # Search the configured RSS source plus each quality feed so Sub and
        # Dual releases are both discoverable, regardless of upload mode.
        rss_urls = list(Var.RSS_ITEMS_ANIME or [])
        rss_urls.extend(
            Var.RSS_LOW_END.get(q)
            for q in ("480", "720", "1080")
            if Var.RSS_LOW_END.get(q)
        )
        rss_urls = list(dict.fromkeys(url for url in rss_urls if url))

        from zoneinfo import ZoneInfo
        from datetime import datetime, timezone
        ist = ZoneInfo("Asia/Kolkata")
        await status.edit_text(
            f"<b>Scanning {len(rss_urls)} configured RSS feeds...</b>\\n"
            f"Date: <code>{target_date.isoformat()}</code> (IST)"
        )
        async def _safe_feed(url):
            try:
                return await asyncio.wait_for(getfeeds(url), timeout=45)
            except asyncio.TimeoutError:
                await rep.report(f"/retry RSS feed timed out: {url}", "warning")
                return []
        feeds = await gather(*(_safe_feed(url) for url in rss_urls))
        candidates = []
        seen_links = set()
        wanted = (anime_filter or "").casefold().strip()

        for entries in feeds:
            for entry in entries:
                link = getattr(entry, "link", None)
                title = getattr(entry, "title", None)
                published = getattr(entry, "published_parsed", None) or getattr(entry, "updated_parsed", None)
                if not link or not title or link in seen_links or not published:
                    continue
                try:
                    published_date = datetime(*published[:6], tzinfo=timezone.utc).astimezone(ist).date()
                except Exception:
                    continue
                if published_date != target_date:
                    continue
                seen_links.add(link)
                candidates.append((title, link))

        queue = []
        total_candidates = len(candidates)
        for candidate_index, (title, link) in enumerate(candidates, start=1):
            if candidate_index == 1 or candidate_index % 3 == 0:
                try:
                    await status.edit_text(
                        f"<b>Checking unfinished releases...</b>\\n"
                        f"Date: <code>{target_date.isoformat()}</code> (IST)\\n"
                        f"Scanned: <code>{candidate_index - 1}/{total_candidates}</code>\\n"
                        f"Queued: <code>{len(queue)}</code>"
                    )
                except Exception:
                    pass
            try:
                info = TextEditor(title)
                await asyncio.wait_for(info.load_info(), timeout=35)
                if wanted:
                    title_data = info.adata.get("title") or {}
                    possible_titles = [str(title)]
                    if isinstance(title_data, dict):
                        possible_titles.extend(str(value) for value in title_data.values() if value)
                    else:
                        possible_titles.append(str(title_data))
                    possible_titles.extend(
                        str(info.adata.get(key))
                        for key in ("english", "romaji", "name")
                        if info.adata.get(key)
                    )
                    if not any(wanted in value.casefold() for value in possible_titles):
                        continue
                ani_id = info.adata.get("id")
                ep_no = info.pdata.get("episode_number")
                if isinstance(ep_no, list):
                    ep_no = ep_no[0] if ep_no else None
                # AniList search results can omit episode_number for sequel RSS
                # titles. The release filename is authoritative for the episode.
                if ep_no is None:
                    ep_no = extract_release_episode(title)
                if ep_no is None:
                    continue
                ep_no = str(int(ep_no))

                # Match get_animes() identity fallback exactly when AniList cannot
                # resolve a transliterated/alternate title. This prevents /retry
                # from failing inspection or looking under a different DB key.
                if not ani_id:
                    season_match = re.search(
                        r"\bS\s*0*(\d{1,2})\s*(?:E|[-._ ])",
                        str(title),
                        re.IGNORECASE,
                    )
                    season_key = (
                        f"S{int(season_match.group(1)):02d}"
                        if season_match else "S00"
                    )
                    title_key = normalize_anime_name_for_search(
                        extract_base_anime_name(clean_anime_title(title))
                    ) or "unknown-anime"
                    ani_id = f"manual:{title_key}:{season_key}"

                saved = await db.getAnime(ani_id)
                episode_data = saved.get(str(ep_no), {}) if isinstance(saved, dict) else {}
                if not isinstance(episode_data, dict):
                    episode_data = {}
                # /retry inspection is read-only. Do not create a Telegram
                # channel just to decide whether an RSS item is unfinished.
                retry_base = extract_base_anime_name(clean_anime_title(title))
                retry_mapping = await db.get_anime_channel(retry_base)
                if not retry_mapping:
                    retry_mapping = await db.get_selected_anime_channel(retry_base)
                retry_channel = await resolve_upload_destination(
                    retry_mapping or int(Var.MAIN_CHANNEL),
                    source="/retry existing anime channel mapping",
                )
                has_post = (
                    bool(await db.getAnimeMainPost(ani_id, str(ep_no)))
                    if retry_channel == int(Var.MAIN_CHANNEL)
                    else bool(await db.getAnimeDestinationPost(ani_id, str(ep_no), retry_channel))
                )
                has_main_post = (
                    True
                    if retry_channel == int(Var.MAIN_CHANNEL)
                    else bool(await db.getAnimeMainPost(ani_id, str(ep_no)))
                )
                # A mapped-channel upload is unfinished until BOTH the dedicated
                # episode card and its Main Channel join-request card exist.
                if (
                    all(episode_data.get(q) for q in required_qualities)
                    and has_post
                    and has_main_post
                ):
                    continue
                queue.append((title, link))
            except Exception as e:
                await rep.report(
                    f"/retry could not inspect {title}: {type(e).__name__}: {e}",
                    "warning",
                )

        if not queue:
            return await status.edit_text(
                f"<b>No matching unfinished releases found for {target_date.isoformat()} (IST).</b>\n"
                f"<i>Checked {len(candidates)} matching RSS entries.</i>"
            )

        from uuid import uuid4
        token = uuid4().hex[:8]
        sessions = ani_cache.setdefault("_retry_sessions", {})
        session = {"date": target_date, "queue": queue, "selected": set(), "page": 0}
        sessions[token] = session
        await status.edit_text(
            f"<b>Select anime to retry</b>\n"
            f"Date: <code>{target_date.isoformat()}</code> (IST)\n"
            f"Found: <code>{len(queue)}</code> unfinished releases\n"
            f"Tick the anime you want, then press Confirm.",
            reply_markup=retry_selection_markup(token, session)
        )
    except Exception as e:
        await status.edit_text(f"<b>/retry error:</b> <code>{e}</code>")
        await rep.report(f"/retry command error: {e}", "error")
    finally:
        # An older cancelled retry must never clear the newer retry state.
        if ani_cache.get("_retry_task") is current_retry:
            ani_cache.pop("_retry_task", None)
            ani_cache.pop("_retry_status", None)
            ani_cache.pop("_retry_cancel_event", None)
            ani_cache["retry_queue_running"] = False



def retry_selection_markup(token, session):
    page_size = 8
    page = session.get("page", 0)
    queue = session["queue"]
    rows = []
    for index in range(page * page_size, min((page + 1) * page_size, len(queue))):
        title = queue[index][0]
        checked = index in session["selected"]
        rows.append([InlineKeyboardButton(("☑ " if checked else "☐ ") + title[:52], callback_data=f"retrytoggle:{token}:{index}")])
    navigation = []
    if page > 0:
        navigation.append(InlineKeyboardButton("‹ Previous", callback_data=f"retrypage:{token}:{page-1}"))
    if (page + 1) * page_size < len(queue):
        navigation.append(InlineKeyboardButton("Next ›", callback_data=f"retrypage:{token}:{page+1}"))
    if navigation:
        rows.append(navigation)
    rows.append([
        InlineKeyboardButton(f"Confirm ({len(session['selected'])})", callback_data=f"retryconfirm:{token}"),
        InlineKeyboardButton("Cancel", callback_data=f"retrycancel:{token}")
    ])
    return InlineKeyboardMarkup(rows)


async def run_selected_retry(client, status, target_date, queue):
    current_retry = asyncio.current_task()
    async with _retry_replace_lock:
        previous = ani_cache.get("_retry_task")
        if previous is not None and previous is not current_retry and not previous.done():
            event = ani_cache.get("_retry_cancel_event")
            if event is not None:
                event.set()
            previous.cancel()
            await asyncio.gather(previous, return_exceptions=True)
        cancel_event = asyncio.Event()
        ani_cache["_retry_task"] = current_retry
        ani_cache["_retry_status"] = status
        ani_cache["_retry_cancel_event"] = cancel_event
        ani_cache["retry_queue_running"] = True

    from bot.core.tguploader import retry_cancel_event
    context_token = retry_cancel_event.set(cancel_event)
    try:
        upload_mode = await db.get_upload_mode()
        required_qualities = ("480", "720", "1080") if upload_mode == "low_end" else tuple(Var.QUALS)
        completed, failed = 0, []

        async def safe_edit_retry_status(text):
            try:
                await status.edit_text(text)
            except Exception as edit_error:
                # Telegram returns MESSAGE_NOT_MODIFIED when the retry status
                # already contains this exact text. Treat it as an idempotent
                # success so a harmless status refresh cannot fail /retry.
                if "MESSAGE_NOT_MODIFIED" not in str(edit_error).upper():
                    raise

        for index, (title, link) in enumerate(queue, start=1):
            if cancel_event.is_set():
                raise asyncio.CancelledError()
            try:
                await safe_edit_retry_status(
                    f"<b>Retrying {index}/{len(queue)}</b>\n"
                    f"<code>{title}</code>\n"
                    f"<i>Reusing saved quality checkpoints...</i>"
                )
                result = await get_animes(title, link, force=False, manual_search=True, retry_mode=True)
                if cancel_event.is_set():
                    raise asyncio.CancelledError()
                verify = TextEditor(title)
                await verify.load_info()
                ani_id = verify.adata.get("id")
                ep_no = verify.pdata.get("episode_number")
                if isinstance(ep_no, list):
                    ep_no = ep_no[0] if ep_no else None
                saved = await db.getAnime(ani_id) if ani_id is not None else {}
                episode = saved.get(str(ep_no), {}) if isinstance(saved, dict) else {}
                verify_channel = (
                    await resolve_upload_destination(
                        await get_or_create_anime_channel(title, verify),
                        source="/retry mapped anime channel",
                    )
                    if ani_id is not None and ep_no is not None
                    else int(Var.MAIN_CHANNEL)
                )
                has_destination_post = (
                    bool(await db.getAnimeMainPost(ani_id, str(ep_no)))
                    if verify_channel == int(Var.MAIN_CHANNEL)
                    else bool(await db.getAnimeDestinationPost(ani_id, str(ep_no), verify_channel))
                ) if ani_id is not None and ep_no is not None else False
                has_main_post = (
                    bool(await db.getAnimeMainPost(ani_id, str(ep_no)))
                    if ani_id is not None and ep_no is not None
                    else False
                )
                missing = []
                if not isinstance(episode, dict):
                    missing.extend(required_qualities)
                else:
                    missing.extend(q for q in required_qualities if not episode.get(q))
                if not has_destination_post:
                    missing.append("dedicated episode post" if verify_channel != int(Var.MAIN_CHANNEL) else "Main Channel episode post")
                if verify_channel != int(Var.MAIN_CHANNEL) and not has_main_post:
                    missing.append("Main Channel request announcement")
                if missing:
                    reason = f"not complete ({', '.join(missing)}); pipeline result={result!r}"
                    failed.append((title, reason))
                    await rep.report(f"/retry verification failed for {title}: {reason}", "error")
                    continue
                completed += 1
            except asyncio.CancelledError:
                raise
            except Exception as error:
                reason = f"{type(error).__name__}: {error}"
                failed.append((title, reason))
                await rep.report(f"/retry failed for {title}: {reason}", "error")
                # Continue with the remaining selected episodes. A single bad
                # torrent, transient RPC, or channel error must not abandon the
                # rest of the user's explicitly selected retry queue.
                continue
        summary = (
            f"<b>/retry finished.</b>\nDate: <code>{target_date.isoformat()}</code> (IST)\n"
            f"Selected: <code>{len(queue)}</code>\nCompleted: <code>{completed}</code>\n"
            f"Failed: <code>{len(failed)}</code>"
        )
        if failed:
            summary += "\n\n<b>Failed items and reasons:</b>\n" + "\n".join(
                f"• <code>{title[:90]}</code> — {reason[:220]}" for title, reason in failed[:8]
            )
        await safe_edit_retry_status(summary)
    except asyncio.CancelledError:
        try:
            await status.edit_text("<b>Previous retry cancelled. Its remaining queue will not be started.</b>")
        except Exception:
            pass
        raise
    except Exception as error:
        await status.edit_text(f"<b>/retry error:</b> <code>{error}</code>")
        await rep.report(f"/retry error: {error}", "error")
    finally:
        retry_cancel_event.reset(context_token)
        if ani_cache.get("_retry_task") is current_retry:
            ani_cache.pop("_retry_task", None)
            ani_cache.pop("_retry_status", None)
            ani_cache.pop("_retry_cancel_event", None)
            ani_cache["retry_queue_running"] = False


@bot.on_callback_query(filters.regex(r"^retry(toggle|page|confirm|cancel):"))
async def retry_selection_callback(client, callback_query):
    if callback_query.from_user.id not in Var.ADMINS:
        return await callback_query.answer("Not authorized.", show_alert=True)
    parts = callback_query.data.split(":")
    action = parts[0][5:]
    token = parts[1]
    sessions = ani_cache.setdefault("_retry_sessions", {})
    session = sessions.get(token)
    if not session:
        return await callback_query.answer("Selection expired. Send /retry again.", show_alert=True)
    if action == "toggle":
        index = int(parts[2])
        if index < 0 or index >= len(session["queue"]):
            return await callback_query.answer("Invalid selection.", show_alert=True)
        if index in session["selected"]:
            session["selected"].remove(index)
        else:
            session["selected"].add(index)
        await callback_query.answer()
        return await callback_query.message.edit_reply_markup(retry_selection_markup(token, session))
    if action == "page":
        session["page"] = max(0, min(int(parts[2]), (len(session["queue"]) - 1) // 8))
        await callback_query.answer()
        return await callback_query.message.edit_reply_markup(retry_selection_markup(token, session))
    if action == "cancel":
        sessions.pop(token, None)
        await callback_query.answer("Cancelled.")
        return await callback_query.message.edit_text("<b>Retry cancelled. No uploads started.</b>")
    if action == "confirm":
        if not session["selected"]:
            return await callback_query.answer("Select at least one anime first.", show_alert=True)
        queue = [session["queue"][i] for i in sorted(session["selected"])]
        target_date = session["date"]
        sessions.pop(token, None)
        await callback_query.answer(f"Starting {len(queue)} selected anime.")
        bot_loop.create_task(run_selected_retry(client, callback_query.message, target_date, queue))


@bot.on_message(filters.command("retry") & filters.user(Var.ADMINS))
@new_task
async def retry_todays_anime_cmd(client, message: Message):
    """Choose Today/Yesterday, or specify any IST date and optional anime title."""
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    args = (message.text or "").split(maxsplit=1)
    if len(args) == 1:
        keyboard = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("Today", callback_data="retrydate:today"),
                InlineKeyboardButton("Yesterday", callback_data="retrydate:yesterday"),
            ]
        ])
        return await message.reply(
            "<b>Choose which release date to recheck:</b>\n"
            "• Today or Yesterday using the buttons\n"
            "• Any date: <code>/retry YYYY-MM-DD</code>\n"
            "• One anime: <code>/retry today Anime Name</code>\n"
            "• One anime on a date: <code>/retry YYYY-MM-DD Anime Name</code>",
            reply_markup=keyboard
        )

    raw = args[1].strip()
    parts = raw.split(maxsplit=1)
    selector = parts[0].casefold()
    anime_filter = parts[1].strip() if len(parts) > 1 else None
    today = datetime.now(ZoneInfo("Asia/Kolkata")).date()

    if selector == "today":
        target_date = today
    elif selector == "yesterday":
        target_date = today - timedelta(days=1)
    else:
        try:
            target_date = datetime.strptime(selector, "%Y-%m-%d").date()
            anime_filter = parts[1].strip() if len(parts) > 1 else None
        except ValueError:
            # A plain anime name means today's releases for that title.
            target_date = today
            anime_filter = raw

    status = await message.reply("<b>Preparing selected-date retry scan...</b>")
    await run_retry_for_date(client, status, target_date, anime_filter)


@bot.on_callback_query(filters.regex(r"^retrydate:(today|yesterday)$"))
async def retry_date_callback(client, callback_query):
    if callback_query.from_user.id not in Var.ADMINS:
        return await callback_query.answer("Not authorized.", show_alert=True)
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    today = datetime.now(ZoneInfo("Asia/Kolkata")).date()
    target_date = today if callback_query.data.endswith(":today") else today - timedelta(days=1)
    await callback_query.answer(f"Checking {target_date.isoformat()} (IST)")
    await run_retry_for_date(client, callback_query.message, target_date)


@bot.on_message(filters.command("addtask") & filters.user(Var.ADMINS))
@new_task
@rate_limit(3)
async def add_custom_task(client, message: Message):
    """Accept one or many episode RSS URLs, then choose one destination."""
    try:
        # Supports both /addtask URL and /addtask followed by multiple URL lines.
        urls = re.findall(r"https?://[^\s<>]+", message.text or "")
        urls = list(dict.fromkeys(url.rstrip(".,") for url in urls))
        if urls:
            PENDING_ADDTASK_BATCHES[message.from_user.id] = urls

        channels = [{"id": int(Var.MAIN_CHANNEL), "name": "Main Channel"}]
        known = await db.get_all_anime_channels()
        me = await client.get_me()
        seen = {int(Var.MAIN_CHANNEL)}
        for anime_name, raw_id in known.items():
            try:
                channel_id = int(raw_id)
                if channel_id in seen:
                    continue
                chat = await get_chat_cached(client, channel_id)
                member = await client.get_chat_member(channel_id, me.id)
                status = str(getattr(member, "status", "")).lower()
                if status.endswith("administrator") or status.endswith("owner") or status.endswith("creator"):
                    if getattr(member, "can_post_messages", True) is not False:
                        channels.append({"id": channel_id, "name": (chat.title or anime_name)[:45]})
                        seen.add(channel_id)
            except Exception:
                continue

        rows = [[InlineKeyboardButton(ch["name"], callback_data=f"addtask_dest:{ch['id']}")]
                for ch in channels]
        if len(rows) == 1:
            PENDING_ADDTASK_BATCHES.pop(message.from_user.id, None)
            await message.reply(
                "<b>No verified destination channels were found.</b>\n"
                "Add the bot as an administrator to a channel and save it in the bot's channel mappings."
            )
            return
        prompt = (
            f"<b>{len(urls)} episode RSS links received.</b>\n"
            "<b>Choose the destination for this sequential all-quality batch:</b>"
            if urls else
            "<b>Select where the RSS episode batch should be posted:</b>\n"
            "<i>You can paste one RSS URL per line after selecting the channel.</i>"
        )
        await message.reply(prompt, reply_markup=InlineKeyboardMarkup(rows))
    except Exception as e:
        await message.reply(f"<b>Could not load destination channels:</b> {e}")


@bot.on_callback_query(filters.regex(r"^addtask_dest:(-?\d+)$"))
async def addtask_destination_callback(client, callback_query):
    if callback_query.from_user.id not in Var.ADMINS:
        return await callback_query.answer("Admin access required.", show_alert=True)
    try:
        destination = int(callback_query.data.split(":", 1)[1])
        await callback_query.answer("Checking destination channel...")
        destination, chat = await resolve_manual_upload_destination(
            client, destination, source="Selected /addtask channel"
        )

        urls = PENDING_ADDTASK_BATCHES.pop(callback_query.from_user.id, [])
        if not urls:
            await callback_query.message.edit_text(
                f"<b>Destination:</b> {chat.title or destination}\n"
                "<b>Now send one or more RSS URLs, one per line.</b>\n"
                "<i>Each RSS link must target the episode you want; this manual batch uploads 720p only.</i>"
            )
            try:
                reply = await client.ask(
                    chat_id=callback_query.from_user.id,
                    text="Paste the episode RSS URLs (one per line):",
                    filters=filters.text,
                    timeout=300
                )
            except asyncio.TimeoutError:
                return await callback_query.message.reply("RSS input timed out. Run /addtask again.")
            urls = list(dict.fromkeys(
                url.rstrip(".,")
                for url in re.findall(r"https?://[^\s<>]+", reply.text or "")
            ))

        if not urls:
            return await callback_query.message.reply("<b>No valid RSS URLs received.</b>")

        status_msg = await callback_query.message.reply(
            f"<b>Starting sequential all-quality batch...</b>\n"
            f"<b>Destination:</b> {chat.title or destination}\n"
            f"<b>Episodes queued:</b> {len(urls)}"
        )

        async def run_addtask_batch():
            nonlocal destination, chat
            completed, skipped, failed = 0, 0, []
            announcement_queue = []
            main_announcement_sent = False
            for index, rss_url in enumerate(urls, start=1):
                try:
                    await status_msg.edit_text(
                        f"<b>Processing episode {index}/{len(urls)}</b>\n"
                        f"<b>Qualities:</b> 480p + 720p + 1080p + HDRip\n"
                        f"<b>Destination:</b> {chat.title or destination}\n"
                        f"<code>{rss_url}</code>"
                    )
                    task_info = await getfeed(rss_url, 0)
                    if not task_info:
                        failed.append(f"{index}: RSS feed could not be read")
                        continue
                    # Do not skip an existing database record: it may contain
                    # only 3/4 qualities. get_animes reuses verified stored files
                    # and encodes only the missing quality before publishing.
                    # Await each episode completely before starting the next.
                    # The override is per task and does not alter global settings.
                    result = await get_animes(
                        task_info.title,
                        task_info.link,
                        force=True,
                        manual_search=True,
                        destination_channel=destination,
                        qualities_override=list(Var.QUALS),
                        defer_main_announcement=(int(destination) != int(Var.MAIN_CHANNEL))
                    )
                    if destination != int(Var.MAIN_CHANNEL):
                        # Keep the rest of this batch and its final announcement
                        # aligned if the chosen destination disappears mid-run.
                        destination, chat = await resolve_manual_upload_destination(
                            client, destination, source="/addtask batch destination"
                        )
                    if result in ("uploaded", "already_published"):
                        completed += 1
                        announcement_queue.append((task_info.title, task_info.link))
                    elif result in (None, "in_progress"):
                        # Some successful legacy paths return None; only count as
                        # completed when the task has not raised an exception.
                        completed += 1
                    else:
                        failed.append(f"{index}: {result}")
                except asyncio.CancelledError:
                    raise
                except Exception as episode_error:
                    failed.append(f"{index}: {str(episode_error)[:180]}")
                    await rep.report(
                        f"/addtask batch episode {index}/{len(urls)} failed: {episode_error}",
                        "error"
                    )
            # For a dedicated destination, publish exactly one Main Channel
            # announcement after the entire batch succeeds. Never announce
            # individual episodes while /addtask is processing the batch.
            if (int(destination) != int(Var.MAIN_CHANNEL)
                    and not failed and len(announcement_queue) == len(urls)):
                try:
                    await publish_manual_search_batch_announcement(
                        announcement_queue[0][0], announcement_queue, int(destination)
                    )
                    main_announcement_sent = True
                except Exception as announcement_error:
                    failed.append(f"Main Channel announcement: {str(announcement_error)[:180]}")
                    await rep.report(
                        f"/addtask combined Main Channel announcement failed: {announcement_error}",
                        "error"
                    )

            summary = (
                f"<b>All-quality batch finished.</b>\n"
                f"<b>Destination:</b> {chat.title or destination}\n"
                f"<b>Completed:</b> {completed}\n"
                f"<b>Already recorded/skipped:</b> {skipped}\n"
                f"<b>Failed:</b> {len(failed)}"
            )
            if int(destination) != int(Var.MAIN_CHANNEL):
                summary += f"\n<b>Main Channel:</b> {'One combined announcement sent.' if main_announcement_sent else 'No announcement sent (batch incomplete or announcement failed).'}"
            if failed:
                summary += "\n\n<b>Failed items:</b>\n" + "\n".join(failed[:10])
            await status_msg.edit_text(summary)

        job_id = secrets.token_hex(3)
        task = bot_loop.create_task(run_addtask_batch())
        ADD_TASK_JOBS[job_id] = {
            "task": task,
            "title": f"All-quality batch ({len(urls)} episodes)",
            "mode": "anime",
            "user_id": callback_query.from_user.id,
            "destination": destination
        }
        task.add_done_callback(lambda _task, jid=job_id: ADD_TASK_JOBS.pop(jid, None))
        await callback_query.message.edit_text(
            f"<b>All-quality batch queued.</b>\n"
            f"<b>Destination:</b> {chat.title or destination}\n"
            f"<b>Episodes:</b> {len(urls)}\n"
            f"<b>Job ID:</b> <code>{job_id}</code>\n"
            "<i>Each episode will receive all four configured qualities before the next episode starts.</i>"
        )
    except Exception as e:
        await callback_query.message.reply(f"<b>Error adding episode batch:</b> {e}")
        await rep.report(f"Task addition error: {e}", "error")


@bot.on_message(filters.command("canceltask") & filters.private & filters.user(Var.ADMINS))
@new_task
async def cancel_addtask_cmd(client, message: Message):
    """List manually added jobs and cancel only the selected job."""
    active = [
        (job_id, job) for job_id, job in ADD_TASK_JOBS.items()
        if not job["task"].done()
    ]
    if not active:
        return await message.reply(
            "<b>No manually added /addtask jobs are currently running.</b>"
        )
    buttons = [
        [InlineKeyboardButton(
            f"Cancel: {job['title'][:40]} ({job['mode']})",
            callback_data=f"cancel_addtask:{job_id}"
        )]
        for job_id, job in active
    ]
    await message.reply(
        "<b>Select the /addtask job you want to cancel:</b>",
        reply_markup=InlineKeyboardMarkup(buttons)
    )


@bot.on_callback_query(filters.regex(r"^cancel_addtask:([a-f0-9]+)$"))
async def cancel_addtask_callback(client, callback_query):
    job_id = callback_query.data.split(":", 1)[1]
    job = ADD_TASK_JOBS.get(job_id)
    if callback_query.from_user.id not in Var.ADMINS:
        return await callback_query.answer("Admin access required.", show_alert=True)
    if not job or job["task"].done():
        ADD_TASK_JOBS.pop(job_id, None)
        return await callback_query.answer("This task has already finished.", show_alert=True)

    job["task"].cancel()
    await callback_query.answer("Cancellation requested.")
    try:
        await callback_query.message.edit_text(
            f"<b>Cancellation requested for:</b> {job['title']}\n"
            "<i>The task will stop at its next cancellable async operation.</i>"
        )
    except Exception:
        pass

@bot.on_message(filters.command("status") & filters.user(Var.ADMINS))
@new_task
async def status_cmd(client, message: Message):
    try:
        mode = await db.get_mode()
        paused = ani_cache.get('global_pause', False)
        encoding = await db.get_encoding()
        channel_creation = await db.get_channel_creation()
        auto_del = Var.AUTO_DEL
        del_timer = Var.DEL_TIMER // 60
        anime_tasks = len([task for task in ani_cache.get('ongoing', set())])
        api_source = await db.get_api_source()
        
        status_text = (
            "<blockquote><b>Bot Status</b>\n\n"
            f"<b>Mode:</b> {mode.capitalize()}\n"
            f"<b>Status:</b> {'Paused ❚❚' if paused else 'Running ▷'}\n"
            f"<b>Encoding:</b> {'Enabled ✓' if encoding else 'Disabled ✘'}\n"
            f"<b>Channel Creation:</b> {'Enabled ✓' if channel_creation else 'Disabled ✘'}\n"
            f"<b>Auto Delete:</b> {'Enabled ✓' if auto_del else 'Disabled ✘'} ({del_timer} min)\n"
            f"<b>API Source:</b> {api_source.capitalize()}\n"
            f"<b>Active Tasks:</b> {anime_tasks}</blockquote>\n\n"
        )

        try:
            import psutil
            process = psutil.Process()
            memory_use = process.memory_info().rss / 1024 / 1024
            cpu_use = process.cpu_percent()
            status_text += f"<blockquote><b>Memory Usage:</b>\n<b>RAM:</b> {memory_use:.1f} MB\n<b>CPU:</b> {cpu_use}%</blockquote>"
        except ImportError:
            status_text += "<i>psutil not installed</i>"
            
        await message.reply_text(status_text)
        
    except Exception as e:
        await message.reply(f"Error getting status: {str(e)}")

@bot.on_message(filters.command("tasks") & filters.user(Var.ADMINS))
@new_task
async def tasks_cmd(client, message: Message):
    try:
        mode = await db.get_mode()
        active_tasks = ani_cache.get('ongoing', set())
        completed_tasks = ani_cache.get('completed', set())
        
        if not active_tasks and not completed_tasks:
            return await message.reply("<blockquote><b>No active or completed tasks.</b></blockquote>")
        
        status_text = f"<blockquote><b>Task Status ({mode.capitalize()} Mode)</b></blockquote>\n\n"
        
        if active_tasks:
            status_text += "<b>Active Tasks:</b>\n"
            for task_id in active_tasks:
                status_text += f"<blockquote>• <code>{task_id}</code></blockquote>\n"
        
        if completed_tasks:
            status_text += "\n<blockquote><b>Completed Tasks:</b></blockquote>\n"
            for task_id in completed_tasks:
                status_text += f"• <code>{task_id}</code>\n"
                
        await message.reply_text(status_text)
        
    except Exception as e:
        await message.reply(f"Error getting tasks: {str(e)}")

@bot.on_message(filters.command("cleartasks") & filters.user(Var.ADMINS))
@new_task
async def clear_tasks_cmd(client, message: Message):
    try:
        args = message.text.split()
        if len(args) > 1 and args[1] in ['active', 'completed', 'all']:
            task_type = args[1]
        else:
            task_type = 'all'
            
        if task_type in ['active', 'all']:
            ani_cache['ongoing'] = set()
        if task_type in ['completed', 'all']:
            ani_cache['completed'] = set()
            
        await message.reply(f"<blockquote><b>Cleared {task_type} tasks.</b></blockquote>")
        
    except Exception as e:
        await message.reply(f"Error clearing tasks: {str(e)}")

@bot.on_message(filters.command("help") & filters.user(Var.ADMINS))
@new_task
@rate_limit(2)
async def help_cmd(client, message: Message):
    help_pages = Var.HELP_PAGE_TEXT

    from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton
    page = 0
    if message.command and len(message.command) > 1 and message.command[1].isdigit():
        page = int(message.command[1]) - 1
    if page < 0 or page >= len(help_pages):
        page = 0
    nav_buttons = []
    if page > 0:
        nav_buttons.append(InlineKeyboardButton("Bᴀᴄᴋ", callback_data=f"help_page_{page}"))
    if page < len(help_pages) - 1:
        nav_buttons.append(InlineKeyboardButton("Nᴇxᴛ", callback_data=f"help_page_{page+2}"))
    markup = InlineKeyboardMarkup([nav_buttons]) if nav_buttons else None
    await send_with_pic(message, help_pages[page], reply_markup=markup)

@bot.on_callback_query(filters.regex(r"^help_page_(\d+)$"))
async def help_page_callback(client, callback_query):
    help_pages = Var.HELP_PAGE_TEXT
    page = int(callback_query.data.split("_")[2]) - 1
    from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton
    nav_buttons = []
    if page > 0:
        nav_buttons.append(InlineKeyboardButton("Bᴀᴄᴋ", callback_data=f"help_page_{page}"))
    if page < len(help_pages) - 1:
        nav_buttons.append(InlineKeyboardButton("Nᴇxᴛ", callback_data=f"help_page_{page+2}"))
    markup = InlineKeyboardMarkup([nav_buttons]) if nav_buttons else None
    await edit_callback_with_pic(callback_query, help_pages[page], markup)

@bot.on_message(filters.command("cleanup") & filters.user(Var.ADMINS))
@new_task
@rate_limit(30)
async def cleanup_cmd(client, message: Message):
    try:
        status_msg = await message.reply("<blockquote><b>Starting cleanup...</b></blockquote>")

        cleanup_dirs = [
            "./downloads",
            "./downloads/manga",
            "./encode",
            "./thumbs",
            "./torrents"
        ]
        
        total_files = 0
        total_size = 0
        
        for directory in cleanup_dirs:
            if not os.path.exists(directory):
                continue
                
            await status_msg.edit_text(f"<blockquote><b>Cleaning {directory}...</b></blockquote>")
            
            for root, dirs, files in os.walk(directory):
                for file in files:
                    try:
                        file_path = os.path.join(root, file)
                        size = os.path.getsize(file_path)
                        os.remove(file_path)
                        total_files += 1
                        total_size += size
                    except Exception as e:
                        await rep.report(f"Failed to delete {file}: {e}", "warning")
        
        if total_size < 1024:
            size_str = f"{total_size} B"
        elif total_size < 1024 * 1024:
            size_str = f"{total_size/1024:.1f} KB"
        elif total_size < 1024 * 1024 * 1024:
            size_str = f"{total_size/(1024*1024):.1f} MB"
        else:
            size_str = f"{total_size/(1024*1024*1024):.1f} GB"
            
        await status_msg.edit_text(
            f"<blockquote><b>Cleanup completed!</b>\n\n"
            f"<b>Files removed:</b> {total_files}\n"
            f"<b>Space freed:</b> {size_str}</blockquote>"
        )
        
    except Exception as e:
        await message.reply(f"<b>Cleanup failed:</b> {str(e)}")
        await rep.report(f"Cleanup error: {str(e)}", "error")

@bot.on_message(filters.command("restart") & filters.user(Var.ADMINS))
@new_task
@rate_limit(15)
async def restart_cmd(client, message: Message):
    try:
        msg = await message.reply("<blockquote><b>Restarting bot...</b></blockquote>")

        async with aiopen(".restart_msg", "w") as f:
            await f.write(f"{msg.chat.id}\n{msg.id}")

        await cleanup_cmd(client, message)

        os.execl(sys.executable, sys.executable, "-m", "bot")
        
    except Exception as e:
        await message.reply(f"<b>Restart failed:</b> {str(e)}")
        await rep.report(f"Restart error: {str(e)}", "error")

@bot.on_message(filters.command(["stats", "statistics"]) & filters.user(Var.ADMINS))
@new_task
@rate_limit(3)
async def stats_cmd(client, message: Message):
    try:
        status_msg = await message.reply("<b>Fetching statistics...</b>")

        total_animes = len(await db.get_all_anime_channels())
        total_fsubs = len(await db.list_fsubs())
        mode = await db.get_mode()
        active_tasks = len(ani_cache.get('ongoing', set()))
        completed_tasks = len(ani_cache.get('completed', set()))
        users_count = await db.get_users_count() if hasattr(db, 'get_users_count') else 0

        import psutil
        process = psutil.Process()

        cpu_usage = process.cpu_percent()
        ram_usage = process.memory_info().rss / 1024 / 1024

        uptime_str = get_readable_time(
            (datetime.now() - bot.start_time_helper.start_time).total_seconds()
        )
        
        stats = f"""
<b><blockquote>Bot Statistics</blockquote>

<blockquote>System:
• CPU Usage: {cpu_usage}%
• RAM Usage: {ram_usage:.1f} MB
• Uptime: {uptime_str}</blockquote>

<blockquote>Bot Status:
• Mode: {mode.capitalize()}
• Auto-Fetch: {'Paused' if ani_cache.get('global_pause') else 'Running'}
• Active Tasks: {active_tasks}
• Completed Tasks: {completed_tasks}
• Users: {users_count}</blockquote>

<blockquote>Database:
• Anime Channels: {total_animes}
• Force Sub Channels: {total_fsubs}
• Response Time: {await get_db_response_time()} ms</blockquote>

<blockquote>API:
• Source: {(await db.get_api_source()).capitalize()}
• Bot Ping: {await get_ping(bot)} ms</b></blockquote>
"""
        await status_msg.edit_text(stats)
        
    except Exception as e:
        await status_msg.edit_text(f"<b>✘ Error fetching stats:</b> {str(e)}")
        await rep.report(f"Stats error: {str(e)}", "error")


# ------------------------------------------------------------
# RSS-backed anime search (authorized feeds configured in the bot)
# ------------------------------------------------------------
ANIME_SEARCH_RESULTS = {}

@bot.on_message(filters.command("searchresume") & filters.private & filters.user(Var.ADMINS))
@new_task
async def resume_manual_search_uploads(client, message: Message):
    """Resume selected /search batches sequentially and announce each batch once."""
    tasks = await db.getPendingManualSearchTasks()
    if not tasks:
        return await message.reply(
            "<b>No interrupted /search uploads are waiting.</b>"
        )

    status = await message.reply(
        f"<b>Resuming saved /search uploads...</b>\n"
        f"Pending episodes: <code>{len(tasks)}</code>"
    )
    completed = skipped = failed = 0

    # Preserve original batch order and never mix destinations between anime.
    batches = {}
    for task in tasks:
        batch_key = str(task.get("batch_id") or task.get("_id"))
        batches.setdefault(batch_key, []).append(task)

    async with MANUAL_SEARCH_BATCH_LOCK:
        for batch_index, (batch_id, batch_tasks) in enumerate(batches.items(), start=1):
            anime_name = batch_tasks[0].get("anime_name") or "Selected anime"
            destination = batch_tasks[0].get("destination_channel")
            batch_queue = [
                (task.get("title"), task.get("torrent_url"))
                for task in sorted(batch_tasks, key=lambda item: item.get("position", 0))
            ]
            batch_completed = batch_skipped = 0
            batch_failed = False

            if destination is None or any(not title or not torrent for title, torrent in batch_queue):
                failed += 1
                await rep.report(
                    f"/searchresume skipped invalid saved batch {batch_id}",
                    "warning"
                )
                break

            for episode_index, task in enumerate(
                sorted(batch_tasks, key=lambda item: item.get("position", 0)), start=1
            ):
                title = task.get("title")
                torrent = task.get("torrent_url")
                await status.edit_text(
                    f"<b>Resuming anime batch {batch_index}/{len(batches)}</b>\n"
                    f"<b>{anime_name}</b> — episode {episode_index}/{len(batch_tasks)}\n"
                    f"<code>{title}</code>\nDestination: <code>{destination}</code>"
                )
                try:
                    while True:
                        if AUTO_UPLOAD_PRIORITY_PENDING.is_set():
                            await asleep(1)
                            continue
                        async with AUTO_UPLOAD_PRIORITY_LOCK:
                            if AUTO_UPLOAD_PRIORITY_PENDING.is_set():
                                continue
                            result = await get_animes(
                                title, torrent, force=True, manual_search=True,
                                destination_channel=int(destination),
                                defer_main_announcement=True
                            )
                            break
                    if result == "uploaded":
                        batch_completed += 1
                    elif result == "already_published":
                        batch_skipped += 1
                    else:
                        batch_failed = True
                        await rep.report(
                            f"/searchresume left batch {batch_id} pending at {title} "
                            f"(result={result!r})",
                            "warning"
                        )
                        break
                except Exception as error:
                    batch_failed = True
                    await rep.report(
                        f"/searchresume failed for {title}: {error}", "error"
                    )
                    break

            if batch_failed:
                failed += 1
                break

            try:
                await publish_manual_search_batch_announcement(
                    anime_name, batch_queue, int(destination)
                )
                # Mark tasks complete only after the combined Main Channel post
                # and its following sticker have been attempted successfully.
                for task in batch_tasks:
                    await db.markManualSearchTaskComplete(task.get("_id"))
                completed += batch_completed
                skipped += batch_skipped
            except Exception as announcement_error:
                failed += 1
                await rep.report(
                    f"/searchresume Main Channel batch announcement failed for "
                    f"{anime_name}: {announcement_error}",
                    "error"
                )
                break

    remaining = await db.getPendingManualSearchTasks()
    await status.edit_text(
        "<b>/searchresume finished.</b>\n"
        f"Uploaded: <code>{completed}</code>\n"
        f"Already posted: <code>{skipped}</code>\n"
        f"Failed: <code>{failed}</code>\n"
        f"Still pending: <code>{len(remaining)}</code>"
    )


@bot.on_message(filters.command("search") & filters.private & filters.user(Var.ADMINS))
@new_task
async def anime_search_cmd(client, message: Message):
    """Search configured RSS feeds and process every matching episode in 720p only."""
    parts = message.text.split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        return await message.reply("<b>Usage:</b> <code>/search Anime Name</code>")
    anime_name = parts[1].strip()
    status = await message.reply("<b>Searching configured anime RSS feeds...</b>")
    try:
        import html
        from bot.core.auto_animes import get_all_possible_anime_names, is_valid_torrent_url
        import re

        def normalize(value):
            # Strip release-group prefixes like [SubsPlease] before matching.
            value = re.sub(r"^\s*\[[^]]+\]\s*", "", str(value or ""))
            value = re.sub(r"\b(480|720|1080|2160)p\b", " ", value, flags=re.IGNORECASE)
            # Season/episode markers are parsed separately; remove them from
            # title matching so "Show Season 4" matches "Show S04 - 08".
            value = re.sub(r"\bseason\s*0*\d{1,2}\b|\bs\s*0*\d{1,2}(?=\s*[-._ ]|e)", " ", value, flags=re.IGNORECASE)
            value = re.sub(r"\b(?:episode|ep)\s*0*\d{1,3}\b", " ", value, flags=re.IGNORECASE)
            return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", value.lower())).strip()

        raw_aliases = await get_all_possible_anime_names(anime_name)
        # Resolve AniList metadata once for the search title. Its English,
        # romaji, native and synonym titles are important when SubsPlease uses
        # a different release-group title from the name typed by the admin.
        search_info = TextEditor(anime_name)
        search_data = {}
        try:
            await search_info.load_info()
            search_data = search_info.adata or {}
        except Exception as metadata_error:
            await rep.report(
                f"/search AniList metadata lookup failed for '{anime_name}'; continuing with RSS title matching: {metadata_error}",
                "warning", log=False,
            )
        search_title_data = search_data.get("title") or {}
        if isinstance(search_title_data, dict):
            raw_aliases.extend(
                value for value in search_title_data.values()
                if isinstance(value, str) and value.strip()
            )
        raw_aliases.extend(search_data.get("synonyms") or [])
        aliases = {normalize(x) for x in raw_aliases if x}
        aliases.add(normalize(anime_name))
        aliases.discard("")
        # Remove generic words so alternate punctuation/season formatting can
        # still match without accepting unrelated shows with one shared word.
        alias_tokens = [
            set(x.split()) for x in aliases
            if len(x.split()) >= 2
        ]

        def title_matches(normalized_title):
            # Reject tiny labels (e.g. navigation links "K", "L", "M") that
            # were previously accepted because a one-letter string is a
            # substring of every alias. Only compare meaningful show titles.
            normalized_title = str(normalized_title or "").strip()
            if len(normalized_title) < 5 or len(normalized_title.split()) < 2:
                return False
            if any(
                len(alias) >= 8 and len(alias.split()) >= 2
                and (alias == normalized_title or alias in normalized_title
                     or normalized_title in alias)
                for alias in aliases
            ):
                return True
            title_tokens = set(normalized_title.split())
            if any(len(tokens) >= 2 and tokens.issubset(title_tokens) for tokens in alias_tokens):
                return True
            # RSS titles often include a subtitle, punctuation or a release
            # suffix. Permit a strong token-overlap match, never a one-word
            # match, to avoid missing valid anime while rejecting unrelated shows.
            for alias in aliases:
                tokens = {token for token in alias.split() if len(token) > 1}
                if len(tokens) < 3:
                    continue
                overlap = len(tokens & title_tokens)
                if overlap >= 3 and overlap / len(tokens) >= 0.78:
                    return True
            return False
        feeds = await db.get_all_rss_links()
        urls = [x.get("link") for x in feeds if x.get("type") == "anime" and x.get("link")]
        configured = getattr(Var, "RSS_ITEMS_ANIME", []) or []
        if isinstance(configured, str):
            configured = configured.split()
        urls.extend(configured)

        # Always search SubsPlease's three release feeds as well. RSS_ITEMS_ANIME
        # is often set to only 1080p, while manual search must find 720p releases.
        low_end_feeds = getattr(Var, "RSS_LOW_END", {}) or {}
        urls.extend(low_end_feeds.values())
        # Include every commonly published SubsPlease resolution feed.
        # RSS is rolling, so combine feeds and the API catalogue below.
        urls.extend([
            "https://subsplease.org/rss/?r=480",
            "https://subsplease.org/rss/?r=720",
            "https://subsplease.org/rss/?r=1080",
        ])

        # SubsPlease's show page can list a release even when its own rolling
        # RSS/API search omits it. Search Nyaa's RSS index for the SubsPlease
        # release group as an additional source; its RSS enclosure is the
        # actual .torrent URL, unlike the human-facing Nyaa item page.
        from urllib.parse import quote_plus
        nyaa_terms = []
        for term in [anime_name, *raw_aliases]:
            term = str(term or "").strip()
            if term and term.casefold() not in {x.casefold() for x in nyaa_terms}:
                nyaa_terms.append(term)
        for term in nyaa_terms[:6]:
            query = quote_plus(f"[SubsPlease] {term}")
            urls.append(
                f"https://nyaa.si/?page=rss&q={query}&c=1_2&f=0"
            )
        urls = list(dict.fromkeys(str(x).strip() for x in urls if x and str(x).strip()))
        if not urls:
            return await status.edit_text("<b>No anime RSS feeds configured.</b> Set RSS_ITEMS_ANIME in Heroku Config Vars.")

        def season_from_identifier(value):
            value = str(value or "").replace("_", " ").replace("/", " ")
            patterns = (
                r"\bS\s*0*(\d{1,2})(?=\s*[-._ ]*E?\s*0*\d{1,3}\b)",
                r"\bS\s*0*(\d{1,2})\b",
                r"\bSeason\s*0*(\d{1,2})\b",
                r"\b(\d{1,2})(?:st|nd|rd|th)\s+Season\b",
            )
            for pattern in patterns:
                found = re.search(pattern, value, re.IGNORECASE)
                if found:
                    return int(found.group(1))
            return None

        explicit_season_match = re.search(r"\b(?:season|s)\s*0*(\d{1,2})\b", anime_name, re.IGNORECASE)
        requested_season = int(explicit_season_match.group(1)) if explicit_season_match else None

        matches, seen = [], set()
        # (verified season number or None, release title, torrent URL)
        catalogue_matches = []
        for feed_url in urls:
            try:
                entries = await getfeeds(feed_url)
            except Exception as feed_error:
                await rep.report(f"/search feed error {feed_url}: {feed_error}", "warning")
                continue
            for entry in entries:
                title = str(getattr(entry, "title", "") or "").strip()
                normalized_title = normalize(title)
                if not title or not title_matches(normalized_title):
                    continue
                candidates = []
                for enclosure in (getattr(entry, "enclosures", None) or []):
                    href = enclosure.get("href") or enclosure.get("url")
                    if href:
                        candidates.append(href)
                # feedparser can expose torrent URLs through links rather than
                # enclosures, especially for magnet-enabled RSS items.
                for rss_link in (getattr(entry, "links", None) or []):
                    href = rss_link.get("href")
                    if href:
                        candidates.append(href)
                if getattr(entry, "link", None):
                    candidates.append(entry.link)
                candidates = list(dict.fromkeys(str(x).strip() for x in candidates if x))
                torrent = None
                for candidate in candidates:
                    if await is_valid_torrent_url(candidate):
                        torrent = candidate
                        break
                if torrent and torrent not in seen:
                    seen.add(torrent)
                    matches.append((title, torrent))
        # RSS is a rolling feed and can omit older releases that remain listed
        # on the SubsPlease show page. Supplement it with SubsPlease's search API.
        try:
            import httpx
            async with httpx.AsyncClient(
                timeout=25,
                headers={"User-Agent": "Mozilla/5.0"}
            ) as api_client:
                # SubsPlease search uses the "s" parameter (not "q").
                # Search every known title variant: the API may index a show
                # under its full Japanese/romaji title rather than the short
                # English title entered in /search.
                api_payloads = []
                api_terms = []
                for term in [anime_name, *raw_aliases]:
                    term = str(term or "").strip()
                    if term and term.casefold() not in {x.casefold() for x in api_terms}:
                        api_terms.append(term)
                for term in api_terms[:8]:
                    try:
                        api_response = await api_client.get(
                            "https://subsplease.org/api/",
                            params={"f": "search", "tz": "Etc/GMT", "s": term}
                        )
                        api_response.raise_for_status()
                        payload = api_response.json()
                        if isinstance(payload, dict):
                            api_payloads.append(payload)
                    except Exception as search_error:
                        await rep.report(
                            f"/search SubsPlease API query failed for '{term}': {search_error}",
                            "warning"
                        )

                # Search API can omit an episode that is still present in the
                # site's latest catalogue. Query latest while the client is open.
                try:
                    latest_response = await api_client.get(
                        "https://subsplease.org/api/",
                        params={"f": "latest", "tz": "Etc/GMT"}
                    )
                    latest_response.raise_for_status()
                    api_payloads.append(latest_response.json())
                except Exception as latest_error:
                    await rep.report(
                        f"/search SubsPlease latest fallback failed for {anime_name}: {latest_error}",
                        "warning"
                    )

            for payload in api_payloads:
                if not isinstance(payload, dict):
                    continue
                api_results = (
                    payload.get("results")
                    or payload.get("latest")
                    or payload.get("releases")
                    or payload.get("data")
                    or {}
                )
                if isinstance(api_results, dict):
                    api_items = list(api_results.items())
                elif isinstance(api_results, list):
                    api_items = list(enumerate(api_results))
                else:
                    api_items = []

                for release_key, item in api_items:
                    if not isinstance(item, dict):
                        continue
                    show_name = str(item.get("show") or "").strip()
                    episode_name = str(item.get("episode") or "").strip()
                    if show_name and episode_name:
                        episode_text = episode_name.strip()
                        if re.fullmatch(r"\d{1,3}(?:v\d+)?", episode_text, re.IGNORECASE):
                            base_title = f"{show_name} - Episode {episode_text}"
                        else:
                            base_title = f"{show_name} {episode_text}"
                    else:
                        base_title = str(item.get("title") or release_key or "").strip()
                    normalized_title = normalize(base_title)
                    if not base_title or not title_matches(normalized_title):
                        continue

                    downloads = item.get("downloads") or []
                    if isinstance(downloads, dict):
                        downloads = list(downloads.values())

                    for download in downloads:
                        if not isinstance(download, dict):
                            continue
                        candidate = download.get("magnet") or download.get("torrent") or download.get("url")
                        if not candidate:
                            continue
                        candidate = str(candidate).strip()
                        if not await is_valid_torrent_url(candidate):
                            continue
                        resolution = str(download.get("res") or download.get("resolution") or "").strip()
                        release_title = f"{base_title} [{resolution}p]" if resolution else base_title
                        if candidate not in seen:
                            seen.add(candidate)
                            matches.append((release_title, candidate))

            # Fetch the complete historical catalogue for every matching show.
            # Search/latest endpoints may expose the show page or SID under
            # different keys, so retain either identifier and query f=show.
            show_catalogues = {}
            for payload in api_payloads:
                if not isinstance(payload, dict):
                    continue
                result_items = (
                    payload.get("results") or payload.get("latest")
                    or payload.get("releases") or payload.get("data") or payload
                )
                if isinstance(result_items, dict):
                    iterable = result_items.values()
                elif isinstance(result_items, list):
                    iterable = result_items
                else:
                    iterable = []
                for item in iterable:
                    if not isinstance(item, dict):
                        continue
                    # Only the explicit show field is a reliable show name.
                    # Generic title/key fields can contain episode labels or IDs.
                    show_name = str(item.get("show") or "").strip()
                    if not show_name or not title_matches(normalize(show_name)):
                        continue
                    page_path = (
                        item.get("page") or item.get("show_page")
                        or item.get("show_url") or item.get("url")
                    )
                    sid = item.get("sid") or item.get("show_id")
                    page_url = ""
                    if page_path:
                        page_path = str(page_path).strip()
                        page_url = (
                            page_path if page_path.startswith("http")
                            else "https://subsplease.org/" + page_path.lstrip("/")
                        )
                    catalogue_key = (str(sid or ""), page_url)
                    previous_catalogue = show_catalogues.get(catalogue_key)
                    previous_season = previous_catalogue[1] if isinstance(previous_catalogue, tuple) else None
                    release_season = (
                        season_from_identifier(item.get("title"))
                        or season_from_identifier(item.get("episode"))
                        or season_from_identifier(item.get("show"))
                    )
                    show_catalogues[catalogue_key] = (
                        show_name, release_season or previous_season
                    )

            async with httpx.AsyncClient(
                timeout=25,
                follow_redirects=True,
                max_redirects=10,
                headers={
                    "User-Agent": "Mozilla/5.0 (compatible; AnimeSoulBot/1.0)",
                    "Accept": "text/html,application/json,*/*",
                }
            ) as catalogue_client:
                # Search/latest may omit show pages. Search the complete show directory too.
                try:
                    directory_response = await catalogue_client.get("https://subsplease.org/shows/")
                    directory_response.raise_for_status()
                    for href, label in re.findall(
                        r'<a[^>]+href=["\']([^"\']+)["\'][^>]*>(.*?)</a>',
                        directory_response.text, re.IGNORECASE | re.DOTALL
                    ):
                        clean_label = re.sub(r"<[^>]+>", " ", label)
                        clean_label = re.sub(r"\s+", " ", clean_label).strip()
                        # The directory contains one-letter navigation links.
                        # Accept only real /shows/ entries with a meaningful title.
                        href = str(href or "").strip()
                        if (
                            clean_label
                            and len(clean_label) >= 5
                            and len(clean_label.split()) >= 2
                            and "/shows/" in href
                            and title_matches(normalize(clean_label))
                        ):
                            page_url = (
                                href if href.startswith("http")
                                else "https://subsplease.org/" + href.lstrip("/")
                            )
                            # Keep every operation that uses catalogue_key inside
                            # the matching-link branch. If the directory has no
                            # matching href, do not reference an uninitialized key.
                            catalogue_key = ("", page_url)
                            previous_catalogue = show_catalogues.get(catalogue_key)
                            previous_season = (
                                previous_catalogue[1]
                                if isinstance(previous_catalogue, tuple) else None
                            )
                            show_catalogues[catalogue_key] = (clean_label, previous_season)
                except Exception as directory_error:
                    await rep.report(
                        f"/search SubsPlease show-directory lookup failed for {anime_name}: {directory_error}",
                        "warning"
                    )

                # After the catalogue map exists, transfer an explicit season
                # marker from a matching release to its exact show catalogue.
                # This avoids the previous initialization-order crash and does
                # not infer a season from an unrelated show or generic catalogue.
                for release_title, _release_torrent in matches:
                    release_season = season_from_identifier(release_title)
                    if release_season is None:
                        continue
                    normalized_release = normalize(release_title)
                    for catalogue_key, catalogue_info in list(show_catalogues.items()):
                        catalogue_name, existing_season = (
                            catalogue_info if isinstance(catalogue_info, tuple)
                            else (catalogue_info, None)
                        )
                        normalized_show = normalize(catalogue_name)
                        if normalized_show and (
                            normalized_release == normalized_show
                            or normalized_release.startswith(normalized_show + " ")
                        ):
                            show_catalogues[catalogue_key] = (
                                catalogue_name, release_season
                            )

                for (sid, page_url), catalogue_info in show_catalogues.items():
                    show_name, catalogue_season_hint = (
                        catalogue_info if isinstance(catalogue_info, tuple)
                        else (catalogue_info, None)
                    )
                    try:
                        if not sid and page_url:
                            page_response = await catalogue_client.get(page_url)
                            page_response.raise_for_status()
                            # SID may be on the table or embedded in page JavaScript.
                            sid_match = (
                                re.search(
                                    r"<table[^>]*id=[\"']show-release-table[\"'][^>]*\bsid=[\"'](\d+)[\"']",
                                    page_response.text, re.IGNORECASE
                                )
                                or re.search(
                                    r"<table[^>]*\bsid=[\"'](\d+)[\"'][^>]*id=[\"']show-release-table[\"']",
                                    page_response.text, re.IGNORECASE
                                )
                                or re.search(
                                    r"\b(?:sid|show_id|showId)\b\s*[:=]\s*[\"']?(\d+)",
                                    page_response.text, re.IGNORECASE
                                )
                            )
                            if sid_match:
                                sid = sid_match.group(1)
                        if not sid:
                            await rep.report(
                                f"/search: no SubsPlease show ID/page available for {show_name}",
                                "warning"
                            )
                            continue

                        show_response = await catalogue_client.get(
                            "https://subsplease.org/api/",
                            params={"f": "show", "tz": "Etc/GMT", "sid": sid}
                        )
                        show_response.raise_for_status()
                        show_payload = show_response.json()
                        episode_map = (
                            show_payload.get("episode") or show_payload.get("episodes") or {}
                        ) if isinstance(show_payload, dict) else {}
                        if isinstance(episode_map, dict):
                            episode_items = episode_map.values()
                        elif isinstance(episode_map, list):
                            episode_items = episode_map
                        else:
                            episode_items = []

                        for episode_item in episode_items:
                            if not isinstance(episode_item, dict):
                                continue
                            episode_no = str(
                                episode_item.get("episode") or episode_item.get("number") or ""
                            ).strip()
                            if not episode_no:
                                continue
                            downloads = episode_item.get("downloads") or []
                            if isinstance(downloads, dict):
                                downloads = list(downloads.values())
                            for download in downloads:
                                if not isinstance(download, dict):
                                    continue
                                candidate = (
                                    download.get("magnet") or download.get("torrent")
                                    or download.get("url")
                                )
                                if not candidate:
                                    continue
                                candidate = str(candidate).strip()
                                if not await is_valid_torrent_url(candidate):
                                    continue
                                resolution = str(
                                    download.get("res") or download.get("resolution") or ""
                                ).strip()
                                # Keep the historical catalogue separate until
                                # the requested/current season has been resolved.
                                release_title = f"{show_name} - Episode {episode_no}"
                                if resolution:
                                    release_title += f" [{resolution}p]"
                                # A catalogue is only assigned to a season when
                                # its show title or URL explicitly identifies it.
                                catalogue_season = (
                                    catalogue_season_hint
                                    or season_from_identifier(show_name)
                                    or season_from_identifier(page_url)
                                )
                                if candidate not in seen:
                                    seen.add(candidate)
                                    catalogue_matches.append((catalogue_season, release_title, candidate))
                    except Exception as show_error:
                        await rep.report(
                            f"/search full SubsPlease catalogue failed for {show_name}: {show_error}",
                            "warning"
                        )
        except Exception as api_error:
            await rep.report(
                f"/search SubsPlease API fallback failed for {anime_name}: {api_error}",
                "warning"
            )

        if not matches and not catalogue_matches:
            return await status.edit_text(
                f"<b>No matching torrent release found:</b> <code>{anime_name}</code>\n"
                "RSS, SubsPlease search API and the full show catalogue did not return a usable torrent link."
            )

        # One source torrent per episode: prefer the highest available source
        # (1080p > 720p > SD). The encoder creates the configured output set:
        # 480p, 720p, 1080p and HDRip. Do not pass qualities_override here:
        # older deployed get_animes builds do not accept that keyword.
        import re

        def extract_episode_number(title):
            # SubsPlease titles vary: "S2 — 04", "S2 - 04",
            # "S02E04", "Episode 04", or a separate trailing "04".
            # Normalize every Unicode dash before matching.
            value = str(title or "").replace("—", "-").replace("–", "-").replace("−", "-")
            patterns = (
                r"\bS\s*\d{1,2}\s*[-._ ]+\s*0*(\d{1,3})\b",
                r"\bS\s*\d{1,2}\s*E\s*0*(\d{1,3})\b",
                r"\b(?:EP|EPISODE)\s*[-._ ]*0*(\d{1,3})\b",
                r"(?:^|[-._\s])\s*0*(\d{1,3})(?:v\d+)?(?=\s*(?:\(|\[|$))",
            )
            for pattern in patterns:
                found = re.search(pattern, value, re.IGNORECASE)
                if found:
                    number = int(found.group(1))
                    if 1 <= number <= 999:
                        return number
            return None

        def extract_season_number(title):
            value = str(title or "").replace("—", "-").replace("–", "-").replace("−", "-")
            patterns = (
                r"\bS0*(\d{1,2})(?=\s*[-._ ]*E?\s*0*\d{1,3}\b)",
                r"\bSeason\s*0*(\d{1,2})\b",
                r"\b(\d{1,2})(?:st|nd|rd|th)\s+Season\b",
            )
            for pattern in patterns:
                found = re.search(pattern, value, re.IGNORECASE)
                if found:
                    return int(found.group(1))
            return None

        # Separate seasons before deduplicating episode numbers. Never let
        # Season 1 Episode 01 replace Season 4 Episode 01.
        tagged_seasons = {
            season for title, _ in matches
            if (season := extract_season_number(title)) is not None
        }
        tagged_catalogue_seasons = {
            season for season, _, _ in catalogue_matches if season is not None
        }
        verified_seasons = tagged_seasons | tagged_catalogue_seasons

        # Never relabel an unseasoned show's complete catalogue as a requested
        # later season. Explicit season requests require evidence in the release
        # title or the SubsPlease show identifier.
        if requested_season is not None:
            current_season = requested_season
            if current_season > 1 and current_season not in verified_seasons:
                return await status.edit_text(
                    f"<b>Season {current_season} could not be verified:</b> "
                    f"<code>{anime_name}</code>\n"
                    "SubsPlease results do not identify this as that season. "
                    "No other season will be relabelled or uploaded."
                )
        elif verified_seasons:
            current_season = max(verified_seasons)
        elif matches or catalogue_matches:
            current_season = 1
        else:
            return await status.edit_text(
                f"<b>Could not determine the season for:</b> <code>{anime_name}</code>\n"
                "No usable SubsPlease releases or show catalogue were found."
            )

        season_matches = [
            (title, torrent) for title, torrent in matches
            if extract_season_number(title) == current_season
            or (current_season == 1 and extract_season_number(title) is None)
        ]

        # Use the highest episode number actually released in the verified
        # season as the live-season boundary. SubsPlease's show endpoint can
        # contain a complete/older catalogue; without this cap it can make an
        # ongoing season appear to have 24 episodes when only 8 have aired.
        current_release_episode_numbers = [
            number for title, _torrent in season_matches
            if (number := extract_episode_number(title)) is not None
        ]
        latest_released_episode = (
            max(current_release_episode_numbers)
            if current_release_episode_numbers else None
        )

        # Only use historical catalogue entries whose show name/URL verifies
        # the selected season, and never show catalogue episodes beyond the
        # newest episode confirmed by a real release in that season.
        for catalogue_season, title, torrent in catalogue_matches:
            if catalogue_season != current_season and not (
                catalogue_season is None and current_season == 1
            ):
                continue
            catalogue_episode_number = extract_episode_number(title)
            if (
                latest_released_episode is not None
                and catalogue_episode_number is not None
                and catalogue_episode_number > latest_released_episode
            ):
                continue
            season_matches.append((title, torrent))

        selected = {}
        for title, torrent in season_matches:
            episode_number = extract_episode_number(title)
            episode_key = (
                f"s{current_season:02d}:ep{episode_number:03d}"
                if episode_number is not None else f"s{current_season:02d}:release:{torrent}"
            )
            resolution_match = re.search(r"(360|480|720|1080|2160)\s*p?", title, re.IGNORECASE)
            resolution = int(resolution_match.group(1)) if resolution_match else 0
            previous = selected.get(episode_key)
            if previous is None or resolution > previous[0]:
                selected[episode_key] = (resolution, episode_number, title, torrent)

        selected_matches = [
            (title, torrent)
            for _, _, title, torrent in sorted(
                selected.values(),
                key=lambda item: (item[1] is None, item[1] if item[1] is not None else 9999, item[2].lower())
            )
        ]

        if not selected_matches:
            return await status.edit_text("<b>No selectable episodes were found.</b>")

        # Keep the search results pending until the admin chooses episodes.
        synopsis = re.sub(r"<[^>]+>", " ", str(search_data.get("description") or ""))
        synopsis = re.sub(r"\\s+", " ", synopsis).strip()
        synopsis = synopsis[:650].rsplit(" ", 1)[0] + "..." if len(synopsis) > 650 else synopsis
        resolved_title = (
            search_title_data.get("english") or search_title_data.get("romaji") or anime_name
            if isinstance(search_title_data, dict) else anime_name
        )
        ANIME_SEARCH_RESULTS[status.id] = {
            "user_id": message.from_user.id,
            "anime": anime_name,
            "display_title": resolved_title,
            "synopsis": synopsis,
            "season": current_season,
            "episodes": selected_matches,
            "selected": set(),
        }

        def build_episode_keyboard(message_id, state):
            rows = []
            episodes = state["episodes"]
            chosen = state["selected"]
            for index, (title, _) in enumerate(episodes):
                episode_number = extract_episode_number(title)
                label = f"S{current_season:02d} • Episode {episode_number:02d}" if episode_number is not None else f"S{current_season:02d} • Release {index + 1}"
                prefix = "☑" if index in chosen else "□"
                rows.append(InlineKeyboardButton(f"{prefix} {label}", callback_data=f"aselect:{message_id}:{index}"))
            keyboard = [rows[i:i + 2] for i in range(0, len(rows), 2)]
            keyboard.append([
                InlineKeyboardButton("Select All", callback_data=f"aselectall:{message_id}"),
                InlineKeyboardButton("Clear", callback_data=f"aselectclear:{message_id}"),
            ])
            keyboard.append([InlineKeyboardButton("⬆ Upload Selected", callback_data=f"aupload:{message_id}")])
            return InlineKeyboardMarkup(keyboard)

        await status.edit_text(
            f"<b>Search results:</b> <code>{html.escape(str(resolved_title))}</code>\n"
            f"<b>Season selected:</b> <code>{current_season}</code> (newest season-tagged releases found)\n"
            f"<b>Episodes found:</b> {len(selected_matches)}\n"
            + (f"<blockquote expandable><b>Synopsis:</b> {html.escape(synopsis)}</blockquote>\n" if synopsis else "")
            + "<b>Output qualities:</b> 480p | 720p | 1080p | HDRip\n\n"
            + "Choose only the episodes you want to upload, then tap <b>Upload Selected</b>.",
            reply_markup=build_episode_keyboard(status.id, ANIME_SEARCH_RESULTS[status.id])
        )
    except Exception as error:
        await status.edit_text(f"<b>Search failed:</b> <code>{str(error)[:600]}</code>")
        await rep.report(f"/search failed: {error}", "error")



@bot.on_callback_query(filters.regex(r"^aselect:(\d+):(\d+)$"))
async def anime_search_select_callback(client, callback_query):
    # Acknowledge the tap before editing Telegram markup; slow edits otherwise
    # leave the iOS client showing a spinner and make the button feel dead.
    try:
        await callback_query.answer("Updating selection...")
    except Exception:
        pass
    if not callback_query.from_user or callback_query.from_user.id not in Var.ADMINS:
        return
    try:
        _, message_id, raw_index = callback_query.data.split(":")
        message_id, index = int(message_id), int(raw_index)
        state = ANIME_SEARCH_RESULTS.get(message_id)
        if not state or state["user_id"] != callback_query.from_user.id:
            return await callback_query.message.reply_text(
                "<b>Search selection expired.</b> Run /search again."
            )
        if index < 0 or index >= len(state["episodes"]):
            return await callback_query.message.reply_text("<b>Episode selection is invalid.</b> Run /search again.")
        if index in state["selected"]:
            state["selected"].remove(index)
        else:
            state["selected"].add(index)
        await callback_query.message.edit_reply_markup(
            reply_markup=build_anime_search_keyboard(message_id, state)
        )
    except Exception as error:
        await rep.report(f"/search selection callback failed: {error}", "error")
        try:
            await callback_query.message.reply_text(
                f"<b>Could not update selection:</b> <code>{str(error)[:250]}</code>"
            )
        except Exception:
            pass


def build_anime_search_keyboard(message_id, state):
    import re
    rows = []
    for index, (title, _) in enumerate(state["episodes"]):
        normalized_title = str(title or "").replace("—", "-").replace("–", "-").replace("−", "-")
        episode_number = re.search(
            r"\bS\s*\d{1,2}\s*[-._ ]+\s*0*(\d{1,3})\b|"
            r"\bS\s*\d{1,2}\s*E\s*0*(\d{1,3})\b|"
            r"\b(?:EP|EPISODE)\s*[-._ ]*0*(\d{1,3})\b|"
            r"(?:^|[-._])\s*0*(\d{1,3})(?=\s*(?:\(|\[|$))",
            normalized_title,
            re.IGNORECASE
        )
        number = next((group for group in episode_number.groups() if group), None) if episode_number else None
        season = int(state.get("season") or 1)
        label = f"S{season:02d} • Episode {int(number):02d}" if number else f"S{season:02d} • Release {index + 1}"
        prefix = "☑" if index in state["selected"] else "□"
        rows.append(InlineKeyboardButton(f"{prefix} {label}", callback_data=f"aselect:{message_id}:{index}"))
    keyboard = [rows[i:i + 2] for i in range(0, len(rows), 2)]
    keyboard.append([
        InlineKeyboardButton("Select All", callback_data=f"aselectall:{message_id}"),
        InlineKeyboardButton("Clear", callback_data=f"aselectclear:{message_id}"),
    ])
    keyboard.append([InlineKeyboardButton("⬆ Upload Selected", callback_data=f"aupload:{message_id}")])
    return InlineKeyboardMarkup(keyboard)


@bot.on_callback_query(filters.regex(r"^aselectall:(\d+)$"))
async def anime_search_select_all_callback(client, callback_query):
    try:
        await callback_query.answer("Selecting all...")
    except Exception:
        pass
    if not callback_query.from_user or callback_query.from_user.id not in Var.ADMINS:
        return
    message_id = int(callback_query.data.split(":")[1])
    state = ANIME_SEARCH_RESULTS.get(message_id)
    if not state or state["user_id"] != callback_query.from_user.id:
        return await callback_query.message.reply_text("<b>Search selection expired.</b> Run /search again.")
    state["selected"] = set(range(len(state["episodes"])))
    await callback_query.message.edit_reply_markup(reply_markup=build_anime_search_keyboard(message_id, state))


@bot.on_callback_query(filters.regex(r"^aselectclear:(\d+)$"))
async def anime_search_clear_callback(client, callback_query):
    try:
        await callback_query.answer("Clearing selection...")
    except Exception:
        pass
    if not callback_query.from_user or callback_query.from_user.id not in Var.ADMINS:
        return
    message_id = int(callback_query.data.split(":")[1])
    state = ANIME_SEARCH_RESULTS.get(message_id)
    if not state or state["user_id"] != callback_query.from_user.id:
        return await callback_query.message.reply_text("<b>Search selection expired.</b> Run /search again.")
    state["selected"].clear()
    await callback_query.message.edit_reply_markup(reply_markup=build_anime_search_keyboard(message_id, state))


@bot.on_callback_query(filters.regex(r"^aupload:(\d+)$"))
async def anime_search_upload_callback(client, callback_query):
    # Telegram callback queries expire quickly. Acknowledge immediately,
    # before MongoDB reads or per-channel permission checks.
    try:
        await callback_query.answer()
    except Exception:
        pass

    if callback_query.from_user.id not in Var.ADMINS:
        return
    message_id = int(callback_query.data.split(":")[1])
    state = ANIME_SEARCH_RESULTS.get(message_id)
    if not state or state["user_id"] != callback_query.from_user.id:
        return await callback_query.message.edit_text(
            "<b>Search results expired. Run /search again.</b>"
        )
    chosen = sorted(state["selected"])
    if not chosen:
        return await callback_query.message.edit_text(
            "<b>Select at least one episode first, then tap Upload Selected.</b>",
            reply_markup=build_anime_search_keyboard(message_id, state)
        )

    # Channel destinations are managed through the original /addanime command.
    channel_candidates = []
    try:
        known = await db.get_all_anime_channels()
        channel_candidates.extend(
            (anime_name, raw_id) for anime_name, raw_id in (known or {}).items()
        )
    except Exception as channel_error:
        print(f"Could not read legacy anime channel mappings: {channel_error}")

    channels = [{"id": int(Var.MAIN_CHANNEL), "name": "Main Channel"}]
    me = await client.get_me()
    seen = {int(Var.MAIN_CHANNEL)}
    for anime_name, raw_id in channel_candidates:
        try:
            if raw_id is None:
                continue
            channel_id = int(raw_id)
            if channel_id in seen:
                continue
            chat = await get_chat_cached(client, channel_id)
            member = await client.get_chat_member(channel_id, me.id)
            status = str(getattr(member, "status", "")).lower()
            is_admin = (
                "administrator" in status
                or "creator" in status
                or "owner" in status
            )
            if not is_admin or getattr(member, "can_post_messages", True) is False:
                continue
            channels.append({
                "id": channel_id,
                "name": str(chat.title or anime_name or f"Channel {channel_id}")[:45]
            })
            seen.add(channel_id)
        except Exception as channel_error:
            print(f"Skipping inaccessible upload channel {anime_name} ({raw_id}): {channel_error}")
            continue

    rows = [
        [InlineKeyboardButton(ch["name"], callback_data=f"searchdest:{message_id}:{ch['id']}")]
        for ch in channels
    ]
    if len(channels) == 1:
        notice = (
            "<b>No connected dedicated anime channels were found.</b>\n"
            "Only Main Channel is currently available. Add anime destinations with /addanime, "
            "and make sure the bot is an administrator with posting permission."
        )
    else:
        notice = "<b>Choose the channel where these episodes should be posted:</b>"

    await callback_query.message.edit_text(
        f"<b>Selected episodes:</b> {len(chosen)}\n"
        f"<b>Anime:</b> <code>{state['anime']}</code>\n"
        f"{notice}",
        reply_markup=InlineKeyboardMarkup(rows)
    )


@bot.on_callback_query(filters.regex(r"^searchdest:(\d+):(-?\d+)$"))
async def anime_search_destination_callback(client, callback_query):
    # Acknowledge before channel permission checks or MongoDB writes so the
    # Telegram callback query cannot expire while this handler is working.
    try:
        await callback_query.answer()
    except Exception:
        pass
    if callback_query.from_user.id not in Var.ADMINS:
        return
    _, raw_message_id, raw_destination = callback_query.data.split(":")
    message_id, destination = int(raw_message_id), int(raw_destination)
    state = ANIME_SEARCH_RESULTS.get(message_id)
    if not state or state["user_id"] != callback_query.from_user.id:
        return await callback_query.message.edit_text("<b>Search results expired. Run /search again.</b>")
    try:
        destination, chat = await resolve_manual_upload_destination(
            client, destination, source="Selected /search channel"
        )
    except Exception as destination_error:
        return await callback_query.message.edit_text(
            f"<b>Cannot publish to selected channel or Main Channel:</b> {str(destination_error)[:400]}"
        )

    # Keep the batch workflow in its own try block. Previously this code was
    # indented inside the destination-error handler, after an unconditional
    # return, so a successful channel selection never started the upload.
    try:
        queue = [state["episodes"][i] for i in sorted(state["selected"])]
        anime_name = state["anime"]
        batch_id = secrets.token_hex(8)
        # Save the complete selected queue before uploading the first episode.
        # If Heroku restarts mid-batch, /searchresume can continue the remainder.
        for position, (episode_title, episode_torrent) in enumerate(queue):
            await db.saveManualSearchTask(
                batch_id, anime_name, position, episode_title,
                episode_torrent, destination
            )
        ANIME_SEARCH_RESULTS.pop(message_id, None)
        await callback_query.message.edit_text(
            f"<b>Uploading selected episodes:</b> <code>{anime_name}</code>\n"
            f"<b>Destination:</b> {chat.title or destination}\n"
            f"<b>Selected:</b> {len(queue)}"
        )
        completed = skipped = failed = 0
        last_uploaded_title = None
        # Hold the upload pipeline for this entire anime/channel batch.
        # Concurrent /search selections wait until this batch is complete.
        async with MANUAL_SEARCH_BATCH_LOCK:
            async with AUTO_UPLOAD_PRIORITY_LOCK:
                MANUAL_SEARCH_HOLD.set()
            try:
                for position, (title, torrent) in enumerate(queue):
                    task_id = f"{batch_id}:{position}"
                    try:
                        # Serialize against any scanner task already in flight,
                        # but never wait on AUTO_UPLOAD_PRIORITY_PENDING itself.
                        # A cancelled/stale scanner can leave that Event set forever,
                        # which previously made Upload Selected appear to do nothing.
                        async with AUTO_UPLOAD_PRIORITY_LOCK:
                            await rep.report(
                                f"/search batch {batch_id} destination {destination}: "
                                f"episode {position + 1}/{len(queue)} — {title}", "info",
                                log=False
                            )
                            result = await get_animes(
                                title, torrent, force=True, manual_search=True,
                                destination_channel=destination,
                                defer_main_announcement=True
                            )
                        if destination != int(Var.MAIN_CHANNEL):
                            # Re-check after each episode; if the selected channel
                            # was deleted mid-batch, remaining episodes go to Main.
                            destination, chat = await resolve_manual_upload_destination(
                                client, destination, source="/search batch destination"
                            )
                        if result == "already_published":
                            skipped += 1
                            await rep.report(
                                f"/search skipped: already posted in selected channel {destination}: {title}",
                                "warning"
                            )
                        elif result == "uploaded":
                            completed += 1
                            last_uploaded_title = title
                            await rep.report(
                                f"/search upload completed in {destination}: {title}", "info"
                            )
                        else:
                            failed += 1
                            await rep.report(
                                f"/search did not confirm upload for {title} (result={result!r})",
                                "warning"
                            )
                            # Keep later anime batches behind this unconfirmed task.
                            break
                    except Exception as item_error:
                        failed += 1
                        await rep.report(
                            f"/search selected episode failed ({title}): {item_error}", "error"
                        )
                        break
            finally:
                MANUAL_SEARCH_HOLD.clear()

        main_announcement_sent = destination == int(Var.MAIN_CHANNEL) and (completed + skipped > 0)
        if failed == 0 and completed + skipped > 0:
            try:
                if destination != int(Var.MAIN_CHANNEL):
                    await publish_manual_search_batch_announcement(
                        anime_name, queue, destination
                    )
                    main_announcement_sent = True
                # If Main Channel was selected/fallback, each episode card is
                # already published there; do not create a duplicate batch card.
                for position in range(len(queue)):
                    await db.markManualSearchTaskComplete(f"{batch_id}:{position}")
            except Exception as announcement_error:
                failed += 1
                await rep.report(
                    f"/search batch Main Channel announcement failed for {anime_name}: {announcement_error}",
                    "error"
                )

        await callback_query.message.edit_text(
            f"<b>Search upload finished:</b> <code>{anime_name}</code>\n"
            f"<b>Selected destination:</b> {chat.title or destination}\n"
            f"<b>Posted:</b> {completed}\n<b>Already in this channel:</b> {skipped}\n"
            f"<b>Failed / unconfirmed:</b> {failed}\n"
            f"<b>Main Channel:</b> {'Episodes posted directly here.' if destination == int(Var.MAIN_CHANNEL) and main_announcement_sent else 'One join-request announcement sent after the full batch.' if main_announcement_sent else 'No announcement sent; check failed/unconfirmed uploads.'}"
        )
    except Exception as error:
        await callback_query.message.edit_text(f"<b>Could not upload to selected channel:</b> {str(error)[:500]}")
        await rep.report(f"/search destination upload error: {error}", "error")


@bot.on_message(filters.command("dualaudio") & filters.private & filters.user(Var.ADMINS))
@new_task
async def dual_audio_list_cmd(client, message: Message):
    """List explicit dual-audio RSS releases; never upload until an admin selects one."""
    status = await message.reply("<b>Scanning configured anime feeds for dual-audio releases...</b>")
    try:
        from bot.core.auto_animes import is_valid_torrent_url
        configured = list(getattr(Var, "RSS_ITEMS_ANIME", []) or [])
        low_end = getattr(Var, "RSS_LOW_END", {}) or {}
        if isinstance(low_end, dict):
            configured.extend(low_end.values())
        try:
            saved = await db.get_all_rss_links()
            configured.extend(
                item.get("link") for item in (saved or [])
                if item.get("type") == "anime" and item.get("link")
            )
        except Exception:
            pass
        urls = list(dict.fromkeys(str(url).strip() for url in configured if url))
        if not urls:
            return await status.edit_text("<b>No anime RSS feeds are configured.</b>")

        feeds = await asyncio.gather(
            *(getfeeds(url) for url in urls),
            return_exceptions=True
        )
        found = []
        seen = set()
        for entries in feeds:
            if isinstance(entries, Exception) or not entries:
                continue
            for entry in entries:
                title = str(getattr(entry, "title", "") or "").strip()
                if not re.search(r"\bdual[ ._-]*audio\b", title, re.IGNORECASE):
                    continue
                candidates = []
                for enclosure in (getattr(entry, "enclosures", None) or []):
                    href = enclosure.get("href") or enclosure.get("url")
                    if href:
                        candidates.append(href)
                for item in (getattr(entry, "links", None) or []):
                    href = item.get("href")
                    if href:
                        candidates.append(href)
                if getattr(entry, "link", None):
                    candidates.append(entry.link)
                torrent = None
                for candidate in dict.fromkeys(str(x).strip() for x in candidates if x):
                    if await is_valid_torrent_url(candidate):
                        torrent = candidate
                        break
                if torrent and torrent not in seen:
                    seen.add(torrent)
                    found.append({"title": title, "torrent": torrent})

        if not found:
            PENDING_DUAL_AUDIO.pop(message.from_user.id, None)
            return await status.edit_text(
                "<b>No explicit Dual Audio releases found in the current RSS feeds.</b>\n"
                "<i>Only releases marked Dual Audio are shown here.</i>"
            )

        found.sort(key=lambda item: item["title"].casefold())
        found = found[:30]
        PENDING_DUAL_AUDIO[message.from_user.id] = found
        rows = [
            [InlineKeyboardButton(
                f"Upload {index:02d} · {item['title'][:35]}",
                callback_data=f"dualup:{message.from_user.id}:{index - 1}"
            )]
            for index, item in enumerate(found, start=1)
        ]
        lines = [
            "<b>DUAL AUDIO RELEASES — MANUAL ONLY</b>",
            f"<b>Found:</b> {len(found)}",
            "",
            "Choose an episode below to upload it. Nothing is uploaded automatically from this list."
        ]
        for index, item in enumerate(found, start=1):
            lines.append(f"<b>{index}.</b> {item['title'][:100]}")
        await status.edit_text("\n".join(lines), reply_markup=InlineKeyboardMarkup(rows))
    except Exception as error:
        await status.edit_text(f"<b>Dual-audio scan failed:</b> <code>{str(error)[:300]}</code>")


@bot.on_callback_query(filters.regex(r"^dualup:(\d+):(\d+)$"))
async def dual_audio_upload_callback(client, callback_query):
    if callback_query.from_user.id not in Var.ADMINS:
        return await callback_query.answer("Admin access required.", show_alert=True)
    try:
        _, owner_text, index_text = callback_query.data.split(":")
        owner_id, index = int(owner_text), int(index_text)
        if owner_id != callback_query.from_user.id:
            return await callback_query.answer("This list belongs to another admin.", show_alert=True)
        items = PENDING_DUAL_AUDIO.get(owner_id) or []
        if index < 0 or index >= len(items):
            return await callback_query.answer("This release list expired. Run /dualaudio again.", show_alert=True)
        item = items[index]
        await callback_query.answer("Starting selected dual-audio upload...")
        await callback_query.message.edit_text(
            f"<b>Uploading selected dual-audio release:</b>\n{item['title']}\n\n<i>Please wait...</i>"
        )
        result = await get_animes(
            item["title"],
            item["torrent"],
            force=True,
            manual_search=True
        )
        await callback_query.message.edit_text(
            f"<b>Selected dual-audio task finished:</b>\n{item['title']}\n"
            f"<b>Result:</b> <code>{result or 'processed'}</code>"
        )
    except Exception as error:
        try:
            await callback_query.message.edit_text(
                f"<b>Dual-audio upload failed:</b> <code>{str(error)[:300]}</code>"
            )
        except Exception:
            pass
