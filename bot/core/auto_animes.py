from asyncio import gather, create_task, sleep as asleep, Event
from asyncio.subprocess import PIPE
from os import path as ospath, system, remove
from aiofiles import open as aiopen
from aiofiles.os import remove as aioremove
from traceback import format_exc
from base64 import urlsafe_b64encode
from time import time
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from pyrogram.errors import UserAlreadyParticipant, ChannelInvalid, PeerIdInvalid
import re
from bot import bot, bot_loop, Var, ani_cache, ffQueue, ffLock, ff_queued, LOGS
from .tordownload import TorDownloader
from .database import db
from .func_utils import getfeed, getfeeds, encode, editMessage, sendMessage, convertBytes
from .text_utils import TextEditor, MangaLister
from .ffencoder import FFEncoder
from .tguploader import TgUploader
from .text_utils import get_manga_filename, parse_manga_title, get_manga_caption, obfuscate_text_for_copyright
from .reporter import rep
import datetime
import asyncio
from pyrogram.errors import FloodWait
import requests
import os
import feedparser
from fpdf import FPDF
import httpx
import io
import subprocess
from PIL import Image
import shutil
import time
import hashlib
from json import loads as jloads
import uuid

# Scheduled releases take priority over manual /search queues.
_ANIME_SOUL_ART_CACHE = {}
AUTO_UPLOAD_PRIORITY_LOCK = asyncio.Lock()
AUTO_UPLOAD_PRIORITY_PENDING = asyncio.Event()
# After each successful scheduled upload, give the scanner a 30-minute quiet
# window to discover and process any newly released ongoing episodes before
# the /uploadchannel archive backlog resumes.
AUTO_UPLOAD_PRIORITY_COOLDOWN_UNTIL = 0.0
# Set while an admin-selected /search batch is being uploaded.
MANUAL_SEARCH_HOLD = asyncio.Event()

MAX_ABOUT_LEN = 255

btn_formatter = {
    "HDRi": "HDRip",
    "1080": "1080p",
    "720": "720p",
    "480": "480p",
    "240": "240p",
    "144": "144p"
}

RAW_BTN = "HDRip"
MANGA_BTN = "Read Now"
MANGA_READ_BUTTON = "Read Now"
MANGA_CHNL_BUTTON = "Join Channel"

DOWNLOAD_BTN = "Download Now"
DOWNLOAD_ANIME_BTN = "• CLICK HERE TO WATCH •"
DOWNLAOD_CHNL_BTN = "Join Channel"

async def build_anime_watch_markup(channel_id):
    """Create one join-request button for the anime's dedicated channel."""
    invite = await bot.create_chat_invite_link(
        channel_id,
        creates_join_request=True
    )
    return InlineKeyboardMarkup([[
        InlineKeyboardButton(DOWNLOAD_ANIME_BTN, url=invite.invite_link)
    ]])


import hashlib
import time
import os
import shutil

def generate_unique_dir(name, torrent_url):
    safe_name = "".join(c for c in name if c.isalnum() or c in " _-").strip()
    safe_name = safe_name[:40]
    url_hash = hashlib.md5(torrent_url.encode()).hexdigest()[:8]
    timestamp = int(time.time())
    return f"./downloads/{safe_name}_{url_hash}_{timestamp}"

def find_video_files(folder):
    video_exts = ('.mp4', '.mkv', '.avi', '.webm', '.wmv')
    files = []
    for root, dirs, filenames in os.walk(folder):
        for f in filenames:
            if f.lower().endswith(video_exts):
                files.append(os.path.join(root, f))
    return sorted(files)

def patch_caption_episode(caption, episode_count):
    try:
        episode_count = int(episode_count)
    except Exception:
        episode_count = 1
    return re.sub(
        r"(â\s*ðð½ð¶ðð¼ð±ð²:\s*<i>)[^<]+(</i>)",
        f"\\1{episode_count}\\2",
        caption
    )

async def detect_audio_type(video_path):
    """Detect audio and subtitle languages from actual media streams."""
    try:
        cmd = ["ffprobe", "-v", "error", "-show_streams", "-of", "json", video_path]
        process = await asyncio.create_subprocess_exec(
            *cmd, stdout=PIPE, stderr=PIPE
        )
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=30)
        if process.returncode != 0:
            return "Unknown"
        payload = jloads(stdout.decode("utf-8", errors="replace") or "{}")
        audio_languages, subtitle_languages = set(), set()
        for stream in payload.get("streams", []):
            language = str((stream.get("tags") or {}).get("language") or "").casefold().strip()
            if not language:
                continue
            if stream.get("codec_type") == "audio":
                audio_languages.add(language)
            elif stream.get("codec_type") == "subtitle":
                subtitle_languages.add(language)
        english_audio = bool(audio_languages & {"eng", "en", "english"})
        japanese_audio = bool(audio_languages & {"jpn", "ja", "japanese"})
        english_subtitles = bool(subtitle_languages & {"eng", "en", "english"})
        if len(audio_languages) > 2:
            return "Multi Audio"
        if english_audio and japanese_audio:
            return "Dual Audio"
        if english_audio:
            return "English Dub"
        if japanese_audio and english_subtitles:
            return "Japanese [English Sub]"
        if japanese_audio:
            return "Japanese"
        return "Unknown"
    except Exception as e:
        LOGS.warning("Audio/subtitle detection failed for %s: %s", video_path, e)
        return "Unknown"


async def detect_release_language(video_path, release_title=""):
    """Prefer stream metadata; fall back to explicit language markers in release title."""
    detected = await detect_audio_type(video_path)
    if detected != "Unknown":
        return detected
    title = str(release_title or "").casefold()
    if re.search(r"\bdual[ ._-]?audio\b", title):
        return "Dual Audio"
    if re.search(r"\bmulti[ ._-]?audio\b", title):
        return "Multi Audio"
    if re.search(r"\b(english[ ._-]?dub|eng[ ._-]?dub|dubbed)\b", title):
        return "English Dub"
    if re.search(r"\b(japanese|jpn)\b", title) and re.search(r"\b(eng[ ._-]?sub|english[ ._-]?sub|multi[ ._-]?sub)\b", title):
        return "Japanese [English Sub]"
    if re.search(r"\b(eng[ ._-]?sub|english[ ._-]?sub|multi[ ._-]?sub)\b", title):
        return "Japanese [English Sub]"
    if re.search(r"\b(japanese|jpn)\b", title):
        return "Japanese"
    if re.search(r"\b(subsplease|erai[- ]?raws|horriblesubs|fansub)\b", title):
        return "Japanese [English Sub]"
    return "Unknown"


async def build_main_channel_feed_caption(aniInfo, anime_name, episode_number, qualities):
    """Build the exact bold Main Channel post with separate Telegram quote blocks."""
    import html
    data = getattr(aniInfo, "adata", {}) or {}
    pdata = getattr(aniInfo, "pdata", {}) or {}
    titles = data.get("title") or {}
    display_title = titles.get("english") or titles.get("romaji") or anime_name

    season_value = pdata.get("anime_season") or "1"
    if isinstance(season_value, list):
        season_value = season_value[-1] if season_value else "1"
    try:
        season_number = str(int(season_value))
    except (TypeError, ValueError):
        season_number = str(season_value)

    if "season" not in str(display_title).lower():
        display_title = f"{display_title} Season {season_number}"

    try:
        episode_label = f"{int(episode_number):02d}"
    except (TypeError, ValueError):
        episode_label = str(episode_number or "—")

    available = [q for q in ("480", "720", "1080", "HDRi") if q in (qualities or {})]
    quality_text = "Multi Quality" if len(available) > 1 else (
        {"480": "480p", "720": "720p", "1080": "1080p", "HDRi": "HDRip"}.get(available[0], "Multi Quality")
        if available else "Multi Quality"
    )
    language = str(pdata.get("audio_type") or "Japanese [English Sub]")
    status = str(data.get("status") or "RELEASING").replace("_", " ").upper()

    def bold(value):
        return f"<b>{html.escape(str(value))}</b>"

    caption = (
        f"<blockquote>❐ {bold(display_title)}</blockquote>\n"
        "✦─━━━━━━━━━━─✦\n"
        f"{bold('›› Sᴇᴀꜱᴏɴ: ' + season_number)}\n"
        f"{bold('›› Eᴘɪsᴏᴅᴇ: ' + episode_label)}\n"
        f"{bold('›› Qᴜᴀʟɪᴛʏ: ' + quality_text)}\n"
        f"{bold('›› Lᴀɴɢᴜᴀɢᴇ: ' + language)}\n"
        "✦─━━━━━━━━━━─✦\n"
        f"<blockquote>{bold('≡ Sᴛᴀᴛᴜꜱ: ' + status)}</blockquote>\n"
        f"<blockquote>{bold('≡ Pᴏᴡᴇʀᴇᴅ Bʏ: ')}<b><a href='https://t.me/Ongoing_Anime_Time'>Ongoing Anime Time</a></b></blockquote>\n"
        "✦─━━━━━━━━━━─✦\n"
        f"<blockquote>{bold('≡ Hᴏᴡ Tᴏ Dᴏᴡɴʟᴏᴀᴅ? - ')}<b><a href='https://t.me/+y6wpSaZzvk0xYjQ9'>Wᴀᴛᴄʜ Nᴏᴡ</a></b></blockquote>\n"
        f"<blockquote>{bold('≡ ᴜꜱᴇ vlc player or mx player ᴛᴏ ᴄʜᴀɴɢᴇ ᴀᴜᴅɪᴏ ᴀɴᴅ sᴜʙᴛɪᴛʟᴇs ᴏʀ ᴀ ʙᴇᴛᴛᴇʀ ᴠɪᴇᴡɪɴɢ ᴇxᴩᴇʀɪᴇɴᴄᴇ.')}</blockquote>"
    )
    description = re.sub(r"<[^>]+>", " ", str(data.get("description") or ""))
    description = html.unescape(re.sub(r"\s+", " ", description)).strip()
    if description:
        synopsis = html.escape(description)
        budget = max(0, 1024 - len(caption) - len("\n<blockquote expandable><b>Synopsis:</b> </blockquote>"))
        if len(synopsis) > budget:
            synopsis = synopsis[:max(0, budget - 3)].rsplit(" ", 1)[0] + "..."
        if synopsis:
            caption += f"\n<blockquote expandable><b>Synopsis:</b> {synopsis}</blockquote>"
    return caption

async def process_batch_anime(anime_name, torrent_url, audio, destination_channel=None, send_completion_sticker=True):
    import re
    import time
    import os
    import shutil
    from os import path as ospath
    import asyncio
    
    cleaned_name = clean_anime_title(anime_name)
    safe_title = re.sub(r'[\\/*?:"<>|\'\n\r\t]', '_', cleaned_name)
    unique_dir = f"./downloads/{safe_title}"
    os.makedirs(unique_dir, exist_ok=True)

    aniInfo = TextEditor(cleaned_name)
    await aniInfo.load_info()
    all_banners = await db.list_anime_banners()
    banner_url = None
    for banner_key, url in all_banners:
        if banner_key.lower() in anime_name.lower():
            banner_url = url
            break
    if banner_url:
        poster_url = banner_url
    elif hasattr(Var, 'ANIME') and Var.ANIME in anime_name:
        poster_url = Var.CUSTOM_BANNER
    else:
        poster_url = aniInfo.adata.get("poster_url", "https://i.ibb.co/NdG0PXdx/not-found.png")

    channel_to_use = (
        int(destination_channel)
        if destination_channel is not None
        else await get_or_create_anime_channel(anime_name, aniInfo)
    )

    channel_valid = False
    for attempt in range(3):
        if await validate_channel_id(channel_to_use):
            channel_valid = True
            break
        await asyncio.sleep(2)
    if not channel_valid:
        if destination_channel is not None:
            raise RuntimeError(
                f"Selected archive destination {channel_to_use} is inaccessible; "
                "batch upload stopped instead of falling back to Main Channel."
            )
        await rep.report(f"Final channel {channel_to_use} is invalid after retries, using main channel", "error")
        channel_to_use = Var.MAIN_CHANNEL

    dl_path = await TorDownloader(unique_dir).download(torrent_url)
    if not dl_path or not ospath.exists(dl_path):
        await rep.report(f"Batch download failed for {anime_name}", "error")
        return

    batch_dir = dl_path if ospath.isdir(dl_path) else unique_dir
    video_files = find_video_files(batch_dir)
    episode_count = len(video_files)
    if not video_files:
        await rep.report(f"No video files found in batch for {anime_name}", "error")
        return False
    expected_episodes = aniInfo.adata.get("episodes")
    if expected_episodes:
        try:
            expected_episodes = int(expected_episodes)
        except (TypeError, ValueError):
            expected_episodes = None
        if expected_episodes and episode_count != expected_episodes:
            raise RuntimeError(
                f"Season pack for {anime_name} contains {episode_count} video(s), "
                f"but AniList lists {expected_episodes} episodes. Refusing to publish an incomplete range."
            )

    aniInfo.pdata["audio_type"] = audio
    aniInfo.pdata["quality_label"] = "720p"
    aniInfo.pdata["episode_number"] = "01"

    # Use the same ANIME SOUL 16:9 dashboard thumbnail as regular episode posts.
    batch_poster_path = (
        f"thumbs/anime_soul_batch_{aniInfo.adata.get('id') or hashlib.md5(cleaned_name.encode()).hexdigest()}.jpg"
    )
    batch_poster = await build_anime_soul_poster(
        aniInfo, anime_name, batch_poster_path
    )
    batch_photo = batch_poster if batch_poster and ospath.exists(batch_poster) else poster_url

    caption = await aniInfo.get_caption()

    caption = re.sub(
        r"(â\s*ðð½ð¶ðð¼ð±ð²:\s*<i>)[^<]+(</i>)",
        lambda m: f"{m.group(1)}1-{episode_count}{m.group(2)}",
        caption
    )

    try:
        fontchanger_status = await db.get_fontchanger()
        if fontchanger_status == "on":
            caption = obfuscate_text_for_copyright(caption)
    except Exception as e:
        await rep.report(f"Error applying font changer: {e}", "warning")

    post_msg = None
    stat_msg = await bot.send_message(chat_id=Var.LOG_CHANNEL, text=f"<b>Processing batch:</b> {anime_name}\nDownloading...")

    batch_buttons = []
    for qual in ("720",):
        qual_msg_ids = []
        os.makedirs("encode", exist_ok=True)
        for idx, vfile in enumerate(video_files, 1):
            ep_num = str(idx).zfill(2)
            aniInfo.pdata["episode_number"] = ep_num
            ep_upname = await aniInfo.get_upname(qual)
            out_path = f"encode/{ep_upname}"

            encoded_path = await FFEncoder(stat_msg, vfile, ep_upname, qual).start_encode()
            if not encoded_path or not ospath.exists(encoded_path):
                await rep.report(f"Encoding failed for {vfile} ({qual}p)", "error")
                continue

            msg = await TgUploader(stat_msg).upload(encoded_path, qual)
            if msg:
                qual_msg_ids.append(msg.id)
            try:
                if ospath.exists(encoded_path):
                    os.remove(encoded_path)
            except Exception:
                pass

        if len(qual_msg_ids) != episode_count:
            raise RuntimeError(
                f"720p archive upload incomplete for {anime_name}: "
                f"{len(qual_msg_ids)}/{episode_count} episodes reached FILE_STORE. "
                "No range button or channel post was published."
            )
        if qual_msg_ids:
            batch_token = hashlib.sha256(
                ",".join(str(int(message_id)) for message_id in qual_msg_ids).encode("utf-8")
            ).hexdigest()[:24]
            await db.set_batch_file_link(batch_token, qual_msg_ids)
            batch_string = f"getbatch-{batch_token}"
            batch_link = f"https://t.me/{Var.FILE_SHARE_BOT_USERNAME}?start={await encode(batch_string)}"
            btn_text = f"• Download Ep 1 To {episode_count} Click Here •"
            batch_buttons.append(InlineKeyboardButton(btn_text, url=batch_link))
            if batch_buttons:
                btns = [batch_buttons[i:i+2] for i in range(0, len(batch_buttons), 2)]

    await stat_msg.delete()
    if batch_buttons:
        batch_markup = InlineKeyboardMarkup([batch_buttons[i:i+2] for i in range(0, len(batch_buttons), 2)])
        if channel_to_use != Var.MAIN_CHANNEL:
            batch_post = await bot.send_photo(channel_to_use, photo=batch_photo, caption=caption, reply_markup=batch_markup)
            main_markup = await build_anime_watch_markup(channel_to_use)
            await bot.send_photo(Var.MAIN_CHANNEL, photo=batch_photo, caption=caption, reply_markup=main_markup)
        else:
            batch_post = await bot.send_photo(Var.MAIN_CHANNEL, photo=batch_photo, caption=caption, reply_markup=batch_markup)
        if batch_post and send_completion_sticker:
            await asleep(Var.STICKER_INTERVAL)
            if channel_to_use != Var.MAIN_CHANNEL:
                await send_sticker_to_channel(channel_to_use, Var.STICKER_ID)
    else:
        await rep.report(f"No batch qualities uploaded for {anime_name}; no Main Channel post sent", "warning")
    import logging
    if ospath.exists(batch_dir):
        logging.info(f"[CLEANUP] Removing batch_dir: {batch_dir}")
        shutil.rmtree(batch_dir, ignore_errors=True)
    await rep.report(f"Batch processing done and cleaned for {anime_name}", "info")
    return bool(batch_buttons)

def download_image(url, filename):
    try:
        if not url:
            print("No URL provided for image download.")
            return None
        r = requests.get(url, timeout=30)
        if r.status_code == 200:
            with open(filename, "wb") as f:
                f.write(r.content)
            print(f"Image downloaded: {filename}")
            return filename
        else:
            print(f"Failed to download image. Status code: {r.status_code}")
    except Exception as e:
        print(f"Exception during image download: {e}")
    return None

async def get_anilist_titles_from_cleaned(name: str):
    cleaned_name = extract_base_anime_name(name)
    query = '''
    query ($search: String) {
      Media(search: $search, type: ANIME) {
        title {
          romaji
          english
          native
        }
        synonyms
      }
    }
    '''
    variables = {"search": cleaned_name}
    url = "https://graphql.anilist.co"
    
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.post(url, json={"query": query, "variables": variables})
            resp.raise_for_status()
            data = resp.json()
            
            media = data.get("data", {}).get("Media", None)
            if not media:
                return []

            titles = set()
            for key in ["romaji", "english", "native"]:
                val = media.get("title", {}).get(key)
                if val:
                    titles.add(val)
            
            for syn in media.get("synonyms", []):
                titles.add(syn)

            return [normalize_anime_name_for_search(t) for t in titles if t]
    
    except Exception as e:
        print(f"Error in get_anilist_titles_from_cleaned: {e}")
        return []

def safe_filename(name):
    return re.sub(r'[\\/*?:"<>|\'\n\r\t]', '_', name)

def clean_anime_title(title: str) -> str:
    cleaned_title = re.sub(r'^\[.*?\]\s*', '', title)
    cleaned_title = re.sub(r'\s*-\s*\d+\s*\(.*?\)', '', cleaned_title)
    cleaned_title = re.sub(r'\[.*?\]', '', cleaned_title)
    cleaned_title = cleaned_title.replace('.mkv', '').strip()
    return cleaned_title

def extract_base_anime_name(name: str) -> str:
    cleaned = name
    # Remove special CJK brackets and punctuation marks early
    cleaned = re.sub(r'[ãã\(\)\[\]{}ãããã<>ãã\u3010\u3011]', '', cleaned)
    cleaned = re.sub(r'^\[[^\]]+\]\s*', '', cleaned)
    cleaned = re.sub(r'\s*-\s*\d+\s*(\([^\)]*\))?', '', cleaned)
    cleaned = re.sub(r'\s*S\d{1,2}E\d{1,3}', '', cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r'\s*Season\s*\d+', '', cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r'\s*Ep(isode)?\s*\d+', '', cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r'\b(HEVC|x265|x264|AAC|WEB[- ]?DL|WEB[- ]?Rip|BluRay|HDTV|MultiSub|Multi-Subs|CR|RAW|SUB|Dub|Dual[- ]?Audio|Dual[- ]?Subs|VOSTFR|AMZN|NF|BILI|WeTV|iQ|AVC|EAC3|DDP2\.0|DDP5\.1|H\.?264|H\.?265|10bit|8bit|OV|REPACK|weekly|English Audio|VARYG|YURASUKA|Tsundere-Raws|Aniplus|YT|Disney\+|Opus|CA|Hero|Finals Arc|Uncensored|Remastered|A Multi-Language Release|Dual Audio|Dual Subs|Multi-Audio|Multi Subs|Dual|Eng|Jap|EN|JP)\b', '', cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r'\b(\d{3,4}p)\b', '', cleaned)
    cleaned = re.sub(r'\.(mkv|mp4|avi|webm|wmv|mov|flv|ts)$', '', cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r'\[[A-Fa-f0-9]{6,}\]', '', cleaned)
    cleaned = re.sub(r'\([^)]+\)', '', cleaned)
    cleaned = re.sub(r'\[[^\]]+\]', '', cleaned)
    cleaned = re.sub(r'[._\-:,/]+', ' ', cleaned)
    cleaned = re.sub(r'\s+', ' ', cleaned)
    return cleaned.strip()

def normalize_anime_name_for_search(name: str) -> str:
    # Remove special CJK brackets and punctuation early
    cleaned = re.sub(r'[ãã\(\)\[\]{}"ãããã<>ãã\u3010\u3011]', '', name)
    base_name = extract_base_anime_name(cleaned)
    normalized = re.sub(r'\s+', ' ', base_name.lower().strip())
    return normalized

async def get_all_possible_anime_names(name: str):
    base_name = extract_base_anime_name(name)
    anilist_titles = await get_anilist_titles_from_cleaned(base_name)
    if not anilist_titles:
        return [base_name]
    all_names = set([normalize_anime_name_for_search(base_name)] + anilist_titles)
    return list(all_names)

def parse_torrent_size(size_str: str) -> float:
    if not size_str or not isinstance(size_str, str):
        return 0.0
    
    size_str = size_str.strip().upper()
 
    match = re.match(r'([\d.]+)\s*([A-Z]+)', size_str)
    if not match:
        return 0.0
    
    try:
        size = float(match.group(1))
        unit = match.group(2).replace(' ', '')
        
        conversions = {
            'B': 1 / (1024**3),
            'KB': 1 / (1024**2),
            'MB': 1 / 1024,
            'GB': 1,
            'TB': 1024,
            'KIB': 1 / (1024**2),
            'MIB': 1 / 1024,
            'GIB': 1,
            'TIB': 1024,
        }
        
        multiplier = conversions.get(unit, 1)
        return size * multiplier
    except (ValueError, AttributeError):
        return 0.0

def is_torrent_oversized(size_str: str, max_size_gb: float = 4.5) -> bool:
    size_in_gb = parse_torrent_size(size_str)
    return size_in_gb > max_size_gb

def is_manga_entry(title: str) -> bool:
    title_lower = title.lower()
    manga_keywords = [
        "ch.", "chapter", "ch ", "vol.", "vol ", "volume",
        " ch:", " chapter:", " vol:", " volume:"
    ]
    return any(keyword in title_lower for keyword in manga_keywords)

async def is_valid_torrent_url(url):
    try:
        if not url or not url.startswith(('http://', 'https://', 'magnet:')):
            return False
        
        if url.startswith('magnet:'):
            return True
        
        if url.endswith('.torrent'):
            return True

        async with httpx.AsyncClient() as client:
            try:
                response = await client.head(url, timeout=10)
                content_type = response.headers.get('content-type', '').lower()
                return 'torrent' in content_type or 'bittorrent' in content_type
            except:
                return False
                
    except Exception:
        return False

async def find_existing_anime_channel(anime_name: str):
    normalized_input = normalize_anime_name_for_search(anime_name)
    all_channels = await db.get_all_anime_channels()

    if normalized_input in all_channels:
        return all_channels[normalized_input]
        
    for stored_name, channel_id in all_channels.items():
        if normalized_input in stored_name or stored_name in normalized_input:
            return channel_id
    return None

_ONGOING_PRIORITY_STICKER_FILE_ID = None

async def send_sticker_to_channel(channel, sticker_id=None, client=None):
    """Always send the FIRST sticker from the user's priority sticker pack."""
    global _ONGOING_PRIORITY_STICKER_FILE_ID
    # Sticker priority is mandatory for episode/schedule posts; do not let an old
    # SEND_STICKER=False setting suppress the explicitly requested pack.
    try:
        # Do not use STICKER_ID or the caller's sticker_id: those may point to
        # an older/different sticker. The requested pack's first sticker wins.
        if not _ONGOING_PRIORITY_STICKER_FILE_ID:
            sticker_set_name = "Ongoing_Anime_stickers_by_fStikBot"
            endpoint = f"https://api.telegram.org/bot{Var.BOT_TOKEN}/getStickerSet"
            async with httpx.AsyncClient(timeout=25.0) as session:
                response = await session.get(endpoint, params={"name": sticker_set_name})
                response.raise_for_status()
                payload = response.json()
            if not payload.get("ok"):
                raise RuntimeError(payload.get("description", "Telegram getStickerSet failed"))
            stickers = payload.get("result", {}).get("stickers") or []
            if not stickers or not stickers[0].get("file_id"):
                raise RuntimeError(f"Priority sticker pack {sticker_set_name} is empty")
            _ONGOING_PRIORITY_STICKER_FILE_ID = stickers[0]["file_id"]

        sender = client or bot
        sticker_to_send = _ONGOING_PRIORITY_STICKER_FILE_ID
        # Bot API file_ids are bot-account scoped. When the channel creator
        # USER_SESSION posts to its private channel, download the sticker bytes
        # through the Bot API and upload those bytes through the user session.
        if sender is not bot:
            get_file_endpoint = f"https://api.telegram.org/bot{Var.BOT_TOKEN}/getFile"
            async with httpx.AsyncClient(timeout=25.0) as session:
                file_response = await session.get(
                    get_file_endpoint,
                    params={"file_id": _ONGOING_PRIORITY_STICKER_FILE_ID},
                )
                file_response.raise_for_status()
                file_payload = file_response.json()
                if not file_payload.get("ok"):
                    raise RuntimeError(file_payload.get("description", "Telegram getFile failed"))
                file_path = (file_payload.get("result") or {}).get("file_path")
                if not file_path:
                    raise RuntimeError("Telegram getFile returned no file_path for priority sticker")
                download_url = f"https://api.telegram.org/file/bot{Var.BOT_TOKEN}/{file_path}"
                sticker_response = await session.get(download_url)
                sticker_response.raise_for_status()
            sticker_to_send = io.BytesIO(sticker_response.content)
            # Preserve the real Telegram sticker format (.webp, .tgs or .webm).
            # Renaming animated/video sticker bytes to .webp makes Pyrogram's
            # upload parser reject an otherwise valid sticker.
            sticker_extension = os.path.splitext(str(file_path))[1].lower() or ".webp"
            if sticker_extension not in (".webp", ".tgs", ".webm"):
                raise RuntimeError(
                    f"Unsupported priority sticker file format: {sticker_extension or 'unknown'}"
                )
            sticker_to_send.name = f"priority_sticker{sticker_extension}"

        sent_message = await sender.send_sticker(
            chat_id=channel,
            sticker=sticker_to_send
        )
        if not sent_message:
            raise RuntimeError("Telegram did not confirm the priority sticker message")
        await rep.report(
            f"Sent FIRST priority sticker from Ongoing_Anime_stickers_by_fStikBot "
            f"after post to {channel} (message_id={sent_message.id})",
            "info"
        )
        # Return Telegram's actual message ID, not boolean True. Callers
        # persist this value as a durable sticker checkpoint; returning True
        # was stored as message_id=1 and made later retries falsely skip it.
        return int(sent_message.id)
    except Exception as error:
        await rep.report(f"Priority sticker delivery failed for {channel}: {error}", "error")
        return None

async def send_priority_sticker_with_retry(channel, sticker_id=None, attempts=3):
    """Deliver the priority sticker reliably after a confirmed episode card."""
    for attempt in range(1, max(1, int(attempts)) + 1):
        message_id = await send_sticker_to_channel(channel, sticker_id)
        if message_id:
            return message_id
        if attempt < attempts:
            await asleep(min(5 * attempt, 15))
    await rep.report(
        f"Priority sticker remains undelivered to {channel} after {attempts} attempts; "
        "the episode post is preserved and must not be duplicated.",
        "error",
    )
    return None


async def build_main_channel_announcement_caption(aniInfo, anime_name, episode_number, qualities, bold_title=True):
    """Build the exact established Main Channel caption with Telegram expandable synopsis."""
    import html
    data = getattr(aniInfo, "adata", {}) or {}
    pdata = getattr(aniInfo, "pdata", {}) or {}
    titles = data.get("title") or {}
    display_title = titles.get("english") or titles.get("romaji") or anime_name
    season_value = pdata.get("anime_season") or "01"
    if isinstance(season_value, list):
        season_value = season_value[-1] if season_value else "01"
    try:
        season_number = str(int(season_value))
    except (TypeError, ValueError):
        season_number = str(season_value)
    if season_number and "season" not in str(display_title).lower():
        display_title = f"{display_title} Season {season_number}"
    display_title = str(display_title).strip()

    audio_value = pdata.get("audio_type")
    if not audio_value:
        lowered = str(anime_name).lower()
        if "dual audio" in lowered or "dual-audio" in lowered:
            audio_value = "Dual Audio"
        elif "multi audio" in lowered or "multi-audio" in lowered:
            audio_value = "Multi Audio"
        elif "english dub" in lowered or "english-dub" in lowered:
            audio_value = "English Dub"
        else:
            audio_value = "Japanese [English Sub]"

    quality_labels = []
    quality_names = {"480": "480p", "720": "720p", "1080": "1080p", "HDRi": "HDRip", "HDRip": "HDRip"}
    for quality in ("480", "720", "1080", "HDRi"):
        if quality in (qualities or {}):
            quality_labels.append(quality_names[quality])
    quality_text = (
        ", ".join(quality_labels[:-1]) + " & " + quality_labels[-1]
        if len(quality_labels) > 1
        else (quality_labels[0] if quality_labels else "Multi Quality")
    )

    description = re.sub(r"<[^>]+>", "", str(data.get("description") or ""))
    description = re.sub(r"\s+", " ", description).strip()
    if len(description) > 240:
        description = description[:237].rsplit(" ", 1)[0] + "..."
    small_caps = str.maketrans({
        "a":"ᴀ","b":"ʙ","c":"ᴄ","d":"ᴅ","e":"ᴇ","f":"ꜰ",
        "g":"ɢ","h":"ʜ","i":"ɪ","j":"ᴊ","k":"ᴋ","l":"ʟ",
        "m":"ᴍ","n":"ɴ","o":"ᴏ","p":"ᴘ","q":"ǫ","r":"ʀ",
        "s":"s","t":"ᴛ","u":"ᴜ","v":"ᴠ","w":"ᴡ","x":"x",
        "y":"ʏ","z":"ᴢ"
    })
    synopsis = html.escape(description.translate(small_caps)) if description else ""
    try:
        episode_label = f"{int(episode_number):02d}"
    except (TypeError, ValueError):
        episode_label = html.escape(str(episode_number or "—"))
    episode_word = "Episode"
    caption = (
        f"<blockquote>❝ <b>{html.escape(str(display_title))}</b> ❞</blockquote>\n"
        "──────────────────────\n"
        f"<b>➥ Audio: {html.escape(str(audio_value))}</b>\n"
        f"<b>➤ Quality: {html.escape(quality_text)}</b>\n"
        f"<b>➥ {episode_word}: {episode_label}</b>\n"
        "──────────────────────\n"
        + (f"<blockquote expandable>≡ {synopsis}</blockquote>" if synopsis else "")
    )
    return caption

async def validate_channel_id(channel_id):
    if not channel_id:
        return None

    try:
        normalized_id = int(channel_id) if str(channel_id).lstrip("-").isdigit() else channel_id
    except (TypeError, ValueError):
        normalized_id = channel_id

    for attempt in range(3):
        try:
            chat_info = await bot.get_chat(normalized_id)
            return chat_info
        except FloodWait as flood:
            wait_seconds = max(1, int(flood.value) + 1)
            await rep.report(
                f"Telegram rate-limited channel validation for {normalized_id}; "
                f"retrying in {wait_seconds}s (attempt {attempt + 1}/3).",
                "warning",
                log=False,
            )
            await asyncio.sleep(wait_seconds)
        except (ChannelInvalid, PeerIdInvalid) as e:
            if attempt < 2:
                await asleep(2)
                continue
            await rep.report(
                f"Channel validation failed for {normalized_id} after 3 attempts: {e}",
                "error"
            )
            return None
        except Exception as e:
            await rep.report(
                f"Unexpected error validating channel {normalized_id}: {e}",
                "error"
            )
            return None
    return None


async def resolve_upload_destination(channel_id, source="episode destination"):
    """Validate a destination; never redirect a mapped anime to Main silently."""
    main_id = int(Var.MAIN_CHANNEL)
    try:
        requested_id = int(channel_id) if channel_id is not None else main_id
    except (TypeError, ValueError):
        raise RuntimeError(f"{source} is invalid: {channel_id!r}.")

    async def _bot_can_publish(candidate_id):
        candidate_chat = await validate_channel_id(candidate_id)
        if not candidate_chat:
            return None
        try:
            bot_me = await bot.get_me()
            member = await bot.get_chat_member(candidate_id, bot_me.id)
            status = str(getattr(member, "status", "")).casefold()
            is_admin = status.endswith("administrator") or status.endswith("owner") or status.endswith("creator")
            if not is_admin or getattr(member, "can_post_messages", True) is False:
                return None
            return candidate_chat
        except Exception:
            return None

    requested_chat = await _bot_can_publish(requested_id)
    if requested_chat:
        return int(getattr(requested_chat, "id", requested_id))

    if requested_id == main_id:
        raise RuntimeError(
            f"Main Channel {main_id} is inaccessible to this bot. "
            "Check MAIN_CHANNEL and ensure the bot is an administrator with post permission."
        )

    # A mapped/selected anime channel is authoritative. If it was deleted or
    # the bot lost posting rights, stop and report the real failure instead of
    # quietly sending the episode to Main Channel.
    raise RuntimeError(
        f"{source} {requested_id} is inaccessible or the bot lacks posting permission. "
        "The episode was stopped; no Main Channel fallback was attempted. "
        "Restore the channel or update its /addanime mapping."
    )


async def mirror_to_main_channel(post_msg, photo_url, caption, channel_to_use):
    try:
        main_post = None
        backup_msg = None
        chat_info = await validate_channel_id(channel_to_use)
        if not chat_info:
            await rep.report(f"Cannot mirror from invalid channel: {channel_to_use}", "error")
            return None, None

        buttons = None
        try:
            if post_msg:
                buttons = await build_anime_watch_markup(channel_to_use)
        except Exception as e:
            await rep.report(f"Failed to construct buttons for mirror: {e}", "warning")
            buttons = None

        try:
            if channel_to_use != Var.MAIN_CHANNEL:
                try:
                    main_post = await bot.send_photo(
                        Var.MAIN_CHANNEL,
                        photo=post_msg.photo.file_id if post_msg and post_msg.photo else photo_url,
                        caption=caption,
                        reply_markup=buttons
                    )
                    # Dedicated-channel episode mirrors do not get an
                    # automatic Main Channel sticker here. The batch/search
                    # announcement flow adds exactly one sticker after its
                    # combined Main Channel post.
                except Exception as e:
                    await rep.report(f"Failed to mirror to main channel {Var.MAIN_CHANNEL}: {e}", "error")
            else:
                main_post = post_msg
                # Main Channel sticker is sent only by the completed
                # announcement workflow, after its post is confirmed.

            try:
                db_backup = await db.get_backup_channel()
            except Exception:
                db_backup = None
            backup_id = db_backup or getattr(Var, 'BACKUP_CHANNEL', 0)

            if backup_id:
                backup_valid = await validate_channel_id(backup_id)
                if not backup_valid:
                    await rep.report(f"Backup channel {backup_id} is invalid", "warning")
                else:
                    try:
                        try:
                            backup_mode = await db.get_backup_mode()
                        except Exception:
                            backup_mode = getattr(Var, 'BACKUP_MODE', 'archive')

                        try:
                            norm_backup_mode = (backup_mode or '').strip().lower()
                        except Exception:
                            norm_backup_mode = 'archive'

                        if norm_backup_mode in ('archive', 'archieve', 'archived'):
                            backup_msg = await bot.send_photo(
                                backup_id,
                                photo=post_msg.photo.file_id if post_msg and post_msg.photo else photo_url,
                                caption=caption,
                                reply_markup=buttons
                            )
                            await asleep(Var.STICKER_INTERVAL)
                            await send_sticker_to_channel(backup_id, Var.STICKER_ID)
                        else:
                            try:
                                await rep.report(f"Backup mode set to '{backup_mode}' â not recognized as archive; marking pending backup.", "warning")
                                if post_msg:
                                    await db.add_pending_backup(Var.MAIN_CHANNEL, post_msg.id)
                                elif main_post:
                                    await db.add_pending_backup(Var.MAIN_CHANNEL, main_post.id)
                            except Exception as e:
                                await rep.report(f"Failed to mark pending backup: {e}", "warning")

                    except Exception as e:
                        await rep.report(f"Failed to mirror to backup channel {backup_id}: {e}", "warning")
        except Exception as e:
            await rep.report(f"Error in mirror_to_main_channel backup flow: {e}", "error")

        return main_post, backup_msg

    except Exception as e:
        await rep.report(f"Mirror Error: {e}", "error")
        return main_post, backup_msg

async def fetch_manga():
    await rep.report("Fetching Manga Started !!!", "info")
    processed_urls = set()
    manga_queue = []
    last_checked = set()

    while True:
        await asleep(10)
        if len(processed_urls) > 1000:
            processed_urls.clear()
        mode = await db.get_mode()
        if ani_cache.get('global_pause') and not ani_cache.get('manual_task'):
            continue
        if mode == "manga" and ani_cache['fetch_manga']:
            for rss_url in Var.RSS_ITEMS_MANGA:
                try:
                    
                    feed = feedparser.parse(rss_url)
                    manga_check_mode = await db.get_manga_check_mode()
                    for entry in feed.entries:
                        title = entry.title
                        link = entry.link
                        if link in processed_urls or link in last_checked:
                            continue
                        if not is_manga_entry(title):
                            continue

                        if await db.getAnime(link):
                            continue

                        if manga_check_mode == "specific_manga":
                            manga_name = title.split(":")[0].strip()
                            possible_names = await get_all_possible_anime_names(manga_name)
                            matched = False
                            for check_name in possible_names:
                                if await db.get_specific_manga(check_name):
                                    matched = True
                                    break
                            if not matched:
                                continue

                        manga_queue.append((title, link))
                        last_checked.add(link)
                except Exception as e:
                    await rep.report(f"Error in fetch_manga: {e}", "error")
            while manga_queue:
                title, url = manga_queue.pop(0)
                try:
                    await process_manga_chapter(title, url)
                    processed_urls.add(url)
                except Exception as e:
                    await rep.report(f"Error processing manga: {e}", "error")
                await asleep(2)

async def get_or_create_manga_channel(name: str, manga_info):
    try:
        manga_name = name.split(":")[0].strip()
        normalized_name = manga_name.lower()

        print(f"Searching for existing manga channel for: {manga_name}")
        await asleep(1.5)
        custom_channel = await db.get_manga_channel(normalized_name)
        if custom_channel:
            await rep.report(f"Found custom manga channel mapping: {custom_channel}", "info")
            return custom_channel

        channel_creation = await db.get_channel_creation()
        if not channel_creation or not Var.USER_SESSION:
            LOGS.info("Channel creation disabled or no user session, using main channel")
            return Var.MAIN_CHANNEL

        await rep.report(f"Creating new channel for manga: {manga_name}", "info")
        new_channel = await create_manga_channel(name, manga_info)
        
        if new_channel:
            await db.add_manga_channel_mapping(normalized_name, new_channel)
            LOGS.info(f"Successfully created and saved manga channel mapping for {manga_name}")
            return new_channel
        else:
            await rep.report("Failed to create manga channel, using main channel", "error")
            return Var.MAIN_CHANNEL
            
    except Exception as e:
        await rep.report(f"Error in get_or_create_manga_channel: {e}", "error")
        return Var.MAIN_CHANNEL

async def create_manga_channel(name: str, manga_info):
    try:
        if not Var.USER_SESSION:
            await rep.report("User session not available for channel creation", "error")
            return None
            
        from pyrogram import Client
        user_client = Client("user_session", session_string=Var.USER_SESSION, 
                           api_id=Var.API_ID, api_hash=Var.API_HASH)
        
        await user_client.start()

        manga_name = name.split(":")[0].strip()
        channel_name = manga_name
        description = f"Manga Channel | Created by AutoAnime @{Var.BOT_USERNAME}"

        created_chat = await user_client.create_channel(channel_name, description)
        channel_id = created_chat.id

        poster_url = (manga_info.get("coverImage", {}).get("large") or 
                     manga_info.get("coverImage", {}).get("medium") or 
                     "https://encrypted-tbn0.gstatic.com/images?q=tbn:ANd9GcSvJiVgwS6MM3Gv0riNlqmCsxqHu5Y9_ScrFQ&s")
        
        if poster_url:
            filename = f"/tmp/{channel_id}_logo.jpg"
            filename = download_image(poster_url, filename)
            if filename:
                try:
                    await user_client.set_chat_photo(channel_id, photo=filename)
                    remove(filename)
                except Exception as e:
                    await rep.report(f"Failed to set manga channel photo: {e}", "warning")

        try:
            from pyrogram.types import ChatPrivileges
            await user_client.promote_chat_member(
                channel_id,
                Var.CREATION_USERNAME,
                privileges=ChatPrivileges(
                    can_post_messages=True,
                    can_edit_messages=True,
                    can_delete_messages=True,
                    can_invite_users=True,
                    can_pin_messages=True,
                    can_manage_chat=True
                )
            )
        except Exception as e:
            await rep.report(f"Failed to add/promote bot in manga channel: {e}", "error")

        await user_client.stop()
        return channel_id
        
    except Exception as e:
        await rep.report(f"Failed to create manga channel: {e}", "error")
        return None

async def process_manga_chapter(title, chapter_url, manual=False):
    try:
        if ani_cache.get('global_pause') and not manual:
            return

        if await db.getAnime(chapter_url):
            await rep.report(f"[DEBUG] Skipping duplicate manga: {title}", "info")
            return

        safe_title = safe_filename(title)
        manga_dir = os.path.join(os.getcwd(), "downloads", "manga")
        os.makedirs(manga_dir, exist_ok=True)

        status_msg = await bot.send_message(
            Var.MAIN_CHANNEL,
            f"<blockquote><b>â£ Manga Name:</b> <i>{title}</i></blockquote>\n\n<pre>Processing...</pre>"
        )

        manga_name = title.split(":")[0].strip()
        try:
            manga_lister = MangaLister(manga_name, datetime.datetime.now().year)
            manga_info = await manga_lister.get_mangadata() or {}
        except Exception as e:
            await rep.report(f"Failed to get manga metadata: {e}", "warning")
            manga_info = {}

        file_store_msg = None
        try:
            await status_msg.edit_text(
                f"<blockquote><b>â£ Manga Name :</b> <i>{title}</i></blockquote>\n\n<pre>Downloading images...</pre>"
            )
            images = await get_mangadex_images(chapter_url)
            if not isinstance(images, list) or not images or not all(isinstance(i, str) and i.strip() for i in images):
                await rep.report(f"Upload failed: No images found or bad image data for {title}", "error")
                await status_msg.edit_text(
                    f"<blockquote><b>â£ Manga Name :</b> <i>{title}</i></blockquote>\n\n<pre>No images found. Skipping.</pre>"
                )
                return

            await status_msg.edit_text(
                f"<blockquote><b>â£ Manga Name :</b> <i>{title}</i></blockquote>\n\n<pre>Creating PDF...</pre>"
            )

            pdf_path = await images_to_pdf(safe_title, images, manga_dir)
            if not pdf_path or not ospath.exists(pdf_path):
                await rep.report(f"PDF creation failed for {title}", "error")
                await status_msg.edit_text(
                    f"<blockquote><b>â£ Manga Name :</b> <i>{title}</i></blockquote>\n\n<pre>PDF creation failed.</pre>"
                )
                return

            await status_msg.edit_text(
                f"<blockquote><b>â£ Manga Name :</b> <i>{title}</i></blockquote>\n\n<pre>Uploading...</pre>"
            )

            file_caption = get_manga_filename(title, Var.BRAND_UNAME)
            if not isinstance(file_caption, str) or not file_caption.strip():
                file_caption = "<b>Manga</b>"
            else:
                file_caption = f"<b>{file_caption}</b>"

            thumb_path = "thumb.jpg" if os.path.exists("thumb.jpg") else None
            if thumb_path is not None and not isinstance(thumb_path, str):
                thumb_path = None

            debug_msg = (
                f"[DEBUG] Manga upload vars: pdf_path={pdf_path!r} (exists={ospath.exists(pdf_path) if isinstance(pdf_path, str) else 'N/A'}), "
                f"file_caption={file_caption!r} (type={type(file_caption)}), thumb_path={thumb_path!r} (type={type(thumb_path)})"
            )
            await rep.report(debug_msg, "info")

            if not isinstance(pdf_path, str) or not ospath.exists(pdf_path):
                await rep.report(f"Upload failed: pdf_path is not a valid string or file does not exist: {pdf_path}", "error")
                return

            if not isinstance(file_caption, str) or not file_caption.strip():
                await rep.report(f"Upload failed: file_caption is not a valid string: {file_caption}", "error")
                file_caption = "<b>Manga</b>"

            if thumb_path is not None and not isinstance(thumb_path, str):
                await rep.report(f"Upload warning: thumb_path is not a string: {thumb_path}", "warning")
                thumb_path = None

            file_store_msg = await bot.send_document(
                Var.FILE_STORE,
                pdf_path,
                caption=file_caption,
                thumb=thumb_path,
                force_document=True
            )

            bot_link = f"https://telegram.me/{Var.FILE_SHARE_BOT_USERNAME}?start={await encode('get-'+str(file_store_msg.id * abs(Var.FILE_STORE)))}"

            manga_banner = await db.get_manga_banner(manga_name)
            poster_url = (manga_banner or 
                        manga_info.get("coverImage", {}).get("large") or 
                        manga_info.get("coverImage", {}).get("medium") or 
                        "https://i.ibb.co/NdG0PXdx/not-found.png")

            main_buttons = [[InlineKeyboardButton(f"{MANGA_BTN}", url=bot_link)]]

            channel_creation = await db.get_channel_creation()
            if channel_creation:
                custom_channel = await get_or_create_manga_channel(title, manga_info)
                if custom_channel and custom_channel != Var.FILE_STORE:
                    await status_msg.edit_text(
                        f"<blockquote><b>â£ Manga Name :</b> <i>{title}</i></blockquote>\n\n<pre>Mirroring to custom channel...</pre>"
                    )

                    custom_msg = await bot.send_document(
                        custom_channel,
                        pdf_path,
                        caption=file_caption,
                        thumb="thumb.jpg" if os.path.exists("thumb.jpg") else None,
                        force_document=True
                    )
                    

                    chat_info = await bot.get_chat(custom_channel)
                    if chat_info.username:
                        custom_link = f"https://t.me/{chat_info.username}/{custom_msg.id}"
                        main_buttons = [[InlineKeyboardButton(f"{MANGA_BUTTON}", url=custom_link)]]
                    else:
                        try:
                            invite_link = await bot.export_chat_invite_link(custom_channel)
                            raw_channel_id = str(custom_channel).replace("-100", "")
                            post_link = f"https://t.me/c/{raw_channel_id}/{custom_msg.id}"
                            main_buttons = [
                                [InlineKeyboardButton(f"{MANGA_READ_BUTTON}", url=post_link),
                                InlineKeyboardButton(f"{MANGA_CHNL_BUTTON}", url=invite_link)]
                            ]
                        except Exception as e:
                            await rep.report(f"Failed to create custom channel links: {e}", "warning")

            await status_msg.edit_text(
                f"<blockquote><b>â£ Manga Name:</b> <i>{title}</i></blockquote>\n\n<pre>Sending main post...</pre>"
            )

            caption = await get_manga_caption(manga_info, title)
            main_post = await bot.send_photo(
                Var.MAIN_CHANNEL,
                photo=poster_url,
                caption=caption,
                reply_markup=InlineKeyboardMarkup(main_buttons)
            )


            backup_id = getattr(Var, 'BACKUP_CHANNEL', 0)
            try:
                db_backup = await db.get_backup_channel()
            except Exception:
                db_backup = None
            backup_id = db_backup or getattr(Var, 'BACKUP_CHANNEL', 0)

            if backup_id:
                backup_valid = await validate_channel_id(backup_id)
                if not backup_valid:
                    await rep.report(f"Backup channel {backup_id} is invalid", "warning")
                else:
                    try:
                        try:
                            backup_mode = await db.get_backup_mode()
                        except Exception:
                            backup_mode = getattr(Var, 'BACKUP_MODE', 'archive')

                        if backup_mode == 'archive':
                            try:
                                await bot.send_photo(
                                    backup_id,
                                    photo=poster_url,
                                    caption=caption,
                                    reply_markup=InlineKeyboardMarkup(main_buttons)
                                )
                                await asleep(Var.STICKER_INTERVAL)
                                await send_sticker_to_channel(backup_id, Var.STICKER_ID)
                            except Exception as e:
                                await rep.report(f"Failed to mirror manga post to backup channel {backup_id}: {e}", "warning")
                        else:
                            try:
                                backup_msg = await bot.send_photo(
                                    backup_id,
                                    photo=poster_url,
                                    caption=caption,
                                    reply_markup=InlineKeyboardMarkup(main_buttons)
                                )
                                await asleep(Var.STICKER_INTERVAL)
                                await send_sticker_to_channel(backup_id, Var.STICKER_ID)
                                try:
                                    await db.add_backup_mapping(Var.MAIN_CHANNEL, main_post.id if 'main_post' in locals() else post_msg.id, backup_id, backup_msg.id)
                                except Exception as e:
                                    await rep.report(f"Failed to save manga backup mapping: {e}", "warning")
                            except Exception as e:
                                await rep.report(f"Failed to create manga backup post in sep mode: {e}", "warning")
                    except Exception as e:
                        await rep.report(f"Failed to mirror to backup channel {backup_id}: {e}", "warning")

            if os.path.exists(pdf_path):
                os.remove(pdf_path)

            await db.saveAnime(chapter_url, "1", "pdf", file_store_msg.id)

            if status_msg:
                await status_msg.delete()

            await rep.report(f"Successfully uploaded manga: {title}", "info")

        except Exception as e:
            raise Exception(f"Upload failed: {e}")

    except Exception as e:
        await rep.report(f"Error processing manga: {e}", "error")
        if 'pdf_path' in locals() and os.path.exists(pdf_path):
            os.remove(pdf_path)
        if 'status_msg' in locals() and status_msg:
            await status_msg.delete()

async def get_mangadex_images(chapter_url):
    try:
        import re
        match = re.search(r'/chapter/([a-f0-9\-]+)', chapter_url)
        if not match:
            return []
        chapter_id = match.group(1)
        
        async with httpx.AsyncClient() as client:
            resp = await client.get(f"https://api.mangadex.org/at-home/server/{chapter_id}")
            if resp.status_code != 200:
                return []
            data = resp.json()
            base_url = data["baseUrl"]
            chapter = data["chapter"]
            hash_ = chapter["hash"]
            images = chapter["data"]
 
            return [f"{base_url}/data/{hash_}/{img}" for img in images]
    except Exception as e:
        await rep.report(f"Failed to fetch MangaDx images: {e}", "error")
        return []

async def images_to_pdf(title, images, manga_dir):
    try:
        if not isinstance(title, str):
            await rep.report(f"PDF creation failed: title is not a string: {title}", "error")
            return None
        if not isinstance(images, list) or not all(isinstance(img, str) for img in images):
            await rep.report(f"PDF creation failed: images list contains non-string items: {images}", "error")
            return None

            
        pdf = FPDF()
        img_paths = []
        error_count = 0
        max_errors = 3

        async with httpx.AsyncClient(timeout=30) as client:
            tasks = []
            for idx, img_url in enumerate(images):
                if not isinstance(img_url, str):
                    await rep.report(f"Skipping non-string image URL: {img_url}", "warning")
                    error_count += 1
                    continue
                img_path = os.path.join(manga_dir, f"{title}_{idx}.jpg")
                tasks.append(download_image_async(client, img_url, img_path))
                img_paths.append(img_path)
            
            await asyncio.gather(*tasks)

        for img_path in img_paths:
            if not ospath.exists(img_path):
                error_count += 1
                if error_count > max_errors:
                    await rep.report(f"Too many image failures for {title}, aborting", "error")
                    break
                continue
                
            try:
                with Image.open(img_path) as im:
                    if im.mode in ('RGBA', 'LA') or (im.mode == 'P' and 'transparency' in im.info):
                        bg = Image.new('RGB', im.size, (255, 255, 255))
                        if im.mode == 'RGBA':
                            bg.paste(im, mask=im.split()[3])
                        elif im.mode == 'LA':
                            bg.paste(im, mask=im.split()[1])
                        else:
                            bg.paste(im)
                        im = bg
                    elif im.mode != 'RGB':
                        im = im.convert('RGB')

                    im.save(img_path, "JPEG", quality=75)

                width, height = Image.open(img_path).size
                pdf_width = 210
                pdf_height = height * (pdf_width / width)
                
                pdf.add_page(orientation='P' if width <= height else 'L')
                pdf.image(img_path, x=0, y=0, w=pdf_width)
            
            except Exception as e:
                error_count += 1
                await rep.report(f"Failed to process image {img_path}: {e}", "warning")
                if error_count > max_errors:
                    await rep.report(f"Too many image failures for {title}, aborting", "error")
                    break
            finally:
                try:
                    if ospath.exists(img_path):
                        os.remove(img_path)
                except Exception:
                    pass

        if error_count > max_errors:
            return None

        pdf_path = os.path.join(manga_dir, f"{title}.pdf")
        pdf.output(pdf_path)
        
        if not ospath.exists(pdf_path) or ospath.getsize(pdf_path) < 1024:
            await rep.report(f"Generated PDF appears invalid for {title}", "error")
            return None
            
        return pdf_path
        
    except Exception as e:
        await rep.report(f"PDF creation failed: {e}", "error")
        return None
    finally:
        for img_path in img_paths:
            try:
                if ospath.exists(img_path):
                    os.remove(img_path)
            except Exception:
                pass
async def download_image_async(client, url, filename):
    try:
        resp = await client.get(url, timeout=30)
        if resp.status_code == 200:
            with open(filename, "wb") as f:
                f.write(resp.content)
    except Exception as e:
        print(f"Failed to download {url}: {e}")

def normalize_title_for_comparison(title):
    """Normalize release titles so quality feeds can be matched to the same episode."""
    value = str(title or "").casefold()
    value = re.sub(r"^\s*\[[^\]]+\]\s*", " ", value)
    value = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", value)
    value = re.sub(r"\bs\d{1,2}\s*[-.]?\s*e?\s*\d{1,3}\b", " ", value)
    value = re.sub(r"\b(?:episode|ep)\s*[-._ ]?\d{1,3}\b", " ", value)
    value = re.sub(r"[^a-z0-9]+", " ", value)
    return " ".join(value.split())

async def process_low_end(name, torrent_url, force=False, destination_channel=None):
    try:
        aniInfo = TextEditor(name)
        await aniInfo.load_info()
        ani_id, ep_no = aniInfo.adata.get('id'), aniInfo.pdata.get("episode_number")
        if isinstance(ep_no, list):
            ep_no = ep_no[0] if ep_no else None
        ep_no = str(ep_no) if ep_no else None

        encoding_enabled = await db.get_encoding()
        episode_key = f"{ani_id}:{ep_no or 'unknown'}"
        if not force and episode_key in ani_cache['completed']:
            return
        if not force and episode_key in ani_cache['ongoing']:
            return
        ani_cache['ongoing'].add(episode_key)

        # Resolve the mapped anime channel for automatic releases too.
        # Previously low-end mode always defaulted to MAIN_CHANNEL and bypassed /addanime.
        explicit_destination = destination_channel is not None
        if explicit_destination:
            channel_to_use = int(destination_channel)
        else:
            channel_to_use = await get_or_create_anime_channel(name, aniInfo)

        channel_info = await validate_channel_id(channel_to_use)
        if not channel_info:
            if explicit_destination:
                # A user-selected destination must never silently route to Main.
                raise RuntimeError(
                    f"Selected destination channel {channel_to_use} is invalid or inaccessible "
                    "to the bot. Check that the bot is still an administrator there."
                )
            await rep.report(
                f"Mapped anime destination {channel_to_use} is unavailable; falling back to Main Channel.",
                "error"
            )
            channel_to_use = Var.MAIN_CHANNEL
            channel_info = await validate_channel_id(channel_to_use)

        target_channel = int(channel_info.id) if channel_info else int(Var.MAIN_CHANNEL)
        existing_target_post = (
            await db.getAnimeMainPost(ani_id, ep_no)
            if target_channel == int(Var.MAIN_CHANNEL)
            else await db.getAnimeDestinationPost(ani_id, ep_no, target_channel)
        )
        if existing_target_post:
            ani_cache['ongoing'].discard(episode_key)
            return "already_published"

        await db.saveAnimeResume(ani_id, ep_no, name, torrent_url)

        if force or (not (ani_data := await db.getAnime(ani_id)) \
            or (ani_data and not (qual_data := ani_data.get(ep_no))) \
            or (ani_data and qual_data and not all(qual for qual in qual_data.values()))):

            if "[Batch]" in name:
                await rep.report(f"Torrent Skipped!\n\n{name}", "warning")
                return

            if "(Batch)" in name:
                await rep.report(f"Torrent Skipped!\n\n{name}", "warning")
                return

            if hasattr(torrent_url, 'size') and torrent_url.size:
                if is_torrent_oversized(str(torrent_url.size), max_size_gb=4.5):
                    await rep.report(f"Torrent Skipped! - Size exceeds 4.5GB limit\n\n{name}", "warning")
                    return

            await rep.report(f"New Anime Torrent Found!\n\n{name}", "info")
            cleaned_name = clean_anime_title(name)
            channel_to_use = target_channel

            channel_valid = False
            for attempt in range(3):
                if await validate_channel_id(channel_to_use):
                    channel_valid = True
                    break
                await asyncio.sleep(2)

            if not channel_valid:
                raise RuntimeError(
                    f"Configured destination channel {channel_to_use} is invalid after retries; "
                    "stopping this episode instead of sending it to Main Channel."
                )

            all_banners = await db.list_anime_banners()
            banner_url = None
            for banner_key, url in all_banners:
                if banner_key.lower() in name.lower():
                    banner_url = url
                    break

            if banner_url:
                photo_url = banner_url
            elif hasattr(Var, 'ANIME') and Var.ANIME in name:
                photo_url = Var.CUSTOM_BANNER
            else:
                photo_url = aniInfo.adata.get("poster_url", "https://i.ibb.co/NdG0PXdx/not-found.png")

            caption = await aniInfo.get_caption()
            try:
                fontchanger_status = await db.get_fontchanger()
                if fontchanger_status == "on" and int(channel_to_use) != int(Var.MAIN_CHANNEL):
                    caption = obfuscate_text_for_copyright(caption)
            except Exception as e:
                await rep.report(f"Error applying font changer: {e}", "warning")

            post_msg = None
            main_post = backup_post = None
            stat_msg = await bot.send_message(chat_id=Var.LOG_CHANNEL, text=f"<b>Processing:</b> {name}\nDownloading...")

            file_store_links = {}
            saved_file_ids = await db.getAnimeFileIds(ani_id, ep_no)
            buttons = []
            btns = []
            post_id = None
            # All four published qualities are mandatory. SubsPlease has no
            # dedicated HDRip RSS feed, so HDRip is encoded from the matching
            # 1080p release instead of silently being skipped.
            for qual in ["480", "720", "1080", "HDRi"]:
                saved_msg_id = saved_file_ids.get(qual)
                if saved_msg_id:
                    try:
                        stored_msg = await bot.get_messages(
                            Var.FILE_STORE, message_ids=int(saved_msg_id)
                        )
                        if stored_msg and not getattr(stored_msg, "empty", False):
                            file_store_links[qual] = int(saved_msg_id)
                            continue
                    except Exception as verify_error:
                        await rep.report(
                            f"Saved {qual} upload is unavailable; rebuilding this quality: {verify_error}",
                            "warning",
                            log=False,
                        )

                rss_link = Var.RSS_LOW_END.get(qual)
                if qual == "HDRi":
                    rss_link = rss_link or Var.RSS_LOW_END.get("1080")
                if not rss_link:
                    await rep.report(
                        f"No SubsPlease RSS source is configured for required quality {qual}.",
                        "error",
                    )
                    continue

                feed = await find_matching_quality_release(rss_link, name)
                if not feed or not feed.get("link"):
                    await rep.report(
                        f"No matching SubsPlease source found for {qual} ({name}).",
                        "warning",
                        log=False,
                    )
                    continue

                await editMessage(
                    stat_msg,
                    f"<b>{name}</b>\nDownloading source for {btn_formatter.get(qual, qual)}...",
                )
                dl_path = await download_torrent(feed["link"])
                if not dl_path or not ospath.exists(dl_path):
                    await rep.report(
                        f"SubsPlease torrent download failed for {name} ({qual}).",
                        "error",
                    )
                    continue

                filename = await aniInfo.get_upname(qual)
                anime_format = str(aniInfo.adata.get("format", "")).lower()
                is_movie = anime_format == "movie"
                out_path = None
                last_encode_error = None

                # Three real attempts: saved/custom profile, safe stream mapping,
                # then minimal H.264/AAC. Each attempt gets a fresh encoder and
                # FFEncoder restores the downloaded source after a failed run.
                for encode_attempt in range(3):
                    await editMessage(
                        stat_msg,
                        f"<b>{name}</b>\nEncoding {btn_formatter.get(qual, qual)} "
                        f"(attempt {encode_attempt + 1}/3)...",
                    )
                    encoder = FFEncoder(
                        stat_msg,
                        dl_path,
                        filename,
                        qual,
                        is_movie=is_movie,
                        force_encode=True,
                        quiet_errors=True,
                        fallback_mode=encode_attempt,
                    )
                    try:
                        candidate = await encoder.start_encode()
                    except Exception as encode_exc:
                        candidate = None
                        encoder.last_error = f"{type(encode_exc).__name__}: {encode_exc}"
                    if candidate and ospath.exists(candidate) and ospath.getsize(candidate) > 0:
                        out_path = candidate
                        break
                    last_encode_error = encoder.last_error or "FFmpeg produced no valid output"
                    LOGS.warning(
                        f"{qual} encode attempt {encode_attempt + 1}/3 failed for {name}: "
                        f"{last_encode_error}"
                    )

                if not out_path:
                    await rep.report(
                        f"Encoding failed for {name} ({qual}) after 3 attempts: "
                        f"{str(last_encode_error)[:700]}",
                        "error",
                    )
                    continue

                await editMessage(
                    stat_msg,
                    f"<b>{name}</b>\nUploading encoded {btn_formatter.get(qual, qual)}...",
                )
                try:
                    msg = await TgUploader(stat_msg).upload(out_path, qual)
                except Exception as upload_exc:
                    await rep.report(
                        f"FILE_STORE upload failed for {name} ({qual}): {upload_exc}",
                        "error",
                    )
                    continue

                if not msg or not getattr(msg, "id", None):
                    await rep.report(
                        f"FILE_STORE did not confirm {qual} upload for {name}.",
                        "error",
                    )
                    continue

                msg_id = int(msg.id)
                file_store_links[qual] = msg_id
                saved_file_ids[qual] = msg_id
                await db.saveAnimeFileId(ani_id, ep_no, qual, msg_id)
                await db.saveAnime(ani_id, ep_no, qual, None)
                bot_loop.create_task(extra_utils(msg_id, out_path))

                gdrive_status = await db.get_gdrive_upload()
                if gdrive_status == "on":
                    possible_names = await get_all_possible_anime_names(cleaned_name)
                    for check_name in possible_names:
                        gdrive_link = await db.get_gdrive_mapping(check_name, qual)
                        if gdrive_link:
                            try:
                                from bot.core.gdrive import GdriveUploader
                                await GdriveUploader().upload_file(out_path, gdrive_link)
                            except Exception as gdrive_error:
                                await rep.report(
                                    f"GDrive upload failed for {check_name} - {qual}: {gdrive_error}",
                                    "warning",
                                    log=False,
                                )
                            break

            quality_order = ["480", "720", "1080", "HDRi"]
            all_buttons = []

            for qual in quality_order:
                msg_id = file_store_links.get(qual)
                if not msg_id:
                    continue

                encoded = await encode(
                    "get-" + str(msg_id * abs(Var.FILE_STORE))
                )
                all_buttons.append(
                    InlineKeyboardButton(
                        text=btn_formatter[qual],
                        url=f"https://t.me/{Var.FILE_SHARE_BOT_USERNAME}?start={encoded}"
                    )
                )

            grouped_buttons = [
                all_buttons[i:i + 2]
                for i in range(0, len(all_buttons), 2)
            ]

            # Use the new ANIME SOUL post template for the actual episode
            # post too (not only the Main Channel join-request announcement).
            # This replaces the legacy purple metadata caption everywhere.
            final_caption = await build_main_channel_announcement_caption(
                aniInfo, name, ep_no, file_store_links
            )
            try:
                fontchanger_status = await db.get_fontchanger()
                if fontchanger_status == "on":
                    final_caption = obfuscate_text_for_copyright(final_caption)
            except Exception as e:
                await rep.report(
                    f"Error applying font changer: {e}",
                    "warning"
                )

            final_markup = (
                InlineKeyboardMarkup(grouped_buttons)
                if grouped_buttons else None
            )

            required_low_end = ["480", "720", "1080", "HDRi"]
            missing_low_end = [q for q in required_low_end if q not in file_store_links]
            if missing_low_end:
                raise RuntimeError(
                    f"Low-end episode {name} is not ready to publish; missing qualities: {', '.join(missing_low_end)}"
                )

            # Publish the quality/download buttons in the anime's own channel.
            episode_post = await bot.send_photo(
                target_channel, photo=photo_url,
                caption=final_caption, reply_markup=final_markup
            )
            if not episode_post or not getattr(episode_post, "id", None):
                raise RuntimeError(f"Anime channel did not confirm post for {name}.")

            # The priority sticker is always sent AFTER the actual episode post.
            await asleep(max(0, getattr(Var, "STICKER_INTERVAL", 1)))
            await send_sticker_to_channel(target_channel)

            if target_channel != int(Var.MAIN_CHANNEL):
                # Keep the established Main Channel announcement layout:
                # title/audio/quality/episode + native expandable synopsis.
                # This creates a fresh join-request invite for this anime channel.
                watch_markup = await build_anime_watch_markup(target_channel)
                announcement_caption = await build_main_channel_announcement_caption(
                    aniInfo, name, ep_no, file_store_links
                )
                import tempfile
                announcement_poster_path = None
                try:
                    with tempfile.NamedTemporaryFile(
                        prefix="anime_soul_announcement_", suffix=".jpg", delete=False
                    ) as poster_file:
                        announcement_poster_path = poster_file.name
                    generated_poster = await build_anime_soul_poster(
                        aniInfo, name, announcement_poster_path, episode_label=ep_no
                    )
                    if generated_poster and os.path.exists(generated_poster):
                        with open(generated_poster, "rb") as poster_file:
                            final_post = await bot.send_photo(
                                Var.MAIN_CHANNEL, photo=poster_file,
                                caption=announcement_caption, reply_markup=watch_markup
                            )
                    else:
                        final_post = await bot.send_photo(
                            Var.MAIN_CHANNEL, photo=photo_url,
                            caption=announcement_caption, reply_markup=watch_markup
                        )
                finally:
                    if announcement_poster_path and os.path.exists(announcement_poster_path):
                        try:
                            os.remove(announcement_poster_path)
                        except OSError:
                            pass
                if not final_post or not getattr(final_post, "id", None):
                    raise RuntimeError(f"Main Channel announcement failed for {name}.")
                await db.saveAnimeDestinationPost(ani_id, ep_no, target_channel, episode_post.id)
                await db.saveAnimeDedicatedPost(ani_id, ep_no, episode_post.id)
                # Sticker for Main Channel announcement is sent only after it exists.
                await asleep(max(0, getattr(Var, "STICKER_INTERVAL", 1)))
                await send_sticker_to_channel(Var.MAIN_CHANNEL)
            else:
                # If Main Channel itself is the destination, its single episode
                # post above is the only Main Channel post; never create a mirror.
                final_post = episode_post

            await db.saveAnimeMainPost(ani_id, ep_no, final_post.id)
            for uploaded_qual in file_store_links:
                await db.saveAnime(ani_id, ep_no, uploaded_qual, final_post.id)
            await db.markAnimeResumeComplete(ani_id, ep_no)
            if ani_id and ep_no:
                await db.mark_episode_completed(ani_id, ep_no)

            # Both published destinations receive the priority sticker immediately after their post.


            if stat_msg:
                await stat_msg.delete()
            ani_cache['completed'].add(episode_key)
            ani_cache['ongoing'].discard(episode_key)
            return "uploaded"

    except Exception as e:
        if 'episode_key' in locals():
            ani_cache['ongoing'].discard(episode_key)
        await rep.report(f"Low-end processing error: {str(e)}", "error")
        return None

async def fetch_animes():
    """Discover scheduled releases and automatically resume every persisted unfinished episode."""
    from zoneinfo import ZoneInfo
    from datetime import datetime, timezone
    from bot.modules.daily_schedule import fetch_today_schedule

    await rep.report(
        "Automatic Anime Fetcher Started. Scheduled discovery and saved unfinished-episode recovery are enabled.",
        "info"
    )
    seen_rss_links = {}
    ist = ZoneInfo("Asia/Kolkata")

    def normalize_schedule_title(value):
        value = re.sub(r"^\s*\[[^\]]+\]\s*", "", str(value or ""))
        value = re.sub(r"\([^)]*(?:480p|720p|1080p|WEB[- ]?DL|BluRay|Batch)[^)]*\)", " ", value, flags=re.I)
        value = re.sub(r"\[[^\]]*(?:480p|720p|1080p|WEB[- ]?DL|BluRay|Batch)[^\]]*\]", " ", value, flags=re.I)
        value = re.sub(r"\s*-\s*(?:\d{1,3})(?:v\d+)?\s*$", "", value)
        return re.sub(r"[^a-z0-9]+", "", value.casefold())

    def published_today(entry, today):
        published = (
            getattr(entry, "published_parsed", None)
            or getattr(entry, "updated_parsed", None)
        )
        # Some RSS providers omit publication timestamps. Schedule title and
        # episode matching below remains the eligibility gate in that case.
        if not published:
            return True
        try:
            published_at = datetime(*published[:6], tzinfo=timezone.utc)
            return published_at.astimezone(ist).date() == today
        except Exception:
            return True

    def extract_episode_number(value):
        text = str(value or "")
        patterns = (
            r"\bS\d{1,2}\s*E(\d{1,3})\b",
            r"\bEpisode\s*(\d{1,3})\b",
            r"\bEp\.?\s*(\d{1,3})\b",
            r"[- ](\d{1,3})(?:v\d+)?(?:\s|$)",
        )
        for pattern in patterns:
            match = re.search(pattern, text, re.IGNORECASE)
            if match:
                try:
                    return str(int(match.group(1)))
                except (TypeError, ValueError):
                    pass
        return None

    while True:
        await asleep(30)
        mode = await db.get_mode()
        if ani_cache.get("global_pause") or mode != "anime" or not ani_cache.get("fetch_animes"):
            continue

        try:
            now_ist = datetime.now(ist)
            today = now_ist.date()

            # First recover every unfinished episode already persisted in MongoDB.
            # This runs automatically after restart and on every scanner cycle;
            # no /retry command is required. The saved destination is retained.
            try:
                pending_tasks = await db.getAnimeResumeTasks()
                for pending in pending_tasks:
                    if ani_cache.get("global_pause") or await db.get_mode() != "anime":
                        break
                    task_name = pending.get("name")
                    task_url = pending.get("torrent_url")
                    if not task_name or not task_url:
                        continue
                    try:
                        await rep.report(
                            f"Automatically resuming unfinished episode: {task_name}",
                            "info"
                        )
                        await get_animes(
                            task_name,
                            task_url,
                            destination_channel=pending.get("destination_channel")
                        )
                    except asyncio.CancelledError:
                        raise
                    except Exception as resume_error:
                        await rep.report(
                            f"Automatic recovery will retry {task_name}: {resume_error}",
                            "warning"
                        )
            except asyncio.CancelledError:
                raise
            except Exception as resume_scan_error:
                await rep.report(
                    f"Could not read automatic recovery queue; next scan will retry: {resume_scan_error}",
                    "error"
                )

            # The daily SubsPlease schedule remains the allow-list for discovering
            # new releases. Saved pending episodes above are not limited to today's
            # schedule and recover even after the episode disappears from RSS.
            schedule_items = await fetch_today_schedule()
            scheduled_titles = set()
            scheduled_episodes = {}
            scheduled_release_times = {}
            for item in schedule_items:
                if not isinstance(item, dict) or not item.get("title"):
                    continue
                schedule_title = str(item.get("title"))
                aliases = [schedule_title]
                try:
                    aliases.extend(await get_all_possible_anime_names(schedule_title))
                except Exception:
                    pass
                for alias in aliases:
                    normalized_alias = normalize_schedule_title(alias)
                    if normalized_alias:
                        scheduled_titles.add(normalized_alias)
                        scheduled_episodes[normalized_alias] = str(
                            item.get("episode") or item.get("episodeNumber")
                            or item.get("episode_number") or ""
                        )
                        scheduled_release_times[normalized_alias] = str(item.get("time") or "")
            scheduled_titles.discard("")
            if not scheduled_titles:
                await rep.report(
                    "No valid anime titles found in today's schedule. Automatic uploads held.",
                    "warning"
                )
                continue

            configured_feeds = list(Var.RSS_ITEMS_ANIME or [])
            quality_feeds = [
                Var.RSS_LOW_END.get(q)
                for q in ("480", "720", "1080")
                if Var.RSS_LOW_END.get(q)
            ]
            rss_urls = list(dict.fromkeys(
                url for url in configured_feeds + quality_feeds if url
            ))
            if not rss_urls:
                await rep.report("No RSS feeds configured; scheduled uploads held.", "warning")
                continue

            # One broken/slow RSS source must not prevent healthy feeds from
            # being scanned. Each feed is isolated and retried next cycle.
            feeds_by_url = await asyncio.gather(
                *(getfeeds(url) for url in rss_urls),
                return_exceptions=True
            )
            candidates = []
            for rss_url, entries in zip(rss_urls, feeds_by_url):
                if isinstance(entries, Exception):
                    await rep.report(f"RSS feed scan failed; it will retry next cycle: {rss_url} - {entries}", "warning")
                    continue
                if not entries:
                    await rep.report(f"RSS feed returned no entries this cycle: {rss_url}", "info")
                    continue
                seen = seen_rss_links.setdefault(rss_url, set())
                for entry in entries:
                    link = getattr(entry, "link", None)
                    title = getattr(entry, "title", None)
                    if not link or not title or link in seen:
                        continue

                    # Only RSS releases published today in India are eligible.
                    if not published_today(entry, today):
                        continue

                    # Dual-audio releases are never selected by the automatic uploader.
                    # They remain available through the admin /dualaudio review list.
                    if re.search(r"\bdual[ ._-]*audio\b", str(title), re.IGNORECASE):
                        continue

                    normalized_feed_title = normalize_schedule_title(title)
                    if not normalized_feed_title:
                        continue

                    # Require the scheduled series title to appear in the
                    # normalized RSS title. Dual-audio releases are manual-only.
                    matched_schedule = next((
                        scheduled for scheduled in scheduled_titles
                        if len(scheduled) >= 5 and (
                            scheduled in normalized_feed_title
                            or normalized_feed_title in scheduled
                        )
                    ), None)
                    if not matched_schedule:
                        continue

                    # When the schedule supplies an episode number, do not
                    # accidentally upload an older episode for the same series.
                    # Do not upload ahead of the published schedule time.
                    release_clock = scheduled_release_times.get(matched_schedule)
                    if release_clock:
                        try:
                            release_time = datetime.strptime(release_clock, "%I:%M %p").time()
                            if now_ist.time().replace(tzinfo=None) < release_time:
                                continue
                        except ValueError:
                            pass

                    expected_episode = scheduled_episodes.get(matched_schedule)
                    actual_episode = extract_episode_number(title)
                    if expected_episode and str(expected_episode).isdigit():
                        if not actual_episode or int(actual_episode) != int(expected_episode):
                            continue

                    candidates.append((title, link, rss_url))

            if not candidates:
                continue

            # Process every distinct release published today in this scan.
            # This avoids one failed RSS item blocking other scheduled anime.
            # Episode-level database checks prevent duplicate posts across feeds.
            candidates.sort(key=lambda item: item[0].casefold())
            for title, link, source_feed in candidates:
                if ani_cache.get("global_pause") or await db.get_mode() != "anime":
                    break
                await rep.report(
                    f"Scheduled release selected: {title}. "
                    f"Dual-audio releases remain manual-only.",
                    "info"
                )
                try:
                    result = await get_animes(title, link)
                    # get_animes may return None on a handled download/encode/
                    # Telegram failure. Do not mark such RSS entries as seen:
                    # the next 30-second scan must retry them. Successful and
                    # already-published results are safe to suppress in memory.
                    if result in ("uploaded", "already_published", "completed"):
                        seen_rss_links.setdefault(source_feed, set()).add(link)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    await rep.report(
                        f"Scheduled release failed; it will be checked again: {title}\n{format_exc()}",
                        "error"
                    )

        except asyncio.CancelledError:
            raise
        except Exception as e:
            await rep.report(
                f"Scheduled-only fetch check failed closed; no RSS upload started: {e}",
                "error"
            )

async def get_or_create_anime_channel(name: str, aniInfo):
    """Resolve saved anime destinations; never silently redirect a broken mapping to Main."""
    try:
        base_name = extract_base_anime_name(name)
        adata = getattr(aniInfo, "adata", {}) or {}
        pdata = getattr(aniInfo, "pdata", {}) or {}
        title_data = adata.get("title") or {}
        candidates = [name, base_name, pdata.get("anime_title"),
                      normalize_anime_name_for_search(base_name)]
        if isinstance(title_data, dict):
            candidates.extend(title_data.get(k) for k in ("english", "romaji", "native"))
        candidates.extend(adata.get("synonyms") or [])
        for value in (name, base_name):
            try:
                candidates.extend(await get_all_possible_anime_names(value))
            except Exception as alias_error:
                await rep.report(f"Could not expand saved-channel aliases for '{value}': {alias_error}", "warning", log=False)

        def compact(value):
            return "".join(ch for ch in str(value or "").casefold() if ch.isalnum())

        def series_key(value):
            value = str(value or "").casefold()
            value = re.sub(r"\bseason\s*0*\d+\b|\bs\s*0*\d{1,2}\b", " ", value)
            value = re.sub(r"\b(?:episode|ep)\s*[-._ ]*0*\d+\b", " ", value)
            value = re.sub(r"\b(?:part|cour)\s*0*\d+\b", " ", value)
            return compact(extract_base_anime_name(value))

        candidates = list(dict.fromkeys(str(v).strip() for v in candidates if v and str(v).strip()))
        wanted_exact = list(dict.fromkeys(compact(v) for v in candidates if compact(v)))
        wanted_series = list(dict.fromkeys(series_key(v) for v in candidates if series_key(v)))
        all_channels = await db.get_all_anime_channels()
        records = list((all_channels or {}).items())

        # Exact title/alias records have priority over broader season aliases.
        for wanted in wanted_exact:
            ids = {int(cid) for stored, cid in records
                   if compact(stored) == wanted and str(cid).lstrip("-").isdigit()}
            if len(ids) > 1:
                raise RuntimeError(f"Conflicting exact saved mappings for '{base_name}': {sorted(ids)}")
            if ids:
                mapped = next(iter(ids))
                info = await validate_channel_id(mapped)
                if not info:
                    raise RuntimeError(f"Saved /addanime mapping for '{base_name}' points to inaccessible channel {mapped}; refusing Main Channel fallback.")
                await rep.report(f"Automatic RSS destination resolved: {base_name} -> {info.id}", "success", log=False)
                return int(info.id)

        for wanted in wanted_series:
            ids = {int(cid) for stored, cid in records
                   if series_key(stored) == wanted and str(cid).lstrip("-").isdigit()}
            if len(ids) > 1:
                raise RuntimeError(f"Multiple saved channels match '{base_name}': {sorted(ids)}; refusing to guess.")
            if ids:
                mapped = next(iter(ids))
                info = await validate_channel_id(mapped)
                if not info:
                    raise RuntimeError(f"Saved anime channel {mapped} for '{base_name}' is inaccessible; refusing Main Channel fallback.")
                await rep.report(f"Automatic RSS destination resolved by series alias: {base_name} -> {info.id}", "success", log=False)
                return int(info.id)

        selected = await db.list_selected_anime_channels()
        for wanted in wanted_exact:
            ids = {int(row.get("channel_id")) for row in (selected or [])
                   if compact(row.get("anime_name")) == wanted
                   and str(row.get("channel_id", "")).lstrip("-").isdigit()}
            if len(ids) > 1:
                raise RuntimeError(f"Conflicting /uploadchannel selections for '{base_name}': {sorted(ids)}")
            if ids:
                mapped = next(iter(ids))
                info = await validate_channel_id(mapped)
                if not info:
                    raise RuntimeError(f"Selected channel {mapped} for '{base_name}' is inaccessible; refusing Main Channel fallback.")
                return int(info.id)

        await rep.report(f"No saved /addanime or /uploadchannel destination matched '{base_name}'; using Main Channel.", "info", log=False)
        return int(Var.MAIN_CHANNEL)
    except Exception as error:
        await rep.report(f"Anime destination resolution failed for '{name}': {error}. Upload stopped instead of redirecting to Main Channel.", "error")
        raise


async def create_anime_channel(name, aniInfo):
    try:
        if not Var.USER_SESSION:
            await rep.report("User session not available for channel creation", "error")
            return None

        from pyrogram import Client
        user_client = Client("user_session", session_string=Var.USER_SESSION, 
                           api_id=Var.API_ID, api_hash=Var.API_HASH)

        await user_client.start()

        anime_format = (aniInfo.adata.get("format", "") or "").lower()
        is_movie = anime_format == "movie" or (
            hasattr(aniInfo, "is_movie_title") and aniInfo.is_movie_title(name)
        )

        titles = aniInfo.adata.get("title", {})
        channel_name = titles.get("english") or titles.get("romaji") or clean_anime_title(name)
        title = channel_name
        status = aniInfo.adata.get("status", "Unknown").capitalize()
        genres = aniInfo.adata.get("genres", [])[:3]
        genres_formatted = ", ".join(genres) if genres else "Unknown"

        if is_movie:
            description = (
                f"â¢ Movie: {title}\n"
                f"â¢ Status: {status}\n"
                f"â¢ Genres: {genres_formatted}\n\n"
                f"Powered by @{Var.BOT_USERNAME}"
            )
        else:
            description = (
                f"â¢ Anime: {title}\n"
                f"â¢ Status: {status}\n"
                f"â¢ Genres: {genres_formatted}\n\n"
                f"Powered by @{Var.BOT_USERNAME}"
            )

        created = await user_client.create_channel(channel_name, description)
        channel_id = created.id

        poster_url = (
            aniInfo.adata.get("coverImage", {}).get("large")
            or aniInfo.adata.get("coverImage", {}).get("medium")
            or aniInfo.adata.get("coverImage", {}).get("small")
        )
        if poster_url:
            filename = f"/tmp/{channel_id}_logo.jpg"
            filename = download_image(poster_url, filename)
            if filename:
                try:
                    await user_client.set_chat_photo(channel_id, photo=filename)
                    print(f"Set channel photo for {channel_id} successfully!")
                    remove(filename)
                except Exception as e:
                    print(f"Failed to set channel photo: {e}")
                    await rep.report(f"Failed to set channel photo: {e}", "warning")
            else:
                print("Image file was not downloaded or does not exist.")
                await rep.report(f"Image file was not downloaded or does not exist.", "warning")
        else:
            print("No poster URL found in AniList data.")
            await rep.report(f"No poster URL found in AniList data.", "warning")

        try:
            from pyrogram.types import ChatPrivileges
            await user_client.promote_chat_member(
                channel_id,
                Var.CREATION_USERNAME,
                privileges=ChatPrivileges(
                    can_post_messages=True,
                    can_edit_messages=True,
                    can_delete_messages=True,
                    can_invite_users=True,
                    can_change_info=True,
                    can_pin_messages=True,
                    can_manage_chat=True,
                    can_manage_video_chats=False,
                    is_anonymous=False
                )
            )
            await rep.report(f"Successfully added and promoted bot in channel", "info")
        except Exception as e:
            await rep.report(f"Failed to add/promote bot in channel: {e}", "error")

        try:
            titles = aniInfo.adata.get("title", {})
            genres = ', '.join(aniInfo.adata.get("genres", [])[:3])
            anime_type = aniInfo.adata.get("format", "Unknown")
            avg_rating = aniInfo.adata.get("averageScore", "N/A")
            status = aniInfo.adata.get("status", "Unknown")
            start_date = aniInfo.adata.get("startDate", {})
            end_date = aniInfo.adata.get("endDate", {})
            runtime = aniInfo.adata.get("duration", "Unknown")
            episodes = aniInfo.adata.get("episodes", "Unknown")
            desc = aniInfo.adata.get("description", "No description available").replace("<br>", "").replace("<i>", "").replace("</i>", "").strip()
            desc = (desc[:200] + "...") if len(desc) > 200 else desc 
            site_url = aniInfo.adata.get("siteUrl", "https://anilist.co")
            media_id = aniInfo.adata.get("id")

            english = titles.get("english", "Unknown")
            romaji = titles.get("romaji", "Unknown")
            display_title = english if english != "Unknown" else romaji

            graphic_poster_url = f"https://img.anili.st/media/{media_id}"

            import aiohttp
            async with aiohttp.ClientSession() as session:
                async with session.head(graphic_poster_url) as resp:
                    if resp.status != 200:
                        graphic_poster_url = poster_url or "https://imgs.search.brave.com/33oSQBqhBoRB6akjKPud5oFd-PxnMFEm1AjnBTS2ZhE/rs:fit:860:0:0:0/g:ce/aHR0cHM6Ly9pbWcu/ZnJlZXBpay5jb20v/dmVjdG9yLXByZW1p/dW0vaWx1c3RyYWNp/b24tYW5pbWUtZXJy/b3ItNDA0LXBhZ2lu/YS1uby1lbmNvbnRy/YWRhXzE1MDk3Mi0y/NTY0LmpwZw"

            if is_movie:
                caption = f"""<b><blockquote>{display_title}</blockquote>

<blockquote>â£ Genres : {genres}
â£ Type : {anime_type}
â£ Average Rating : {avg_rating}
â£ Status : {status}
â£ Release Date : {start_date.get("year", '')}-{start_date.get("month", '')}-{start_date.get("day", '')}
â£ Duration : {runtime} minutes</blockquote>
<blockquote expandable>â£ Synopsis : <i>{desc}</i></blockquote expandable>
</b>"""
            else:
                caption = f"""<b><blockquote>{display_title}</blockquote>

<blockquote>â£ Genres : {genres}
â£ Type : {anime_type}
â£ Average Rating : {avg_rating}
â£ Status : {status}
â£ First aired : {start_date.get("year", '')}-{start_date.get("month", '')}-{start_date.get("day", '')}
â£ Last aired : {end_date.get("year", '')}-{end_date.get("month", '')}-{end_date.get("day", '')}
â£ Runtime : {runtime} minutes
â£ No of episodes : {episodes}</blockquote>
<blockquote expandable>â£ Synopsis : <i>{desc}</i></blockquote expandable>
</b>"""

            await user_client.send_photo(
                chat_id=channel_id,
                photo=graphic_poster_url,
                caption=caption
            )

            STICKER_ID = "CAACAgUAAxkBAAIERmhruO6M5RpLtZjb2yrvPJxTuw0IAAIzEwACTrLwVSdrhgIPuK1TNgQ"
            await user_client.send_sticker(channel_id, STICKER_ID)

            await rep.report("Intro poster, caption, and sticker sent to channel", "info")

        except Exception as e:
            await rep.report(f"Failed to send intro content: {e}", "warning")

        await db.add_anime_channel_mapping(channel_name, channel_id)

        await asleep(2)

        await user_client.stop()

        await rep.report(f"Successfully created channel: {channel_name} (ID: {channel_id})", "info")
        return channel_id

    except Exception as e:
        await rep.report(f"Failed to create anime channel: {e}", "error")
        return None


async def build_anime_soul_poster(anime_info, anime_name, output_path, episode_label=None, info_card=False, artwork_override=None):
    """Create the ANIME SOUL split-screen streaming thumbnail (16:9)."""
    import io
    import textwrap
    from PIL import Image, ImageDraw, ImageFont, ImageOps, ImageFilter, ImageEnhance

    data = anime_info.adata or {}
    titles = data.get("title") or {}
    title = titles.get("english") or titles.get("romaji") or anime_name

    def clean_value(value, default=""):
        if isinstance(value, list):
            value = value[0] if value else default
        return str(value or default).strip()

    season = clean_value(anime_info.pdata.get("anime_season"), "01")
    episode = None if info_card else clean_value(episode_label or anime_info.pdata.get("episode_number"), "01")
    try:
        season = str(int(season))
    except Exception:
        pass
    if episode is not None:
        try:
            episode = str(int(episode)).zfill(2)
        except Exception:
            pass

    cover_data = data.get("coverImage") or {}
    # Prefer an explicitly selected anime banner, but reject known placeholder
    # URLs and fall through to AniList's actual cover/poster artwork.
    artwork_urls = []
    for candidate in (
        artwork_override,
        cover_data.get("extraLarge"),
        cover_data.get("large"),
        cover_data.get("medium"),
        cover_data.get("small"),
        data.get("poster_url"),
        data.get("bannerImage"),
    ):
        candidate = str(candidate or "").strip()
        lowered = candidate.lower()
        if (
            candidate
            and candidate not in artwork_urls
            and "not-found" not in lowered
            and "not_found" not in lowered
            and "404" not in lowered
        ):
            artwork_urls.append(candidate)

    # AniList can legitimately have no usable cover for a title. In that case,
    # discover artwork from independent anime catalogues before holding the upload.
    # Require a close title match so an unrelated anime poster is never attached.
    import difflib
    import re

    def _art_title_key(value):
        return re.sub(r"[^a-z0-9]+", "", str(value or "").lower())

    target_key = _art_title_key(title or anime_name)
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(15.0, connect=7.0),
        follow_redirects=True,
        headers={"User-Agent": "AutoAnimeUploader/1.0"},
    ) as discovery_client:
        # Kitsu catalogue fallback.
        try:
            kitsu_response = await discovery_client.get(
                "https://kitsu.io/api/edge/anime",
                params={"filter[text]": title or anime_name, "page[limit]": 5},
            )
            kitsu_response.raise_for_status()
            for item in (kitsu_response.json().get("data") or []):
                attrs = item.get("attributes") or {}
                candidate_titles = [
                    attrs.get("canonicalTitle"),
                    *((attrs.get("titles") or {}).values()),
                ]
                score = max(
                    (difflib.SequenceMatcher(None, target_key, _art_title_key(t)).ratio()
                     for t in candidate_titles if t),
                    default=0,
                )
                poster = attrs.get("posterImage") or {}
                if score >= 0.78:
                    for candidate in (
                        poster.get("large"), poster.get("medium"), poster.get("small")
                    ):
                        if candidate and candidate not in artwork_urls:
                            artwork_urls.append(candidate)
        except Exception as exc:
            last_discovery_error = str(exc)
        else:
            last_discovery_error = None

        # Jikan/MyAnimeList is also queried as an independent second fallback.
        try:
            jikan_response = await discovery_client.get(
                "https://api.jikan.moe/v4/anime",
                params={"q": title or anime_name, "limit": 5, "sfw": "true"},
            )
            jikan_response.raise_for_status()
            for item in (jikan_response.json().get("data") or []):
                candidate_title = item.get("title_english") or item.get("title")
                score = difflib.SequenceMatcher(
                    None, target_key, _art_title_key(candidate_title)
                ).ratio()
                images = (item.get("images") or {}).get("jpg") or {}
                if score >= 0.78:
                    candidate = images.get("large_image_url") or images.get("image_url")
                    if candidate and candidate not in artwork_urls:
                        artwork_urls.append(candidate)
        except Exception as exc:
            last_discovery_error = str(exc)

    art = None
    last_art_error = None
    for artwork_url in artwork_urls:
        try:
            cached_bytes = _ANIME_SOUL_ART_CACHE.get(artwork_url)
            if cached_bytes:
                cached_image = Image.open(io.BytesIO(cached_bytes))
                cached_image.verify()
                art = Image.open(io.BytesIO(cached_bytes)).convert("RGB")
                art.load()
                break
        except Exception:
            # A corrupt cached response must not prevent trying another source.
            _ANIME_SOUL_ART_CACHE.pop(artwork_url, None)
            art = None

    if art is None:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(25.0, connect=10.0),
            follow_redirects=True,
        ) as client:
            for artwork_url in artwork_urls:
                try:
                    response = await client.get(artwork_url)
                    response.raise_for_status()
                    content_type = response.headers.get("content-type", "").lower()
                    if content_type and not (
                        content_type.startswith("image/")
                        or "octet-stream" in content_type
                    ):
                        raise ValueError(f"URL returned non-image content ({content_type})")
                    image_bytes = response.content
                    candidate_image = Image.open(io.BytesIO(image_bytes))
                    candidate_image.verify()
                    candidate_image = Image.open(io.BytesIO(image_bytes)).convert("RGB")
                    candidate_image.load()
                    # Cache only fully verified image bytes, never HTML/error pages.
                    _ANIME_SOUL_ART_CACHE[artwork_url] = image_bytes
                    art = candidate_image
                    break
                except Exception as exc:
                    last_art_error = exc
                    # Do not retry a known dead URL twice; continue to the next
                    # independent AniList artwork source instead.
                    continue

    if art is None:
        # Last-resort artwork-independent card. Kitsu and Jikan have already
        # been searched above; never attach an unrelated poster. Keep the
        # valid torrent upload moving with a branded 16:9 title card instead.
        await rep.report(
            f"ANIME SOUL: no verified poster found for '{title}' "
            f"(last artwork error: {last_art_error}); generating branded fallback card.",
            "warning",
            log=False,
        )
        W, H = 1600, 900
        art = Image.new("RGB", (W, H), (12, 16, 30))
        fallback_draw = ImageDraw.Draw(art)
        for x in range(W):
            blend = x / max(1, W - 1)
            color = (
                int(12 + 30 * blend),
                int(16 + 10 * blend),
                int(30 + 48 * blend),
            )
            fallback_draw.line((x, 0, x, H), fill=color)
        for offset in range(-H, W, 180):
            fallback_draw.line(
                (offset, 0, offset + H, H),
                fill=(42, 58, 96),
                width=3,
            )

    W, H = 1600, 900
    split_x = 690
    art = ImageEnhance.Color(art).enhance(1.08)
    art = ImageEnhance.Contrast(art).enhance(1.04)

    # Left: full-height poster artwork, cropped to fill without stretching.
    left_art = ImageOps.fit(
        art, (split_x, H), method=Image.Resampling.LANCZOS,
        centering=(0.5, 0.45),
    )

    # Right: same anime artwork, blurred and washed out under a translucent light panel.
    right_art = ImageOps.fit(
        art, (W - split_x, H), method=Image.Resampling.LANCZOS,
        centering=(0.5, 0.35),
    ).filter(ImageFilter.GaussianBlur(16))
    right_art = ImageEnhance.Brightness(right_art).enhance(1.8)
    right_art = ImageEnhance.Color(right_art).enhance(0.45)

    canvas = Image.new("RGB", (W, H), (245, 246, 250))
    canvas.paste(left_art, (0, 0))
    canvas.paste(right_art, (split_x, 0))
    overlay = Image.new("RGBA", (W - split_x, H), (250, 250, 253, 222))
    canvas.paste(overlay, (split_x, 0), overlay)
    draw = ImageDraw.Draw(canvas)

    regular_candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf",
    ]
    bold_candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf",
    ]
    def font(size, bold=False):
        for path in (bold_candidates if bold else regular_candidates):
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                continue
        return ImageFont.load_default()

    def fit_line(text, fnt, max_width):
        text = str(text)
        while text and draw.textbbox((0, 0), text, font=fnt)[2] > max_width:
            text = text[:-2].rstrip() + "…"
        return text

    def wrapped(text, fnt, max_width, max_lines):
        words = re.sub(r"\\s+", " ", str(text or "")).split()
        lines, current = [], ""
        for word in words:
            candidate = (current + " " + word).strip()
            if draw.textbbox((0, 0), candidate, font=fnt)[2] <= max_width:
                current = candidate
            else:
                if current:
                    lines.append(current)
                current = word
            if len(lines) >= max_lines:
                break
        if current and len(lines) < max_lines:
            lines.append(current)
        if len(lines) == max_lines and len(words) > sum(len(x.split()) for x in lines):
            lines[-1] = fit_line(lines[-1] + "…", fnt, max_width)
        return lines

    def wrap_complete(text, fnt, max_width):
        """Wrap every title word; never drop the tail of a long AniList title."""
        words = re.sub(r"\\s+", " ", str(text or "")).split()
        lines, current = [], ""
        for word in words:
            candidate = (current + " " + word).strip()
            if draw.textbbox((0, 0), candidate, font=fnt)[2] <= max_width:
                current = candidate
            else:
                if current:
                    lines.append(current)
                current = word
        if current:
            lines.append(current)
        return lines

    # Left poster branding and title overlay.
    left_overlay = Image.new("RGBA", (split_x, H), (0, 0, 0, 0))
    left_draw = ImageDraw.Draw(left_overlay)
    for y in range(560, H):
        alpha = int(205 * ((y - 560) / (H - 560)))
        left_draw.line((0, y, split_x, y), fill=(0, 0, 0, alpha))
    canvas.paste(left_overlay, (0, 0), left_overlay)
    draw = ImageDraw.Draw(canvas)

    draw.rounded_rectangle((34, 30, 330, 90), radius=15, fill=(8, 12, 22), outline=(255,255,255), width=2)
    draw.text((55, 45), "ANIME SOUL", font=font(29, True), fill=(255,255,255))
    draw.text((235, 51), "/ STREAM", font=font(16, True), fill=(235,55,70))
    # Show the complete AniList title across lines instead of truncating it.
    left_title_font = font(38, True)
    left_title_lines = wrap_complete(str(title), left_title_font, split_x - 84)
    if len(left_title_lines) == 3:
        left_title_font = font(32, True)
        left_title_lines = wrap_complete(str(title), left_title_font, split_x - 84)
    left_title_y = 720 if len(left_title_lines) <= 2 else 690
    for title_line in left_title_lines:
        draw.text((42, left_title_y), title_line, font=left_title_font,
                  fill=(255,255,255), stroke_width=2, stroke_fill=(0,0,0))
        left_title_y += left_title_font.size + 8
    if info_card:
        year_label = (data.get("startDate") or {}).get("year") or data.get("seasonYear") or ""
        season_label = str(data.get("season") or "").replace("_", " ").title()
        left_meta = " • ".join(x for x in (season_label, str(year_label)) if x) or f"SEASON {season}"
        draw.text((48, 850), left_meta.upper(), font=font(23, True), fill=(255,220,70))
    else:
        draw.text((48, 850), f"SEASON {season}   •   EPISODE {episode}",
                  font=font(23, True), fill=(255,220,70))

    # Right-side streaming dashboard header and content geometry.
    rx = split_x + 58
    right_w = W - rx - 58
    draw.text((rx, 40), "ANIME SOUL", font=font(25, True), fill=(15,18,27))
    draw.text((rx+210, 45), "/ STREAM", font=font(18), fill=(210,35,55))
    nav = "HOME     ANIME     SCHEDULE     LIBRARY"
    nav_font = font(17, True)
    nav_width = draw.textbbox((0,0), nav, font=nav_font)[2]
    if nav_width < right_w:
        draw.text((W-58-nav_width, 48), nav, font=nav_font, fill=(35,38,48))

    # Wrap the complete AniList title instead of cutting it off with an ellipsis.
    title_font = font(50, True)
    title_lines = wrap_complete(str(title), title_font, right_w)
    if len(title_lines) == 3:
        title_font = font(42, True)
        title_lines = wrap_complete(str(title), title_font, right_w)
    title_y = 150
    for title_line in title_lines:
        draw.text((rx, title_y), title_line, font=title_font, fill=(8,10,18))
        title_y += title_font.size + 10

    rule_y = title_y + 8
    draw.rounded_rectangle((rx, rule_y, rx+right_w, rule_y+8), radius=4, fill=(25,92,190))
    pill_y = rule_y + 32
    # Used below in both poster variants; initialize before the conditional.
    episode_badge = "SERIES INFO" if info_card else f"EPISODE {episode}"
    if info_card:
        season_label = str(data.get("season") or "ANIME").replace("_", " ").title()
        year_label = (data.get("seasonYear") or (data.get("startDate") or {}).get("year") or "")
        draw.text((rx, pill_y), f"{season_label.upper()}  {year_label}".strip(),
                  font=font(23, True), fill=(165,48,62))
        pill_y += 38
    else:
        draw.rounded_rectangle((rx, pill_y, rx+195, pill_y+56), radius=26, fill=(20,91,190))
        draw.text((rx+25, pill_y+13), f"SEASON {season}", font=font(23, True), fill=(255,255,255))
        draw.rounded_rectangle((rx+215, pill_y, rx+440, pill_y+56), radius=26, outline=(65,70,85), width=2, fill=(255,255,255))
    draw.text((rx+238, pill_y+13), episode_badge, font=font(23, True), fill=(18,20,28))
    draw.rounded_rectangle((rx+right_w-112, pill_y, rx+right_w, pill_y+56), radius=12, outline=(20,24,35), width=2)
    draw.text((rx+right_w-92, pill_y+13), "HD", font=font(25, True), fill=(18,20,28))

    # Place the AniList synopsis below the variable-height title block.
    synopsis = re.sub(r"<[^>]+>", " ", str(data.get("description") or "Discover the story in this anime."))
    synopsis = re.sub(r"\\s+", " ", synopsis).strip()
    syn_font = font(19)
    sy = pill_y + 82
    synopsis_lines = max(2, min(6, (735 - sy) // 29))
    for line in wrapped(synopsis, syn_font, right_w, synopsis_lines):
        draw.text((rx, sy), line, font=syn_font, fill=(35,38,48))
        sy += 29

    # Watch button.
    button_y = min(650, max(sy + 18, pill_y + 145))
    draw.rounded_rectangle((rx, button_y, rx+310, button_y+78), radius=38, fill=(12,14,20))
    draw.polygon([(rx+38,button_y+24),(rx+38,button_y+54),(rx+64,button_y+39)], fill=(255,255,255))
    draw.text((rx+83, button_y+22), "WATCH NOW", font=font(25, True), fill=(255,255,255))
    draw.ellipse((rx+340, button_y+2, rx+416, button_y+78), outline=(75,80,92), width=2)
    draw.text((rx+363, button_y+19), "☆", font=font(38), fill=(20,24,34))

    # Metadata row at the bottom.
    line_y = 770
    draw.line((rx, line_y, W-58, line_y), fill=(130,135,145), width=2)
    studio_nodes = (data.get("studios") or {}).get("nodes") or []
    studio = studio_nodes[0].get("name") if studio_nodes else "Not listed"
    year = (data.get("startDate") or {}).get("year") or data.get("seasonYear") or "—"
    genres = ", ".join((data.get("genres") or [])[:2]) or "Anime"
    status = str(data.get("status") or "—").replace("_", " ").title()
    anime_type = str(data.get("format") or data.get("type") or "TV")
    metadata = [
        ("STUDIO", str(studio)),
        ("GENRES", genres),
        ("STATUS", status),
        ("TYPE" if info_card else "YEAR", anime_type if info_card else str(year)),
    ]
    col_w = right_w // 4
    for i, (label, value) in enumerate(metadata):
        x = rx + i * col_w
        draw.text((x, 795), label, font=font(14, True), fill=(100,105,115))
        draw.text((x, 823), fit_line(value, font(17, True), col_w-14), font=font(17, True), fill=(15,18,27))

    os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)
    canvas.save(output_path, "JPEG", quality=94, optimize=True, progressive=True)
    return output_path


# Preserve the info-card-capable ANIME SOUL dashboard builder before legacy
# duplicate definitions later in this module shadow its public name.
_build_anime_soul_poster_with_info_card = build_anime_soul_poster


async def get_animes(name, torrent, force=False, qualities_override=None, destination_channel=None, manual_search=False):
    mode = await db.get_mode()
    if mode != "anime":
        await rep.report(f"Skipping {name} because mode is not anime (current mode: {mode})", "info")
        return

    try:
        cleaned_name = clean_anime_title(name)
        base_name = extract_base_anime_name(cleaned_name)
        normalized_name = normalize_anime_name_for_search(base_name)
        
        gdrive_status = await db.get_gdrive_upload()
        if gdrive_status == "on":
            print(f"Checking GDrive mapping for: {normalized_name}")
            await asleep(1.5)
            possible_names = await get_all_possible_anime_names(normalized_name)
            
            for check_name in possible_names:
                for quality in Var.QUALS:
                    gdrive_link = await db.get_gdrive_mapping(check_name, quality)
                    if gdrive_link:
                        await rep.report(f"Found GDrive mapping for {check_name} - {quality}p", "info")
                        await db.saveAnime(torrent, "1", quality, None, gdrive_link)
                        break
                    
        upload_mode = await db.get_upload_mode()
        print(f"get_animes: upload_mode={upload_mode}")
        if upload_mode == "low_end":
            print(f"get_animes: calling process_low_end for {name}")
            return await process_low_end(name, torrent, destination_channel=destination_channel)
    except Exception as e:
        await rep.report(f"Error checking upload mode: {str(e)}", "error")
        return

    if not await is_valid_torrent_url(torrent):
        await rep.report(f"Invalid or non-torrent URL for {name}: {torrent}", "error")
        return
    
    try:
        aniInfo = TextEditor(name)
        await aniInfo.load_info()
        ani_id, ep_no = aniInfo.adata.get('id'), aniInfo.pdata.get("episode_number")
        if isinstance(ep_no, list):
            ep_no = ep_no[0] if ep_no else None
        ep_no = str(ep_no) if ep_no else None

        # RSS release naming is authoritative for the requested episode in a
        # manual /addtask job. Parse it independently of AniList title matching;
        # AniList frequently has a different punctuation/alternate title.
        release_episode = extract_release_episode(name) if manual_search else None
        if manual_search and release_episode:
            ep_no = str(int(release_episode))

        # Retry AniList matching against the cleaned series title whenever the
        # first lookup did not identify the series. Preserve SxxExx from the
        # original RSS release, not from the cleaned title.
        if manual_search and not ani_id:
            fallback_title = extract_base_anime_name(clean_anime_title(name))
            if fallback_title:
                fallback_info = TextEditor(fallback_title)
                await fallback_info.load_info()
                fallback_id = fallback_info.adata.get("id")
                if fallback_id:
                    season_match = re.search(
                        r"\bS\s*0*(\d{1,2})\s*(?:E|[-._ ])",
                        str(name),
                        re.IGNORECASE,
                    )
                    if release_episode:
                        fallback_info.pdata["episode_number"] = str(int(release_episode))
                    if season_match:
                        fallback_info.pdata["anime_season"] = str(int(season_match.group(1))).zfill(2)
                    aniInfo = fallback_info
                    ani_id = fallback_id
                    ep_no = str(int(release_episode)) if release_episode else ep_no
                    await rep.report(
                        f"Manual release metadata recovered using cleaned title '{fallback_title}' "
                        f"(AniList ID {ani_id}, episode {ep_no or 'unknown'}).",
                        "success",
                    )

        # Cache state per anime episode, not per series. A series can have
        # many episodes; using ani_id alone incorrectly blocks later episodes.
        episode_key = f"{ani_id}:{ep_no or 'unknown'}"
        encoding_enabled = await db.get_encoding()
        if not force and episode_key in ani_cache['completed']:
            return
        if not force and episode_key in ani_cache['ongoing']:
            return
        ani_cache['ongoing'].add(episode_key)

        # Resolve the real destination before duplicate checks. Scheduled
        # automatic releases must use the anime's mapped channel; explicit
        # /search or /addtask destinations must be respected.
        if destination_channel is not None:
            channel_to_use = int(destination_channel)
        else:
            channel_to_use = await get_or_create_anime_channel(name, aniInfo)

        channel_info = await validate_channel_id(channel_to_use)
        if not channel_info:
            await rep.report(
                f"Anime destination {channel_to_use} is unavailable; falling back to Main Channel.",
                "error"
            )
            channel_to_use = int(Var.MAIN_CHANNEL)
        else:
            channel_to_use = int(channel_info.id)

        existing_target_post = (
            await db.getAnimeMainPost(ani_id, ep_no)
            if channel_to_use == int(Var.MAIN_CHANNEL)
            else await db.getAnimeDestinationPost(ani_id, ep_no, channel_to_use)
        )
        if existing_target_post and not (force and manual_search):
            await db.markAnimeResumeComplete(ani_id, ep_no)
            ani_cache['completed'].add(episode_key)
            ani_cache['ongoing'].discard(episode_key)
            return "already_published"

        # A deliberate admin /search force-run may republish the episode even
        # when a post already exists in this destination. Continue into the
        # quality checkpoint below: verified FILE_STORE qualities are reused,
        # missing qualities are encoded/uploaded, and a fresh episode card is
        # published. Normal RSS runs still stop at the duplicate guard.

        # Keep the torrent source in MongoDB so a restart can rediscover this
        # episode even after it falls out of the RSS feed window.
        await db.saveAnimeResume(ani_id, ep_no, name, torrent)

        if force or not existing_target_post:

            if "[Batch]" in name:
                await rep.report(f"Torrent Skipped!\n{name}", "warning")
                return
            
            await rep.report(f"New Anime Torrent Found!\n{name}", "info")
            cleaned_name = clean_anime_title(name)
            # channel_to_use was resolved and validated before duplicate checks.
            channel_valid = bool(await validate_channel_id(channel_to_use))
            if not channel_valid:
                channel_to_use = int(Var.MAIN_CHANNEL)
            
            post_msg = None
            photo_path = None
            all_banners = await db.list_anime_banners()
            banner_url = None
            
            for banner_key, url in all_banners:
                if banner_key.lower() in name.lower():
                    banner_url = url
                    break
            
            if banner_url:
                photo_url = banner_url
            elif hasattr(Var, 'ANIME') and Var.ANIME in name:
                photo_url = Var.CUSTOM_BANNER
            else:
                photo_url = aniInfo.adata.get("poster_url", "https://i.ibb.co/NdG0PXdx/not-found.png")
            
            caption = await aniInfo.get_caption()
            try:
                fontchanger_status = await db.get_fontchanger()
                if fontchanger_status == "on":
                    caption = obfuscate_text_for_copyright(caption)
            except Exception as e:
                await rep.report(f"Error applying font changer: {e}", "warning")
            
            try:
                poster_path = f"thumbs/anime_soul_{aniInfo.adata.get('id') or hashlib.md5(cleaned_name.encode()).hexdigest()}.jpg"
                photo_path = await build_anime_soul_poster(aniInfo, cleaned_name, poster_path)
            except Exception as poster_error:
                await rep.report(f"ANIME SOUL poster builder failed; using original artwork: {poster_error}", "warning")
                photo_path = None
            post_msg = None
            stat_msg = await bot.send_message(chat_id=Var.LOG_CHANNEL, text=f"<b>Processing:</b> {name}\nDownloading...")
            
            dl_path = await download_torrent(torrent, name)
            if not dl_path or not ospath.exists(dl_path):
                await rep.report(f"File Download Incomplete for {name}, Try Again", "error")
                await stat_msg.delete()
                return
            
            post_id = int(datetime.datetime.now().timestamp() * 1000000)
            ffEvent = Event()
            ff_queued[post_id] = ffEvent
            
            if ffLock.locked():
                await editMessage(stat_msg, f"<blockquote>â£ <b>Anime Name :</b> <b><i>{name}</i></b></blockquote>\n\n<pre><i>Queued to Encode...</i></pre>")
                await rep.report("Added Task to Queue...", "info")
            
            await ffQueue.put(post_id)
            await ffEvent.wait()
            await ffLock.acquire()
            try:
                btns = []
                uploaded_qualities = []
                required_qualities = list(qualities_override) if qualities_override else (list(Var.QUALS) if encoding_enabled else ["HDRi"])
                saved_file_ids = await db.getAnimeFileIds(ani_id, ep_no)

                async def add_quality_button(qual, msg_id):
                    link = f"https://telegram.me/{Var.FILE_SHARE_BOT_USERNAME}?start={{}}".format(
                        await encode('get-' + str(int(msg_id) * abs(Var.FILE_STORE)))
                    )
                    label = RAW_BTN if qual == "HDRi" else btn_formatter.get(qual, qual + "p")
                    button = InlineKeyboardButton(label, url=link)
                    if btns and len(btns[-1]) == 1:
                        btns[-1].append(button)
                    else:
                        btns.append([button])

                for qual in required_qualities:
                    # Reuse a quality that was already uploaded before the last
                    # crash. Verify the message still exists in FILE_STORE.
                    filename = await aniInfo.get_upname(qual)
                    saved_msg_id = saved_file_ids.get(qual)

                    # Older successful uploads may exist in FILE_STORE without
                    # a database file_ids entry. Recover them by exact filename.
                    if not saved_msg_id:
                        recovered_id = storage_name_to_id.get(_storage_name_key(filename))
                        if recovered_id:
                            try:
                                recovered_msg = await bot.get_messages(
                                    Var.FILE_STORE, message_ids=int(recovered_id)
                                )
                                if recovered_msg and not getattr(recovered_msg, "empty", False):
                                    saved_msg_id = int(recovered_id)
                                    saved_file_ids[qual] = saved_msg_id
                                    await db.saveAnimeFileId(ani_id, ep_no, qual, saved_msg_id)
                                    await db.saveAnime(ani_id, ep_no, qual, None)
                                    await rep.report(
                                        f"Recovered existing {qual} file from storage for {name}; no re-encode needed.",
                                        "info",
                                        log=False,
                                    )
                            except Exception as recover_error:
                                await rep.report(
                                    f"Could not verify recovered {qual} storage message {recovered_id}: {recover_error}",
                                    "warning",
                                    log=False,
                                )

                    if saved_msg_id:
                        try:
                            stored_msg = await bot.get_messages(
                                Var.FILE_STORE, message_ids=int(saved_msg_id)
                            )
                            if stored_msg and not getattr(stored_msg, "empty", False):
                                await add_quality_button(qual, saved_msg_id)
                                uploaded_qualities.append(qual)
                                await rep.report(
                                    f"Resume: reusing existing {qual} upload for {name}; skipping encode.",
                                    "info"
                                )
                                continue
                        except Exception as verify_error:
                            await rep.report(
                                f"Saved {qual} message {saved_msg_id} is unavailable; re-uploading this quality: {verify_error}",
                                "warning"
                            )

                    anime_format = aniInfo.adata.get("format", "").lower()
                    is_movie = anime_format == "movie"
                    await editMessage(
                        stat_msg,
                        f"<blockquote>‣ <b>Anime Name :</b> <b><i>{name}</i></b></blockquote>\n\n"
                        f"<pre><i>Encoding {qual}...</i></pre>"
                    )
                    await rep.report(f"Starting Encode for {qual}...", "info")

                    out_path = await FFEncoder(
                        stat_msg, dl_path, filename, qual, is_movie=is_movie
                    ).start_encode()
                    if not out_path or not ospath.exists(out_path):
                        raise RuntimeError(
                            f"{qual} encoding failed for {name}; earlier uploaded qualities are saved and will be reused on retry."
                        )

                    await editMessage(
                        stat_msg,
                        f"<blockquote>‣ <b>Anime Name :</b> <b><i>{filename}</i></b></blockquote>\n\n"
                        f"<pre><i>Uploading {qual}...</i></pre>"
                    )
                    msg = await TgUploader(stat_msg).upload(out_path, qual)
                    if not msg or not getattr(msg, "id", None):
                        raise RuntimeError(f"Telegram did not confirm {qual} upload for {name}.")

                    # Persist immediately after Telegram confirms the upload.
                    await db.saveAnimeFileId(ani_id, ep_no, qual, msg.id)
                    await db.saveAnime(ani_id, ep_no, qual, None)
                    saved_file_ids[qual] = msg.id
                    await add_quality_button(qual, msg.id)
                    uploaded_qualities.append(qual)
                    await rep.report(f"Successfully uploaded and checkpointed {qual} for {name}.", "info")
                    bot_loop.create_task(extra_utils(msg.id, out_path))

            finally:
                ffLock.release()
            
            await stat_msg.delete()
            if btns:
                markup = InlineKeyboardMarkup(btns)
                if int(channel_to_use) == int(Var.MAIN_CHANNEL):
                    caption = await build_main_channel_feed_caption(
                        aniInfo, name, ep_no, {quality: True for quality in uploaded_qualities}
                    )
                # Telegram may temporarily rate-limit the destination post.
                # Retry the publish step without re-uploading the already stored files.
                last_publish_error = None
                for publish_attempt in range(5):
                    try:
                        target_channel = int(channel_to_use)
                        if photo_path and ospath.exists(photo_path):
                            with open(photo_path, 'rb') as photo_file:
                                post_msg = await bot.send_photo(
                                    target_channel, photo=photo_file,
                                    caption=caption, reply_markup=markup
                                )
                        else:
                            post_msg = await bot.send_photo(
                                target_channel, photo=photo_url,
                                caption=caption, reply_markup=markup
                            )
                        last_publish_error = None
                        break
                    except FloodWait as flood:
                        wait_seconds = max(1, int(flood.value) + 1)
                        await rep.report(
                            f"Main Channel FLOOD_WAIT: retrying publish in {wait_seconds}s "
                            f"(attempt {publish_attempt + 1}/5).", "warning"
                        )
                        await asyncio.sleep(wait_seconds)
                        last_publish_error = flood
                    except Exception as publish_error:
                        last_publish_error = publish_error
                        break

                if last_publish_error is not None or post_msg is None:
                    raise RuntimeError(
                        f"Failed to publish episode to destination channel: {last_publish_error}"
                    )

                # Only mark the canonical Main Channel post when that was the destination.
                target_channel = int(channel_to_use)
                if int(target_channel) == int(Var.MAIN_CHANNEL):
                    await db.saveAnimeMainPost(ani_id, ep_no, post_msg.id)
                else:
                    await db.saveAnimeDestinationPost(ani_id, ep_no, target_channel, post_msg.id)
                    # The dedicated channel gets the full episode post and
                    # quality buttons. Main Channel gets exactly one join-request
                    # announcement after every requested quality has uploaded.
                    # Every dedicated-channel episode also gets a clean
                    # English-title request card in Main Channel, including
                    # manual /search uploads. Keep the download action pointed
                    # at the mapped anime channel.
                    main_caption = await build_main_channel_announcement_caption(
                        aniInfo, name, ep_no,
                        {quality: True for quality in uploaded_qualities}
                    )
                    join_markup = await build_anime_watch_markup(target_channel)
                    main_join_post = await bot.send_photo(
                        Var.MAIN_CHANNEL,
                        photo=(post_msg.photo.file_id if post_msg.photo else photo_url),
                        caption=main_caption,
                        reply_markup=join_markup
                    )
                    if not main_join_post:
                        raise RuntimeError("Dedicated upload completed but Main Channel join-request post was not confirmed.")
                for uploaded_qual in uploaded_qualities:
                    await db.saveAnime(ani_id, ep_no, uploaded_qual, post_msg.id)

                # Post sticker only after Telegram confirms the episode announcement.
                # Dedicated automatic routing posts to the anime channel and main channel.
                sticker_targets = []
                if destination_channel is not None:
                    sticker_targets = [] if manual_search else [int(destination_channel)]
                elif channel_to_use != int(Var.MAIN_CHANNEL):
                    sticker_targets = [int(channel_to_use)]
                else:
                    sticker_targets = [int(Var.MAIN_CHANNEL)]

                for sticker_target in dict.fromkeys(sticker_targets):
                    await asleep(max(0, getattr(Var, "STICKER_INTERVAL", 1)))
                    await send_priority_sticker_with_retry(
                        sticker_target, getattr(Var, "STICKER_ID", None)
                    )

                await db.markAnimeResumeComplete(ani_id, ep_no)
                # Manual /search uploads send their sticker from the selection
                # workflow, using the exact chosen destination. This prevents
                # the generic uploader path from placing it in Main Channel.
                # Mark complete only after the selected/mapped destination post exists.
                ani_cache['completed'].add(episode_key)
                ani_cache['ongoing'].discard(episode_key)
            else:
                await rep.report(f"No qualities uploaded for {name}; no Main Channel post sent", "warning")
                raise RuntimeError(f"No qualities uploaded for {name}; episode remains retryable")

            if encoding_enabled:
                await aioremove(dl_path)
        else:
            # Existing Main Channel post is already recorded.
            await db.markAnimeResumeComplete(ani_id, ep_no)
            ani_cache['completed'].add(episode_key)
    except asyncio.CancelledError:
        if 'episode_key' in locals():
            ani_cache['ongoing'].discard(episode_key)
        try:
            await rep.report(f"Manual task cancelled: {name}", "warning")
        except Exception:
            pass
        raise
    except Exception as error:
        if 'episode_key' in locals():
            ani_cache['ongoing'].discard(episode_key)
        await rep.report(format_exc(), "error")
        # Propagate the failure to fetch_animes so it does not mark this
        # episode as handled and advance to the next RSS item.
        raise

async def extra_utils(msg_id, out_path):
    try:
        msg = await bot.get_messages(Var.FILE_STORE, message_ids=msg_id)

        if hasattr(Var, 'BACKUP_FILE_STORE') and Var.BACKUP_FILE_STORE != 0:
            for chat_id in str(Var.BACKUP_FILE_STORE).split():
                try:
                    await msg.copy(int(chat_id))
                except Exception as e:
                    # BACKUP_FILE_STORE is an optional mirror, not the primary
                    # FILE_STORE upload. An invalid/unreachable mirror must
                    # never make a successfully uploaded episode look failed.
                    error_text = str(e)
                    if "CHANNEL_INVALID" in error_text or "PEER_ID_INVALID" in error_text:
                        LOGS.warning(
                            "Optional BACKUP_FILE_STORE %s is not a valid Telegram peer "
                            "for this bot session; primary FILE_STORE upload is unaffected.",
                            chat_id,
                        )
                    else:
                        await rep.report(
                            f"Optional backup to {chat_id} failed; primary FILE_STORE "
                            f"upload is unaffected: {error_text}",
                            "warning",
                        )
    except Exception as e:
        await rep.report(f"Error in extra_utils: {e}", "error")

def safe_dirname(name):
    return re.sub(r'[\\/*?:"<>|\'\n\r\t]', '_', name)

async def download_torrent(torrent_url, name=""):
    try:
        unique_dir = generate_unique_dir(name, torrent_url)
        
        if os.path.exists(unique_dir):
            shutil.rmtree(unique_dir)
        os.makedirs(unique_dir, exist_ok=True)
        
        downloader = TorDownloader(unique_dir)
        dl_path = await downloader.download(torrent_url)
        
        if not dl_path or not os.path.exists(dl_path):
            await rep.report(f"Failed to download torrent: {torrent_url}", "error")
            return None
        
        print(f"Download directory contents: {os.listdir(unique_dir)}")
        print(f"Successfully downloaded to: {dl_path}")
        return dl_path
    except Exception as e:
        await rep.report(f"Download error: {str(e)}", "error")
        return None

async def upload_file(file_path, quality):
    try:
        uploader = TgUploader() 
        msg = await uploader.upload(file_path, quality)
        return msg
    except Exception as e:
        await rep.report(f"Upload error: {str(e)}", "error")
        return None
async def process_low_end(name, torrent_url, force=False):
    try:
        aniInfo = TextEditor(name)
        await aniInfo.load_info()
        ani_id, ep_no = aniInfo.adata.get('id'), aniInfo.pdata.get("episode_number")
        if isinstance(ep_no, list):
            ep_no = ep_no[0] if ep_no else None
        ep_no = str(ep_no) if ep_no else None

        encoding_enabled = await db.get_encoding()
        episode_key = f"{ani_id}:{ep_no or 'unknown'}"
        if not force and episode_key in ani_cache['completed']:
            return
        if not force and episode_key in ani_cache['ongoing']:
            return
        ani_cache['ongoing'].add(episode_key)

        existing_main_post = await db.getAnimeMainPost(ani_id, ep_no)
        if existing_main_post:
            await db.markAnimeResumeComplete(ani_id, ep_no)
            ani_cache['completed'].add(episode_key)
            ani_cache['ongoing'].discard(episode_key)
            return

        await db.saveAnimeResume(ani_id, ep_no, name, torrent_url)

        if force or (not (ani_data := await db.getAnime(ani_id)) \
            or (ani_data and not (qual_data := ani_data.get(ep_no))) \
            or (ani_data and qual_data and not all(qual for qual in qual_data.values()))):

            if "[Batch]" in name:
                await rep.report(f"Torrent Skipped!\n\n{name}", "warning")
                return

            if "(Batch)" in name:
                await rep.report(f"Torrent Skipped!\n\n{name}", "warning")
                return

            if hasattr(torrent_url, 'size') and torrent_url.size:
                if is_torrent_oversized(str(torrent_url.size), max_size_gb=4.5):
                    await rep.report(f"Torrent Skipped! - Size exceeds 4.5GB limit\n\n{name}", "warning")
                    return

            await rep.report(f"New Anime Torrent Found!\n\n{name}", "info")
            cleaned_name = clean_anime_title(name)
            channel_to_use = target_channel if destination_channel is not None else await get_or_create_anime_channel(name, aniInfo)

            channel_valid = False
            for attempt in range(3):
                if await validate_channel_id(channel_to_use):
                    channel_valid = True
                    break
                await asyncio.sleep(2)

            if not channel_valid:
                await rep.report(f"Final channel {channel_to_use} is invalid after retries, using main channel", "error")
                channel_to_use = Var.MAIN_CHANNEL

            all_banners = await db.list_anime_banners()
            banner_url = None
            for banner_key, url in all_banners:
                if banner_key.lower() in name.lower():
                    banner_url = url
                    break

            if banner_url:
                photo_url = banner_url
            elif hasattr(Var, 'ANIME') and Var.ANIME in name:
                photo_url = Var.CUSTOM_BANNER
            else:
                photo_url = aniInfo.adata.get("poster_url", "https://i.ibb.co/NdG0PXdx/not-found.png")

            caption = await aniInfo.get_caption()
            try:
                fontchanger_status = await db.get_fontchanger()
                if fontchanger_status == "on":
                    caption = obfuscate_text_for_copyright(caption)
            except Exception as e:
                await rep.report(f"Error applying font changer: {e}", "warning")

            post_msg = None
            main_post = backup_post = None
            stat_msg = await bot.send_message(chat_id=Var.LOG_CHANNEL, text=f"<b>Processing:</b> {name}\nDownloading...")

            file_store_links = {}
            saved_file_ids = await db.getAnimeFileIds(ani_id, ep_no)
            buttons = []
            btns = []
            post_id = None
            for qual in ["480", "720", "1080"]:
                saved_msg_id = saved_file_ids.get(qual)
                if saved_msg_id:
                    try:
                        stored_msg = await bot.get_messages(
                            Var.FILE_STORE, message_ids=int(saved_msg_id)
                        )
                        if stored_msg and not getattr(stored_msg, "empty", False):
                            file_store_links[qual] = int(saved_msg_id)
                            await rep.report(
                                f"Resume: reusing existing {qual} upload for {name}; skipping encode.",
                                "info"
                            )
                            continue
                    except Exception as verify_error:
                        await rep.report(
                            f"Saved {qual} upload is unavailable; retrying this quality: {verify_error}",
                            "warning"
                        )

                rss_link = Var.RSS_LOW_END.get(qual)
                if not rss_link:
                    continue
                feed = await getfeed(rss_link)
                if not feed or not feed.get("link"):
                    continue

                await editMessage(stat_msg, f"<blockquote>â£ <b>Anime Name :</b> <b><i>{name}</i></b></blockquote>\n\n<pre><i>Downloading...</i></pre>")
                dl_path = await download_torrent(feed["link"])
                if not dl_path:
                    await editMessage(stat_msg, f"<blockquote>â£ <b>Anime Name :</b> <b><i>{name}</i></b></blockquote>\n\n<pre><i>Failed to download {qual}p</i></pre>")
                    continue

                if Var.LOW_END_RENAME:
                        editor = TextEditor(name)
                        filename = await aniInfo.get_upname(qual)
                        anime_format = aniInfo.adata.get("format", "").lower()
                        is_movie = anime_format == "movie"
                        await editMessage(stat_msg, f"<blockquote>â£ <b>Anime Name:</b> <b><i>{filename}</i></b></blockquote>\n\n<pre><i>Ready to Encode...</i></pre>")
                        await asleep(1.5)
                        await rep.report("Starting Encode...", "info")
                        try:
                            out_path = await FFEncoder(stat_msg, dl_path, filename, qual, is_movie=is_movie).start_encode()
                        except Exception as e:
                            await rep.report(f"Error: {e}, Cancelled, Retry Again !", "error")
                            await stat_msg.delete()
                            return
                        await rep.report("Successfully Compressed Now Going To Upload...", "info")
                        await editMessage(stat_msg, f"<blockquote>â£ <b>Anime Name:</b> <b><i>{filename}</i></b></blockquote>\n\n<pre><i>Ready to Upload...</i></pre>")
                        await asleep(1.5)
                        try:
                            msg = await TgUploader(stat_msg).upload(out_path, qual)
                        except Exception as e:
                            await rep.report(f"Error: {e}, Cancelled, Retry Again !", "error")
                            await stat_msg.delete()
                            return
                        await rep.report("Successfully Uploaded File into Channel...", "info")
                        msg_id = msg.id
                        file_store_links[qual] = msg_id
                        await db.saveAnimeFileId(ani_id, ep_no, qual, msg_id)
                        await db.saveAnime(ani_id, ep_no, qual, None)
                        saved_file_ids[qual] = msg_id
                        link = f"https://telegram.me/{Var.FILE_SHARE_BOT_USERNAME}?start={{}}".format(await encode('get-'+str(msg_id * abs(Var.FILE_STORE))))
                        if len(btns) != 0 and len(btns[-1]) == 1:
                            btns[-1].insert(1, InlineKeyboardButton(f"{btn_formatter[qual]}", url=link))
                        else:
                            btns.append([InlineKeyboardButton(f"{btn_formatter[qual]}", url=link)])
                        await db.saveAnime(ani_id, ep_no, qual, None)
                        bot_loop.create_task(extra_utils(msg_id, out_path))

                        gdrive_status = await db.get_gdrive_upload()
                        if gdrive_status == "on":
                            possible_names = await get_all_possible_anime_names(cleaned_name)
                            gdrive_link = None
                            for check_name in possible_names:
                                gdrive_link = await db.get_gdrive_mapping(check_name, qual)
                                if gdrive_link:
                                    try:
                                        from bot.core.gdrive import GdriveUploader
                                        await rep.report(f"Uploading to GDrive for {check_name} - {qual}p", "info")
                                        gdrive_uploader = GdriveUploader()
                                        await gdrive_uploader.upload_file(out_path, gdrive_link)
                                        await rep.report(f"Uploaded to GDrive for {check_name} - {qual}p", "info")
                                    except Exception as e:
                                        await rep.report(f"GDrive upload failed for {check_name} - {qual}p: {e}", "error")
                                    break
                else:
                    await editMessage(stat_msg, f"<blockquote>â£ <b>Anime Name :</b> <b><i>{name}</i></b></blockquote>\n\n<pre><i>Failed to upload {qual}p</i></pre>")

            quality_order = ["480", "720", "1080", "HDRi"]
            all_buttons = []

            for qual in quality_order:
                msg_id = file_store_links.get(qual)
                if not msg_id:
                    continue

                encoded = await encode(
                    "get-" + str(msg_id * abs(Var.FILE_STORE))
                )
                all_buttons.append(
                    InlineKeyboardButton(
                        text=btn_formatter[qual],
                        url=f"https://t.me/{Var.FILE_SHARE_BOT_USERNAME}?start={encoded}"
                    )
                )

            grouped_buttons = [
                all_buttons[i:i + 2]
                for i in range(0, len(all_buttons), 2)
            ]

            final_caption = await aniInfo.get_caption()
            try:
                fontchanger_status = await db.get_fontchanger()
                if fontchanger_status == "on":
                    final_caption = obfuscate_text_for_copyright(final_caption)
            except Exception as e:
                await rep.report(
                    f"Error applying font changer: {e}",
                    "warning"
                )

            final_markup = (
                InlineKeyboardMarkup(grouped_buttons)
                if grouped_buttons else None
            )

            required_low_end = ["480", "720", "1080", "HDRi"]
            missing_low_end = [q for q in required_low_end if q not in file_store_links]
            if missing_low_end:
                raise RuntimeError(
                    f"Low-end episode {name} is not ready to publish; missing qualities: {', '.join(missing_low_end)}"
                )

            final_post = await bot.send_photo(
                Var.MAIN_CHANNEL, photo=photo_url,
                caption=final_caption, reply_markup=final_markup
            )
            if not final_post or not getattr(final_post, "id", None):
                raise RuntimeError(f"Main Channel did not confirm post for {name}.")

            await db.saveAnimeMainPost(ani_id, ep_no, final_post.id)
            for uploaded_qual in file_store_links:
                await db.saveAnime(ani_id, ep_no, uploaded_qual, final_post.id)
            await db.markAnimeResumeComplete(ani_id, ep_no)
            if ani_id and ep_no:
                await db.mark_episode_completed(ani_id, ep_no)


            if stat_msg:
                await stat_msg.delete()
            ani_cache['completed'].add(episode_key)
            ani_cache['ongoing'].discard(episode_key)

    except Exception as e:
        if 'episode_key' in locals():
            ani_cache['ongoing'].discard(episode_key)
        await rep.report(f"Anime upload failed for {name}: {str(e)}", "error")
        return None

async def fetch_animes():
    await rep.report("Fetching Anime Started !!!", "info")
    seen_rss_links = {}
    while True:
        await asleep(15)
        mode, upload_mode = await asyncio.gather(db.get_mode(), db.get_upload_mode())
        if ani_cache.get('global_pause') and not ani_cache.get('manual_task'):
            continue
        if mode != "anime" or not ani_cache['fetch_animes']:
            continue
        try:
            # Scan every configured quality feed in both upload modes.
            # The main RSS list may contain only 1080p; omitting the 480p/720p
            # feeds caused scheduled releases and Sub/Dual variants to be missed.
            configured_feeds = list(Var.RSS_ITEMS_ANIME or [])
            quality_feeds = [
                Var.RSS_LOW_END.get(q)
                for q in ("480", "720", "1080")
                if Var.RSS_LOW_END.get(q)
            ]
            rss_urls = list(dict.fromkeys(
                url for url in configured_feeds + quality_feeds if url
            ))

            # Recover unfinished episodes from MongoDB before scanning fresh RSS.
            # This works even if the source entry has fallen out of the RSS window.
            recovered_links = set()
            resume_failed = False
            try:
                resume_tasks = await db.getAnimeResumeTasks()
                for resume_task in resume_tasks:
                    resume_name = resume_task.get("name")
                    resume_link = resume_task.get("torrent_url")
                    if not resume_name or not resume_link:
                        continue
                    recovered_links.add(resume_link)
                    await rep.report(
                        f"Resuming unfinished episode from saved checkpoint: {resume_name}",
                        "info"
                    )
                    # Do not advance to another episode until this saved episode
                    # completes. get_animes re-raises failures after preserving
                    # successful per-quality checkpoints.
                    resume_result = await get_animes(resume_name, resume_link)
                    if resume_result not in ("uploaded", "already_published", "completed"):
                        resume_failed = True
                        await rep.report(
                            f"Saved episode is still unfinished and will retry automatically: {resume_name}",
                            "warning"
                        )
            except Exception as resume_error:
                resume_failed = True
                await rep.report(
                    f"Episode resume failed; it remains pending for the next automatic scan: {resume_error}",
                    "error"
                )

            # A failed old item must remain pending, but must not block unrelated
            # releases from being checked and uploaded in this scan.

            feeds_by_url = await asyncio.gather(*(getfeeds(url) for url in rss_urls))
            pending = []
            for rss_url, entries in zip(rss_urls, feeds_by_url):
                if not entries:
                    continue
                seen = seen_rss_links.setdefault(rss_url, set())
                # Process oldest unseen entry first so a burst of releases is not skipped.
                for entry in entries:
                    link = getattr(entry, "link", None)
                    title = getattr(entry, "title", None)
                    if not link or not title or link in seen or link in recovered_links:
                        continue
                    pending.append((title, link, rss_url))
                # Bound memory while retaining a recent de-duplication window.
                if len(seen) > 500:
                    seen_rss_links[rss_url] = set(list(seen)[-250:])

            # One episode at a time: finish/retry the current item before advancing.
            for title, link, source_feed in pending:
                try:
                    result = await get_animes(title, link)
                    if result in ("uploaded", "already_published", "completed"):
                        seen_rss_links.setdefault(source_feed, set()).add(link)
                    else:
                        await rep.report(
                            f"Upload did not confirm completion; keeping release pending for automatic retry: {title}",
                            "warning"
                        )
                        continue
                except asyncio.CancelledError:
                    raise
                except Exception:
                    await rep.report(
                        f"Episode processing failed; keeping it pending for the next automatic scan: {title}\\n{format_exc()}",
                        "error"
                    )
                    continue
        except Exception as e:
            await rep.report(f"Anime fetch error: {str(e)}", "error")

async def get_or_create_anime_channel(name: str, aniInfo):
    try:
        base_anime_name = extract_base_anime_name(name)
        normalized_name = normalize_anime_name_for_search(name)
        
        await rep.report(f"Searching for existing channel for: {base_anime_name}", "info")
        await asleep(1.5)
        custom_channel = await db.get_anime_channel(normalized_name)
        if custom_channel:
            await rep.report(f"Found custom channel mapping: {custom_channel}", "info")
            return custom_channel

        raw_entry = await db.get_raw_anime_channel(normalized_name)
        if raw_entry is not None and 'channel_id' not in raw_entry:
            await rep.report(f"Found banner-only mapping for {normalized_name} (no channel_id)", "info")
            channel_creation = await db.get_channel_creation()
            if channel_creation and Var.USER_SESSION:
                await rep.report("Banner-only mapping found â creating channel because channel creation is enabled", "info")
                new_channel = await create_anime_channel(name, aniInfo)
                if new_channel:
                    await db.add_anime_channel_mapping(normalized_name, new_channel)
                    await rep.report(f"Created channel for banner-only mapping and updated DB: {new_channel}", "info")
                    return new_channel
                else:
                    await rep.report("Failed to create channel for banner-only mapping, falling back to main channel", "error")
                    return Var.MAIN_CHANNEL
            else:
                await rep.report("Banner-only mapping present but channel creation is disabled or no user session; using main channel", "info")
                return Var.MAIN_CHANNEL

        existing_channel = await find_existing_anime_channel(name)
        if existing_channel:
            await rep.report(f"Found existing channel for {base_anime_name}: {existing_channel}", "info")
            await db.add_anime_channel_mapping(normalized_name, existing_channel)
            return existing_channel
        
        channel_creation = await db.get_channel_creation()
        if not channel_creation or not Var.USER_SESSION:
            await rep.report("Channel creation disabled or no user session, using main channel", "info")
            return Var.MAIN_CHANNEL

        await rep.report(f"Creating new channel for: {base_anime_name}", "info")
        new_channel = await create_anime_channel(name, aniInfo)
        
        if new_channel:
            await db.add_anime_channel_mapping(normalized_name, new_channel)
            await rep.report(f"Successfully created and saved channel mapping for {base_anime_name}", "info")
            return new_channel
        else:
            await rep.report("Failed to create channel, using main channel", "error")
            return Var.MAIN_CHANNEL
            
    except Exception as e:
        await rep.report(f"Error in get_or_create_anime_channel: {e}", "error")
        return Var.MAIN_CHANNEL

async def create_anime_channel(name, aniInfo):
    try:
        if not Var.USER_SESSION:
            await rep.report("User session not available for channel creation", "error")
            return None

        from pyrogram import Client
        user_client = Client("user_session", session_string=Var.USER_SESSION, 
                           api_id=Var.API_ID, api_hash=Var.API_HASH)

        await user_client.start()

        anime_format = (aniInfo.adata.get("format", "") or "").lower()
        is_movie = anime_format == "movie" or (
            hasattr(aniInfo, "is_movie_title") and aniInfo.is_movie_title(name)
        )

        titles = aniInfo.adata.get("title", {})
        channel_name = titles.get("english") or titles.get("romaji") or clean_anime_title(name)
        title = channel_name
        status = aniInfo.adata.get("status", "Unknown").capitalize()
        genres = aniInfo.adata.get("genres", [])[:3]
        genres_formatted = ", ".join(genres) if genres else "Unknown"

        if is_movie:
            description = (
                f"â¢ Movie: {title}\n"
                f"â¢ Status: {status}\n"
                f"â¢ Genres: {genres_formatted}\n\n"
                f"Powered by @{Var.BOT_USERNAME}"
            )
        else:
            description = (
                f"â¢ Anime: {title}\n"
                f"â¢ Status: {status}\n"
                f"â¢ Genres: {genres_formatted}\n\n"
                f"Powered by @{Var.BOT_USERNAME}"
            )

        created = await user_client.create_channel(channel_name, description)
        channel_id = created.id

        poster_url = (
            aniInfo.adata.get("coverImage", {}).get("large")
            or aniInfo.adata.get("coverImage", {}).get("medium")
            or aniInfo.adata.get("coverImage", {}).get("small")
        )
        if poster_url:
            filename = f"/tmp/{channel_id}_logo.jpg"
            filename = download_image(poster_url, filename)
            if filename:
                try:
                    await user_client.set_chat_photo(channel_id, photo=filename)
                    print(f"Set channel photo for {channel_id} successfully!")
                    remove(filename)
                except Exception as e:
                    print(f"Failed to set channel photo: {e}")
                    await rep.report(f"Failed to set channel photo: {e}", "warning")
            else:
                print("Image file was not downloaded or does not exist.")
                await rep.report(f"Image file was not downloaded or does not exist.", "warning")
        else:
            print("No poster URL found in AniList data.")
            await rep.report(f"No poster URL found in AniList data.", "warning")

        try:
            from pyrogram.types import ChatPrivileges
            await user_client.promote_chat_member(
                channel_id,
                Var.CREATION_USERNAME,
                privileges=ChatPrivileges(
                    can_post_messages=True,
                    can_edit_messages=True,
                    can_delete_messages=True,
                    can_invite_users=True,
                    can_change_info=True,
                    can_pin_messages=True,
                    can_manage_chat=True,
                    can_manage_video_chats=False,
                    is_anonymous=False
                )
            )
            await rep.report(f"Successfully added and promoted bot in channel", "info")
        except Exception as e:
            await rep.report(f"Failed to add/promote bot in channel: {e}", "error")

        try:
            titles = aniInfo.adata.get("title", {})
            genres = ', '.join(aniInfo.adata.get("genres", [])[:3])
            anime_type = aniInfo.adata.get("format", "Unknown")
            avg_rating = aniInfo.adata.get("averageScore", "N/A")
            status = aniInfo.adata.get("status", "Unknown")
            start_date = aniInfo.adata.get("startDate", {})
            end_date = aniInfo.adata.get("endDate", {})
            runtime = aniInfo.adata.get("duration", "Unknown")
            episodes = aniInfo.adata.get("episodes", "Unknown")
            desc = aniInfo.adata.get("description", "No description available").replace("<br>", "").replace("<i>", "").replace("</i>", "").strip()
            desc = (desc[:200] + "...") if len(desc) > 200 else desc 
            site_url = aniInfo.adata.get("siteUrl", "https://anilist.co")
            media_id = aniInfo.adata.get("id")

            english = titles.get("english", "Unknown")
            romaji = titles.get("romaji", "Unknown")
            display_title = english if english != "Unknown" else romaji

            graphic_poster_url = f"https://img.anili.st/media/{media_id}"

            import aiohttp
            async with aiohttp.ClientSession() as session:
                async with session.head(graphic_poster_url) as resp:
                    if resp.status != 200:
                        graphic_poster_url = poster_url or "https://imgs.search.brave.com/33oSQBqhBoRB6akjKPud5oFd-PxnMFEm1AjnBTS2ZhE/rs:fit:860:0:0:0/g:ce/aHR0cHM6Ly9pbWcu/ZnJlZXBpay5jb20v/dmVjdG9yLXByZW1p/dW0vaWx1c3RyYWNp/b24tYW5pbWUtZXJy/b3ItNDA0LXBhZ2lu/YS1uby1lbmNvbnRy/YWRhXzE1MDk3Mi0y/NTY0LmpwZw"

            if is_movie:
                caption = f"""<b><blockquote>{display_title}</blockquote>

<blockquote>â£ Genres : {genres}
â£ Type : {anime_type}
â£ Average Rating : {avg_rating}
â£ Status : {status}
â£ Release Date : {start_date.get("year", '')}-{start_date.get("month", '')}-{start_date.get("day", '')}
â£ Duration : {runtime} minutes</blockquote>
<blockquote expandable>â£ Synopsis : <i>{desc}</i></blockquote expandable>
</b>"""
            else:
                caption = f"""<b><blockquote>{display_title}</blockquote>

<blockquote>â£ Genres : {genres}
â£ Type : {anime_type}
â£ Average Rating : {avg_rating}
â£ Status : {status}
â£ First aired : {start_date.get("year", '')}-{start_date.get("month", '')}-{start_date.get("day", '')}
â£ Last aired : {end_date.get("year", '')}-{end_date.get("month", '')}-{end_date.get("day", '')}
â£ Runtime : {runtime} minutes
â£ No of episodes : {episodes}</blockquote>
<blockquote expandable>â£ Synopsis : <i>{desc}</i></blockquote expandable>
</b>"""

            await user_client.send_photo(
                chat_id=channel_id,
                photo=graphic_poster_url,
                caption=caption
            )

            STICKER_ID = "CAACAgUAAxkBAAIERmhruO6M5RpLtZjb2yrvPJxTuw0IAAIzEwACTrLwVSdrhgIPuK1TNgQ"
            await user_client.send_sticker(channel_id, STICKER_ID)

            await rep.report("Intro poster, caption, and sticker sent to channel", "info")

        except Exception as e:
            await rep.report(f"Failed to send intro content: {e}", "warning")

        await db.add_anime_channel_mapping(channel_name, channel_id)

        await asleep(2)

        await user_client.stop()

        await rep.report(f"Successfully created channel: {channel_name} (ID: {channel_id})", "info")
        return channel_id

    except Exception as e:
        await rep.report(f"Failed to create anime channel: {e}", "error")
        return None


async def build_anime_soul_poster(anime_info, anime_name, output_path, episode_label=None, info_card=False):
    """Create the ANIME SOUL split-screen streaming thumbnail (16:9)."""
    import io
    import textwrap
    from PIL import Image, ImageDraw, ImageFont, ImageOps, ImageFilter, ImageEnhance

    data = anime_info.adata or {}
    titles = data.get("title") or {}
    title = titles.get("english") or titles.get("romaji") or anime_name

    def clean_value(value, default=""):
        if isinstance(value, list):
            value = value[0] if value else default
        return str(value or default).strip()

    season = clean_value(anime_info.pdata.get("anime_season"), "01")
    episode = clean_value(episode_label or anime_info.pdata.get("episode_number"), "01")
    if info_card:
        episode = "INFO"
    try:
        season = str(int(season))
    except Exception:
        pass
    try:
        episode = str(int(episode)).zfill(2)
    except Exception:
        pass

    cover_data = data.get("coverImage") or {}
    cover_url = cover_data.get("extraLarge") or cover_data.get("large") or data.get("poster_url")
    banner_url = data.get("bannerImage")
    # Prefer the portrait cover for the large poster panel; use banner if cover is unavailable.
    artwork_url = cover_url or banner_url
    if not artwork_url:
        await rep.report("ANIME SOUL split-screen thumbnail skipped: AniList has no artwork URL.", "warning")
        return None

    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(25.0, connect=10.0),
            follow_redirects=True,
        ) as client:
            response = await client.get(artwork_url)
            response.raise_for_status()
            art = Image.open(io.BytesIO(response.content)).convert("RGB")
    except Exception as exc:
        await rep.report(f"ANIME SOUL artwork download failed: {exc}", "warning")
        return None

    W, H = 1600, 900
    split_x = 690
    art = ImageEnhance.Color(art).enhance(1.08)
    art = ImageEnhance.Contrast(art).enhance(1.04)

    # Left: full-height poster artwork, cropped to fill without stretching.
    left_art = ImageOps.fit(
        art, (split_x, H), method=Image.Resampling.LANCZOS,
        centering=(0.5, 0.45),
    )

    # Right: same anime artwork, blurred and washed out under a translucent light panel.
    right_art = ImageOps.fit(
        art, (W - split_x, H), method=Image.Resampling.LANCZOS,
        centering=(0.5, 0.35),
    ).filter(ImageFilter.GaussianBlur(16))
    right_art = ImageEnhance.Brightness(right_art).enhance(1.8)
    right_art = ImageEnhance.Color(right_art).enhance(0.45)

    canvas = Image.new("RGB", (W, H), (245, 246, 250))
    canvas.paste(left_art, (0, 0))
    canvas.paste(right_art, (split_x, 0))
    overlay = Image.new("RGBA", (W - split_x, H), (250, 250, 253, 222))
    canvas.paste(overlay, (split_x, 0), overlay)
    draw = ImageDraw.Draw(canvas)

    regular_candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf",
    ]
    bold_candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf",
    ]
    def font(size, bold=False):
        for path in (bold_candidates if bold else regular_candidates):
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                continue
        return ImageFont.load_default()

    def fit_line(text, fnt, max_width):
        text = str(text)
        while text and draw.textbbox((0, 0), text, font=fnt)[2] > max_width:
            text = text[:-2].rstrip() + "…"
        return text

    def wrapped(text, fnt, max_width, max_lines):
        words = re.sub(r"\\s+", " ", str(text or "")).split()
        lines, current = [], ""
        for word in words:
            candidate = (current + " " + word).strip()
            if draw.textbbox((0, 0), candidate, font=fnt)[2] <= max_width:
                current = candidate
            else:
                if current:
                    lines.append(current)
                current = word
            if len(lines) >= max_lines:
                break
        if current and len(lines) < max_lines:
            lines.append(current)
        if len(lines) == max_lines and len(words) > sum(len(x.split()) for x in lines):
            lines[-1] = fit_line(lines[-1] + "…", fnt, max_width)
        return lines

    def wrap_complete(text, fnt, max_width):
        """Wrap every title word; never drop the tail of a long AniList title."""
        words = re.sub(r"\\s+", " ", str(text or "")).split()
        lines, current = [], ""
        for word in words:
            candidate = (current + " " + word).strip()
            if draw.textbbox((0, 0), candidate, font=fnt)[2] <= max_width:
                current = candidate
            else:
                if current:
                    lines.append(current)
                current = word
        if current:
            lines.append(current)
        return lines

    # Left poster branding and title overlay.
    left_overlay = Image.new("RGBA", (split_x, H), (0, 0, 0, 0))
    left_draw = ImageDraw.Draw(left_overlay)
    for y in range(560, H):
        alpha = int(205 * ((y - 560) / (H - 560)))
        left_draw.line((0, y, split_x, y), fill=(0, 0, 0, alpha))
    canvas.paste(left_overlay, (0, 0), left_overlay)
    draw = ImageDraw.Draw(canvas)

    draw.rounded_rectangle((34, 30, 330, 90), radius=15, fill=(8, 12, 22), outline=(255,255,255), width=2)
    draw.text((55, 45), "ANIME SOUL", font=font(29, True), fill=(255,255,255))
    draw.text((235, 51), "/ STREAM", font=font(16, True), fill=(235,55,70))
    # Show the complete AniList title across lines instead of truncating it.
    left_title_font = font(38, True)
    left_title_lines = wrap_complete(str(title), left_title_font, split_x - 84)
    if len(left_title_lines) == 3:
        left_title_font = font(32, True)
        left_title_lines = wrap_complete(str(title), left_title_font, split_x - 84)
    left_title_y = 720 if len(left_title_lines) <= 2 else 690
    for title_line in left_title_lines:
        draw.text((42, left_title_y), title_line, font=left_title_font,
                  fill=(255,255,255), stroke_width=2, stroke_fill=(0,0,0))
        left_title_y += left_title_font.size + 8
    left_badge = f"SEASON {season}   •   SERIES INFO" if info_card else f"SEASON {season}   •   EPISODE {episode}"
    draw.text((48, 850), left_badge, font=font(23, True), fill=(255,220,70))

    # Right-side streaming dashboard header and content geometry.
    rx = split_x + 58
    right_w = W - rx - 58
    draw.text((rx, 40), "ANIME SOUL", font=font(25, True), fill=(15,18,27))
    draw.text((rx+210, 45), "/ STREAM", font=font(18), fill=(210,35,55))
    nav = "HOME     ANIME     SCHEDULE     LIBRARY"
    nav_font = font(17, True)
    nav_width = draw.textbbox((0,0), nav, font=nav_font)[2]
    if nav_width < right_w:
        draw.text((W-58-nav_width, 48), nav, font=nav_font, fill=(35,38,48))

    # Wrap the complete AniList title instead of cutting it off with an ellipsis.
    title_font = font(50, True)
    title_lines = wrap_complete(str(title), title_font, right_w)
    if len(title_lines) == 3:
        title_font = font(42, True)
        title_lines = wrap_complete(str(title), title_font, right_w)
    title_y = 150
    for title_line in title_lines:
        draw.text((rx, title_y), title_line, font=title_font, fill=(8,10,18))
        title_y += title_font.size + 10

    rule_y = title_y + 8
    draw.rounded_rectangle((rx, rule_y, rx+right_w, rule_y+8), radius=4, fill=(25,92,190))
    pill_y = rule_y + 32
    draw.rounded_rectangle((rx, pill_y, rx+195, pill_y+56), radius=26, fill=(20,91,190))
    draw.text((rx+25, pill_y+13), f"SEASON {season}", font=font(23, True), fill=(255,255,255))
    draw.rounded_rectangle((rx+215, pill_y, rx+440, pill_y+56), radius=26, outline=(65,70,85), width=2, fill=(255,255,255))
    draw.text((rx+238, pill_y+13), f"EPISODE {episode}", font=font(23, True), fill=(18,20,28))
    draw.rounded_rectangle((rx+right_w-112, pill_y, rx+right_w, pill_y+56), radius=12, outline=(20,24,35), width=2)
    draw.text((rx+right_w-92, pill_y+13), "HD", font=font(25, True), fill=(18,20,28))

    # Place the AniList synopsis below the variable-height title block.
    synopsis = re.sub(r"<[^>]+>", " ", str(data.get("description") or "Discover the story in this anime."))
    synopsis = re.sub(r"\\s+", " ", synopsis).strip()
    syn_font = font(19)
    sy = pill_y + 82
    synopsis_lines = max(2, min(6, (735 - sy) // 29))
    for line in wrapped(synopsis, syn_font, right_w, synopsis_lines):
        draw.text((rx, sy), line, font=syn_font, fill=(35,38,48))
        sy += 29

    # Watch button.
    button_y = min(650, max(sy + 18, pill_y + 145))
    draw.rounded_rectangle((rx, button_y, rx+310, button_y+78), radius=38, fill=(12,14,20))
    draw.polygon([(rx+38,button_y+24),(rx+38,button_y+54),(rx+64,button_y+39)], fill=(255,255,255))
    draw.text((rx+83, button_y+22), "WATCH NOW", font=font(25, True), fill=(255,255,255))
    draw.ellipse((rx+340, button_y+2, rx+416, button_y+78), outline=(75,80,92), width=2)
    draw.text((rx+363, button_y+19), "☆", font=font(38), fill=(20,24,34))

    # Metadata row at the bottom.
    line_y = 770
    draw.line((rx, line_y, W-58, line_y), fill=(130,135,145), width=2)
    studio_nodes = (data.get("studios") or {}).get("nodes") or []
    studio = studio_nodes[0].get("name") if studio_nodes else "Not listed"
    year = (data.get("startDate") or {}).get("year") or data.get("seasonYear") or "—"
    genres = ", ".join((data.get("genres") or [])[:2]) or "Anime"
    status = str(data.get("status") or "—").replace("_", " ").title()
    metadata = [
        ("YEAR", str(year)),
        ("STUDIO", str(studio)),
        ("GENRES", genres),
        ("STATUS", status),
    ]
    col_w = right_w // 4
    for i, (label, value) in enumerate(metadata):
        x = rx + i * col_w
        draw.text((x, 795), label, font=font(14, True), fill=(100,105,115))
        draw.text((x, 823), fit_line(value, font(17, True), col_w-14), font=font(17, True), fill=(15,18,27))

    os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)
    canvas.save(output_path, "JPEG", quality=94, optimize=True, progressive=True)
    return output_path


async def get_animes(name, torrent, force=False):
    mode = await db.get_mode()
    if mode != "anime":
        await rep.report(f"Skipping {name} because mode is not anime (current mode: {mode})", "info")
        return

    try:
        cleaned_name = clean_anime_title(name)
        base_name = extract_base_anime_name(cleaned_name)
        normalized_name = normalize_anime_name_for_search(base_name)
        
        gdrive_status = await db.get_gdrive_upload()
        if gdrive_status == "on":
            print(f"Checking GDrive mapping for: {normalized_name}")
            await asleep(1.5)
            possible_names = await get_all_possible_anime_names(normalized_name)
            
            for check_name in possible_names:
                for quality in Var.QUALS:
                    gdrive_link = await db.get_gdrive_mapping(check_name, quality)
                    if gdrive_link:
                        await rep.report(f"Found GDrive mapping for {check_name} - {quality}p", "info")
                        await db.saveAnime(torrent, "1", quality, None, gdrive_link)
                        break
                    
        upload_mode = await db.get_upload_mode()
        print(f"get_animes: upload_mode={upload_mode}")
        if upload_mode == "low_end":
            print(f"get_animes: calling process_low_end for {name}")
            await process_low_end(name, torrent)
            return
    except Exception as e:
        await rep.report(f"Error checking upload mode: {str(e)}", "error")
        return

    if not await is_valid_torrent_url(torrent):
        await rep.report(f"Invalid or non-torrent URL for {name}: {torrent}", "error")
        return
    
    try:
        aniInfo = TextEditor(name)
        await aniInfo.load_info()
        ani_id, ep_no = aniInfo.adata.get('id'), aniInfo.pdata.get("episode_number")
        if isinstance(ep_no, list):
            ep_no = ep_no[0] if ep_no else None
        ep_no = str(ep_no) if ep_no else None

        # Cache state per anime episode, not per series. A series can have
        # many episodes; using ani_id alone incorrectly blocks later episodes.
        episode_key = f"{ani_id}:{ep_no or 'unknown'}"
        encoding_enabled = await db.get_encoding()
        if not force and episode_key in ani_cache['completed']:
            return
        if not force and episode_key in ani_cache['ongoing']:
            return
        ani_cache['ongoing'].add(episode_key)

        # If the Main Channel post already exists, never publish it twice.
        existing_main_post = await db.getAnimeMainPost(ani_id, ep_no)
        if existing_main_post:
            await db.markAnimeResumeComplete(ani_id, ep_no)
            ani_cache['completed'].add(episode_key)
            ani_cache['ongoing'].discard(episode_key)
            return

        # Keep the torrent source in MongoDB so a restart can rediscover this
        # episode even after it falls out of the RSS feed window.
        await db.saveAnimeResume(ani_id, ep_no, name, torrent)
        
        if force or not existing_main_post:
            
            if "[Batch]" in name:
                await rep.report(f"Torrent Skipped!\n{name}", "warning")
                return
            
            await rep.report(f"New Anime Torrent Found!\n{name}", "info")
            cleaned_name = clean_anime_title(name)
            channel_to_use = target_channel if destination_channel is not None else await get_or_create_anime_channel(name, aniInfo)
            
            channel_valid = False
            for attempt in range(3):
                if await validate_channel_id(channel_to_use):
                    channel_valid = True
                    break
                await asyncio.sleep(2)
            
            if not channel_valid:
                await rep.report(f"Final channel {channel_to_use} is invalid after retries, using main channel", "error")
                channel_to_use = Var.MAIN_CHANNEL
            
            post_msg = None
            photo_path = None
            all_banners = await db.list_anime_banners()
            banner_url = None
            
            for banner_key, url in all_banners:
                if banner_key.lower() in name.lower():
                    banner_url = url
                    break
            
            if banner_url:
                photo_url = banner_url
            elif hasattr(Var, 'ANIME') and Var.ANIME in name:
                photo_url = Var.CUSTOM_BANNER
            else:
                photo_url = aniInfo.adata.get("poster_url", "https://i.ibb.co/NdG0PXdx/not-found.png")
            
            caption = await aniInfo.get_caption()
            try:
                fontchanger_status = await db.get_fontchanger()
                if fontchanger_status == "on":
                    caption = obfuscate_text_for_copyright(caption)
            except Exception as e:
                await rep.report(f"Error applying font changer: {e}", "warning")
            
            try:
                poster_path = f"thumbs/anime_soul_{aniInfo.adata.get('id') or hashlib.md5(cleaned_name.encode()).hexdigest()}.jpg"
                photo_path = await build_anime_soul_poster(aniInfo, cleaned_name, poster_path)
            except Exception as poster_error:
                await rep.report(f"ANIME SOUL poster builder failed; using original artwork: {poster_error}", "warning")
                photo_path = None
            post_msg = None
            stat_msg = await bot.send_message(chat_id=Var.LOG_CHANNEL, text=f"<b>Processing:</b> {name}\nDownloading...")
            
            dl_path = await download_torrent(torrent, name)
            if not dl_path or not ospath.exists(dl_path):
                await rep.report(f"File Download Incomplete for {name}, Try Again", "error")
                await stat_msg.delete()
                return
            
            post_id = int(datetime.datetime.now().timestamp() * 1000000)
            ffEvent = Event()
            ff_queued[post_id] = ffEvent
            
            if ffLock.locked():
                await editMessage(stat_msg, f"<blockquote>â£ <b>Anime Name :</b> <b><i>{name}</i></b></blockquote>\n\n<pre><i>Queued to Encode...</i></pre>")
                await rep.report("Added Task to Queue...", "info")
            
            await ffQueue.put(post_id)
            await ffEvent.wait()
            await ffLock.acquire()
            try:
                btns = []
                uploaded_qualities = []
                required_qualities = list(Var.QUALS) if encoding_enabled else ["HDRi"]
                saved_file_ids = await db.getAnimeFileIds(ani_id, ep_no)

                async def add_quality_button(qual, msg_id):
                    link = f"https://telegram.me/{Var.FILE_SHARE_BOT_USERNAME}?start={{}}".format(
                        await encode('get-' + str(int(msg_id) * abs(Var.FILE_STORE)))
                    )
                    label = RAW_BTN if qual == "HDRi" else btn_formatter.get(qual, qual + "p")
                    button = InlineKeyboardButton(label, url=link)
                    if btns and len(btns[-1]) == 1:
                        btns[-1].append(button)
                    else:
                        btns.append([button])

                for qual in required_qualities:
                    # Reuse a quality that was already uploaded before the last
                    # crash. Verify the message still exists in FILE_STORE.
                    saved_msg_id = saved_file_ids.get(qual)
                    if saved_msg_id:
                        try:
                            stored_msg = await bot.get_messages(
                                Var.FILE_STORE, message_ids=int(saved_msg_id)
                            )
                            if stored_msg and not getattr(stored_msg, "empty", False):
                                await add_quality_button(qual, saved_msg_id)
                                uploaded_qualities.append(qual)
                                await rep.report(
                                    f"Resume: reusing existing {qual} upload for {name}; skipping encode.",
                                    "info"
                                )
                                continue
                        except Exception as verify_error:
                            await rep.report(
                                f"Saved {qual} message {saved_msg_id} is unavailable; re-uploading this quality: {verify_error}",
                                "warning"
                            )

                    filename = await aniInfo.get_upname(qual)
                    anime_format = aniInfo.adata.get("format", "").lower()
                    is_movie = anime_format == "movie"
                    await editMessage(
                        stat_msg,
                        f"<blockquote>‣ <b>Anime Name :</b> <b><i>{name}</i></b></blockquote>\n\n"
                        f"<pre><i>Encoding {qual}...</i></pre>"
                    )
                    await rep.report(f"Starting Encode for {qual}...", "info")

                    out_path = await FFEncoder(
                        stat_msg, dl_path, filename, qual, is_movie=is_movie
                    ).start_encode()
                    if not out_path or not ospath.exists(out_path):
                        raise RuntimeError(
                            f"{qual} encoding failed for {name}; earlier uploaded qualities are saved and will be reused on retry."
                        )

                    await editMessage(
                        stat_msg,
                        f"<blockquote>‣ <b>Anime Name :</b> <b><i>{filename}</i></b></blockquote>\n\n"
                        f"<pre><i>Uploading {qual}...</i></pre>"
                    )
                    msg = await TgUploader(stat_msg).upload(out_path, qual)
                    if not msg or not getattr(msg, "id", None):
                        raise RuntimeError(f"Telegram did not confirm {qual} upload for {name}.")

                    # Persist immediately after Telegram confirms the upload.
                    await db.saveAnimeFileId(ani_id, ep_no, qual, msg.id)
                    await db.saveAnime(ani_id, ep_no, qual, None)
                    saved_file_ids[qual] = msg.id
                    await add_quality_button(qual, msg.id)
                    uploaded_qualities.append(qual)
                    await rep.report(f"Successfully uploaded and checkpointed {qual} for {name}.", "info")
                    bot_loop.create_task(extra_utils(msg.id, out_path))

            finally:
                ffLock.release()
            
            await stat_msg.delete()
            if btns:
                markup = InlineKeyboardMarkup(btns)
                # Telegram may temporarily rate-limit the Main Channel post.
                # Retry the publish step without re-uploading the already stored files.
                last_publish_error = None
                for publish_attempt in range(5):
                    try:
                        if photo_path and ospath.exists(photo_path):
                            with open(photo_path, 'rb') as photo_file:
                                post_msg = await bot.send_photo(
                                    Var.MAIN_CHANNEL, photo=photo_file,
                                    caption=caption, reply_markup=markup
                                )
                        else:
                            post_msg = await bot.send_photo(
                                Var.MAIN_CHANNEL, photo=photo_url,
                                caption=caption, reply_markup=markup
                            )
                        last_publish_error = None
                        break
                    except FloodWait as flood:
                        wait_seconds = max(1, int(flood.value) + 1)
                        await rep.report(
                            f"Main Channel FLOOD_WAIT: retrying publish in {wait_seconds}s "
                            f"(attempt {publish_attempt + 1}/5).", "warning"
                        )
                        await asyncio.sleep(wait_seconds)
                        last_publish_error = flood
                    except Exception as publish_error:
                        last_publish_error = publish_error
                        break

                if last_publish_error is not None or post_msg is None:
                    raise RuntimeError(
                        f"Failed to publish completed episode to Main Channel: {last_publish_error}"
                    )

                # Persist the Main Channel post ID immediately after send succeeds.
                await db.saveAnimeMainPost(ani_id, ep_no, post_msg.id)
                for uploaded_qual in uploaded_qualities:
                    await db.saveAnime(ani_id, ep_no, uploaded_qual, post_msg.id)

                await db.markAnimeResumeComplete(ani_id, ep_no)
                # Keep the Ongoing Anime Time sticker beside the episode in
                # its actual destination. Never send an extra sticker to Main
                # Channel when this episode was uploaded to a dedicated channel.
                sticker_channel = (
                    int(destination_channel)
                    if destination_channel is not None
                    else int(channel_to_use)
                )
                try:
                    await asleep(Var.STICKER_INTERVAL)
                    await send_sticker_to_channel(sticker_channel, Var.STICKER_ID)
                except FloodWait as flood:
                    await asyncio.sleep(max(1, int(flood.value) + 1))
                    await send_sticker_to_channel(sticker_channel, Var.STICKER_ID)
                except Exception as sticker_error:
                    await rep.report(
                        f"Episode published to {sticker_channel}, but sticker send failed: {sticker_error}",
                        "warning"
                    )

                # Mark complete only after the Main Channel post exists.
                ani_cache['completed'].add(episode_key)
                ani_cache['ongoing'].discard(episode_key)
            else:
                await rep.report(f"No qualities uploaded for {name}; no Main Channel post sent", "warning")
                raise RuntimeError(f"No qualities uploaded for {name}; episode remains retryable")

            if encoding_enabled:
                await aioremove(dl_path)
        else:
            # Existing Main Channel post is already recorded.
            await db.markAnimeResumeComplete(ani_id, ep_no)
            ani_cache['completed'].add(episode_key)
        return "uploaded"
    except Exception as error:
        if 'episode_key' in locals():
            ani_cache['ongoing'].discard(episode_key)
        await rep.report(format_exc(), "error")
        # Propagate the failure to fetch_animes so it does not mark this
        # episode as handled and advance to the next RSS item.
        raise

async def extra_utils(msg_id, out_path):
    try:
        msg = await bot.get_messages(Var.FILE_STORE, message_ids=msg_id)

        if hasattr(Var, 'BACKUP_FILE_STORE') and Var.BACKUP_FILE_STORE != 0:
            for chat_id in str(Var.BACKUP_FILE_STORE).split():
                try:
                    await msg.copy(int(chat_id))
                except Exception as e:
                    # BACKUP_FILE_STORE is an optional mirror, not the primary
                    # FILE_STORE upload. An invalid/unreachable mirror must
                    # never make a successfully uploaded episode look failed.
                    error_text = str(e)
                    if "CHANNEL_INVALID" in error_text or "PEER_ID_INVALID" in error_text:
                        LOGS.warning(
                            "Optional BACKUP_FILE_STORE %s is not a valid Telegram peer "
                            "for this bot session; primary FILE_STORE upload is unaffected.",
                            chat_id,
                        )
                    else:
                        await rep.report(
                            f"Optional backup to {chat_id} failed; primary FILE_STORE "
                            f"upload is unaffected: {error_text}",
                            "warning",
                        )
    except Exception as e:
        await rep.report(f"Error in extra_utils: {e}", "error")

def safe_dirname(name):
    return re.sub(r'[\\/*?:"<>|\'\n\r\t]', '_', name)

async def download_torrent(torrent_url, name=""):
    try:
        unique_dir = generate_unique_dir(name, torrent_url)
        
        if os.path.exists(unique_dir):
            shutil.rmtree(unique_dir)
        os.makedirs(unique_dir, exist_ok=True)
        
        downloader = TorDownloader(unique_dir)
        dl_path = await downloader.download(torrent_url)
        
        if not dl_path or not os.path.exists(dl_path):
            await rep.report(f"Failed to download torrent: {torrent_url}", "error")
            return None
        
        print(f"Download directory contents: {os.listdir(unique_dir)}")
        print(f"Successfully downloaded to: {dl_path}")
        return dl_path
    except Exception as e:
        await rep.report(f"Download error: {str(e)}", "error")
        return None

async def upload_file(file_path, quality):
    try:
        uploader = TgUploader() 
        msg = await uploader.upload(file_path, quality)
        return msg
    except Exception as e:
        await rep.report(f"Upload error: {str(e)}", "error")
        return None

async def process_low_end(name, torrent_url, force=False):
    try:
        aniInfo = TextEditor(name)
        await aniInfo.load_info()
        ani_id, ep_no = aniInfo.adata.get('id'), aniInfo.pdata.get("episode_number")
        if isinstance(ep_no, list):
            ep_no = ep_no[0] if ep_no else None
        ep_no = str(ep_no) if ep_no else None

        encoding_enabled = await db.get_encoding()
        episode_key = f"{ani_id}:{ep_no or 'unknown'}"
        if not force and episode_key in ani_cache['completed']:
            return
        if not force and episode_key in ani_cache['ongoing']:
            return
        ani_cache['ongoing'].add(episode_key)

        existing_main_post = await db.getAnimeMainPost(ani_id, ep_no)
        if existing_main_post:
            await db.markAnimeResumeComplete(ani_id, ep_no)
            ani_cache['completed'].add(episode_key)
            ani_cache['ongoing'].discard(episode_key)
            return

        await db.saveAnimeResume(ani_id, ep_no, name, torrent_url)

        if force or (not (ani_data := await db.getAnime(ani_id)) \
            or (ani_data and not (qual_data := ani_data.get(ep_no))) \
            or (ani_data and qual_data and not all(qual for qual in qual_data.values()))):

            if "[Batch]" in name:
                await rep.report(f"Torrent Skipped!\n\n{name}", "warning")
                return

            if "(Batch)" in name:
                await rep.report(f"Torrent Skipped!\n\n{name}", "warning")
                return

            if hasattr(torrent_url, 'size') and torrent_url.size:
                if is_torrent_oversized(str(torrent_url.size), max_size_gb=4.5):
                    await rep.report(f"Torrent Skipped! - Size exceeds 4.5GB limit\n\n{name}", "warning")
                    return

            await rep.report(f"New Anime Torrent Found!\n\n{name}", "info")
            cleaned_name = clean_anime_title(name)
            channel_to_use = target_channel if destination_channel is not None else await get_or_create_anime_channel(name, aniInfo)

            channel_valid = False
            for attempt in range(3):
                if await validate_channel_id(channel_to_use):
                    channel_valid = True
                    break
                await asyncio.sleep(2)

            if not channel_valid:
                await rep.report(f"Final channel {channel_to_use} is invalid after retries, using main channel", "error")
                channel_to_use = Var.MAIN_CHANNEL

            all_banners = await db.list_anime_banners()
            banner_url = None
            for banner_key, url in all_banners:
                if banner_key.lower() in name.lower():
                    banner_url = url
                    break

            if banner_url:
                photo_url = banner_url
            elif hasattr(Var, 'ANIME') and Var.ANIME in name:
                photo_url = Var.CUSTOM_BANNER
            else:
                photo_url = aniInfo.adata.get("poster_url", "https://i.ibb.co/NdG0PXdx/not-found.png")

            caption = await aniInfo.get_caption()
            try:
                fontchanger_status = await db.get_fontchanger()
                if fontchanger_status == "on":
                    caption = obfuscate_text_for_copyright(caption)
            except Exception as e:
                await rep.report(f"Error applying font changer: {e}", "warning")

            post_msg = None
            main_post = backup_post = None
            stat_msg = await bot.send_message(chat_id=Var.LOG_CHANNEL, text=f"<b>Processing:</b> {name}\nDownloading...")

            file_store_links = {}
            saved_file_ids = await db.getAnimeFileIds(ani_id, ep_no)
            buttons = []
            btns = []
            post_id = None
            for qual in ["480", "720", "1080"]:
                saved_msg_id = saved_file_ids.get(qual)
                if saved_msg_id:
                    try:
                        stored_msg = await bot.get_messages(
                            Var.FILE_STORE, message_ids=int(saved_msg_id)
                        )
                        if stored_msg and not getattr(stored_msg, "empty", False):
                            file_store_links[qual] = int(saved_msg_id)
                            await rep.report(
                                f"Resume: reusing existing {qual} upload for {name}; skipping encode.",
                                "info"
                            )
                            continue
                    except Exception as verify_error:
                        await rep.report(
                            f"Saved {qual} upload is unavailable; retrying this quality: {verify_error}",
                            "warning"
                        )

                rss_link = Var.RSS_LOW_END.get(qual)
                if not rss_link:
                    continue
                feed = await getfeed(rss_link)
                if not feed or not feed.get("link"):
                    continue

                await editMessage(stat_msg, f"<blockquote>â£ <b>Anime Name :</b> <b><i>{name}</i></b></blockquote>\n\n<pre><i>Downloading...</i></pre>")
                dl_path = await download_torrent(feed["link"])
                if not dl_path:
                    await editMessage(stat_msg, f"<blockquote>â£ <b>Anime Name :</b> <b><i>{name}</i></b></blockquote>\n\n<pre><i>Failed to download {qual}p</i></pre>")
                    continue

                if Var.LOW_END_RENAME:
                        editor = TextEditor(name)
                        filename = await aniInfo.get_upname(qual)
                        anime_format = aniInfo.adata.get("format", "").lower()
                        is_movie = anime_format == "movie"
                        await editMessage(stat_msg, f"<blockquote>â£ <b>Anime Name:</b> <b><i>{filename}</i></b></blockquote>\n\n<pre><i>Ready to Encode...</i></pre>")
                        await asleep(1.5)
                        await rep.report("Starting Encode...", "info")
                        try:
                            out_path = await FFEncoder(stat_msg, dl_path, filename, qual, is_movie=is_movie).start_encode()
                        except Exception as e:
                            await rep.report(f"Error: {e}, Cancelled, Retry Again !", "error")
                            await stat_msg.delete()
                            return
                        await rep.report("Successfully Compressed Now Going To Upload...", "info")
                        await editMessage(stat_msg, f"<blockquote>â£ <b>Anime Name:</b> <b><i>{filename}</i></b></blockquote>\n\n<pre><i>Ready to Upload...</i></pre>")
                        await asleep(1.5)
                        try:
                            msg = await TgUploader(stat_msg).upload(out_path, qual)
                        except Exception as e:
                            await rep.report(f"Error: {e}, Cancelled, Retry Again !", "error")
                            await stat_msg.delete()
                            return
                        await rep.report("Successfully Uploaded File into Channel...", "info")
                        msg_id = msg.id
                        file_store_links[qual] = msg_id
                        await db.saveAnimeFileId(ani_id, ep_no, qual, msg_id)
                        await db.saveAnime(ani_id, ep_no, qual, None)
                        saved_file_ids[qual] = msg_id
                        link = f"https://telegram.me/{Var.FILE_SHARE_BOT_USERNAME}?start={{}}".format(await encode('get-'+str(msg_id * abs(Var.FILE_STORE))))
                        if len(btns) != 0 and len(btns[-1]) == 1:
                            btns[-1].insert(1, InlineKeyboardButton(f"{btn_formatter[qual]}", url=link))
                        else:
                            btns.append([InlineKeyboardButton(f"{btn_formatter[qual]}", url=link)])
                        await db.saveAnime(ani_id, ep_no, qual, None)
                        bot_loop.create_task(extra_utils(msg_id, out_path))

                        gdrive_status = await db.get_gdrive_upload()
                        if gdrive_status == "on":
                            possible_names = await get_all_possible_anime_names(cleaned_name)
                            gdrive_link = None
                            for check_name in possible_names:
                                gdrive_link = await db.get_gdrive_mapping(check_name, qual)
                                if gdrive_link:
                                    try:
                                        from bot.core.gdrive import GdriveUploader
                                        await rep.report(f"Uploading to GDrive for {check_name} - {qual}p", "info")
                                        gdrive_uploader = GdriveUploader()
                                        await gdrive_uploader.upload_file(out_path, gdrive_link)
                                        await rep.report(f"Uploaded to GDrive for {check_name} - {qual}p", "info")
                                    except Exception as e:
                                        await rep.report(f"GDrive upload failed for {check_name} - {qual}p: {e}", "error")
                                    break
                else:
                    await editMessage(stat_msg, f"<blockquote>â£ <b>Anime Name :</b> <b><i>{name}</i></b></blockquote>\n\n<pre><i>Failed to upload {qual}p</i></pre>")

            quality_order = ["480", "720", "1080", "HDRi"]
            all_buttons = []

            for qual in quality_order:
                msg_id = file_store_links.get(qual)
                if not msg_id:
                    continue

                encoded = await encode(
                    "get-" + str(msg_id * abs(Var.FILE_STORE))
                )
                all_buttons.append(
                    InlineKeyboardButton(
                        text=btn_formatter[qual],
                        url=f"https://t.me/{Var.FILE_SHARE_BOT_USERNAME}?start={encoded}"
                    )
                )

            grouped_buttons = [
                all_buttons[i:i + 2]
                for i in range(0, len(all_buttons), 2)
            ]

            final_caption = await aniInfo.get_caption()
            try:
                fontchanger_status = await db.get_fontchanger()
                if fontchanger_status == "on":
                    final_caption = obfuscate_text_for_copyright(final_caption)
            except Exception as e:
                await rep.report(
                    f"Error applying font changer: {e}",
                    "warning"
                )

            final_markup = (
                InlineKeyboardMarkup(grouped_buttons)
                if grouped_buttons else None
            )

            required_low_end = ["480", "720", "1080", "HDRi"]
            missing_low_end = [q for q in required_low_end if q not in file_store_links]
            if missing_low_end:
                raise RuntimeError(
                    f"Low-end episode {name} is not ready to publish; missing qualities: {', '.join(missing_low_end)}"
                )

            final_post = await bot.send_photo(
                Var.MAIN_CHANNEL, photo=photo_url,
                caption=final_caption, reply_markup=final_markup
            )
            if not final_post or not getattr(final_post, "id", None):
                raise RuntimeError(f"Main Channel did not confirm post for {name}.")

            await db.saveAnimeMainPost(ani_id, ep_no, final_post.id)
            for uploaded_qual in file_store_links:
                await db.saveAnime(ani_id, ep_no, uploaded_qual, final_post.id)
            await db.markAnimeResumeComplete(ani_id, ep_no)
            if ani_id and ep_no:
                await db.mark_episode_completed(ani_id, ep_no)


            if stat_msg:
                await stat_msg.delete()
            ani_cache['completed'].add(episode_key)
            ani_cache['ongoing'].discard(episode_key)

    except Exception as e:
        if 'episode_key' in locals():
            ani_cache['ongoing'].discard(episode_key)
        await rep.report(f"Low-end processing error: {str(e)}", "error")

async def fetch_animes():
    await rep.report("Fetching Anime Started !!!", "info")
    seen_rss_links = {}
    while True:
        await asleep(15)
        mode, upload_mode = await asyncio.gather(db.get_mode(), db.get_upload_mode())
        if ani_cache.get('global_pause') and not ani_cache.get('manual_task'):
            continue
        if mode != "anime" or not ani_cache['fetch_animes']:
            continue
        try:
            # Scan every configured quality feed in both upload modes.
            # The main RSS list may contain only 1080p; omitting the 480p/720p
            # feeds caused scheduled releases and Sub/Dual variants to be missed.
            configured_feeds = list(Var.RSS_ITEMS_ANIME or [])
            quality_feeds = [
                Var.RSS_LOW_END.get(q)
                for q in ("480", "720", "1080")
                if Var.RSS_LOW_END.get(q)
            ]
            rss_urls = list(dict.fromkeys(
                url for url in configured_feeds + quality_feeds if url
            ))

            # Recover unfinished episodes from MongoDB before scanning fresh RSS.
            # This works even if the source entry has fallen out of the RSS window.
            recovered_links = set()
            resume_failed = False
            try:
                resume_tasks = await db.getAnimeResumeTasks()
                for resume_task in resume_tasks:
                    resume_name = resume_task.get("name")
                    resume_link = resume_task.get("torrent_url")
                    if not resume_name or not resume_link:
                        continue
                    recovered_links.add(resume_link)
                    await rep.report(
                        f"Resuming unfinished episode from saved checkpoint: {resume_name}",
                        "info"
                    )
                    # Do not advance to another episode until this saved episode
                    # completes. get_animes re-raises failures after preserving
                    # successful per-quality checkpoints.
                    await get_animes(resume_name, resume_link)
            except Exception as resume_error:
                resume_failed = True
                await rep.report(
                    f"Episode resume failed; holding the queue on this unfinished episode. "
                    f"It will retry on the next scan: {resume_error}",
                    "error"
                )

            if resume_failed:
                # Never start fresh RSS jobs while an earlier episode is unfinished.
                continue

            feeds_by_url = await asyncio.gather(*(getfeeds(url) for url in rss_urls))
            pending = []
            for rss_url, entries in zip(rss_urls, feeds_by_url):
                if not entries:
                    continue
                seen = seen_rss_links.setdefault(rss_url, set())
                # Process oldest unseen entry first so a burst of releases is not skipped.
                for entry in entries:
                    link = getattr(entry, "link", None)
                    title = getattr(entry, "title", None)
                    if not link or not title or link in seen or link in recovered_links:
                        continue
                    seen.add(link)
                    pending.append((title, link))
                # Bound memory while retaining a recent de-duplication window.
                if len(seen) > 500:
                    seen_rss_links[rss_url] = set(list(seen)[-250:])

            # One episode at a time: finish/retry the current item before advancing.
            for title, link in pending:
                try:
                    await get_animes(title, link)
                except Exception:
                    await rep.report(f"Episode processing failed; will retry on next RSS scan: {title}\\n{format_exc()}", "error")
                    # Make it eligible for the next scan instead of permanently consuming it.
                    for rss_url in rss_urls:
                        seen_rss_links.get(rss_url, set()).discard(link)
                    break
        except Exception as e:
            await rep.report(f"Anime fetch error: {str(e)}", "error")

async def get_or_create_anime_channel(name: str, aniInfo):
    try:
        base_anime_name = extract_base_anime_name(name)
        normalized_name = normalize_anime_name_for_search(name)
        
        await rep.report(f"Searching for existing channel for: {base_anime_name}", "info")
        await asleep(1.5)
        custom_channel = await db.get_anime_channel(normalized_name)
        if custom_channel:
            await rep.report(f"Found custom channel mapping: {custom_channel}", "info")
            return custom_channel

        raw_entry = await db.get_raw_anime_channel(normalized_name)
        if raw_entry is not None and 'channel_id' not in raw_entry:
            await rep.report(f"Found banner-only mapping for {normalized_name} (no channel_id)", "info")
            channel_creation = await db.get_channel_creation()
            if channel_creation and Var.USER_SESSION:
                await rep.report("Banner-only mapping found â creating channel because channel creation is enabled", "info")
                new_channel = await create_anime_channel(name, aniInfo)
                if new_channel:
                    await db.add_anime_channel_mapping(normalized_name, new_channel)
                    await rep.report(f"Created channel for banner-only mapping and updated DB: {new_channel}", "info")
                    return new_channel
                else:
                    await rep.report("Failed to create channel for banner-only mapping, falling back to main channel", "error")
                    return Var.MAIN_CHANNEL
            else:
                await rep.report("Banner-only mapping present but channel creation is disabled or no user session; using main channel", "info")
                return Var.MAIN_CHANNEL

        existing_channel = await find_existing_anime_channel(name)
        if existing_channel:
            await rep.report(f"Found existing channel for {base_anime_name}: {existing_channel}", "info")
            await db.add_anime_channel_mapping(normalized_name, existing_channel)
            return existing_channel
        
        channel_creation = await db.get_channel_creation()
        if not channel_creation or not Var.USER_SESSION:
            await rep.report("Channel creation disabled or no user session, using main channel", "info")
            return Var.MAIN_CHANNEL

        await rep.report(f"Creating new channel for: {base_anime_name}", "info")
        new_channel = await create_anime_channel(name, aniInfo)
        
        if new_channel:
            await db.add_anime_channel_mapping(normalized_name, new_channel)
            await rep.report(f"Successfully created and saved channel mapping for {base_anime_name}", "info")
            return new_channel
        else:
            await rep.report("Failed to create channel, using main channel", "error")
            return Var.MAIN_CHANNEL
            
    except Exception as e:
        await rep.report(f"Error in get_or_create_anime_channel: {e}", "error")
        return Var.MAIN_CHANNEL

async def create_anime_channel(name, aniInfo):
    try:
        if not Var.USER_SESSION:
            await rep.report("User session not available for channel creation", "error")
            return None

        from pyrogram import Client
        user_client = Client("user_session", session_string=Var.USER_SESSION, 
                           api_id=Var.API_ID, api_hash=Var.API_HASH)

        await user_client.start()

        anime_format = (aniInfo.adata.get("format", "") or "").lower()
        is_movie = anime_format == "movie" or (
            hasattr(aniInfo, "is_movie_title") and aniInfo.is_movie_title(name)
        )

        titles = aniInfo.adata.get("title", {})
        channel_name = titles.get("english") or titles.get("romaji") or clean_anime_title(name)
        title = channel_name
        status = aniInfo.adata.get("status", "Unknown").capitalize()
        genres = aniInfo.adata.get("genres", [])[:3]
        genres_formatted = ", ".join(genres) if genres else "Unknown"

        if is_movie:
            description = (
                f"â¢ Movie: {title}\n"
                f"â¢ Status: {status}\n"
                f"â¢ Genres: {genres_formatted}\n\n"
                f"Powered by @{Var.BOT_USERNAME}"
            )
        else:
            description = (
                f"â¢ Anime: {title}\n"
                f"â¢ Status: {status}\n"
                f"â¢ Genres: {genres_formatted}\n\n"
                f"Powered by @{Var.BOT_USERNAME}"
            )

        created = await user_client.create_channel(channel_name, description)
        channel_id = created.id

        poster_url = (
            aniInfo.adata.get("coverImage", {}).get("large")
            or aniInfo.adata.get("coverImage", {}).get("medium")
            or aniInfo.adata.get("coverImage", {}).get("small")
        )
        if poster_url:
            filename = f"/tmp/{channel_id}_logo.jpg"
            filename = download_image(poster_url, filename)
            if filename:
                try:
                    await user_client.set_chat_photo(channel_id, photo=filename)
                    print(f"Set channel photo for {channel_id} successfully!")
                    remove(filename)
                except Exception as e:
                    print(f"Failed to set channel photo: {e}")
                    await rep.report(f"Failed to set channel photo: {e}", "warning")
            else:
                print("Image file was not downloaded or does not exist.")
                await rep.report(f"Image file was not downloaded or does not exist.", "warning")
        else:
            print("No poster URL found in AniList data.")
            await rep.report(f"No poster URL found in AniList data.", "warning")

        try:
            from pyrogram.types import ChatPrivileges
            await user_client.promote_chat_member(
                channel_id,
                Var.CREATION_USERNAME,
                privileges=ChatPrivileges(
                    can_post_messages=True,
                    can_edit_messages=True,
                    can_delete_messages=True,
                    can_invite_users=True,
                    can_change_info=True,
                    can_pin_messages=True,
                    can_manage_chat=True,
                    can_manage_video_chats=False,
                    is_anonymous=False
                )
            )
            await rep.report(f"Successfully added and promoted bot in channel", "info")
        except Exception as e:
            await rep.report(f"Failed to add/promote bot in channel: {e}", "error")

        try:
            titles = aniInfo.adata.get("title", {})
            genres = ', '.join(aniInfo.adata.get("genres", [])[:3])
            anime_type = aniInfo.adata.get("format", "Unknown")
            avg_rating = aniInfo.adata.get("averageScore", "N/A")
            status = aniInfo.adata.get("status", "Unknown")
            start_date = aniInfo.adata.get("startDate", {})
            end_date = aniInfo.adata.get("endDate", {})
            runtime = aniInfo.adata.get("duration", "Unknown")
            episodes = aniInfo.adata.get("episodes", "Unknown")
            desc = aniInfo.adata.get("description", "No description available").replace("<br>", "").replace("<i>", "").replace("</i>", "").strip()
            desc = (desc[:200] + "...") if len(desc) > 200 else desc 
            site_url = aniInfo.adata.get("siteUrl", "https://anilist.co")
            media_id = aniInfo.adata.get("id")

            english = titles.get("english", "Unknown")
            romaji = titles.get("romaji", "Unknown")
            display_title = english if english != "Unknown" else romaji

            graphic_poster_url = f"https://img.anili.st/media/{media_id}"

            import aiohttp
            async with aiohttp.ClientSession() as session:
                async with session.head(graphic_poster_url) as resp:
                    if resp.status != 200:
                        graphic_poster_url = poster_url or "https://imgs.search.brave.com/33oSQBqhBoRB6akjKPud5oFd-PxnMFEm1AjnBTS2ZhE/rs:fit:860:0:0:0/g:ce/aHR0cHM6Ly9pbWcu/ZnJlZXBpay5jb20v/dmVjdG9yLXByZW1p/dW0vaWx1c3RyYWNp/b24tYW5pbWUtZXJy/b3ItNDA0LXBhZ2lu/YS1uby1lbmNvbnRy/YWRhXzE1MDk3Mi0y/NTY0LmpwZw"

            if is_movie:
                caption = f"""<b><blockquote>{display_title}</blockquote>

<blockquote>â£ Genres : {genres}
â£ Type : {anime_type}
â£ Average Rating : {avg_rating}
â£ Status : {status}
â£ Release Date : {start_date.get("year", '')}-{start_date.get("month", '')}-{start_date.get("day", '')}
â£ Duration : {runtime} minutes</blockquote>
<blockquote expandable>â£ Synopsis : <i>{desc}</i></blockquote expandable>
</b>"""
            else:
                caption = f"""<b><blockquote>{display_title}</blockquote>

<blockquote>â£ Genres : {genres}
â£ Type : {anime_type}
â£ Average Rating : {avg_rating}
â£ Status : {status}
â£ First aired : {start_date.get("year", '')}-{start_date.get("month", '')}-{start_date.get("day", '')}
â£ Last aired : {end_date.get("year", '')}-{end_date.get("month", '')}-{end_date.get("day", '')}
â£ Runtime : {runtime} minutes
â£ No of episodes : {episodes}</blockquote>
<blockquote expandable>â£ Synopsis : <i>{desc}</i></blockquote expandable>
</b>"""

            await user_client.send_photo(
                chat_id=channel_id,
                photo=graphic_poster_url,
                caption=caption
            )

            STICKER_ID = "CAACAgUAAxkBAAIERmhruO6M5RpLtZjb2yrvPJxTuw0IAAIzEwACTrLwVSdrhgIPuK1TNgQ"
            await user_client.send_sticker(channel_id, STICKER_ID)

            await rep.report("Intro poster, caption, and sticker sent to channel", "info")

        except Exception as e:
            await rep.report(f"Failed to send intro content: {e}", "warning")

        await db.add_anime_channel_mapping(channel_name, channel_id)

        await asleep(2)

        await user_client.stop()

        await rep.report(f"Successfully created channel: {channel_name} (ID: {channel_id})", "info")
        return channel_id

    except Exception as e:
        await rep.report(f"Failed to create anime channel: {e}", "error")
        return None


async def build_anime_soul_poster(anime_info, anime_name, output_path, episode_label=None):
    """Create the ANIME SOUL split-screen streaming thumbnail (16:9)."""
    import io
    import textwrap
    from PIL import Image, ImageDraw, ImageFont, ImageOps, ImageFilter, ImageEnhance

    data = anime_info.adata or {}
    titles = data.get("title") or {}
    title = titles.get("english") or titles.get("romaji") or anime_name

    def clean_value(value, default=""):
        if isinstance(value, list):
            value = value[0] if value else default
        return str(value or default).strip()

    season = clean_value(anime_info.pdata.get("anime_season"), "01")
    episode = clean_value(episode_label or anime_info.pdata.get("episode_number"), "01")
    try:
        season = str(int(season))
    except Exception:
        pass
    try:
        episode = str(int(episode)).zfill(2)
    except Exception:
        pass

    cover_data = data.get("coverImage") or {}
    cover_url = cover_data.get("extraLarge") or cover_data.get("large") or data.get("poster_url")
    banner_url = data.get("bannerImage")
    # Prefer the portrait cover for the large poster panel; use banner if cover is unavailable.
    artwork_url = cover_url or banner_url
    if not artwork_url:
        await rep.report("ANIME SOUL split-screen thumbnail skipped: AniList has no artwork URL.", "warning")
        return None

    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(25.0, connect=10.0),
            follow_redirects=True,
        ) as client:
            response = await client.get(artwork_url)
            response.raise_for_status()
            art = Image.open(io.BytesIO(response.content)).convert("RGB")
    except Exception as exc:
        await rep.report(f"ANIME SOUL artwork download failed: {exc}", "warning")
        return None

    W, H = 1600, 900
    split_x = 690
    art = ImageEnhance.Color(art).enhance(1.08)
    art = ImageEnhance.Contrast(art).enhance(1.04)

    # Left: full-height poster artwork, cropped to fill without stretching.
    left_art = ImageOps.fit(
        art, (split_x, H), method=Image.Resampling.LANCZOS,
        centering=(0.5, 0.45),
    )

    # Right: same anime artwork, blurred and washed out under a translucent light panel.
    right_art = ImageOps.fit(
        art, (W - split_x, H), method=Image.Resampling.LANCZOS,
        centering=(0.5, 0.35),
    ).filter(ImageFilter.GaussianBlur(16))
    right_art = ImageEnhance.Brightness(right_art).enhance(1.8)
    right_art = ImageEnhance.Color(right_art).enhance(0.45)

    canvas = Image.new("RGB", (W, H), (245, 246, 250))
    canvas.paste(left_art, (0, 0))
    canvas.paste(right_art, (split_x, 0))
    overlay = Image.new("RGBA", (W - split_x, H), (250, 250, 253, 222))
    canvas.paste(overlay, (split_x, 0), overlay)
    draw = ImageDraw.Draw(canvas)

    regular_candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf",
    ]
    bold_candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf",
    ]
    def font(size, bold=False):
        for path in (bold_candidates if bold else regular_candidates):
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                continue
        return ImageFont.load_default()

    def fit_line(text, fnt, max_width):
        text = str(text)
        while text and draw.textbbox((0, 0), text, font=fnt)[2] > max_width:
            text = text[:-2].rstrip() + "…"
        return text

    def wrapped(text, fnt, max_width, max_lines):
        words = re.sub(r"\\s+", " ", str(text or "")).split()
        lines, current = [], ""
        for word in words:
            candidate = (current + " " + word).strip()
            if draw.textbbox((0, 0), candidate, font=fnt)[2] <= max_width:
                current = candidate
            else:
                if current:
                    lines.append(current)
                current = word
            if len(lines) >= max_lines:
                break
        if current and len(lines) < max_lines:
            lines.append(current)
        if len(lines) == max_lines and len(words) > sum(len(x.split()) for x in lines):
            lines[-1] = fit_line(lines[-1] + "…", fnt, max_width)
        return lines

    def wrap_complete(text, fnt, max_width):
        """Wrap every title word; never drop the tail of a long AniList title."""
        words = re.sub(r"\\s+", " ", str(text or "")).split()
        lines, current = [], ""
        for word in words:
            candidate = (current + " " + word).strip()
            if draw.textbbox((0, 0), candidate, font=fnt)[2] <= max_width:
                current = candidate
            else:
                if current:
                    lines.append(current)
                current = word
        if current:
            lines.append(current)
        return lines

    # Left poster branding and title overlay.
    left_overlay = Image.new("RGBA", (split_x, H), (0, 0, 0, 0))
    left_draw = ImageDraw.Draw(left_overlay)
    for y in range(560, H):
        alpha = int(205 * ((y - 560) / (H - 560)))
        left_draw.line((0, y, split_x, y), fill=(0, 0, 0, alpha))
    canvas.paste(left_overlay, (0, 0), left_overlay)
    draw = ImageDraw.Draw(canvas)

    draw.rounded_rectangle((34, 30, 330, 90), radius=15, fill=(8, 12, 22), outline=(255,255,255), width=2)
    draw.text((55, 45), "ANIME SOUL", font=font(29, True), fill=(255,255,255))
    draw.text((235, 51), "/ STREAM", font=font(16, True), fill=(235,55,70))
    # Show the complete AniList title across lines instead of truncating it.
    left_title_font = font(38, True)
    left_title_lines = wrap_complete(str(title), left_title_font, split_x - 84)
    if len(left_title_lines) == 3:
        left_title_font = font(32, True)
        left_title_lines = wrap_complete(str(title), left_title_font, split_x - 84)
    left_title_y = 720 if len(left_title_lines) <= 2 else 690
    for title_line in left_title_lines:
        draw.text((42, left_title_y), title_line, font=left_title_font,
                  fill=(255,255,255), stroke_width=2, stroke_fill=(0,0,0))
        left_title_y += left_title_font.size + 8
    draw.text((48, 850), f"SEASON {season}   •   EPISODE {episode}",
              font=font(23, True), fill=(255,220,70))

    # Right-side streaming dashboard header and content geometry.
    rx = split_x + 58
    right_w = W - rx - 58
    draw.text((rx, 40), "ANIME SOUL", font=font(25, True), fill=(15,18,27))
    draw.text((rx+210, 45), "/ STREAM", font=font(18), fill=(210,35,55))
    nav = "HOME     ANIME     SCHEDULE     LIBRARY"
    nav_font = font(17, True)
    nav_width = draw.textbbox((0,0), nav, font=nav_font)[2]
    if nav_width < right_w:
        draw.text((W-58-nav_width, 48), nav, font=nav_font, fill=(35,38,48))

    # Wrap the complete AniList title instead of cutting it off with an ellipsis.
    title_font = font(50, True)
    title_lines = wrap_complete(str(title), title_font, right_w)
    if len(title_lines) == 3:
        title_font = font(42, True)
        title_lines = wrap_complete(str(title), title_font, right_w)
    title_y = 150
    for title_line in title_lines:
        draw.text((rx, title_y), title_line, font=title_font, fill=(8,10,18))
        title_y += title_font.size + 10

    rule_y = title_y + 8
    draw.rounded_rectangle((rx, rule_y, rx+right_w, rule_y+8), radius=4, fill=(25,92,190))
    pill_y = rule_y + 32
    draw.rounded_rectangle((rx, pill_y, rx+195, pill_y+56), radius=26, fill=(20,91,190))
    draw.text((rx+25, pill_y+13), f"SEASON {season}", font=font(23, True), fill=(255,255,255))
    draw.rounded_rectangle((rx+215, pill_y, rx+440, pill_y+56), radius=26, outline=(65,70,85), width=2, fill=(255,255,255))
    draw.text((rx+238, pill_y+13), f"EPISODE {episode}", font=font(23, True), fill=(18,20,28))
    draw.rounded_rectangle((rx+right_w-112, pill_y, rx+right_w, pill_y+56), radius=12, outline=(20,24,35), width=2)
    draw.text((rx+right_w-92, pill_y+13), "HD", font=font(25, True), fill=(18,20,28))

    # Place the AniList synopsis below the variable-height title block.
    synopsis = re.sub(r"<[^>]+>", " ", str(data.get("description") or "Discover the story in this anime."))
    synopsis = re.sub(r"\\s+", " ", synopsis).strip()
    syn_font = font(19)
    sy = pill_y + 82
    synopsis_lines = max(2, min(6, (735 - sy) // 29))
    for line in wrapped(synopsis, syn_font, right_w, synopsis_lines):
        draw.text((rx, sy), line, font=syn_font, fill=(35,38,48))
        sy += 29

    # Watch button.
    button_y = min(650, max(sy + 18, pill_y + 145))
    draw.rounded_rectangle((rx, button_y, rx+310, button_y+78), radius=38, fill=(12,14,20))
    draw.polygon([(rx+38,button_y+24),(rx+38,button_y+54),(rx+64,button_y+39)], fill=(255,255,255))
    draw.text((rx+83, button_y+22), "WATCH NOW", font=font(25, True), fill=(255,255,255))
    draw.ellipse((rx+340, button_y+2, rx+416, button_y+78), outline=(75,80,92), width=2)
    draw.text((rx+363, button_y+19), "☆", font=font(38), fill=(20,24,34))

    # Metadata row at the bottom.
    line_y = 770
    draw.line((rx, line_y, W-58, line_y), fill=(130,135,145), width=2)
    studio_nodes = (data.get("studios") or {}).get("nodes") or []
    studio = studio_nodes[0].get("name") if studio_nodes else "Not listed"
    year = (data.get("startDate") or {}).get("year") or data.get("seasonYear") or "—"
    genres = ", ".join((data.get("genres") or [])[:2]) or "Anime"
    status = str(data.get("status") or "—").replace("_", " ").title()
    metadata = [
        ("YEAR", str(year)),
        ("STUDIO", str(studio)),
        ("GENRES", genres),
        ("STATUS", status),
    ]
    col_w = right_w // 4
    for i, (label, value) in enumerate(metadata):
        x = rx + i * col_w
        draw.text((x, 795), label, font=font(14, True), fill=(100,105,115))
        draw.text((x, 823), fit_line(value, font(17, True), col_w-14), font=font(17, True), fill=(15,18,27))

    os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)
    canvas.save(output_path, "JPEG", quality=94, optimize=True, progressive=True)
    return output_path


async def get_animes(name, torrent, force=False):
    mode = await db.get_mode()
    if mode != "anime":
        await rep.report(f"Skipping {name} because mode is not anime (current mode: {mode})", "info")
        return

    try:
        cleaned_name = clean_anime_title(name)
        base_name = extract_base_anime_name(cleaned_name)
        normalized_name = normalize_anime_name_for_search(base_name)
        
        gdrive_status = await db.get_gdrive_upload()
        if gdrive_status == "on":
            print(f"Checking GDrive mapping for: {normalized_name}")
            await asleep(1.5)
            possible_names = await get_all_possible_anime_names(normalized_name)
            
            for check_name in possible_names:
                for quality in Var.QUALS:
                    gdrive_link = await db.get_gdrive_mapping(check_name, quality)
                    if gdrive_link:
                        await rep.report(f"Found GDrive mapping for {check_name} - {quality}p", "info")
                        await db.saveAnime(torrent, "1", quality, None, gdrive_link)
                        break
                    
        upload_mode = await db.get_upload_mode()
        print(f"get_animes: upload_mode={upload_mode}")
        if upload_mode == "low_end":
            print(f"get_animes: calling process_low_end for {name}")
            await process_low_end(name, torrent)
            return
    except Exception as e:
        await rep.report(f"Error checking upload mode: {str(e)}", "error")
        return

    if not await is_valid_torrent_url(torrent):
        await rep.report(f"Invalid or non-torrent URL for {name}: {torrent}", "error")
        return
    
    try:
        aniInfo = TextEditor(name)
        await aniInfo.load_info()
        ani_id, ep_no = aniInfo.adata.get('id'), aniInfo.pdata.get("episode_number")
        if isinstance(ep_no, list):
            ep_no = ep_no[0] if ep_no else None
        ep_no = str(ep_no) if ep_no else None

        # Cache state per anime episode, not per series. A series can have
        # many episodes; using ani_id alone incorrectly blocks later episodes.
        episode_key = f"{ani_id}:{ep_no or 'unknown'}"
        encoding_enabled = await db.get_encoding()
        if not force and episode_key in ani_cache['completed']:
            return
        if not force and episode_key in ani_cache['ongoing']:
            return
        ani_cache['ongoing'].add(episode_key)

        # If the Main Channel post already exists, never publish it twice.
        existing_main_post = await db.getAnimeMainPost(ani_id, ep_no)
        if existing_main_post:
            await db.markAnimeResumeComplete(ani_id, ep_no)
            ani_cache['completed'].add(episode_key)
            ani_cache['ongoing'].discard(episode_key)
            return

        # Keep the torrent source in MongoDB so a restart can rediscover this
        # episode even after it falls out of the RSS feed window.
        await db.saveAnimeResume(ani_id, ep_no, name, torrent)
        
        if force or not existing_main_post:
            
            if "[Batch]" in name:
                await rep.report(f"Torrent Skipped!\n{name}", "warning")
                return
            
            await rep.report(f"New Anime Torrent Found!\n{name}", "info")
            cleaned_name = clean_anime_title(name)
            channel_to_use = target_channel if destination_channel is not None else await get_or_create_anime_channel(name, aniInfo)
            
            channel_valid = False
            for attempt in range(3):
                if await validate_channel_id(channel_to_use):
                    channel_valid = True
                    break
                await asyncio.sleep(2)
            
            if not channel_valid:
                await rep.report(f"Final channel {channel_to_use} is invalid after retries, using main channel", "error")
                channel_to_use = Var.MAIN_CHANNEL
            
            post_msg = None
            photo_path = None
            all_banners = await db.list_anime_banners()
            banner_url = None
            
            for banner_key, url in all_banners:
                if banner_key.lower() in name.lower():
                    banner_url = url
                    break
            
            if banner_url:
                photo_url = banner_url
            elif hasattr(Var, 'ANIME') and Var.ANIME in name:
                photo_url = Var.CUSTOM_BANNER
            else:
                photo_url = aniInfo.adata.get("poster_url", "https://i.ibb.co/NdG0PXdx/not-found.png")
            
            caption = await aniInfo.get_caption()
            try:
                fontchanger_status = await db.get_fontchanger()
                if fontchanger_status == "on":
                    caption = obfuscate_text_for_copyright(caption)
            except Exception as e:
                await rep.report(f"Error applying font changer: {e}", "warning")
            
            try:
                poster_path = f"thumbs/anime_soul_{aniInfo.adata.get('id') or hashlib.md5(cleaned_name.encode()).hexdigest()}.jpg"
                photo_path = await build_anime_soul_poster(aniInfo, cleaned_name, poster_path)
            except Exception as poster_error:
                await rep.report(f"ANIME SOUL poster builder failed; using original artwork: {poster_error}", "warning")
                photo_path = None
            post_msg = None
            stat_msg = await bot.send_message(chat_id=Var.LOG_CHANNEL, text=f"<b>Processing:</b> {name}\nDownloading...")
            
            dl_path = await download_torrent(torrent, name)
            if not dl_path or not ospath.exists(dl_path):
                await rep.report(f"File Download Incomplete for {name}, Try Again", "error")
                await stat_msg.delete()
                return
            
            post_id = int(datetime.datetime.now().timestamp() * 1000000)
            ffEvent = Event()
            ff_queued[post_id] = ffEvent
            
            if ffLock.locked():
                await editMessage(stat_msg, f"<blockquote>â£ <b>Anime Name :</b> <b><i>{name}</i></b></blockquote>\n\n<pre><i>Queued to Encode...</i></pre>")
                await rep.report("Added Task to Queue...", "info")
            
            await ffQueue.put(post_id)
            await ffEvent.wait()
            await ffLock.acquire()
            try:
                btns = []
                uploaded_qualities = []
                required_qualities = list(Var.QUALS) if encoding_enabled else ["HDRi"]
                saved_file_ids = await db.getAnimeFileIds(ani_id, ep_no)

                async def add_quality_button(qual, msg_id):
                    link = f"https://telegram.me/{Var.FILE_SHARE_BOT_USERNAME}?start={{}}".format(
                        await encode('get-' + str(int(msg_id) * abs(Var.FILE_STORE)))
                    )
                    label = RAW_BTN if qual == "HDRi" else btn_formatter.get(qual, qual + "p")
                    button = InlineKeyboardButton(label, url=link)
                    if btns and len(btns[-1]) == 1:
                        btns[-1].append(button)
                    else:
                        btns.append([button])

                for qual in required_qualities:
                    # Reuse a quality that was already uploaded before the last
                    # crash. Verify the message still exists in FILE_STORE.
                    saved_msg_id = saved_file_ids.get(qual)
                    if saved_msg_id:
                        try:
                            stored_msg = await bot.get_messages(
                                Var.FILE_STORE, message_ids=int(saved_msg_id)
                            )
                            if stored_msg and not getattr(stored_msg, "empty", False):
                                await add_quality_button(qual, saved_msg_id)
                                uploaded_qualities.append(qual)
                                await rep.report(
                                    f"Resume: reusing existing {qual} upload for {name}; skipping encode.",
                                    "info"
                                )
                                continue
                        except Exception as verify_error:
                            await rep.report(
                                f"Saved {qual} message {saved_msg_id} is unavailable; re-uploading this quality: {verify_error}",
                                "warning"
                            )

                    filename = await aniInfo.get_upname(qual)
                    anime_format = aniInfo.adata.get("format", "").lower()
                    is_movie = anime_format == "movie"
                    await editMessage(
                        stat_msg,
                        f"<blockquote>‣ <b>Anime Name :</b> <b><i>{name}</i></b></blockquote>\n\n"
                        f"<pre><i>Encoding {qual}...</i></pre>"
                    )
                    await rep.report(f"Starting Encode for {qual}...", "info")

                    out_path = await FFEncoder(
                        stat_msg, dl_path, filename, qual, is_movie=is_movie
                    ).start_encode()
                    if not out_path or not ospath.exists(out_path):
                        raise RuntimeError(
                            f"{qual} encoding failed for {name}; earlier uploaded qualities are saved and will be reused on retry."
                        )

                    await editMessage(
                        stat_msg,
                        f"<blockquote>‣ <b>Anime Name :</b> <b><i>{filename}</i></b></blockquote>\n\n"
                        f"<pre><i>Uploading {qual}...</i></pre>"
                    )
                    msg = await TgUploader(stat_msg).upload(out_path, qual)
                    if not msg or not getattr(msg, "id", None):
                        raise RuntimeError(f"Telegram did not confirm {qual} upload for {name}.")

                    # Persist immediately after Telegram confirms the upload.
                    await db.saveAnimeFileId(ani_id, ep_no, qual, msg.id)
                    await db.saveAnime(ani_id, ep_no, qual, None)
                    saved_file_ids[qual] = msg.id
                    await add_quality_button(qual, msg.id)
                    uploaded_qualities.append(qual)
                    await rep.report(f"Successfully uploaded and checkpointed {qual} for {name}.", "info")
                    bot_loop.create_task(extra_utils(msg.id, out_path))

            finally:
                ffLock.release()
            
            await stat_msg.delete()
            if btns:
                markup = InlineKeyboardMarkup(btns)
                # Telegram may temporarily rate-limit the Main Channel post.
                # Retry the publish step without re-uploading the already stored files.
                last_publish_error = None
                for publish_attempt in range(5):
                    try:
                        if photo_path and ospath.exists(photo_path):
                            with open(photo_path, 'rb') as photo_file:
                                post_msg = await bot.send_photo(
                                    Var.MAIN_CHANNEL, photo=photo_file,
                                    caption=caption, reply_markup=markup
                                )
                        else:
                            post_msg = await bot.send_photo(
                                Var.MAIN_CHANNEL, photo=photo_url,
                                caption=caption, reply_markup=markup
                            )
                        last_publish_error = None
                        break
                    except FloodWait as flood:
                        wait_seconds = max(1, int(flood.value) + 1)
                        await rep.report(
                            f"Main Channel FLOOD_WAIT: retrying publish in {wait_seconds}s "
                            f"(attempt {publish_attempt + 1}/5).", "warning"
                        )
                        await asyncio.sleep(wait_seconds)
                        last_publish_error = flood
                    except Exception as publish_error:
                        last_publish_error = publish_error
                        break

                if last_publish_error is not None or post_msg is None:
                    raise RuntimeError(
                        f"Failed to publish completed episode to Main Channel: {last_publish_error}"
                    )

                # Persist the Main Channel post ID immediately after send succeeds.
                await db.saveAnimeMainPost(ani_id, ep_no, post_msg.id)
                for uploaded_qual in uploaded_qualities:
                    await db.saveAnime(ani_id, ep_no, uploaded_qual, post_msg.id)

                await db.markAnimeResumeComplete(ani_id, ep_no)
                # No standalone sticker for an episode uploaded through a
                # selected destination. Main Channel gets only the joining post.

                # Mark complete only after the Main Channel post exists.
                ani_cache['completed'].add(episode_key)
                ani_cache['ongoing'].discard(episode_key)
            else:
                await rep.report(f"No qualities uploaded for {name}; no Main Channel post sent", "warning")
                raise RuntimeError(f"No qualities uploaded for {name}; episode remains retryable")

            if encoding_enabled:
                await aioremove(dl_path)
        else:
            # Existing Main Channel post is already recorded.
            await db.markAnimeResumeComplete(ani_id, ep_no)
            ani_cache['completed'].add(episode_key)
    except Exception as error:
        if 'episode_key' in locals():
            ani_cache['ongoing'].discard(episode_key)
        await rep.report(format_exc(), "error")
        # Propagate the failure to fetch_animes so it does not mark this
        # episode as handled and advance to the next RSS item.
        raise

async def extra_utils(msg_id, out_path):
    try:
        msg = await bot.get_messages(Var.FILE_STORE, message_ids=msg_id)

        if hasattr(Var, 'BACKUP_FILE_STORE') and Var.BACKUP_FILE_STORE != 0:
            for chat_id in str(Var.BACKUP_FILE_STORE).split():
                try:
                    await msg.copy(int(chat_id))
                except Exception as e:
                    # BACKUP_FILE_STORE is an optional mirror, not the primary
                    # FILE_STORE upload. An invalid/unreachable mirror must
                    # never make a successfully uploaded episode look failed.
                    error_text = str(e)
                    if "CHANNEL_INVALID" in error_text or "PEER_ID_INVALID" in error_text:
                        LOGS.warning(
                            "Optional BACKUP_FILE_STORE %s is not a valid Telegram peer "
                            "for this bot session; primary FILE_STORE upload is unaffected.",
                            chat_id,
                        )
                    else:
                        await rep.report(
                            f"Optional backup to {chat_id} failed; primary FILE_STORE "
                            f"upload is unaffected: {error_text}",
                            "warning",
                        )
    except Exception as e:
        await rep.report(f"Error in extra_utils: {e}", "error")

def safe_dirname(name):
    return re.sub(r'[\\/*?:"<>|\'\n\r\t]', '_', name)

async def download_torrent(torrent_url, name=""):
    try:
        unique_dir = generate_unique_dir(name, torrent_url)
        
        if os.path.exists(unique_dir):
            shutil.rmtree(unique_dir)
        os.makedirs(unique_dir, exist_ok=True)
        
        downloader = TorDownloader(unique_dir)
        dl_path = await downloader.download(torrent_url)
        
        if not dl_path or not os.path.exists(dl_path):
            await rep.report(f"Failed to download torrent: {torrent_url}", "error")
            return None
        
        print(f"Download directory contents: {os.listdir(unique_dir)}")
        print(f"Successfully downloaded to: {dl_path}")
        return dl_path
    except Exception as e:
        await rep.report(f"Download error: {str(e)}", "error")
        return None

async def upload_file(file_path, quality):
    try:
        uploader = TgUploader() 
        msg = await uploader.upload(file_path, quality)
        return msg
    except Exception as e:
        await rep.report(f"Upload error: {str(e)}", "error")
        return None

async def process_low_end(name, torrent_url, force=False):
    try:
        aniInfo = TextEditor(name)
        await aniInfo.load_info()
        ani_id, ep_no = aniInfo.adata.get('id'), aniInfo.pdata.get("episode_number")
        if isinstance(ep_no, list):
            ep_no = ep_no[0] if ep_no else None
        ep_no = str(ep_no) if ep_no else None

        encoding_enabled = await db.get_encoding()
        episode_key = f"{ani_id}:{ep_no or 'unknown'}"
        if not force and episode_key in ani_cache['completed']:
            return
        if not force and episode_key in ani_cache['ongoing']:
            return
        ani_cache['ongoing'].add(episode_key)

        existing_main_post = await db.getAnimeMainPost(ani_id, ep_no)
        if existing_main_post:
            await db.markAnimeResumeComplete(ani_id, ep_no)
            ani_cache['completed'].add(episode_key)
            ani_cache['ongoing'].discard(episode_key)
            return

        await db.saveAnimeResume(ani_id, ep_no, name, torrent_url)

        if force or (not (ani_data := await db.getAnime(ani_id)) \
            or (ani_data and not (qual_data := ani_data.get(ep_no))) \
            or (ani_data and qual_data and not all(qual for qual in qual_data.values()))):

            if "[Batch]" in name:
                await rep.report(f"Torrent Skipped!\n\n{name}", "warning")
                return

            if "(Batch)" in name:
                await rep.report(f"Torrent Skipped!\n\n{name}", "warning")
                return

            if hasattr(torrent_url, 'size') and torrent_url.size:
                if is_torrent_oversized(str(torrent_url.size), max_size_gb=4.5):
                    await rep.report(f"Torrent Skipped! - Size exceeds 4.5GB limit\n\n{name}", "warning")
                    return

            await rep.report(f"New Anime Torrent Found!\n\n{name}", "info")
            cleaned_name = clean_anime_title(name)
            channel_to_use = target_channel if destination_channel is not None else await get_or_create_anime_channel(name, aniInfo)

            channel_valid = False
            for attempt in range(3):
                if await validate_channel_id(channel_to_use):
                    channel_valid = True
                    break
                await asyncio.sleep(2)

            if not channel_valid:
                await rep.report(f"Final channel {channel_to_use} is invalid after retries, using main channel", "error")
                channel_to_use = Var.MAIN_CHANNEL

            all_banners = await db.list_anime_banners()
            banner_url = None
            for banner_key, url in all_banners:
                if banner_key.lower() in name.lower():
                    banner_url = url
                    break

            if banner_url:
                photo_url = banner_url
            elif hasattr(Var, 'ANIME') and Var.ANIME in name:
                photo_url = Var.CUSTOM_BANNER
            else:
                photo_url = aniInfo.adata.get("poster_url", "https://i.ibb.co/NdG0PXdx/not-found.png")

            caption = await aniInfo.get_caption()
            try:
                fontchanger_status = await db.get_fontchanger()
                if fontchanger_status == "on":
                    caption = obfuscate_text_for_copyright(caption)
            except Exception as e:
                await rep.report(f"Error applying font changer: {e}", "warning")

            post_msg = None
            main_post = backup_post = None
            stat_msg = await bot.send_message(chat_id=Var.LOG_CHANNEL, text=f"<b>Processing:</b> {name}\nDownloading...")

            file_store_links = {}
            saved_file_ids = await db.getAnimeFileIds(ani_id, ep_no)
            buttons = []
            btns = []
            post_id = None
            for qual in ["480", "720", "1080"]:
                saved_msg_id = saved_file_ids.get(qual)
                if saved_msg_id:
                    try:
                        stored_msg = await bot.get_messages(
                            Var.FILE_STORE, message_ids=int(saved_msg_id)
                        )
                        if stored_msg and not getattr(stored_msg, "empty", False):
                            file_store_links[qual] = int(saved_msg_id)
                            await rep.report(
                                f"Resume: reusing existing {qual} upload for {name}; skipping encode.",
                                "info"
                            )
                            continue
                    except Exception as verify_error:
                        await rep.report(
                            f"Saved {qual} upload is unavailable; retrying this quality: {verify_error}",
                            "warning"
                        )

                rss_link = Var.RSS_LOW_END.get(qual)
                if not rss_link:
                    continue
                feed = await getfeed(rss_link)
                if not feed or not feed.get("link"):
                    continue

                await editMessage(stat_msg, f"<blockquote>â£ <b>Anime Name :</b> <b><i>{name}</i></b></blockquote>\n\n<pre><i>Downloading...</i></pre>")
                dl_path = await download_torrent(feed["link"])
                if not dl_path:
                    await editMessage(stat_msg, f"<blockquote>â£ <b>Anime Name :</b> <b><i>{name}</i></b></blockquote>\n\n<pre><i>Failed to download {qual}p</i></pre>")
                    continue

                if Var.LOW_END_RENAME:
                        editor = TextEditor(name)
                        filename = await aniInfo.get_upname(qual)
                        anime_format = aniInfo.adata.get("format", "").lower()
                        is_movie = anime_format == "movie"
                        await editMessage(stat_msg, f"<blockquote>â£ <b>Anime Name:</b> <b><i>{filename}</i></b></blockquote>\n\n<pre><i>Ready to Encode...</i></pre>")
                        await asleep(1.5)
                        await rep.report("Starting Encode...", "info")
                        try:
                            out_path = await FFEncoder(stat_msg, dl_path, filename, qual, is_movie=is_movie).start_encode()
                        except Exception as e:
                            await rep.report(f"Error: {e}, Cancelled, Retry Again !", "error")
                            await stat_msg.delete()
                            return
                        await rep.report("Successfully Compressed Now Going To Upload...", "info")
                        await editMessage(stat_msg, f"<blockquote>â£ <b>Anime Name:</b> <b><i>{filename}</i></b></blockquote>\n\n<pre><i>Ready to Upload...</i></pre>")
                        await asleep(1.5)
                        try:
                            msg = await TgUploader(stat_msg).upload(out_path, qual)
                        except Exception as e:
                            await rep.report(f"Error: {e}, Cancelled, Retry Again !", "error")
                            await stat_msg.delete()
                            return
                        await rep.report("Successfully Uploaded File into Channel...", "info")
                        msg_id = msg.id
                        file_store_links[qual] = msg_id
                        await db.saveAnimeFileId(ani_id, ep_no, qual, msg_id)
                        await db.saveAnime(ani_id, ep_no, qual, None)
                        saved_file_ids[qual] = msg_id
                        link = f"https://telegram.me/{Var.FILE_SHARE_BOT_USERNAME}?start={{}}".format(await encode('get-'+str(msg_id * abs(Var.FILE_STORE))))
                        if len(btns) != 0 and len(btns[-1]) == 1:
                            btns[-1].insert(1, InlineKeyboardButton(f"{btn_formatter[qual]}", url=link))
                        else:
                            btns.append([InlineKeyboardButton(f"{btn_formatter[qual]}", url=link)])
                        await db.saveAnime(ani_id, ep_no, qual, None)
                        bot_loop.create_task(extra_utils(msg_id, out_path))

                        gdrive_status = await db.get_gdrive_upload()
                        if gdrive_status == "on":
                            possible_names = await get_all_possible_anime_names(cleaned_name)
                            gdrive_link = None
                            for check_name in possible_names:
                                gdrive_link = await db.get_gdrive_mapping(check_name, qual)
                                if gdrive_link:
                                    try:
                                        from bot.core.gdrive import GdriveUploader
                                        await rep.report(f"Uploading to GDrive for {check_name} - {qual}p", "info")
                                        gdrive_uploader = GdriveUploader()
                                        await gdrive_uploader.upload_file(out_path, gdrive_link)
                                        await rep.report(f"Uploaded to GDrive for {check_name} - {qual}p", "info")
                                    except Exception as e:
                                        await rep.report(f"GDrive upload failed for {check_name} - {qual}p: {e}", "error")
                                    break
                else:
                    await editMessage(stat_msg, f"<blockquote>â£ <b>Anime Name :</b> <b><i>{name}</i></b></blockquote>\n\n<pre><i>Failed to upload {qual}p</i></pre>")

            quality_order = ["480", "720", "1080", "HDRi"]
            all_buttons = []

            for qual in quality_order:
                msg_id = file_store_links.get(qual)
                if not msg_id:
                    continue

                encoded = await encode(
                    "get-" + str(msg_id * abs(Var.FILE_STORE))
                )
                all_buttons.append(
                    InlineKeyboardButton(
                        text=btn_formatter[qual],
                        url=f"https://t.me/{Var.FILE_SHARE_BOT_USERNAME}?start={encoded}"
                    )
                )

            grouped_buttons = [
                all_buttons[i:i + 2]
                for i in range(0, len(all_buttons), 2)
            ]

            final_caption = await aniInfo.get_caption()
            try:
                fontchanger_status = await db.get_fontchanger()
                if fontchanger_status == "on":
                    final_caption = obfuscate_text_for_copyright(final_caption)
            except Exception as e:
                await rep.report(
                    f"Error applying font changer: {e}",
                    "warning"
                )

            final_markup = (
                InlineKeyboardMarkup(grouped_buttons)
                if grouped_buttons else None
            )

            required_low_end = ["480", "720", "1080", "HDRi"]
            missing_low_end = [q for q in required_low_end if q not in file_store_links]
            if missing_low_end:
                raise RuntimeError(
                    f"Low-end episode {name} is not ready to publish; missing qualities: {', '.join(missing_low_end)}"
                )

            final_post = await bot.send_photo(
                Var.MAIN_CHANNEL, photo=photo_url,
                caption=final_caption, reply_markup=final_markup
            )
            if not final_post or not getattr(final_post, "id", None):
                raise RuntimeError(f"Main Channel did not confirm post for {name}.")

            await db.saveAnimeMainPost(ani_id, ep_no, final_post.id)
            for uploaded_qual in file_store_links:
                await db.saveAnime(ani_id, ep_no, uploaded_qual, final_post.id)
            await db.markAnimeResumeComplete(ani_id, ep_no)
            if ani_id and ep_no:
                await db.mark_episode_completed(ani_id, ep_no)


            if stat_msg:
                await stat_msg.delete()
            ani_cache['completed'].add(episode_key)
            ani_cache['ongoing'].discard(episode_key)

    except Exception as e:
        if 'episode_key' in locals():
            ani_cache['ongoing'].discard(episode_key)
        await rep.report(f"Low-end processing error: {str(e)}", "error")

async def fetch_animes():
    await rep.report("Fetching Anime Started !!!", "info")
    seen_rss_links = {}
    while True:
        await asleep(15)
        mode, upload_mode = await asyncio.gather(db.get_mode(), db.get_upload_mode())
        if ani_cache.get('global_pause') and not ani_cache.get('manual_task'):
            continue
        if mode != "anime" or not ani_cache['fetch_animes']:
            continue
        try:
            # Scan every configured quality feed in both upload modes.
            # The main RSS list may contain only 1080p; omitting the 480p/720p
            # feeds caused scheduled releases and Sub/Dual variants to be missed.
            configured_feeds = list(Var.RSS_ITEMS_ANIME or [])
            quality_feeds = [
                Var.RSS_LOW_END.get(q)
                for q in ("480", "720", "1080")
                if Var.RSS_LOW_END.get(q)
            ]
            rss_urls = list(dict.fromkeys(
                url for url in configured_feeds + quality_feeds if url
            ))

            # Recover unfinished episodes from MongoDB before scanning fresh RSS.
            # This works even if the source entry has fallen out of the RSS window.
            recovered_links = set()
            resume_failed = False
            try:
                resume_tasks = await db.getAnimeResumeTasks()
                for resume_task in resume_tasks:
                    resume_name = resume_task.get("name")
                    resume_link = resume_task.get("torrent_url")
                    if not resume_name or not resume_link:
                        continue
                    recovered_links.add(resume_link)
                    await rep.report(
                        f"Resuming unfinished episode from saved checkpoint: {resume_name}",
                        "info"
                    )
                    # Do not advance to another episode until this saved episode
                    # completes. get_animes re-raises failures after preserving
                    # successful per-quality checkpoints.
                    await get_animes(resume_name, resume_link)
            except Exception as resume_error:
                resume_failed = True
                await rep.report(
                    f"Episode resume failed; holding the queue on this unfinished episode. "
                    f"It will retry on the next scan: {resume_error}",
                    "error"
                )

            if resume_failed:
                # Never start fresh RSS jobs while an earlier episode is unfinished.
                continue

            feeds_by_url = await asyncio.gather(*(getfeeds(url) for url in rss_urls))
            pending = []
            for rss_url, entries in zip(rss_urls, feeds_by_url):
                if not entries:
                    continue
                seen = seen_rss_links.setdefault(rss_url, set())
                # Process oldest unseen entry first so a burst of releases is not skipped.
                for entry in entries:
                    link = getattr(entry, "link", None)
                    title = getattr(entry, "title", None)
                    if not link or not title or link in seen or link in recovered_links:
                        continue
                    seen.add(link)
                    pending.append((title, link))
                # Bound memory while retaining a recent de-duplication window.
                if len(seen) > 500:
                    seen_rss_links[rss_url] = set(list(seen)[-250:])

            # One episode at a time: finish/retry the current item before advancing.
            for title, link in pending:
                try:
                    await get_animes(title, link)
                except Exception:
                    await rep.report(f"Episode processing failed; will retry on next RSS scan: {title}\\n{format_exc()}", "error")
                    # Make it eligible for the next scan instead of permanently consuming it.
                    for rss_url in rss_urls:
                        seen_rss_links.get(rss_url, set()).discard(link)
                    break
        except Exception as e:
            await rep.report(f"Anime fetch error: {str(e)}", "error")

async def get_or_create_anime_channel(name: str, aniInfo):
    try:
        base_anime_name = extract_base_anime_name(name)
        normalized_name = normalize_anime_name_for_search(name)
        
        await rep.report(f"Searching for existing channel for: {base_anime_name}", "info")
        await asleep(1.5)
        custom_channel = await db.get_anime_channel(normalized_name)
        if custom_channel:
            await rep.report(f"Found custom channel mapping: {custom_channel}", "info")
            return custom_channel

        raw_entry = await db.get_raw_anime_channel(normalized_name)
        if raw_entry is not None and 'channel_id' not in raw_entry:
            await rep.report(f"Found banner-only mapping for {normalized_name} (no channel_id)", "info")
            channel_creation = await db.get_channel_creation()
            if channel_creation and Var.USER_SESSION:
                await rep.report("Banner-only mapping found â creating channel because channel creation is enabled", "info")
                new_channel = await create_anime_channel(name, aniInfo)
                if new_channel:
                    await db.add_anime_channel_mapping(normalized_name, new_channel)
                    await rep.report(f"Created channel for banner-only mapping and updated DB: {new_channel}", "info")
                    return new_channel
                else:
                    await rep.report("Failed to create channel for banner-only mapping, falling back to main channel", "error")
                    return Var.MAIN_CHANNEL
            else:
                await rep.report("Banner-only mapping present but channel creation is disabled or no user session; using main channel", "info")
                return Var.MAIN_CHANNEL

        existing_channel = await find_existing_anime_channel(name)
        if existing_channel:
            await rep.report(f"Found existing channel for {base_anime_name}: {existing_channel}", "info")
            await db.add_anime_channel_mapping(normalized_name, existing_channel)
            return existing_channel
        
        channel_creation = await db.get_channel_creation()
        if not channel_creation or not Var.USER_SESSION:
            await rep.report("Channel creation disabled or no user session, using main channel", "info")
            return Var.MAIN_CHANNEL

        await rep.report(f"Creating new channel for: {base_anime_name}", "info")
        new_channel = await create_anime_channel(name, aniInfo)
        
        if new_channel:
            await db.add_anime_channel_mapping(normalized_name, new_channel)
            await rep.report(f"Successfully created and saved channel mapping for {base_anime_name}", "info")
            return new_channel
        else:
            await rep.report("Failed to create channel, using main channel", "error")
            return Var.MAIN_CHANNEL
            
    except Exception as e:
        await rep.report(f"Error in get_or_create_anime_channel: {e}", "error")
        return Var.MAIN_CHANNEL

async def create_anime_channel(name, aniInfo):
    try:
        if not Var.USER_SESSION:
            await rep.report("User session not available for channel creation", "error")
            return None

        from pyrogram import Client
        user_client = Client("user_session", session_string=Var.USER_SESSION, 
                           api_id=Var.API_ID, api_hash=Var.API_HASH)

        await user_client.start()

        anime_format = (aniInfo.adata.get("format", "") or "").lower()
        is_movie = anime_format == "movie" or (
            hasattr(aniInfo, "is_movie_title") and aniInfo.is_movie_title(name)
        )

        titles = aniInfo.adata.get("title", {})
        channel_name = titles.get("english") or titles.get("romaji") or clean_anime_title(name)
        title = channel_name
        status = aniInfo.adata.get("status", "Unknown").capitalize()
        genres = aniInfo.adata.get("genres", [])[:3]
        genres_formatted = ", ".join(genres) if genres else "Unknown"

        if is_movie:
            description = (
                f"â¢ Movie: {title}\n"
                f"â¢ Status: {status}\n"
                f"â¢ Genres: {genres_formatted}\n\n"
                f"Powered by @{Var.BOT_USERNAME}"
            )
        else:
            description = (
                f"â¢ Anime: {title}\n"
                f"â¢ Status: {status}\n"
                f"â¢ Genres: {genres_formatted}\n\n"
                f"Powered by @{Var.BOT_USERNAME}"
            )

        created = await user_client.create_channel(channel_name, description)
        channel_id = created.id

        poster_url = (
            aniInfo.adata.get("coverImage", {}).get("large")
            or aniInfo.adata.get("coverImage", {}).get("medium")
            or aniInfo.adata.get("coverImage", {}).get("small")
        )
        if poster_url:
            filename = f"/tmp/{channel_id}_logo.jpg"
            filename = download_image(poster_url, filename)
            if filename:
                try:
                    await user_client.set_chat_photo(channel_id, photo=filename)
                    print(f"Set channel photo for {channel_id} successfully!")
                    remove(filename)
                except Exception as e:
                    print(f"Failed to set channel photo: {e}")
                    await rep.report(f"Failed to set channel photo: {e}", "warning")
            else:
                print("Image file was not downloaded or does not exist.")
                await rep.report(f"Image file was not downloaded or does not exist.", "warning")
        else:
            print("No poster URL found in AniList data.")
            await rep.report(f"No poster URL found in AniList data.", "warning")

        try:
            from pyrogram.types import ChatPrivileges
            await user_client.promote_chat_member(
                channel_id,
                Var.CREATION_USERNAME,
                privileges=ChatPrivileges(
                    can_post_messages=True,
                    can_edit_messages=True,
                    can_delete_messages=True,
                    can_invite_users=True,
                    can_change_info=True,
                    can_pin_messages=True,
                    can_manage_chat=True,
                    can_manage_video_chats=False,
                    is_anonymous=False
                )
            )
            await rep.report(f"Successfully added and promoted bot in channel", "info")
        except Exception as e:
            await rep.report(f"Failed to add/promote bot in channel: {e}", "error")

        try:
            titles = aniInfo.adata.get("title", {})
            genres = ', '.join(aniInfo.adata.get("genres", [])[:3])
            anime_type = aniInfo.adata.get("format", "Unknown")
            avg_rating = aniInfo.adata.get("averageScore", "N/A")
            status = aniInfo.adata.get("status", "Unknown")
            start_date = aniInfo.adata.get("startDate", {})
            end_date = aniInfo.adata.get("endDate", {})
            runtime = aniInfo.adata.get("duration", "Unknown")
            episodes = aniInfo.adata.get("episodes", "Unknown")
            desc = aniInfo.adata.get("description", "No description available").replace("<br>", "").replace("<i>", "").replace("</i>", "").strip()
            desc = (desc[:200] + "...") if len(desc) > 200 else desc 
            site_url = aniInfo.adata.get("siteUrl", "https://anilist.co")
            media_id = aniInfo.adata.get("id")

            english = titles.get("english", "Unknown")
            romaji = titles.get("romaji", "Unknown")
            display_title = english if english != "Unknown" else romaji

            graphic_poster_url = f"https://img.anili.st/media/{media_id}"

            import aiohttp
            async with aiohttp.ClientSession() as session:
                async with session.head(graphic_poster_url) as resp:
                    if resp.status != 200:
                        graphic_poster_url = poster_url or "https://imgs.search.brave.com/33oSQBqhBoRB6akjKPud5oFd-PxnMFEm1AjnBTS2ZhE/rs:fit:860:0:0:0/g:ce/aHR0cHM6Ly9pbWcu/ZnJlZXBpay5jb20v/dmVjdG9yLXByZW1p/dW0vaWx1c3RyYWNp/b24tYW5pbWUtZXJy/b3ItNDA0LXBhZ2lu/YS1uby1lbmNvbnRy/YWRhXzE1MDk3Mi0y/NTY0LmpwZw"

            if is_movie:
                caption = f"""<b><blockquote>{display_title}</blockquote>

<blockquote>â£ Genres : {genres}
â£ Type : {anime_type}
â£ Average Rating : {avg_rating}
â£ Status : {status}
â£ Release Date : {start_date.get("year", '')}-{start_date.get("month", '')}-{start_date.get("day", '')}
â£ Duration : {runtime} minutes</blockquote>
<blockquote expandable>â£ Synopsis : <i>{desc}</i></blockquote expandable>
</b>"""
            else:
                caption = f"""<b><blockquote>{display_title}</blockquote>

<blockquote>â£ Genres : {genres}
â£ Type : {anime_type}
â£ Average Rating : {avg_rating}
â£ Status : {status}
â£ First aired : {start_date.get("year", '')}-{start_date.get("month", '')}-{start_date.get("day", '')}
â£ Last aired : {end_date.get("year", '')}-{end_date.get("month", '')}-{end_date.get("day", '')}
â£ Runtime : {runtime} minutes
â£ No of episodes : {episodes}</blockquote>
<blockquote expandable>â£ Synopsis : <i>{desc}</i></blockquote expandable>
</b>"""

            await user_client.send_photo(
                chat_id=channel_id,
                photo=graphic_poster_url,
                caption=caption
            )

            STICKER_ID = "CAACAgUAAxkBAAIERmhruO6M5RpLtZjb2yrvPJxTuw0IAAIzEwACTrLwVSdrhgIPuK1TNgQ"
            await user_client.send_sticker(channel_id, STICKER_ID)

            await rep.report("Intro poster, caption, and sticker sent to channel", "info")

        except Exception as e:
            await rep.report(f"Failed to send intro content: {e}", "warning")

        await db.add_anime_channel_mapping(channel_name, channel_id)

        await asleep(2)

        await user_client.stop()

        await rep.report(f"Successfully created channel: {channel_name} (ID: {channel_id})", "info")
        return channel_id

    except Exception as e:
        await rep.report(f"Failed to create anime channel: {e}", "error")
        return None


async def build_anime_soul_poster(anime_info, anime_name, output_path, episode_label=None):
    """Create the ANIME SOUL split-screen streaming thumbnail (16:9)."""
    import io
    import textwrap
    from PIL import Image, ImageDraw, ImageFont, ImageOps, ImageFilter, ImageEnhance

    data = anime_info.adata or {}
    titles = data.get("title") or {}
    title = titles.get("english") or titles.get("romaji") or anime_name

    def clean_value(value, default=""):
        if isinstance(value, list):
            value = value[0] if value else default
        return str(value or default).strip()

    season = clean_value(anime_info.pdata.get("anime_season"), "01")
    episode = clean_value(episode_label or anime_info.pdata.get("episode_number"), "01")
    try:
        season = str(int(season))
    except Exception:
        pass
    try:
        episode = str(int(episode)).zfill(2)
    except Exception:
        pass

    cover_data = data.get("coverImage") or {}
    cover_url = cover_data.get("extraLarge") or cover_data.get("large") or data.get("poster_url")
    banner_url = data.get("bannerImage")
    # Prefer the portrait cover for the large poster panel; use banner if cover is unavailable.
    artwork_url = cover_url or banner_url
    if not artwork_url:
        await rep.report("ANIME SOUL split-screen thumbnail skipped: AniList has no artwork URL.", "warning")
        return None

    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(25.0, connect=10.0),
            follow_redirects=True,
        ) as client:
            response = await client.get(artwork_url)
            response.raise_for_status()
            art = Image.open(io.BytesIO(response.content)).convert("RGB")
    except Exception as exc:
        await rep.report(f"ANIME SOUL artwork download failed: {exc}", "warning")
        return None

    W, H = 1600, 900
    split_x = 690
    art = ImageEnhance.Color(art).enhance(1.08)
    art = ImageEnhance.Contrast(art).enhance(1.04)

    # Left: full-height poster artwork, cropped to fill without stretching.
    left_art = ImageOps.fit(
        art, (split_x, H), method=Image.Resampling.LANCZOS,
        centering=(0.5, 0.45),
    )

    # Right: same anime artwork, blurred and washed out under a translucent light panel.
    right_art = ImageOps.fit(
        art, (W - split_x, H), method=Image.Resampling.LANCZOS,
        centering=(0.5, 0.35),
    ).filter(ImageFilter.GaussianBlur(16))
    right_art = ImageEnhance.Brightness(right_art).enhance(1.8)
    right_art = ImageEnhance.Color(right_art).enhance(0.45)

    canvas = Image.new("RGB", (W, H), (245, 246, 250))
    canvas.paste(left_art, (0, 0))
    canvas.paste(right_art, (split_x, 0))
    overlay = Image.new("RGBA", (W - split_x, H), (250, 250, 253, 222))
    canvas.paste(overlay, (split_x, 0), overlay)
    draw = ImageDraw.Draw(canvas)

    regular_candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf",
    ]
    bold_candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf",
    ]
    def font(size, bold=False):
        for path in (bold_candidates if bold else regular_candidates):
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                continue
        return ImageFont.load_default()

    def fit_line(text, fnt, max_width):
        text = str(text)
        while text and draw.textbbox((0, 0), text, font=fnt)[2] > max_width:
            text = text[:-2].rstrip() + "…"
        return text

    def wrapped(text, fnt, max_width, max_lines):
        words = re.sub(r"\\s+", " ", str(text or "")).split()
        lines, current = [], ""
        for word in words:
            candidate = (current + " " + word).strip()
            if draw.textbbox((0, 0), candidate, font=fnt)[2] <= max_width:
                current = candidate
            else:
                if current:
                    lines.append(current)
                current = word
            if len(lines) >= max_lines:
                break
        if current and len(lines) < max_lines:
            lines.append(current)
        if len(lines) == max_lines and len(words) > sum(len(x.split()) for x in lines):
            lines[-1] = fit_line(lines[-1] + "…", fnt, max_width)
        return lines

    def wrap_complete(text, fnt, max_width):
        """Wrap every title word; never drop the tail of a long AniList title."""
        words = re.sub(r"\\s+", " ", str(text or "")).split()
        lines, current = [], ""
        for word in words:
            candidate = (current + " " + word).strip()
            if draw.textbbox((0, 0), candidate, font=fnt)[2] <= max_width:
                current = candidate
            else:
                if current:
                    lines.append(current)
                current = word
        if current:
            lines.append(current)
        return lines

    # Left poster branding and title overlay.
    left_overlay = Image.new("RGBA", (split_x, H), (0, 0, 0, 0))
    left_draw = ImageDraw.Draw(left_overlay)
    for y in range(560, H):
        alpha = int(205 * ((y - 560) / (H - 560)))
        left_draw.line((0, y, split_x, y), fill=(0, 0, 0, alpha))
    canvas.paste(left_overlay, (0, 0), left_overlay)
    draw = ImageDraw.Draw(canvas)

    draw.rounded_rectangle((34, 30, 330, 90), radius=15, fill=(8, 12, 22), outline=(255,255,255), width=2)
    draw.text((55, 45), "ANIME SOUL", font=font(29, True), fill=(255,255,255))
    draw.text((235, 51), "/ STREAM", font=font(16, True), fill=(235,55,70))
    # Show the complete AniList title across lines instead of truncating it.
    left_title_font = font(38, True)
    left_title_lines = wrap_complete(str(title), left_title_font, split_x - 84)
    if len(left_title_lines) == 3:
        left_title_font = font(32, True)
        left_title_lines = wrap_complete(str(title), left_title_font, split_x - 84)
    left_title_y = 720 if len(left_title_lines) <= 2 else 690
    for title_line in left_title_lines:
        draw.text((42, left_title_y), title_line, font=left_title_font,
                  fill=(255,255,255), stroke_width=2, stroke_fill=(0,0,0))
        left_title_y += left_title_font.size + 8
    draw.text((48, 850), f"SEASON {season}   •   EPISODE {episode}",
              font=font(23, True), fill=(255,220,70))

    # Right-side streaming dashboard header and content geometry.
    rx = split_x + 58
    right_w = W - rx - 58
    draw.text((rx, 40), "ANIME SOUL", font=font(25, True), fill=(15,18,27))
    draw.text((rx+210, 45), "/ STREAM", font=font(18), fill=(210,35,55))
    nav = "HOME     ANIME     SCHEDULE     LIBRARY"
    nav_font = font(17, True)
    nav_width = draw.textbbox((0,0), nav, font=nav_font)[2]
    if nav_width < right_w:
        draw.text((W-58-nav_width, 48), nav, font=nav_font, fill=(35,38,48))

    # Wrap the complete AniList title instead of cutting it off with an ellipsis.
    title_font = font(50, True)
    title_lines = wrap_complete(str(title), title_font, right_w)
    if len(title_lines) == 3:
        title_font = font(42, True)
        title_lines = wrap_complete(str(title), title_font, right_w)
    title_y = 150
    for title_line in title_lines:
        draw.text((rx, title_y), title_line, font=title_font, fill=(8,10,18))
        title_y += title_font.size + 10

    rule_y = title_y + 8
    draw.rounded_rectangle((rx, rule_y, rx+right_w, rule_y+8), radius=4, fill=(25,92,190))
    pill_y = rule_y + 32
    draw.rounded_rectangle((rx, pill_y, rx+195, pill_y+56), radius=26, fill=(20,91,190))
    draw.text((rx+25, pill_y+13), f"SEASON {season}", font=font(23, True), fill=(255,255,255))
    draw.rounded_rectangle((rx+215, pill_y, rx+440, pill_y+56), radius=26, outline=(65,70,85), width=2, fill=(255,255,255))
    draw.text((rx+238, pill_y+13), f"EPISODE {episode}", font=font(23, True), fill=(18,20,28))
    draw.rounded_rectangle((rx+right_w-112, pill_y, rx+right_w, pill_y+56), radius=12, outline=(20,24,35), width=2)
    draw.text((rx+right_w-92, pill_y+13), "HD", font=font(25, True), fill=(18,20,28))

    # Place the AniList synopsis below the variable-height title block.
    synopsis = re.sub(r"<[^>]+>", " ", str(data.get("description") or "Discover the story in this anime."))
    synopsis = re.sub(r"\\s+", " ", synopsis).strip()
    syn_font = font(19)
    sy = pill_y + 82
    synopsis_lines = max(2, min(6, (735 - sy) // 29))
    for line in wrapped(synopsis, syn_font, right_w, synopsis_lines):
        draw.text((rx, sy), line, font=syn_font, fill=(35,38,48))
        sy += 29

    # Watch button.
    button_y = min(650, max(sy + 18, pill_y + 145))
    draw.rounded_rectangle((rx, button_y, rx+310, button_y+78), radius=38, fill=(12,14,20))
    draw.polygon([(rx+38,button_y+24),(rx+38,button_y+54),(rx+64,button_y+39)], fill=(255,255,255))
    draw.text((rx+83, button_y+22), "WATCH NOW", font=font(25, True), fill=(255,255,255))
    draw.ellipse((rx+340, button_y+2, rx+416, button_y+78), outline=(75,80,92), width=2)
    draw.text((rx+363, button_y+19), "☆", font=font(38), fill=(20,24,34))

    # Metadata row at the bottom.
    line_y = 770
    draw.line((rx, line_y, W-58, line_y), fill=(130,135,145), width=2)
    studio_nodes = (data.get("studios") or {}).get("nodes") or []
    studio = studio_nodes[0].get("name") if studio_nodes else "Not listed"
    year = (data.get("startDate") or {}).get("year") or data.get("seasonYear") or "—"
    genres = ", ".join((data.get("genres") or [])[:2]) or "Anime"
    status = str(data.get("status") or "—").replace("_", " ").title()
    metadata = [
        ("YEAR", str(year)),
        ("STUDIO", str(studio)),
        ("GENRES", genres),
        ("STATUS", status),
    ]
    col_w = right_w // 4
    for i, (label, value) in enumerate(metadata):
        x = rx + i * col_w
        draw.text((x, 795), label, font=font(14, True), fill=(100,105,115))
        draw.text((x, 823), fit_line(value, font(17, True), col_w-14), font=font(17, True), fill=(15,18,27))

    os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)
    canvas.save(output_path, "JPEG", quality=94, optimize=True, progressive=True)
    return output_path


async def get_animes(name, torrent, force=False):
    mode = await db.get_mode()
    if mode != "anime":
        await rep.report(f"Skipping {name} because mode is not anime (current mode: {mode})", "info")
        return

    try:
        cleaned_name = clean_anime_title(name)
        base_name = extract_base_anime_name(cleaned_name)
        normalized_name = normalize_anime_name_for_search(base_name)
        
        gdrive_status = await db.get_gdrive_upload()
        if gdrive_status == "on":
            print(f"Checking GDrive mapping for: {normalized_name}")
            await asleep(1.5)
            possible_names = await get_all_possible_anime_names(normalized_name)
            
            for check_name in possible_names:
                for quality in Var.QUALS:
                    gdrive_link = await db.get_gdrive_mapping(check_name, quality)
                    if gdrive_link:
                        await rep.report(f"Found GDrive mapping for {check_name} - {quality}p", "info")
                        await db.saveAnime(torrent, "1", quality, None, gdrive_link)
                        break
                    
        upload_mode = await db.get_upload_mode()
        print(f"get_animes: upload_mode={upload_mode}")
        if upload_mode == "low_end":
            print(f"get_animes: calling process_low_end for {name}")
            await process_low_end(name, torrent)
            return
    except Exception as e:
        await rep.report(f"Error checking upload mode: {str(e)}", "error")
        return

    if not await is_valid_torrent_url(torrent):
        await rep.report(f"Invalid or non-torrent URL for {name}: {torrent}", "error")
        return
    
    try:
        aniInfo = TextEditor(name)
        await aniInfo.load_info()
        ani_id, ep_no = aniInfo.adata.get('id'), aniInfo.pdata.get("episode_number")
        if isinstance(ep_no, list):
            ep_no = ep_no[0] if ep_no else None
        ep_no = str(ep_no) if ep_no else None

        # Cache state per anime episode, not per series. A series can have
        # many episodes; using ani_id alone incorrectly blocks later episodes.
        episode_key = f"{ani_id}:{ep_no or 'unknown'}"
        encoding_enabled = await db.get_encoding()
        if not force and episode_key in ani_cache['completed']:
            return
        if not force and episode_key in ani_cache['ongoing']:
            return
        ani_cache['ongoing'].add(episode_key)

        # If the Main Channel post already exists, never publish it twice.
        existing_main_post = await db.getAnimeMainPost(ani_id, ep_no)
        if existing_main_post:
            await db.markAnimeResumeComplete(ani_id, ep_no)
            ani_cache['completed'].add(episode_key)
            ani_cache['ongoing'].discard(episode_key)
            return

        # Keep the torrent source in MongoDB so a restart can rediscover this
        # episode even after it falls out of the RSS feed window.
        await db.saveAnimeResume(ani_id, ep_no, name, torrent)
        
        if force or not existing_main_post:
            
            if "[Batch]" in name:
                await rep.report(f"Torrent Skipped!\n{name}", "warning")
                return
            
            await rep.report(f"New Anime Torrent Found!\n{name}", "info")
            cleaned_name = clean_anime_title(name)
            channel_to_use = target_channel if destination_channel is not None else await get_or_create_anime_channel(name, aniInfo)
            
            channel_valid = False
            for attempt in range(3):
                if await validate_channel_id(channel_to_use):
                    channel_valid = True
                    break
                await asyncio.sleep(2)
            
            if not channel_valid:
                await rep.report(f"Final channel {channel_to_use} is invalid after retries, using main channel", "error")
                channel_to_use = Var.MAIN_CHANNEL
            
            post_msg = None
            photo_path = None
            all_banners = await db.list_anime_banners()
            banner_url = None
            
            for banner_key, url in all_banners:
                if banner_key.lower() in name.lower():
                    banner_url = url
                    break
            
            if banner_url:
                photo_url = banner_url
            elif hasattr(Var, 'ANIME') and Var.ANIME in name:
                photo_url = Var.CUSTOM_BANNER
            else:
                photo_url = aniInfo.adata.get("poster_url", "https://i.ibb.co/NdG0PXdx/not-found.png")
            
            caption = await aniInfo.get_caption()
            try:
                fontchanger_status = await db.get_fontchanger()
                if fontchanger_status == "on":
                    caption = obfuscate_text_for_copyright(caption)
            except Exception as e:
                await rep.report(f"Error applying font changer: {e}", "warning")
            
            try:
                poster_path = f"thumbs/anime_soul_{aniInfo.adata.get('id') or hashlib.md5(cleaned_name.encode()).hexdigest()}.jpg"
                photo_path = await build_anime_soul_poster(aniInfo, cleaned_name, poster_path)
            except Exception as poster_error:
                await rep.report(f"ANIME SOUL poster builder failed; using original artwork: {poster_error}", "warning")
                photo_path = None
            post_msg = None
            stat_msg = await bot.send_message(chat_id=Var.LOG_CHANNEL, text=f"<b>Processing:</b> {name}\nDownloading...")
            
            dl_path = await download_torrent(torrent, name)
            if not dl_path or not ospath.exists(dl_path):
                await rep.report(f"File Download Incomplete for {name}, Try Again", "error")
                await stat_msg.delete()
                return
            
            post_id = int(datetime.datetime.now().timestamp() * 1000000)
            ffEvent = Event()
            ff_queued[post_id] = ffEvent
            
            if ffLock.locked():
                await editMessage(stat_msg, f"<blockquote>â£ <b>Anime Name :</b> <b><i>{name}</i></b></blockquote>\n\n<pre><i>Queued to Encode...</i></pre>")
                await rep.report("Added Task to Queue...", "info")
            
            await ffQueue.put(post_id)
            await ffEvent.wait()
            await ffLock.acquire()
            try:
                btns = []
                uploaded_qualities = []
                required_qualities = list(Var.QUALS) if encoding_enabled else ["HDRi"]
                saved_file_ids = await db.getAnimeFileIds(ani_id, ep_no)

                async def add_quality_button(qual, msg_id):
                    link = f"https://telegram.me/{Var.FILE_SHARE_BOT_USERNAME}?start={{}}".format(
                        await encode('get-' + str(int(msg_id) * abs(Var.FILE_STORE)))
                    )
                    label = RAW_BTN if qual == "HDRi" else btn_formatter.get(qual, qual + "p")
                    button = InlineKeyboardButton(label, url=link)
                    if btns and len(btns[-1]) == 1:
                        btns[-1].append(button)
                    else:
                        btns.append([button])

                for qual in required_qualities:
                    # Reuse a quality that was already uploaded before the last
                    # crash. Verify the message still exists in FILE_STORE.
                    saved_msg_id = saved_file_ids.get(qual)
                    if saved_msg_id:
                        try:
                            stored_msg = await bot.get_messages(
                                Var.FILE_STORE, message_ids=int(saved_msg_id)
                            )
                            if stored_msg and not getattr(stored_msg, "empty", False):
                                await add_quality_button(qual, saved_msg_id)
                                uploaded_qualities.append(qual)
                                await rep.report(
                                    f"Resume: reusing existing {qual} upload for {name}; skipping encode.",
                                    "info"
                                )
                                continue
                        except Exception as verify_error:
                            await rep.report(
                                f"Saved {qual} message {saved_msg_id} is unavailable; re-uploading this quality: {verify_error}",
                                "warning"
                            )

                    filename = await aniInfo.get_upname(qual)
                    anime_format = aniInfo.adata.get("format", "").lower()
                    is_movie = anime_format == "movie"
                    await editMessage(
                        stat_msg,
                        f"<blockquote>‣ <b>Anime Name :</b> <b><i>{name}</i></b></blockquote>\n\n"
                        f"<pre><i>Encoding {qual}...</i></pre>"
                    )
                    await rep.report(f"Starting Encode for {qual}...", "info")

                    out_path = await FFEncoder(
                        stat_msg, dl_path, filename, qual, is_movie=is_movie
                    ).start_encode()
                    if not out_path or not ospath.exists(out_path):
                        raise RuntimeError(
                            f"{qual} encoding failed for {name}; earlier uploaded qualities are saved and will be reused on retry."
                        )

                    await editMessage(
                        stat_msg,
                        f"<blockquote>‣ <b>Anime Name :</b> <b><i>{filename}</i></b></blockquote>\n\n"
                        f"<pre><i>Uploading {qual}...</i></pre>"
                    )
                    msg = await TgUploader(stat_msg).upload(out_path, qual)
                    if not msg or not getattr(msg, "id", None):
                        raise RuntimeError(f"Telegram did not confirm {qual} upload for {name}.")

                    # Persist immediately after Telegram confirms the upload.
                    await db.saveAnimeFileId(ani_id, ep_no, qual, msg.id)
                    await db.saveAnime(ani_id, ep_no, qual, None)
                    saved_file_ids[qual] = msg.id
                    await add_quality_button(qual, msg.id)
                    uploaded_qualities.append(qual)
                    await rep.report(f"Successfully uploaded and checkpointed {qual} for {name}.", "info")
                    bot_loop.create_task(extra_utils(msg.id, out_path))

            finally:
                ffLock.release()
            
            await stat_msg.delete()
            if btns:
                markup = InlineKeyboardMarkup(btns)
                # Telegram may temporarily rate-limit the Main Channel post.
                # Retry the publish step without re-uploading the already stored files.
                last_publish_error = None
                for publish_attempt in range(5):
                    try:
                        if photo_path and ospath.exists(photo_path):
                            with open(photo_path, 'rb') as photo_file:
                                post_msg = await bot.send_photo(
                                    Var.MAIN_CHANNEL, photo=photo_file,
                                    caption=caption, reply_markup=markup
                                )
                        else:
                            post_msg = await bot.send_photo(
                                Var.MAIN_CHANNEL, photo=photo_url,
                                caption=caption, reply_markup=markup
                            )
                        last_publish_error = None
                        break
                    except FloodWait as flood:
                        wait_seconds = max(1, int(flood.value) + 1)
                        await rep.report(
                            f"Main Channel FLOOD_WAIT: retrying publish in {wait_seconds}s "
                            f"(attempt {publish_attempt + 1}/5).", "warning"
                        )
                        await asyncio.sleep(wait_seconds)
                        last_publish_error = flood
                    except Exception as publish_error:
                        last_publish_error = publish_error
                        break

                if last_publish_error is not None or post_msg is None:
                    raise RuntimeError(
                        f"Failed to publish completed episode to Main Channel: {last_publish_error}"
                    )

                # Persist the Main Channel post ID immediately after send succeeds.
                await db.saveAnimeMainPost(ani_id, ep_no, post_msg.id)
                for uploaded_qual in uploaded_qualities:
                    await db.saveAnime(ani_id, ep_no, uploaded_qual, post_msg.id)

                await db.markAnimeResumeComplete(ani_id, ep_no)
                # Episode upload completed. Do not send a standalone sticker;
                # selected-channel uploads must not create extra Main Channel posts.

                # Mark complete only after the Main Channel post exists.
                ani_cache['completed'].add(episode_key)
                ani_cache['ongoing'].discard(episode_key)
            else:
                await rep.report(f"No qualities uploaded for {name}; no Main Channel post sent", "warning")
                raise RuntimeError(f"No qualities uploaded for {name}; episode remains retryable")

            if encoding_enabled:
                await aioremove(dl_path)
        else:
            # Existing Main Channel post is already recorded.
            await db.markAnimeResumeComplete(ani_id, ep_no)
            ani_cache['completed'].add(episode_key)
    except Exception as error:
        if 'episode_key' in locals():
            ani_cache['ongoing'].discard(episode_key)
        await rep.report(format_exc(), "error")
        # Propagate the failure to fetch_animes so it does not mark this
        # episode as handled and advance to the next RSS item.
        raise

async def extra_utils(msg_id, out_path):
    try:
        msg = await bot.get_messages(Var.FILE_STORE, message_ids=msg_id)

        if hasattr(Var, 'BACKUP_FILE_STORE') and Var.BACKUP_FILE_STORE != 0:
            for chat_id in str(Var.BACKUP_FILE_STORE).split():
                try:
                    await msg.copy(int(chat_id))
                except Exception as e:
                    # BACKUP_FILE_STORE is an optional mirror, not the primary
                    # FILE_STORE upload. An invalid/unreachable mirror must
                    # never make a successfully uploaded episode look failed.
                    error_text = str(e)
                    if "CHANNEL_INVALID" in error_text or "PEER_ID_INVALID" in error_text:
                        LOGS.warning(
                            "Optional BACKUP_FILE_STORE %s is not a valid Telegram peer "
                            "for this bot session; primary FILE_STORE upload is unaffected.",
                            chat_id,
                        )
                    else:
                        await rep.report(
                            f"Optional backup to {chat_id} failed; primary FILE_STORE "
                            f"upload is unaffected: {error_text}",
                            "warning",
                        )
    except Exception as e:
        await rep.report(f"Error in extra_utils: {e}", "error")

def safe_dirname(name):
    return re.sub(r'[\\/*?:"<>|\'\n\r\t]', '_', name)

async def download_torrent(torrent_url, name=""):
    try:
        unique_dir = generate_unique_dir(name, torrent_url)
        
        if os.path.exists(unique_dir):
            shutil.rmtree(unique_dir)
        os.makedirs(unique_dir, exist_ok=True)
        
        downloader = TorDownloader(unique_dir)
        dl_path = await downloader.download(torrent_url)
        
        if not dl_path or not os.path.exists(dl_path):
            await rep.report(f"Failed to download torrent: {torrent_url}", "error")
            return None
        
        print(f"Download directory contents: {os.listdir(unique_dir)}")
        print(f"Successfully downloaded to: {dl_path}")
        return dl_path
    except Exception as e:
        await rep.report(f"Download error: {str(e)}", "error")
        return None

async def upload_file(file_path, quality):
    try:
        uploader = TgUploader() 
        msg = await uploader.upload(file_path, quality)
        return msg
    except Exception as e:
        await rep.report(f"Upload error: {str(e)}", "error")
        return None

async def process_low_end(name, torrent_url, force=False):
    try:
        aniInfo = TextEditor(name)
        await aniInfo.load_info()
        ani_id, ep_no = aniInfo.adata.get('id'), aniInfo.pdata.get("episode_number")
        if isinstance(ep_no, list):
            ep_no = ep_no[0] if ep_no else None
        ep_no = str(ep_no) if ep_no else None

        encoding_enabled = await db.get_encoding()
        episode_key = f"{ani_id}:{ep_no or 'unknown'}"
        if not force and episode_key in ani_cache['completed']:
            return
        if not force and episode_key in ani_cache['ongoing']:
            return
        ani_cache['ongoing'].add(episode_key)

        existing_main_post = await db.getAnimeMainPost(ani_id, ep_no)
        if existing_main_post:
            await db.markAnimeResumeComplete(ani_id, ep_no)
            ani_cache['completed'].add(episode_key)
            ani_cache['ongoing'].discard(episode_key)
            return

        await db.saveAnimeResume(ani_id, ep_no, name, torrent_url)

        if force or (not (ani_data := await db.getAnime(ani_id)) \
            or (ani_data and not (qual_data := ani_data.get(ep_no))) \
            or (ani_data and qual_data and not all(qual for qual in qual_data.values()))):

            if "[Batch]" in name:
                await rep.report(f"Torrent Skipped!\n\n{name}", "warning")
                return

            if "(Batch)" in name:
                await rep.report(f"Torrent Skipped!\n\n{name}", "warning")
                return

            if hasattr(torrent_url, 'size') and torrent_url.size:
                if is_torrent_oversized(str(torrent_url.size), max_size_gb=4.5):
                    await rep.report(f"Torrent Skipped! - Size exceeds 4.5GB limit\n\n{name}", "warning")
                    return

            await rep.report(f"New Anime Torrent Found!\n\n{name}", "info")
            cleaned_name = clean_anime_title(name)
            channel_to_use = target_channel if destination_channel is not None else await get_or_create_anime_channel(name, aniInfo)

            channel_valid = False
            for attempt in range(3):
                if await validate_channel_id(channel_to_use):
                    channel_valid = True
                    break
                await asyncio.sleep(2)

            if not channel_valid:
                await rep.report(f"Final channel {channel_to_use} is invalid after retries, using main channel", "error")
                channel_to_use = Var.MAIN_CHANNEL

            all_banners = await db.list_anime_banners()
            banner_url = None
            for banner_key, url in all_banners:
                if banner_key.lower() in name.lower():
                    banner_url = url
                    break

            if banner_url:
                photo_url = banner_url
            elif hasattr(Var, 'ANIME') and Var.ANIME in name:
                photo_url = Var.CUSTOM_BANNER
            else:
                photo_url = aniInfo.adata.get("poster_url", "https://i.ibb.co/NdG0PXdx/not-found.png")

            caption = await aniInfo.get_caption()
            try:
                fontchanger_status = await db.get_fontchanger()
                if fontchanger_status == "on":
                    caption = obfuscate_text_for_copyright(caption)
            except Exception as e:
                await rep.report(f"Error applying font changer: {e}", "warning")

            post_msg = None
            main_post = backup_post = None
            stat_msg = await bot.send_message(chat_id=Var.LOG_CHANNEL, text=f"<b>Processing:</b> {name}\nDownloading...")

            file_store_links = {}
            saved_file_ids = await db.getAnimeFileIds(ani_id, ep_no)
            buttons = []
            btns = []
            post_id = None
            for qual in ["480", "720", "1080"]:
                saved_msg_id = saved_file_ids.get(qual)
                if saved_msg_id:
                    try:
                        stored_msg = await bot.get_messages(
                            Var.FILE_STORE, message_ids=int(saved_msg_id)
                        )
                        if stored_msg and not getattr(stored_msg, "empty", False):
                            file_store_links[qual] = int(saved_msg_id)
                            await rep.report(
                                f"Resume: reusing existing {qual} upload for {name}; skipping encode.",
                                "info"
                            )
                            continue
                    except Exception as verify_error:
                        await rep.report(
                            f"Saved {qual} upload is unavailable; retrying this quality: {verify_error}",
                            "warning"
                        )

                rss_link = Var.RSS_LOW_END.get(qual)
                if not rss_link:
                    continue
                feed = await getfeed(rss_link)
                if not feed or not feed.get("link"):
                    continue

                await editMessage(stat_msg, f"<blockquote>â£ <b>Anime Name :</b> <b><i>{name}</i></b></blockquote>\n\n<pre><i>Downloading...</i></pre>")
                dl_path = await download_torrent(feed["link"])
                if not dl_path:
                    await editMessage(stat_msg, f"<blockquote>â£ <b>Anime Name :</b> <b><i>{name}</i></b></blockquote>\n\n<pre><i>Failed to download {qual}p</i></pre>")
                    continue

                if Var.LOW_END_RENAME:
                        editor = TextEditor(name)
                        filename = await aniInfo.get_upname(qual)
                        anime_format = aniInfo.adata.get("format", "").lower()
                        is_movie = anime_format == "movie"
                        await editMessage(stat_msg, f"<blockquote>â£ <b>Anime Name:</b> <b><i>{filename}</i></b></blockquote>\n\n<pre><i>Ready to Encode...</i></pre>")
                        await asleep(1.5)
                        await rep.report("Starting Encode...", "info")
                        try:
                            out_path = await FFEncoder(stat_msg, dl_path, filename, qual, is_movie=is_movie).start_encode()
                        except Exception as e:
                            await rep.report(f"Error: {e}, Cancelled, Retry Again !", "error")
                            await stat_msg.delete()
                            return
                        await rep.report("Successfully Compressed Now Going To Upload...", "info")
                        await editMessage(stat_msg, f"<blockquote>â£ <b>Anime Name:</b> <b><i>{filename}</i></b></blockquote>\n\n<pre><i>Ready to Upload...</i></pre>")
                        await asleep(1.5)
                        try:
                            msg = await TgUploader(stat_msg).upload(out_path, qual)
                        except Exception as e:
                            await rep.report(f"Error: {e}, Cancelled, Retry Again !", "error")
                            await stat_msg.delete()
                            return
                        await rep.report("Successfully Uploaded File into Channel...", "info")
                        msg_id = msg.id
                        file_store_links[qual] = msg_id
                        await db.saveAnimeFileId(ani_id, ep_no, qual, msg_id)
                        await db.saveAnime(ani_id, ep_no, qual, None)
                        saved_file_ids[qual] = msg_id
                        link = f"https://telegram.me/{Var.FILE_SHARE_BOT_USERNAME}?start={{}}".format(await encode('get-'+str(msg_id * abs(Var.FILE_STORE))))
                        if len(btns) != 0 and len(btns[-1]) == 1:
                            btns[-1].insert(1, InlineKeyboardButton(f"{btn_formatter[qual]}", url=link))
                        else:
                            btns.append([InlineKeyboardButton(f"{btn_formatter[qual]}", url=link)])
                        await db.saveAnime(ani_id, ep_no, qual, None)
                        bot_loop.create_task(extra_utils(msg_id, out_path))

                        gdrive_status = await db.get_gdrive_upload()
                        if gdrive_status == "on":
                            possible_names = await get_all_possible_anime_names(cleaned_name)
                            gdrive_link = None
                            for check_name in possible_names:
                                gdrive_link = await db.get_gdrive_mapping(check_name, qual)
                                if gdrive_link:
                                    try:
                                        from bot.core.gdrive import GdriveUploader
                                        await rep.report(f"Uploading to GDrive for {check_name} - {qual}p", "info")
                                        gdrive_uploader = GdriveUploader()
                                        await gdrive_uploader.upload_file(out_path, gdrive_link)
                                        await rep.report(f"Uploaded to GDrive for {check_name} - {qual}p", "info")
                                    except Exception as e:
                                        await rep.report(f"GDrive upload failed for {check_name} - {qual}p: {e}", "error")
                                    break
                else:
                    await editMessage(stat_msg, f"<blockquote>â£ <b>Anime Name :</b> <b><i>{name}</i></b></blockquote>\n\n<pre><i>Failed to upload {qual}p</i></pre>")

            quality_order = ["480", "720", "1080", "HDRi"]
            all_buttons = []

            for qual in quality_order:
                msg_id = file_store_links.get(qual)
                if not msg_id:
                    continue

                encoded = await encode(
                    "get-" + str(msg_id * abs(Var.FILE_STORE))
                )
                all_buttons.append(
                    InlineKeyboardButton(
                        text=btn_formatter[qual],
                        url=f"https://t.me/{Var.FILE_SHARE_BOT_USERNAME}?start={encoded}"
                    )
                )

            grouped_buttons = [
                all_buttons[i:i + 2]
                for i in range(0, len(all_buttons), 2)
            ]

            final_caption = await aniInfo.get_caption()
            try:
                fontchanger_status = await db.get_fontchanger()
                if fontchanger_status == "on":
                    final_caption = obfuscate_text_for_copyright(final_caption)
            except Exception as e:
                await rep.report(
                    f"Error applying font changer: {e}",
                    "warning"
                )

            final_markup = (
                InlineKeyboardMarkup(grouped_buttons)
                if grouped_buttons else None
            )

            required_low_end = ["480", "720", "1080", "HDRi"]
            missing_low_end = [q for q in required_low_end if q not in file_store_links]
            if missing_low_end:
                raise RuntimeError(
                    f"Low-end episode {name} is not ready to publish; missing qualities: {', '.join(missing_low_end)}"
                )

            final_post = await bot.send_photo(
                Var.MAIN_CHANNEL, photo=photo_url,
                caption=final_caption, reply_markup=final_markup
            )
            if not final_post or not getattr(final_post, "id", None):
                raise RuntimeError(f"Main Channel did not confirm post for {name}.")

            await db.saveAnimeMainPost(ani_id, ep_no, final_post.id)
            for uploaded_qual in file_store_links:
                await db.saveAnime(ani_id, ep_no, uploaded_qual, final_post.id)
            await db.markAnimeResumeComplete(ani_id, ep_no)
            if ani_id and ep_no:
                await db.mark_episode_completed(ani_id, ep_no)


            if stat_msg:
                await stat_msg.delete()
            ani_cache['completed'].add(episode_key)
            ani_cache['ongoing'].discard(episode_key)

    except Exception as e:
        if 'episode_key' in locals():
            ani_cache['ongoing'].discard(episode_key)
        await rep.report(f"Low-end processing error: {str(e)}", "error")

async def fetch_animes():
    await rep.report("Fetching Anime Started !!!", "info")
    seen_rss_links = {}
    while True:
        await asleep(15)
        mode, upload_mode = await asyncio.gather(db.get_mode(), db.get_upload_mode())
        if ani_cache.get('global_pause') and not ani_cache.get('manual_task'):
            continue
        if mode != "anime" or not ani_cache['fetch_animes']:
            continue
        try:
            # Scan every configured quality feed in both upload modes.
            # The main RSS list may contain only 1080p; omitting the 480p/720p
            # feeds caused scheduled releases and Sub/Dual variants to be missed.
            configured_feeds = list(Var.RSS_ITEMS_ANIME or [])
            quality_feeds = [
                Var.RSS_LOW_END.get(q)
                for q in ("480", "720", "1080")
                if Var.RSS_LOW_END.get(q)
            ]
            rss_urls = list(dict.fromkeys(
                url for url in configured_feeds + quality_feeds if url
            ))

            # Recover unfinished episodes from MongoDB before scanning fresh RSS.
            # This works even if the source entry has fallen out of the RSS window.
            recovered_links = set()
            resume_failed = False
            try:
                resume_tasks = await db.getAnimeResumeTasks()
                for resume_task in resume_tasks:
                    resume_name = resume_task.get("name")
                    resume_link = resume_task.get("torrent_url")
                    if not resume_name or not resume_link:
                        continue
                    recovered_links.add(resume_link)
                    await rep.report(
                        f"Resuming unfinished episode from saved checkpoint: {resume_name}",
                        "info"
                    )
                    # Do not advance to another episode until this saved episode
                    # completes. get_animes re-raises failures after preserving
                    # successful per-quality checkpoints.
                    await get_animes(resume_name, resume_link)
            except Exception as resume_error:
                resume_failed = True
                await rep.report(
                    f"Episode resume failed; holding the queue on this unfinished episode. "
                    f"It will retry on the next scan: {resume_error}",
                    "error"
                )

            if resume_failed:
                # Never start fresh RSS jobs while an earlier episode is unfinished.
                continue

            feeds_by_url = await asyncio.gather(*(getfeeds(url) for url in rss_urls))
            pending = []
            for rss_url, entries in zip(rss_urls, feeds_by_url):
                if not entries:
                    continue
                seen = seen_rss_links.setdefault(rss_url, set())
                # Process oldest unseen entry first so a burst of releases is not skipped.
                for entry in entries:
                    link = getattr(entry, "link", None)
                    title = getattr(entry, "title", None)
                    if not link or not title or link in seen or link in recovered_links:
                        continue
                    seen.add(link)
                    pending.append((title, link))
                # Bound memory while retaining a recent de-duplication window.
                if len(seen) > 500:
                    seen_rss_links[rss_url] = set(list(seen)[-250:])

            # One episode at a time: finish/retry the current item before advancing.
            for title, link in pending:
                try:
                    await get_animes(title, link)
                except Exception:
                    await rep.report(f"Episode processing failed; will retry on next RSS scan: {title}\\n{format_exc()}", "error")
                    # Make it eligible for the next scan instead of permanently consuming it.
                    for rss_url in rss_urls:
                        seen_rss_links.get(rss_url, set()).discard(link)
                    break
        except Exception as e:
            await rep.report(f"Anime fetch error: {str(e)}", "error")

async def get_or_create_anime_channel(name: str, aniInfo):
    try:
        base_anime_name = extract_base_anime_name(name)
        normalized_name = normalize_anime_name_for_search(name)
        
        await rep.report(f"Searching for existing channel for: {base_anime_name}", "info")
        await asleep(1.5)
        custom_channel = await db.get_anime_channel(normalized_name)
        if custom_channel:
            await rep.report(f"Found custom channel mapping: {custom_channel}", "info")
            return custom_channel

        raw_entry = await db.get_raw_anime_channel(normalized_name)
        if raw_entry is not None and 'channel_id' not in raw_entry:
            await rep.report(f"Found banner-only mapping for {normalized_name} (no channel_id)", "info")
            channel_creation = await db.get_channel_creation()
            if channel_creation and Var.USER_SESSION:
                await rep.report("Banner-only mapping found â creating channel because channel creation is enabled", "info")
                new_channel = await create_anime_channel(name, aniInfo)
                if new_channel:
                    await db.add_anime_channel_mapping(normalized_name, new_channel)
                    await rep.report(f"Created channel for banner-only mapping and updated DB: {new_channel}", "info")
                    return new_channel
                else:
                    await rep.report("Failed to create channel for banner-only mapping, falling back to main channel", "error")
                    return Var.MAIN_CHANNEL
            else:
                await rep.report("Banner-only mapping present but channel creation is disabled or no user session; using main channel", "info")
                return Var.MAIN_CHANNEL

        existing_channel = await find_existing_anime_channel(name)
        if existing_channel:
            await rep.report(f"Found existing channel for {base_anime_name}: {existing_channel}", "info")
            await db.add_anime_channel_mapping(normalized_name, existing_channel)
            return existing_channel
        
        channel_creation = await db.get_channel_creation()
        if not channel_creation or not Var.USER_SESSION:
            await rep.report("Channel creation disabled or no user session, using main channel", "info")
            return Var.MAIN_CHANNEL

        await rep.report(f"Creating new channel for: {base_anime_name}", "info")
        new_channel = await create_anime_channel(name, aniInfo)
        
        if new_channel:
            await db.add_anime_channel_mapping(normalized_name, new_channel)
            await rep.report(f"Successfully created and saved channel mapping for {base_anime_name}", "info")
            return new_channel
        else:
            await rep.report("Failed to create channel, using main channel", "error")
            return Var.MAIN_CHANNEL
            
    except Exception as e:
        await rep.report(f"Error in get_or_create_anime_channel: {e}", "error")
        return Var.MAIN_CHANNEL

async def create_anime_channel(name, aniInfo):
    try:
        if not Var.USER_SESSION:
            await rep.report("User session not available for channel creation", "error")
            return None

        from pyrogram import Client
        user_client = Client("user_session", session_string=Var.USER_SESSION, 
                           api_id=Var.API_ID, api_hash=Var.API_HASH)

        await user_client.start()

        anime_format = (aniInfo.adata.get("format", "") or "").lower()
        is_movie = anime_format == "movie" or (
            hasattr(aniInfo, "is_movie_title") and aniInfo.is_movie_title(name)
        )

        titles = aniInfo.adata.get("title", {})
        channel_name = titles.get("english") or titles.get("romaji") or clean_anime_title(name)
        title = channel_name
        status = aniInfo.adata.get("status", "Unknown").capitalize()
        genres = aniInfo.adata.get("genres", [])[:3]
        genres_formatted = ", ".join(genres) if genres else "Unknown"

        if is_movie:
            description = (
                f"â¢ Movie: {title}\n"
                f"â¢ Status: {status}\n"
                f"â¢ Genres: {genres_formatted}\n\n"
                f"Powered by @{Var.BOT_USERNAME}"
            )
        else:
            description = (
                f"â¢ Anime: {title}\n"
                f"â¢ Status: {status}\n"
                f"â¢ Genres: {genres_formatted}\n\n"
                f"Powered by @{Var.BOT_USERNAME}"
            )

        created = await user_client.create_channel(channel_name, description)
        channel_id = created.id

        poster_url = (
            aniInfo.adata.get("coverImage", {}).get("large")
            or aniInfo.adata.get("coverImage", {}).get("medium")
            or aniInfo.adata.get("coverImage", {}).get("small")
        )
        if poster_url:
            filename = f"/tmp/{channel_id}_logo.jpg"
            filename = download_image(poster_url, filename)
            if filename:
                try:
                    await user_client.set_chat_photo(channel_id, photo=filename)
                    print(f"Set channel photo for {channel_id} successfully!")
                    remove(filename)
                except Exception as e:
                    print(f"Failed to set channel photo: {e}")
                    await rep.report(f"Failed to set channel photo: {e}", "warning")
            else:
                print("Image file was not downloaded or does not exist.")
                await rep.report(f"Image file was not downloaded or does not exist.", "warning")
        else:
            print("No poster URL found in AniList data.")
            await rep.report(f"No poster URL found in AniList data.", "warning")

        try:
            from pyrogram.types import ChatPrivileges
            await user_client.promote_chat_member(
                channel_id,
                Var.CREATION_USERNAME,
                privileges=ChatPrivileges(
                    can_post_messages=True,
                    can_edit_messages=True,
                    can_delete_messages=True,
                    can_invite_users=True,
                    can_change_info=True,
                    can_pin_messages=True,
                    can_manage_chat=True,
                    can_manage_video_chats=False,
                    is_anonymous=False
                )
            )
            await rep.report(f"Successfully added and promoted bot in channel", "info")
        except Exception as e:
            await rep.report(f"Failed to add/promote bot in channel: {e}", "error")

        try:
            titles = aniInfo.adata.get("title", {})
            genres = ', '.join(aniInfo.adata.get("genres", [])[:3])
            anime_type = aniInfo.adata.get("format", "Unknown")
            avg_rating = aniInfo.adata.get("averageScore", "N/A")
            status = aniInfo.adata.get("status", "Unknown")
            start_date = aniInfo.adata.get("startDate", {})
            end_date = aniInfo.adata.get("endDate", {})
            runtime = aniInfo.adata.get("duration", "Unknown")
            episodes = aniInfo.adata.get("episodes", "Unknown")
            desc = aniInfo.adata.get("description", "No description available").replace("<br>", "").replace("<i>", "").replace("</i>", "").strip()
            desc = (desc[:200] + "...") if len(desc) > 200 else desc 
            site_url = aniInfo.adata.get("siteUrl", "https://anilist.co")
            media_id = aniInfo.adata.get("id")

            english = titles.get("english", "Unknown")
            romaji = titles.get("romaji", "Unknown")
            display_title = english if english != "Unknown" else romaji

            graphic_poster_url = f"https://img.anili.st/media/{media_id}"

            import aiohttp
            async with aiohttp.ClientSession() as session:
                async with session.head(graphic_poster_url) as resp:
                    if resp.status != 200:
                        graphic_poster_url = poster_url or "https://imgs.search.brave.com/33oSQBqhBoRB6akjKPud5oFd-PxnMFEm1AjnBTS2ZhE/rs:fit:860:0:0:0/g:ce/aHR0cHM6Ly9pbWcu/ZnJlZXBpay5jb20v/dmVjdG9yLXByZW1p/dW0vaWx1c3RyYWNp/b24tYW5pbWUtZXJy/b3ItNDA0LXBhZ2lu/YS1uby1lbmNvbnRy/YWRhXzE1MDk3Mi0y/NTY0LmpwZw"

            if is_movie:
                caption = f"""<b><blockquote>{display_title}</blockquote>

<blockquote>â£ Genres : {genres}
â£ Type : {anime_type}
â£ Average Rating : {avg_rating}
â£ Status : {status}
â£ Release Date : {start_date.get("year", '')}-{start_date.get("month", '')}-{start_date.get("day", '')}
â£ Duration : {runtime} minutes</blockquote>
<blockquote expandable>â£ Synopsis : <i>{desc}</i></blockquote expandable>
</b>"""
            else:
                caption = f"""<b><blockquote>{display_title}</blockquote>

<blockquote>â£ Genres : {genres}
â£ Type : {anime_type}
â£ Average Rating : {avg_rating}
â£ Status : {status}
â£ First aired : {start_date.get("year", '')}-{start_date.get("month", '')}-{start_date.get("day", '')}
â£ Last aired : {end_date.get("year", '')}-{end_date.get("month", '')}-{end_date.get("day", '')}
â£ Runtime : {runtime} minutes
â£ No of episodes : {episodes}</blockquote>
<blockquote expandable>â£ Synopsis : <i>{desc}</i></blockquote expandable>
</b>"""

            await user_client.send_photo(
                chat_id=channel_id,
                photo=graphic_poster_url,
                caption=caption
            )

            STICKER_ID = "CAACAgUAAxkBAAIERmhruO6M5RpLtZjb2yrvPJxTuw0IAAIzEwACTrLwVSdrhgIPuK1TNgQ"
            await user_client.send_sticker(channel_id, STICKER_ID)

            await rep.report("Intro poster, caption, and sticker sent to channel", "info")

        except Exception as e:
            await rep.report(f"Failed to send intro content: {e}", "warning")

        await db.add_anime_channel_mapping(channel_name, channel_id)

        await asleep(2)

        await user_client.stop()

        await rep.report(f"Successfully created channel: {channel_name} (ID: {channel_id})", "info")
        return channel_id

    except Exception as e:
        await rep.report(f"Failed to create anime channel: {e}", "error")
        return None


async def build_anime_soul_poster(anime_info, anime_name, output_path, episode_label=None):
    """Create the ANIME SOUL split-screen streaming thumbnail (16:9)."""
    import io
    import textwrap
    from PIL import Image, ImageDraw, ImageFont, ImageOps, ImageFilter, ImageEnhance

    data = anime_info.adata or {}
    titles = data.get("title") or {}
    title = titles.get("english") or titles.get("romaji") or anime_name

    def clean_value(value, default=""):
        if isinstance(value, list):
            value = value[0] if value else default
        return str(value or default).strip()

    season = clean_value(anime_info.pdata.get("anime_season"), "01")
    episode = clean_value(episode_label or anime_info.pdata.get("episode_number"), "01")
    try:
        season = str(int(season))
    except Exception:
        pass
    try:
        episode = str(int(episode)).zfill(2)
    except Exception:
        pass

    cover_data = data.get("coverImage") or {}
    cover_url = cover_data.get("extraLarge") or cover_data.get("large") or data.get("poster_url")
    banner_url = data.get("bannerImage")
    # Prefer the portrait cover for the large poster panel; use banner if cover is unavailable.
    artwork_url = cover_url or banner_url
    if not artwork_url:
        await rep.report("ANIME SOUL split-screen thumbnail skipped: AniList has no artwork URL.", "warning")
        return None

    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(25.0, connect=10.0),
            follow_redirects=True,
        ) as client:
            response = await client.get(artwork_url)
            response.raise_for_status()
            art = Image.open(io.BytesIO(response.content)).convert("RGB")
    except Exception as exc:
        await rep.report(f"ANIME SOUL artwork download failed: {exc}", "warning")
        return None

    W, H = 1600, 900
    split_x = 690
    art = ImageEnhance.Color(art).enhance(1.08)
    art = ImageEnhance.Contrast(art).enhance(1.04)

    # Left: full-height poster artwork, cropped to fill without stretching.
    left_art = ImageOps.fit(
        art, (split_x, H), method=Image.Resampling.LANCZOS,
        centering=(0.5, 0.45),
    )

    # Right: same anime artwork, blurred and washed out under a translucent light panel.
    right_art = ImageOps.fit(
        art, (W - split_x, H), method=Image.Resampling.LANCZOS,
        centering=(0.5, 0.35),
    ).filter(ImageFilter.GaussianBlur(16))
    right_art = ImageEnhance.Brightness(right_art).enhance(1.8)
    right_art = ImageEnhance.Color(right_art).enhance(0.45)

    canvas = Image.new("RGB", (W, H), (245, 246, 250))
    canvas.paste(left_art, (0, 0))
    canvas.paste(right_art, (split_x, 0))
    overlay = Image.new("RGBA", (W - split_x, H), (250, 250, 253, 222))
    canvas.paste(overlay, (split_x, 0), overlay)
    draw = ImageDraw.Draw(canvas)

    regular_candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf",
    ]
    bold_candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf",
    ]
    def font(size, bold=False):
        for path in (bold_candidates if bold else regular_candidates):
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                continue
        return ImageFont.load_default()

    def fit_line(text, fnt, max_width):
        text = str(text)
        while text and draw.textbbox((0, 0), text, font=fnt)[2] > max_width:
            text = text[:-2].rstrip() + "…"
        return text

    def wrapped(text, fnt, max_width, max_lines):
        words = re.sub(r"\\s+", " ", str(text or "")).split()
        lines, current = [], ""
        for word in words:
            candidate = (current + " " + word).strip()
            if draw.textbbox((0, 0), candidate, font=fnt)[2] <= max_width:
                current = candidate
            else:
                if current:
                    lines.append(current)
                current = word
            if len(lines) >= max_lines:
                break
        if current and len(lines) < max_lines:
            lines.append(current)
        if len(lines) == max_lines and len(words) > sum(len(x.split()) for x in lines):
            lines[-1] = fit_line(lines[-1] + "…", fnt, max_width)
        return lines

    def wrap_complete(text, fnt, max_width):
        """Wrap every title word; never drop the tail of a long AniList title."""
        words = re.sub(r"\\s+", " ", str(text or "")).split()
        lines, current = [], ""
        for word in words:
            candidate = (current + " " + word).strip()
            if draw.textbbox((0, 0), candidate, font=fnt)[2] <= max_width:
                current = candidate
            else:
                if current:
                    lines.append(current)
                current = word
        if current:
            lines.append(current)
        return lines

    # Left poster branding and title overlay.
    left_overlay = Image.new("RGBA", (split_x, H), (0, 0, 0, 0))
    left_draw = ImageDraw.Draw(left_overlay)
    for y in range(560, H):
        alpha = int(205 * ((y - 560) / (H - 560)))
        left_draw.line((0, y, split_x, y), fill=(0, 0, 0, alpha))
    canvas.paste(left_overlay, (0, 0), left_overlay)
    draw = ImageDraw.Draw(canvas)

    draw.rounded_rectangle((34, 30, 330, 90), radius=15, fill=(8, 12, 22), outline=(255,255,255), width=2)
    draw.text((55, 45), "ANIME SOUL", font=font(29, True), fill=(255,255,255))
    draw.text((235, 51), "/ STREAM", font=font(16, True), fill=(235,55,70))
    # Show the complete AniList title across lines instead of truncating it.
    left_title_font = font(38, True)
    left_title_lines = wrap_complete(str(title), left_title_font, split_x - 84)
    if len(left_title_lines) == 3:
        left_title_font = font(32, True)
        left_title_lines = wrap_complete(str(title), left_title_font, split_x - 84)
    left_title_y = 720 if len(left_title_lines) <= 2 else 690
    for title_line in left_title_lines:
        draw.text((42, left_title_y), title_line, font=left_title_font,
                  fill=(255,255,255), stroke_width=2, stroke_fill=(0,0,0))
        left_title_y += left_title_font.size + 8
    draw.text((48, 850), f"SEASON {season}   •   EPISODE {episode}",
              font=font(23, True), fill=(255,220,70))

    # Right-side streaming dashboard header and content geometry.
    rx = split_x + 58
    right_w = W - rx - 58
    draw.text((rx, 40), "ANIME SOUL", font=font(25, True), fill=(15,18,27))
    draw.text((rx+210, 45), "/ STREAM", font=font(18), fill=(210,35,55))
    nav = "HOME     ANIME     SCHEDULE     LIBRARY"
    nav_font = font(17, True)
    nav_width = draw.textbbox((0,0), nav, font=nav_font)[2]
    if nav_width < right_w:
        draw.text((W-58-nav_width, 48), nav, font=nav_font, fill=(35,38,48))

    # Wrap the complete AniList title instead of cutting it off with an ellipsis.
    title_font = font(50, True)
    title_lines = wrap_complete(str(title), title_font, right_w)
    if len(title_lines) == 3:
        title_font = font(42, True)
        title_lines = wrap_complete(str(title), title_font, right_w)
    title_y = 150
    for title_line in title_lines:
        draw.text((rx, title_y), title_line, font=title_font, fill=(8,10,18))
        title_y += title_font.size + 10

    rule_y = title_y + 8
    draw.rounded_rectangle((rx, rule_y, rx+right_w, rule_y+8), radius=4, fill=(25,92,190))
    pill_y = rule_y + 32
    draw.rounded_rectangle((rx, pill_y, rx+195, pill_y+56), radius=26, fill=(20,91,190))
    draw.text((rx+25, pill_y+13), f"SEASON {season}", font=font(23, True), fill=(255,255,255))
    draw.rounded_rectangle((rx+215, pill_y, rx+440, pill_y+56), radius=26, outline=(65,70,85), width=2, fill=(255,255,255))
    draw.text((rx+238, pill_y+13), f"EPISODE {episode}", font=font(23, True), fill=(18,20,28))
    draw.rounded_rectangle((rx+right_w-112, pill_y, rx+right_w, pill_y+56), radius=12, outline=(20,24,35), width=2)
    draw.text((rx+right_w-92, pill_y+13), "HD", font=font(25, True), fill=(18,20,28))

    # Place the AniList synopsis below the variable-height title block.
    synopsis = re.sub(r"<[^>]+>", " ", str(data.get("description") or "Discover the story in this anime."))
    synopsis = re.sub(r"\\s+", " ", synopsis).strip()
    syn_font = font(19)
    sy = pill_y + 82
    synopsis_lines = max(2, min(6, (735 - sy) // 29))
    for line in wrapped(synopsis, syn_font, right_w, synopsis_lines):
        draw.text((rx, sy), line, font=syn_font, fill=(35,38,48))
        sy += 29

    # Watch button.
    button_y = min(650, max(sy + 18, pill_y + 145))
    draw.rounded_rectangle((rx, button_y, rx+310, button_y+78), radius=38, fill=(12,14,20))
    draw.polygon([(rx+38,button_y+24),(rx+38,button_y+54),(rx+64,button_y+39)], fill=(255,255,255))
    draw.text((rx+83, button_y+22), "WATCH NOW", font=font(25, True), fill=(255,255,255))
    draw.ellipse((rx+340, button_y+2, rx+416, button_y+78), outline=(75,80,92), width=2)
    draw.text((rx+363, button_y+19), "☆", font=font(38), fill=(20,24,34))

    # Metadata row at the bottom.
    line_y = 770
    draw.line((rx, line_y, W-58, line_y), fill=(130,135,145), width=2)
    studio_nodes = (data.get("studios") or {}).get("nodes") or []
    studio = studio_nodes[0].get("name") if studio_nodes else "Not listed"
    year = (data.get("startDate") or {}).get("year") or data.get("seasonYear") or "—"
    genres = ", ".join((data.get("genres") or [])[:2]) or "Anime"
    status = str(data.get("status") or "—").replace("_", " ").title()
    metadata = [
        ("YEAR", str(year)),
        ("STUDIO", str(studio)),
        ("GENRES", genres),
        ("STATUS", status),
    ]
    col_w = right_w // 4
    for i, (label, value) in enumerate(metadata):
        x = rx + i * col_w
        draw.text((x, 795), label, font=font(14, True), fill=(100,105,115))
        draw.text((x, 823), fit_line(value, font(17, True), col_w-14), font=font(17, True), fill=(15,18,27))

    os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)
    canvas.save(output_path, "JPEG", quality=94, optimize=True, progressive=True)
    return output_path


async def get_animes(name, torrent, force=False):
    mode = await db.get_mode()
    if mode != "anime":
        await rep.report(f"Skipping {name} because mode is not anime (current mode: {mode})", "info")
        return

    try:
        cleaned_name = clean_anime_title(name)
        base_name = extract_base_anime_name(cleaned_name)
        normalized_name = normalize_anime_name_for_search(base_name)
        
        gdrive_status = await db.get_gdrive_upload()
        if gdrive_status == "on":
            print(f"Checking GDrive mapping for: {normalized_name}")
            await asleep(1.5)
            possible_names = await get_all_possible_anime_names(normalized_name)
            
            for check_name in possible_names:
                for quality in Var.QUALS:
                    gdrive_link = await db.get_gdrive_mapping(check_name, quality)
                    if gdrive_link:
                        await rep.report(f"Found GDrive mapping for {check_name} - {quality}p", "info")
                        await db.saveAnime(torrent, "1", quality, None, gdrive_link)
                        break
                    
        upload_mode = await db.get_upload_mode()
        print(f"get_animes: upload_mode={upload_mode}")
        if upload_mode == "low_end":
            print(f"get_animes: calling process_low_end for {name}")
            await process_low_end(name, torrent)
            return
    except Exception as e:
        await rep.report(f"Error checking upload mode: {str(e)}", "error")
        return

    if not await is_valid_torrent_url(torrent):
        await rep.report(f"Invalid or non-torrent URL for {name}: {torrent}", "error")
        return
    
    try:
        aniInfo = TextEditor(name)
        await aniInfo.load_info()
        ani_id, ep_no = aniInfo.adata.get('id'), aniInfo.pdata.get("episode_number")
        if isinstance(ep_no, list):
            ep_no = ep_no[0] if ep_no else None
        ep_no = str(ep_no) if ep_no else None

        # Cache state per anime episode, not per series. A series can have
        # many episodes; using ani_id alone incorrectly blocks later episodes.
        episode_key = f"{ani_id}:{ep_no or 'unknown'}"
        encoding_enabled = await db.get_encoding()
        if not force and episode_key in ani_cache['completed']:
            return
        if not force and episode_key in ani_cache['ongoing']:
            return
        ani_cache['ongoing'].add(episode_key)

        # If the Main Channel post already exists, never publish it twice.
        existing_main_post = await db.getAnimeMainPost(ani_id, ep_no)
        if existing_main_post:
            await db.markAnimeResumeComplete(ani_id, ep_no)
            ani_cache['completed'].add(episode_key)
            ani_cache['ongoing'].discard(episode_key)
            return

        # Keep the torrent source in MongoDB so a restart can rediscover this
        # episode even after it falls out of the RSS feed window.
        await db.saveAnimeResume(ani_id, ep_no, name, torrent)
        
        if force or not existing_main_post:
            
            if "[Batch]" in name:
                await rep.report(f"Torrent Skipped!\n{name}", "warning")
                return
            
            await rep.report(f"New Anime Torrent Found!\n{name}", "info")
            cleaned_name = clean_anime_title(name)
            channel_to_use = target_channel if destination_channel is not None else await get_or_create_anime_channel(name, aniInfo)
            
            channel_valid = False
            for attempt in range(3):
                if await validate_channel_id(channel_to_use):
                    channel_valid = True
                    break
                await asyncio.sleep(2)
            
            if not channel_valid:
                await rep.report(f"Final channel {channel_to_use} is invalid after retries, using main channel", "error")
                channel_to_use = Var.MAIN_CHANNEL
            
            post_msg = None
            photo_path = None
            all_banners = await db.list_anime_banners()
            banner_url = None
            
            for banner_key, url in all_banners:
                if banner_key.lower() in name.lower():
                    banner_url = url
                    break
            
            if banner_url:
                photo_url = banner_url
            elif hasattr(Var, 'ANIME') and Var.ANIME in name:
                photo_url = Var.CUSTOM_BANNER
            else:
                photo_url = aniInfo.adata.get("poster_url", "https://i.ibb.co/NdG0PXdx/not-found.png")
            
            caption = await aniInfo.get_caption()
            try:
                fontchanger_status = await db.get_fontchanger()
                if fontchanger_status == "on":
                    caption = obfuscate_text_for_copyright(caption)
            except Exception as e:
                await rep.report(f"Error applying font changer: {e}", "warning")
            
            try:
                poster_path = f"thumbs/anime_soul_{aniInfo.adata.get('id') or hashlib.md5(cleaned_name.encode()).hexdigest()}.jpg"
                photo_path = await build_anime_soul_poster(aniInfo, cleaned_name, poster_path)
            except Exception as poster_error:
                await rep.report(f"ANIME SOUL poster builder failed; using original artwork: {poster_error}", "warning")
                photo_path = None
            post_msg = None
            stat_msg = await bot.send_message(chat_id=Var.LOG_CHANNEL, text=f"<b>Processing:</b> {name}\nDownloading...")
            
            dl_path = await download_torrent(torrent, name)
            if not dl_path or not ospath.exists(dl_path):
                await rep.report(f"File Download Incomplete for {name}, Try Again", "error")
                await stat_msg.delete()
                return
            
            post_id = int(datetime.datetime.now().timestamp() * 1000000)
            ffEvent = Event()
            ff_queued[post_id] = ffEvent
            
            if ffLock.locked():
                await editMessage(stat_msg, f"<blockquote>â£ <b>Anime Name :</b> <b><i>{name}</i></b></blockquote>\n\n<pre><i>Queued to Encode...</i></pre>")
                await rep.report("Added Task to Queue...", "info")
            
            await ffQueue.put(post_id)
            await ffEvent.wait()
            await ffLock.acquire()
            try:
                btns = []
                uploaded_qualities = []
                required_qualities = list(Var.QUALS) if encoding_enabled else ["HDRi"]
                saved_file_ids = await db.getAnimeFileIds(ani_id, ep_no)

                async def add_quality_button(qual, msg_id):
                    link = f"https://telegram.me/{Var.FILE_SHARE_BOT_USERNAME}?start={{}}".format(
                        await encode('get-' + str(int(msg_id) * abs(Var.FILE_STORE)))
                    )
                    label = RAW_BTN if qual == "HDRi" else btn_formatter.get(qual, qual + "p")
                    button = InlineKeyboardButton(label, url=link)
                    if btns and len(btns[-1]) == 1:
                        btns[-1].append(button)
                    else:
                        btns.append([button])

                for qual in required_qualities:
                    # Reuse a quality that was already uploaded before the last
                    # crash. Verify the message still exists in FILE_STORE.
                    saved_msg_id = saved_file_ids.get(qual)
                    if saved_msg_id:
                        try:
                            stored_msg = await bot.get_messages(
                                Var.FILE_STORE, message_ids=int(saved_msg_id)
                            )
                            if stored_msg and not getattr(stored_msg, "empty", False):
                                await add_quality_button(qual, saved_msg_id)
                                uploaded_qualities.append(qual)
                                await rep.report(
                                    f"Resume: reusing existing {qual} upload for {name}; skipping encode.",
                                    "info"
                                )
                                continue
                        except Exception as verify_error:
                            await rep.report(
                                f"Saved {qual} message {saved_msg_id} is unavailable; re-uploading this quality: {verify_error}",
                                "warning"
                            )

                    filename = await aniInfo.get_upname(qual)
                    anime_format = aniInfo.adata.get("format", "").lower()
                    is_movie = anime_format == "movie"
                    await editMessage(
                        stat_msg,
                        f"<blockquote>‣ <b>Anime Name :</b> <b><i>{name}</i></b></blockquote>\n\n"
                        f"<pre><i>Encoding {qual}...</i></pre>"
                    )
                    await rep.report(f"Starting Encode for {qual}...", "info")

                    out_path = await FFEncoder(
                        stat_msg, dl_path, filename, qual, is_movie=is_movie
                    ).start_encode()
                    if not out_path or not ospath.exists(out_path):
                        raise RuntimeError(
                            f"{qual} encoding failed for {name}; earlier uploaded qualities are saved and will be reused on retry."
                        )

                    await editMessage(
                        stat_msg,
                        f"<blockquote>‣ <b>Anime Name :</b> <b><i>{filename}</i></b></blockquote>\n\n"
                        f"<pre><i>Uploading {qual}...</i></pre>"
                    )
                    msg = await TgUploader(stat_msg).upload(out_path, qual)
                    if not msg or not getattr(msg, "id", None):
                        raise RuntimeError(f"Telegram did not confirm {qual} upload for {name}.")

                    # Persist immediately after Telegram confirms the upload.
                    await db.saveAnimeFileId(ani_id, ep_no, qual, msg.id)
                    await db.saveAnime(ani_id, ep_no, qual, None)
                    saved_file_ids[qual] = msg.id
                    await add_quality_button(qual, msg.id)
                    uploaded_qualities.append(qual)
                    await rep.report(f"Successfully uploaded and checkpointed {qual} for {name}.", "info")
                    bot_loop.create_task(extra_utils(msg.id, out_path))

            finally:
                ffLock.release()
            
            await stat_msg.delete()
            if btns:
                markup = InlineKeyboardMarkup(btns)
                # Telegram may temporarily rate-limit the Main Channel post.
                # Retry the publish step without re-uploading the already stored files.
                last_publish_error = None
                for publish_attempt in range(5):
                    try:
                        if photo_path and ospath.exists(photo_path):
                            with open(photo_path, 'rb') as photo_file:
                                post_msg = await bot.send_photo(
                                    Var.MAIN_CHANNEL, photo=photo_file,
                                    caption=caption, reply_markup=markup
                                )
                        else:
                            post_msg = await bot.send_photo(
                                Var.MAIN_CHANNEL, photo=photo_url,
                                caption=caption, reply_markup=markup
                            )
                        last_publish_error = None
                        break
                    except FloodWait as flood:
                        wait_seconds = max(1, int(flood.value) + 1)
                        await rep.report(
                            f"Main Channel FLOOD_WAIT: retrying publish in {wait_seconds}s "
                            f"(attempt {publish_attempt + 1}/5).", "warning"
                        )
                        await asyncio.sleep(wait_seconds)
                        last_publish_error = flood
                    except Exception as publish_error:
                        last_publish_error = publish_error
                        break

                if last_publish_error is not None or post_msg is None:
                    raise RuntimeError(
                        f"Failed to publish completed episode to Main Channel: {last_publish_error}"
                    )

                # Persist the Main Channel post ID immediately after send succeeds.
                await db.saveAnimeMainPost(ani_id, ep_no, post_msg.id)
                for uploaded_qual in uploaded_qualities:
                    await db.saveAnime(ani_id, ep_no, uploaded_qual, post_msg.id)

                await db.markAnimeResumeComplete(ani_id, ep_no)

                # Mark complete only after the Main Channel post exists.
                ani_cache['completed'].add(episode_key)
                ani_cache['ongoing'].discard(episode_key)
            else:
                await rep.report(f"No qualities uploaded for {name}; no Main Channel post sent", "warning")
                raise RuntimeError(f"No qualities uploaded for {name}; episode remains retryable")

            if encoding_enabled:
                await aioremove(dl_path)
        else:
            # Existing Main Channel post is already recorded.
            await db.markAnimeResumeComplete(ani_id, ep_no)
            ani_cache['completed'].add(episode_key)
    except Exception as error:
        if 'episode_key' in locals():
            ani_cache['ongoing'].discard(episode_key)
        await rep.report(format_exc(), "error")
        # Propagate the failure to fetch_animes so it does not mark this
        # episode as handled and advance to the next RSS item.
        raise

async def extra_utils(msg_id, out_path):
    try:
        msg = await bot.get_messages(Var.FILE_STORE, message_ids=msg_id)

        if hasattr(Var, 'BACKUP_FILE_STORE') and Var.BACKUP_FILE_STORE != 0:
            for chat_id in str(Var.BACKUP_FILE_STORE).split():
                try:
                    await msg.copy(int(chat_id))
                except Exception as e:
                    # BACKUP_FILE_STORE is an optional mirror, not the primary
                    # FILE_STORE upload. An invalid/unreachable mirror must
                    # never make a successfully uploaded episode look failed.
                    error_text = str(e)
                    if "CHANNEL_INVALID" in error_text or "PEER_ID_INVALID" in error_text:
                        LOGS.warning(
                            "Optional BACKUP_FILE_STORE %s is not a valid Telegram peer "
                            "for this bot session; primary FILE_STORE upload is unaffected.",
                            chat_id,
                        )
                    else:
                        await rep.report(
                            f"Optional backup to {chat_id} failed; primary FILE_STORE "
                            f"upload is unaffected: {error_text}",
                            "warning",
                        )
    except Exception as e:
        await rep.report(f"Error in extra_utils: {e}", "error")

def safe_dirname(name):
    return re.sub(r'[\\/*?:"<>|\'\n\r\t]', '_', name)

async def download_torrent(torrent_url, name=""):
    try:
        unique_dir = generate_unique_dir(name, torrent_url)
        
        if os.path.exists(unique_dir):
            shutil.rmtree(unique_dir)
        os.makedirs(unique_dir, exist_ok=True)
        
        downloader = TorDownloader(unique_dir)
        dl_path = await downloader.download(torrent_url)
        
        if not dl_path or not os.path.exists(dl_path):
            await rep.report(f"Failed to download torrent: {torrent_url}", "error")
            return None
        
        print(f"Download directory contents: {os.listdir(unique_dir)}")
        print(f"Successfully downloaded to: {dl_path}")
        return dl_path
    except Exception as e:
        await rep.report(f"Download error: {str(e)}", "error")
        return None

async def upload_file(file_path, quality):
    try:
        uploader = TgUploader() 
        msg = await uploader.upload(file_path, quality)
        return msg
    except Exception as e:
        await rep.report(f"Upload error: {str(e)}", "error")
        return None
def extract_release_episode(title):
    """Extract episode numbers from SubsPlease and common fansub release titles."""
    # RSS feeds sometimes use non-breaking spaces or Unicode dash characters.
    # Normalize these before applying the release-name patterns.
    value = str(title or "").replace("\u00a0", " ").replace("\u202f", " ")
    value = re.sub(r"[‐‑‒–—−]", "-", value)
    patterns = (
        r'\bS\s*0*\d{1,2}\s*[-.]\s*0*(\d{1,3})\b',
        r'\bS\s*0*\d{1,2}\s*E\s*0*(\d{1,3})\b',
        r'\b(?:episode|ep)\s*[-._ ]?0*(\d{1,3})\b',
        # SubsPlease: "[SubsPlease] Series Name - 10 (720p) [HASH].mkv"
        r'\s-\s*0*(\d{1,3})(?=\s*(?:\(|\[|\.|$))',
        # Also accept an en/em dash separator after normalization and compact
        # filenames such as "Series_-_10_1080p".
        r'[-_]\s*0*(\d{1,3})(?=\s*(?:\(|\[|_|\.|$))',
    )
    for pattern in patterns:
        match = re.search(pattern, value, flags=re.IGNORECASE)
        if match:
            return str(int(match.group(1)))
    return None


async def find_matching_quality_release(rss_url, requested_title):
    """Find the same series and episode in a quality RSS; never use its newest unrelated item."""
    wanted_series = normalize_title_for_comparison(requested_title)
    wanted_episode = extract_release_episode(requested_title)
    if not wanted_series or wanted_episode is None:
        return None

    for entry in await getfeeds(rss_url):
        candidate_title = getattr(entry, "title", "") or ""
        candidate_link = getattr(entry, "link", None)
        if not candidate_link:
            continue
        candidate_series = normalize_title_for_comparison(candidate_title)
        candidate_episode = extract_release_episode(candidate_title)
        if candidate_episode != wanted_episode:
            continue
        if candidate_series == wanted_series or (
            candidate_series and wanted_series
            and (candidate_series in wanted_series or wanted_series in candidate_series)
        ):
            return {"title": candidate_title, "link": candidate_link}
    return None

async def process_low_end(name, torrent_url, force=False, destination_channel=None, mapped_channel=None):
    episode_lock_token = None
    ani_id = ep_no = None
    try:
        # A pause may be enabled after the RSS scanner queued this task.
        # Recheck here so queued/stale tasks cannot start a fresh download.
        if ani_cache.get("global_pause"):
            await rep.report(
                f"Paused before processing; not downloading this release: {name}",
                "warning",
                log=False,
            )
            return "paused"

        aniInfo = TextEditor(name)
        await aniInfo.load_info()
        ani_id, ep_no = aniInfo.adata.get('id'), aniInfo.pdata.get("episode_number")
        if isinstance(ep_no, list):
            ep_no = ep_no[0] if ep_no else None
        ep_no = str(ep_no) if ep_no else None
        if not ep_no:
            # TextEditor metadata can occasionally omit the episode number.
            # Recover it from the exact RSS release title; never upload under
            # an "unknown" key because every scan would look like a new episode.
            ep_no = extract_release_episode(name)
        if not ani_id or not ep_no:
            await rep.report(
                f"Automatic upload held: AniList ID/episode number could not be verified "
                f"for release '{name}'. No download or channel post was started.",
                "warning",
                log=False,
            )
            return "metadata_unresolved"

        episode_key = f"{ani_id}:{ep_no}"
        episode_lock_token = uuid.uuid4().hex
        if not await db.claimAnimeEpisode(
            ani_id, ep_no, episode_lock_token, takeover=bool(retry_mode)
        ):
            return "in_progress"

        encoding_enabled = await db.get_encoding()
        if not force and episode_key in ani_cache['completed']:
            return "already_published"
        if not force and episode_key in ani_cache['ongoing']:
            return "in_progress"
        ani_cache['ongoing'].add(episode_key)

        target_channel = (
            int(destination_channel)
            if destination_channel is not None
            else int(mapped_channel)
            if mapped_channel is not None
            else int(await get_or_create_anime_channel(name, aniInfo))
        )
        target_channel = await resolve_upload_destination(
            target_channel,
            source="Selected /configured anime destination",
        )
        existing_target_post = (
            await db.getAnimeMainPost(ani_id, ep_no)
            if target_channel == int(Var.MAIN_CHANNEL)
            else await db.getAnimeDestinationPost(ani_id, ep_no, target_channel)
        )
        if existing_target_post:
            await db.markAnimeResumeComplete(ani_id, ep_no)
            ani_cache['completed'].add(episode_key)
            ani_cache['ongoing'].discard(episode_key)
            return "already_published"

        await db.saveAnimeResume(ani_id, ep_no, name, torrent_url, destination_channel=target_channel)

        if force or not existing_target_post:

            if "[Batch]" in name:
                await rep.report(f"Torrent Skipped!\n\n{name}", "warning")
                ani_cache['ongoing'].discard(episode_key)
                return "skipped"

            if "(Batch)" in name:
                await rep.report(f"Torrent Skipped!\n\n{name}", "warning")
                ani_cache['ongoing'].discard(episode_key)
                return "skipped"

            if hasattr(torrent_url, 'size') and torrent_url.size:
                if is_torrent_oversized(str(torrent_url.size), max_size_gb=4.5):
                    await rep.report(f"Torrent Skipped! - Size exceeds 4.5GB limit\n\n{name}", "warning")
                    ani_cache['ongoing'].discard(episode_key)
                    return "skipped"

            await rep.report(f"New Anime Torrent Found!\n\n{name}", "info")
            cleaned_name = clean_anime_title(name)
            channel_to_use = target_channel

            channel_valid = False
            for attempt in range(3):
                if await validate_channel_id(channel_to_use):
                    channel_valid = True
                    break
                await asyncio.sleep(2)

            if not channel_valid:
                raise RuntimeError(
                    f"Configured destination channel {channel_to_use} is inaccessible; "
                    "low-end upload stopped to prevent posting to the wrong channel."
                )

            all_banners = await db.list_anime_banners()
            banner_url = None
            for banner_key, url in all_banners:
                if banner_key.lower() in name.lower():
                    banner_url = url
                    break

            if banner_url:
                photo_url = banner_url
            elif hasattr(Var, 'ANIME') and Var.ANIME in name:
                photo_url = Var.CUSTOM_BANNER
            else:
                photo_url = aniInfo.adata.get("poster_url", "https://i.ibb.co/NdG0PXdx/not-found.png")

            caption = await aniInfo.get_caption()
            try:
                fontchanger_status = await db.get_fontchanger()
                if fontchanger_status == "on":
                    caption = obfuscate_text_for_copyright(caption)
            except Exception as e:
                await rep.report(f"Error applying font changer: {e}", "warning")

            post_msg = None
            main_post = backup_post = None
            stat_msg = await bot.send_message(chat_id=Var.LOG_CHANNEL, text=f"<b>Processing:</b> {name}\nDownloading...")

            file_store_links = {}
            saved_file_ids = await db.getAnimeFileIds(ani_id, ep_no)
            buttons = []
            btns = []
            post_id = None
            for qual in ["480", "720", "1080"]:
                # Pause can be toggled while a multi-quality episode is running.
                # Stop before starting the next quality download/encode.
                if ani_cache.get("global_pause"):
                    if stat_msg:
                        await editMessage(
                            stat_msg,
                            f"<blockquote>â£ <b>Anime Name:</b> <b><i>{name}</i></b></blockquote>\n\n<pre><i>Paused; remaining qualities will resume later.</i></pre>",
                        )
                        await stat_msg.delete()
                    return "paused"

                saved_msg_id = saved_file_ids.get(qual)
                if saved_msg_id:
                    try:
                        stored_msg = await bot.get_messages(
                            Var.FILE_STORE, message_ids=int(saved_msg_id)
                        )
                        if stored_msg and not getattr(stored_msg, "empty", False):
                            file_store_links[qual] = int(saved_msg_id)
                            await rep.report(
                                f"Resume: reusing existing {qual} upload for {name}; skipping encode.",
                                "info"
                            )
                            continue
                    except Exception as verify_error:
                        await rep.report(
                            f"Saved {qual} upload is unavailable; retrying this quality: {verify_error}",
                            "warning"
                        )

                rss_link = Var.RSS_LOW_END.get(qual)
                if not rss_link:
                    continue
                # Match this exact anime and episode in every quality feed.
                # Never take the newest unrelated item from a quality RSS.
                feed = await find_matching_quality_release(rss_link, name)
                if not feed or not feed.get("link"):
                    continue

                await editMessage(stat_msg, f"<blockquote>â£ <b>Anime Name :</b> <b><i>{name}</i></b></blockquote>\n\n<pre><i>Downloading...</i></pre>")
                # Do not continue a queued download if pause was enabled
                # while the RSS match or previous quality was being processed.
                if ani_cache.get("global_pause"):
                    if stat_msg:
                        await stat_msg.delete()
                    return "paused"

                dl_path = await download_torrent(feed["link"])
                if not dl_path:
                    await editMessage(stat_msg, f"<blockquote>â£ <b>Anime Name :</b> <b><i>{name}</i></b></blockquote>\n\n<pre><i>Failed to download {qual}p</i></pre>")
                    continue

                if Var.LOW_END_RENAME:
                        editor = TextEditor(name)
                        filename = await aniInfo.get_upname(qual)
                        anime_format = aniInfo.adata.get("format", "").lower()
                        is_movie = anime_format == "movie"
                        await editMessage(stat_msg, f"<blockquote>â£ <b>Anime Name:</b> <b><i>{filename}</i></b></blockquote>\n\n<pre><i>Ready to Encode...</i></pre>")
                        await asleep(1.5)
                        if ani_cache.get("global_pause"):
                            if stat_msg:
                                await stat_msg.delete()
                            return "paused"
                        await rep.report("Starting Encode...", "info")
                        try:
                            out_path = await FFEncoder(stat_msg, dl_path, filename, qual, is_movie=is_movie).start_encode()
                        except Exception as e:
                            await rep.report(f"Error: {e}, Cancelled, Retry Again !", "error")
                            await stat_msg.delete()
                            raise RuntimeError(f"{qual} processing failed for {name}; retry is safe.")
                        await rep.report("Successfully Compressed Now Going To Upload...", "info")
                        await editMessage(stat_msg, f"<blockquote>â£ <b>Anime Name:</b> <b><i>{filename}</i></b></blockquote>\n\n<pre><i>Ready to Upload...</i></pre>")
                        await asleep(1.5)
                        try:
                            msg = await TgUploader(stat_msg).upload(out_path, qual)
                        except Exception as e:
                            await rep.report(f"Error: {e}, Cancelled, Retry Again !", "error")
                            await stat_msg.delete()
                            raise RuntimeError(f"{qual} processing failed for {name}; retry is safe.")
                        await rep.report("Successfully Uploaded File into Channel...", "info")
                        msg_id = msg.id
                        file_store_links[qual] = msg_id
                        await db.saveAnimeFileId(ani_id, ep_no, qual, msg_id)
                        await db.saveAnime(ani_id, ep_no, qual, None)
                        saved_file_ids[qual] = msg_id
                        link = f"https://telegram.me/{Var.FILE_SHARE_BOT_USERNAME}?start={{}}".format(await encode('get-'+str(msg_id * abs(Var.FILE_STORE))))
                        if len(btns) != 0 and len(btns[-1]) == 1:
                            btns[-1].insert(1, InlineKeyboardButton(f"{btn_formatter[qual]}", url=link))
                        else:
                            btns.append([InlineKeyboardButton(f"{btn_formatter[qual]}", url=link)])
                        await db.saveAnime(ani_id, ep_no, qual, None)
                        bot_loop.create_task(extra_utils(msg_id, out_path))

                        gdrive_status = await db.get_gdrive_upload()
                        if gdrive_status == "on":
                            possible_names = await get_all_possible_anime_names(cleaned_name)
                            gdrive_link = None
                            for check_name in possible_names:
                                gdrive_link = await db.get_gdrive_mapping(check_name, qual)
                                if gdrive_link:
                                    try:
                                        from bot.core.gdrive import GdriveUploader
                                        await rep.report(f"Uploading to GDrive for {check_name} - {qual}p", "info")
                                        gdrive_uploader = GdriveUploader()
                                        await gdrive_uploader.upload_file(out_path, gdrive_link)
                                        await rep.report(f"Uploaded to GDrive for {check_name} - {qual}p", "info")
                                    except Exception as e:
                                        await rep.report(f"GDrive upload failed for {check_name} - {qual}p: {e}", "error")
                                    break
                else:
                    await editMessage(stat_msg, f"<blockquote>â£ <b>Anime Name :</b> <b><i>{name}</i></b></blockquote>\n\n<pre><i>Failed to upload {qual}p</i></pre>")

            quality_order = ["480", "720", "1080", "HDRi"]
            all_buttons = []

            for qual in quality_order:
                msg_id = file_store_links.get(qual)
                if not msg_id:
                    continue

                encoded = await encode(
                    "get-" + str(msg_id * abs(Var.FILE_STORE))
                )
                all_buttons.append(
                    InlineKeyboardButton(
                        text=btn_formatter[qual],
                        url=f"https://t.me/{Var.FILE_SHARE_BOT_USERNAME}?start={encoded}"
                    )
                )

            grouped_buttons = [
                all_buttons[i:i + 2]
                for i in range(0, len(all_buttons), 2)
            ]

            final_caption = await build_main_channel_announcement_caption(
                aniInfo, name, ep_no, {quality: True for quality in file_store_links}
            )
            try:
                fontchanger_status = await db.get_fontchanger()
                if fontchanger_status == "on":
                    final_caption = obfuscate_text_for_copyright(final_caption)
            except Exception as e:
                await rep.report(
                    f"Error applying font changer: {e}",
                    "warning"
                )

            final_markup = (
                InlineKeyboardMarkup(grouped_buttons)
                if grouped_buttons else None
            )

            # Low-end mode has configured 480p/720p/1080p feeds only.
            # HDRip is not a configured low-end feed and must not block publishing.
            required_low_end = [
                quality for quality in ("480", "720", "1080")
                if Var.RSS_LOW_END.get(quality)
            ]
            if not required_low_end:
                raise RuntimeError("No low-end quality RSS feeds are configured.")
            missing_low_end = [q for q in required_low_end if q not in file_store_links]
            if missing_low_end:
                raise RuntimeError(
                    f"Low-end episode {name} is not ready to publish; missing qualities: {', '.join(missing_low_end)}"
                )

            final_post = None
            if channel_to_use != int(Var.MAIN_CHANNEL):
                dedicated_post = await bot.send_photo(
                    channel_to_use, photo=photo_url,
                    caption=final_caption, reply_markup=final_markup
                )
                if not dedicated_post or not getattr(dedicated_post, "id", None):
                    raise RuntimeError(f"Dedicated channel did not confirm post for {name}.")
                # Persist the first destination immediately after Telegram
                # confirms it, before attempting the second channel post.
                await db.saveAnimeDedicatedPost(ani_id, ep_no, dedicated_post.id)
                await db.saveAnimeDestinationPost(ani_id, ep_no, channel_to_use, dedicated_post.id)

                announcement_markup = await build_anime_watch_markup(channel_to_use)
                final_post = await bot.send_photo(
                    Var.MAIN_CHANNEL, photo=photo_url,
                    caption=final_caption, reply_markup=announcement_markup
                )
                if not final_post or not getattr(final_post, "id", None):
                    raise RuntimeError(f"Main Channel announcement was not confirmed for {name}.")
                await db.saveAnimeMainPost(ani_id, ep_no, final_post.id)
            else:
                final_post = await bot.send_photo(
                    Var.MAIN_CHANNEL, photo=photo_url,
                    caption=final_caption, reply_markup=final_markup
                )
                if not final_post or not getattr(final_post, "id", None):
                    raise RuntimeError(f"Main Channel did not confirm post for {name}.")
                await db.saveAnimeMainPost(ani_id, ep_no, final_post.id)

            for uploaded_qual in file_store_links:
                await db.saveAnime(ani_id, ep_no, uploaded_qual, final_post.id)
            await db.markAnimeResumeComplete(ani_id, ep_no)
            if ani_id and ep_no:
                await db.mark_episode_completed(ani_id, ep_no)

            sticker_targets = (
                [int(channel_to_use), int(Var.MAIN_CHANNEL)]
                if channel_to_use != int(Var.MAIN_CHANNEL)
                else [int(Var.MAIN_CHANNEL)]
            )
            for sticker_target in dict.fromkeys(sticker_targets):
                await asleep(max(0, getattr(Var, "STICKER_INTERVAL", 1)))
                await send_sticker_to_channel(sticker_target, getattr(Var, "STICKER_ID", None))

            if stat_msg:
                await stat_msg.delete()
            ani_cache['completed'].add(episode_key)
            ani_cache['ongoing'].discard(episode_key)
            return "uploaded"

    except Exception as e:
        if 'episode_key' in locals():
            ani_cache['ongoing'].discard(episode_key)
        await rep.report(f"Low-end processing error: {str(e)}", "error")
        return None
    finally:
        if episode_lock_token and ani_id is not None and ep_no is not None:
            try:
                await db.releaseAnimeEpisode(ani_id, ep_no, episode_lock_token)
            except Exception as release_error:
                await rep.report(
                    f"Could not release automatic episode lock for {ani_id} E{ep_no}: {release_error}",
                    "warning",
                )

async def fetch_animes():
    """Match today's scheduled anime against SubsPlease RSS titles and upload releases."""
    from zoneinfo import ZoneInfo
    from datetime import datetime, timezone
    from bot.modules.daily_schedule import fetch_today_schedule
    import aiohttp

    ist = ZoneInfo("Asia/Kolkata")
    alias_query = """
    query ($search: String!) {
      Page(page: 1, perPage: 6) {
        media(search: $search, type: ANIME, isAdult: false) {
          title { english romaji native }
          synonyms
        }
      }
    }
    """

    def normalize(value):
        value = str(value or "").casefold()
        value = re.sub(r"\b(?:480p|720p|1080p|2160p|web[- ]?dl|bluray|hevc|x26[45])\b", " ", value, flags=re.I)
        value = re.sub(r"\[[^\]]*(?:480p|720p|1080p|2160p|web[- ]?dl|bluray|hevc|x26[45]|subsplease|erai-raws|horriblesubs)[^\]]*\]", " ", value, flags=re.I)
        value = re.sub(r"\([^)]*(?:480p|720p|1080p|2160p|web[- ]?dl|bluray|hevc|x26[45])[^)]*\)", " ", value, flags=re.I)
        value = re.sub(r"\[[^\]]+\]", " ", value)
        value = re.sub(r"\([^)]*\)", " ", value)
        value = re.sub(r"\s+-\s+\d{1,3}(?:v\d+)?\s*$", " ", value)
        return re.sub(r"[^a-z0-9]+", "", value)

    def season_number(value):
        text_value = str(value or "")
        patterns = (
            r"(?i)\bseason\s*0*(\d{1,2})\b",
            r"(?i)\bs\s*0*(\d{1,2})(?:\s*[-._ ]*e\s*0*\d{1,3})?\b",
            r"(?i)\b(\d{1,2})(?:st|nd|rd|th)\s+season\b",
        )
        for pattern in patterns:
            match = re.search(pattern, text_value)
            if match:
                return int(match.group(1))
        return None

    def title_matches(rss_title, aliases):
        candidate = normalize(rss_title)
        if not candidate:
            return False
        rss_season = season_number(rss_title)
        required_seasons = {
            season_number(alias) for alias in aliases
            if season_number(alias) is not None
        }
        # The daily schedule is authoritative: if it names a season, require
        # that exact season in the RSS release, even when AniList synonyms omit it.
        if required_seasons and (
            len(required_seasons) != 1 or rss_season not in required_seasons
        ):
            return False
        candidate_base = re.sub(
            r"(?i)\b(?:season\s*0*\d{1,2}|s\s*0*\d{1,2}(?:\s*[-._ ]*e\s*0*\d{1,3})?|\d{1,2}(?:st|nd|rd|th)\s+season)\b",
            " ", str(rss_title),
        )
        rss_words = {
            w for w in re.findall(r"[a-z0-9]+", candidate_base.casefold())
            if len(w) > 2 and not w.isdigit()
        }
        for alias in aliases:
            alias_season = season_number(alias)
            if alias_season is not None and rss_season is not None and alias_season != rss_season:
                continue
            alias_base = re.sub(
                r"(?i)\b(?:season\s*0*\d{1,2}|s\s*0*\d{1,2}|\d{1,2}(?:st|nd|rd|th)\s+season)\b",
                " ", str(alias),
            )
            target = normalize(alias_base)
            if target and target == normalize(candidate_base):
                return True
            words = {
                w for w in re.findall(r"[a-z0-9]+", alias_base.casefold())
                if len(w) > 2 and not w.isdigit()
            }
            if alias_season is not None and rss_season is None:
                continue
            if len(words) >= 2 and words.issubset(rss_words):
                return True
        return False

    def extract_episode_number(title):
        """Return one explicit episode number; reject ranges and batch packs."""
        value = str(title or "")
        if re.search(r"(?i)\b(?:batch|complete\s+series|full\s+season)\b", value):
            return None
        if re.search(r"(?i)\b0*\d{1,3}\s*[-–~]\s*0*\d{1,3}\b", value):
            return None
        patterns = (
            r"(?i)\b(?:episode|ep)\s*[-._ ]*0*(\d{1,3})\b",
            r"(?i)\bS\s*\d{1,2}\s*[-._ ]*E\s*0*(\d{1,3})\b",
            r"(?:^|[\s._-])0*(\d{1,3})(?=\s*(?:\([^)]*\)|\[[^]]*\]|$))",
        )
        numbers = []
        for pattern in patterns:
            numbers.extend(int(match.group(1)) for match in re.finditer(pattern, value))
        numbers = [number for number in numbers if 1 <= number <= 999]
        return numbers[-1] if numbers else None

    def schedule_episode_number(item):
        raw = (
            item.get("episode")
            or item.get("episodeNumber")
            or item.get("episode_number")
        )
        match = re.search(r"\d{1,3}", str(raw or ""))
        return int(match.group()) if match else None

    def published_today(entry, today):
        # Only the original publication timestamp proves a new release.
        # An RSS "updated" timestamp may change when an old torrent is edited
        # or re-indexed, so it must never make an archive episode look new.
        stamp = getattr(entry, "published_parsed", None)
        if not stamp:
            return False
        try:
            return datetime(*stamp[:6], tzinfo=timezone.utc).astimezone(ist).date() == today
        except Exception:
            return False

    await rep.report(
        "SCHEDULE-BASED ONGOING SCANNER STARTED. Resolving English, romaji, native and alternate anime titles.",
        "info"
    )
    seen_links = set()
    retry_after = {}
    alias_cache = {}
    last_schedule_status = {}

    async def report_schedule_status_once(key, message, level="info"):
        kind = key[0] if isinstance(key, tuple) and key else str(key)
        if last_schedule_status.get(kind) != key:
            await rep.report(message, level)
            last_schedule_status[kind] = key

    while True:
        await asleep(30)
        try:
            current_mode = await db.get_mode()
            if ani_cache.get("global_pause") or current_mode != "anime" or not ani_cache.get("fetch_animes"):
                reasons = []
                if ani_cache.get("global_pause"):
                    reasons.append("global pause is enabled")
                if current_mode != "anime":
                    reasons.append(f"database mode is '{current_mode}'")
                if not ani_cache.get("fetch_animes"):
                    reasons.append("fetch_animes flag is disabled")
                await report_schedule_status_once(
                    ("scanner_paused", tuple(reasons)),
                    "Automatic RSS upload scanner is waiting: " + "; ".join(reasons) + ".",
                    "warning",
                )
                continue
            last_schedule_status.pop("scanner_paused", None)

            today = datetime.now(ist).date()
            schedule = await fetch_today_schedule()
            if not schedule:
                await report_schedule_status_once(("empty_schedule", today.isoformat()), "Today's schedule is empty; will retry.", "warning")
                continue

            timeout = aiohttp.ClientTimeout(total=18)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                scheduled = []
                alias_errors = []
                for item in schedule:
                    if not isinstance(item, dict) or not item.get("title"):
                        continue
                    original = str(item["title"]).strip()
                    cache_key = original.casefold()
                    if cache_key not in alias_cache:
                        aliases = {original}
                        try:
                            def _schedule_tokens(value):
                                return re.findall(r"[a-z0-9]+", str(value or "").casefold())

                            def _schedule_identity(value):
                                return re.sub(r"[^\w]+", "", str(value or "").casefold())

                            # SubsPlease schedule labels append season markers that
                            # AniList search often does not index (e.g. "Ao Ashi S2").
                            # Search both the full label and a conservative base-title
                            # variant; this lookup only supplies channel aliases. The
                            # daily schedule remains the upload allow-list.
                            base_title = re.sub(
                                r"\s*(?:[-:：]?\s*)?(?:season\s*\d+|s\s*\d+|\d+(?:st|nd|rd|th)\s+season)\s*$",
                                "",
                                original,
                                flags=re.IGNORECASE,
                            ).strip(" -:：")
                            search_variants = list(dict.fromkeys(
                                value for value in (original, base_title) if value
                            ))
                            matched_media = None
                            matched_names = []
                            last_status = None
                            for search_title in search_variants:
                                async with session.post(
                                    "https://graphql.anilist.co",
                                    json={"query": alias_query, "variables": {"search": search_title}},
                                ) as response:
                                    last_status = response.status
                                    if response.status != 200:
                                        continue
                                    payload = await response.json(content_type=None)
                                    results = payload.get("data", {}).get("Page", {}).get("media", []) or []
                                schedule_tokens = _schedule_tokens(base_title or original)
                                schedule_identity = _schedule_identity(base_title or original)
                                schedule_set = {
                                    token for token in schedule_tokens if len(token) > 1
                                }
                                for candidate_media in results:
                                    candidate_titles = candidate_media.get("title") or {}
                                    candidate_names = [
                                        value for value in candidate_titles.values() if value
                                    ] + [
                                        value for value in (candidate_media.get("synonyms") or [])
                                        if value
                                    ]
                                    verified = False
                                    for candidate_name in candidate_names:
                                        candidate_tokens = _schedule_tokens(candidate_name)
                                        candidate_identity = _schedule_identity(candidate_name)
                                        candidate_set = {
                                            token for token in candidate_tokens if len(token) > 1
                                        }
                                        if schedule_identity and candidate_identity == schedule_identity:
                                            verified = True
                                            break
                                        # Accept a full base-title prefix, or a strong
                                        # token match for translated/reordered official
                                        # titles. Require at least 3 meaningful tokens
                                        # for unordered matching to avoid generic hits.
                                        if (
                                            len(schedule_tokens) >= 2
                                            and candidate_tokens[:len(schedule_tokens)] == schedule_tokens
                                        ):
                                            verified = True
                                            break
                                        if (
                                            len(schedule_set) >= 3
                                            and len(schedule_set & candidate_set) / len(schedule_set) >= 0.85
                                        ):
                                            verified = True
                                            break
                                    if verified:
                                        matched_media = candidate_media
                                        matched_names = candidate_names
                                        break
                                if matched_media:
                                    break

                            if matched_media:
                                titles = matched_media.get("title") or {}
                                aliases.update(value for value in titles.values() if value)
                                aliases.update(value for value in (matched_media.get("synonyms") or []) if value)
                            elif last_status != 200:
                                # AniList alias lookup is optional for uploads. Keep
                                # the exact schedule title usable for mapping and do
                                # not turn an API/network failure into an upload rejection.
                                alias_errors.append(
                                    f"{original}: AniList alias API unavailable (HTTP {last_status}); using schedule title only"
                                )
                            # HTTP 200 with no verified match is a normal metadata
                            # miss, not an operational warning. The exact daily
                            # schedule title remains in aliases and stays eligible.
                        except Exception as alias_error:
                            alias_errors.append(f"{original}: {alias_error}")
                        alias_cache[cache_key] = aliases
                    # Today's schedule is the allow-list. A dedicated channel
                    # mapping is optional; unmapped scheduled shows go to Main Channel.
                    selected_channel = None
                    # Check only the exact schedule title and aliases verified
                    # against its AniList canonical/native title. Never strip season
                    # or subtitle words into a generic franchise alias.
                    direct_candidates = [original]
                    direct_candidates.extend(sorted(alias_cache[cache_key]))
                    for alias in direct_candidates:
                        alias_value = re.sub(r"\s+", " ", str(alias or "")).strip()
                        if not alias_value:
                            continue
                        alias_keys = (
                            alias_value.lower(),
                            normalize_anime_name_for_search(alias_value),
                        )
                        for alias_key in dict.fromkeys(k for k in alias_keys if k):
                            selected_channel = await db.get_anime_channel(alias_key)
                            if not selected_channel:
                                selected_channel = await db.get_selected_anime_channel(alias_key)
                            if selected_channel:
                                break
                        if selected_channel:
                            break
                    if selected_channel:
                        try:
                            selected_channel = int(str(selected_channel).strip())
                        except (TypeError, ValueError):
                            selected_chat = await validate_channel_id(selected_channel)
                            if selected_chat:
                                selected_channel = int(selected_chat.id)
                            else:
                                await report_schedule_status_once(
                                    ("invalid_selected_channel", original, str(selected_channel)),
                                    f"Selected channel mapping for '{original}' is inaccessible; release will not be redirected to Main Channel.",
                                    "error"
                                )
                                # Do not silently redirect a configured but
                                # inaccessible destination to Main Channel.
                                continue

                    scheduled.append((
                        original,
                        alias_cache[cache_key],
                        int(selected_channel) if selected_channel else None,
                        schedule_episode_number(item),
                    ))

                if alias_errors:
                    await report_schedule_status_once(
                        ("alias_errors", tuple(alias_errors)),
                        f"AniList alias lookup warnings for {len(alias_errors)} title(s): "
                        + "; ".join(alias_errors[:5]),
                        "warning"
                    )

            feed_urls = list(dict.fromkeys(
                url for url in (
                    list(Var.RSS_ITEMS_ANIME or [])
                    + [Var.RSS_LOW_END.get(q) for q in ("480", "720", "1080")]
                ) if url
            ))
            if not feed_urls:
                await report_schedule_status_once(("no_feeds",), "No anime RSS feeds configured.", "error")
                continue

            feed_results = await asyncio.gather(
                *(getfeeds(url) for url in feed_urls),
                return_exceptions=True
            )
            # Do not replay MongoDB resume tasks from prior days. A pending
            # checkpoint is not proof that its release belongs to today's schedule.
            # Failed uploads are retried only while their original RSS item is still
            # present and passes today's publication-date + title + episode filters.
            recovered_links = set()

            eligible = []
            total_entries = 0
            for feed_url, entries in zip(feed_urls, feed_results):
                if isinstance(entries, Exception):
                    await report_schedule_status_once(
                        ("feed_error", feed_url, str(entries)),
                        f"RSS feed request failed; it will be retried automatically: {feed_url} - {entries}",
                        "warning"
                    )
                    continue
                if not entries:
                    await report_schedule_status_once(
                        ("feed_empty", feed_url, today.isoformat()),
                        f"RSS feed returned no entries; it will be checked again: {feed_url}",
                        "warning"
                    )
                    continue
                total_entries += len(entries)
                for entry in entries:
                    link = getattr(entry, "link", None)
                    title = getattr(entry, "title", None)
                    if not link or not title or link in seen_links or link in recovered_links:
                        continue
                    if retry_after.get(link, 0) > asyncio.get_running_loop().time():
                        continue
                    # Only releases published today in India are eligible.
                    # Missing/invalid timestamps are not proof of a same-day release.
                    if not published_today(entry, today):
                        continue
                    # Today's schedule must provide an exact episode number.
                    # Never treat an unknown schedule episode as permission to
                    # ingest an arbitrary older episode from the RSS backlog.
                    release_title = str(title)
                    dual_multi_audio = re.search(
                        r"(?i)(?:\bdual(?:[- ]audio)?\b|\bmulti(?:[- ]audio)?\b)",
                        release_title
                    )
                    japanese_english_sub = re.search(
                        r"(?i)(?:japanese.{0,20}(?:english\s*subs?|subtitles?)|"
                        r"(?:english\s*subs?|subtitles?).{0,20}japanese|"
                        r"\beng(?:lish)?[- ]?sub\b|\bsubbed\b)",
                        release_title
                    )
                    if dual_multi_audio:
                        # Dual/multi-audio stays out of automatic uploads and
                        # remains available through the existing manual review flow.
                        continue
                    subsplease_feed = "subsplease" in str(feed_url).casefold()
                    # All configured anime feeds are eligible once title and
                    # exact scheduled episode match. Explicit dual/multi-audio
                    # remains excluded from automatic upload.
                    rss_episode = extract_episode_number(release_title)
                    if rss_episode is None:
                        # Never accept season packs, episode ranges, or an RSS
                        # title whose single episode number cannot be verified.
                        continue
                    for scheduled_title, aliases, selected_channel, expected_episode in scheduled:
                        if not title_matches(title, aliases):
                            continue
                        if expected_episode is None or rss_episode != expected_episode:
                            # Fail closed: unknown schedule episode or any older/newer
                            # RSS episode is excluded from automatic scheduled uploads.
                            continue
                        # Exact show + exact episode + today's publication date are
                        # all required before an RSS item can enter the upload queue.
                        route_to_main = not bool(selected_channel)
                        eligible.append((
                            title, link, feed_url, scheduled_title,
                            route_to_main, selected_channel, rss_episode
                        ))
                        break

            # Different quality feeds can expose the same torrent link. Process
            # each link once, and do not mark it seen until the upload succeeds.
            unique = {}
            for row in eligible:
                unique.setdefault(row[1], row)
            eligible = list(unique.values())

            if not eligible:
                await report_schedule_status_once(
                    ("no_match", today.isoformat(), tuple(sorted(x[0] for x in scheduled)), len(feed_urls), total_entries),
                    f"Schedule scan: {len(scheduled)} selected scheduled shows, {len(feed_urls)} RSS feeds, "
                    f"{total_entries} RSS entries; no same-day release matched yet. "
                    f"Known schedule titles: {', '.join(x[0] for x in scheduled[:8])}",
                    "info"
                )
                continue
            last_schedule_status.pop("no_match", None)

            # Announce only when the set of matched release links changes.
            # The scanner runs repeatedly; reporting the full list every pass
            # floods Anime Logs and obscures real failures.
            matched_signature = tuple(sorted(row[1] for row in eligible))
            await report_schedule_status_once(
                ("matched", matched_signature),
                f"Schedule scan matched {len(eligible)} eligible release(s) for today. "
                "Automatic scheduled uploads are enabled; releases are routed to mapped channels or Main Channel.",
                "success"
            )

            for title, link, feed_url, scheduled_title, route_to_main, selected_channel, rss_episode in eligible:
                try:
                    while MANUAL_SEARCH_HOLD.is_set():
                        await asleep(2)
                    AUTO_UPLOAD_PRIORITY_PENDING.set()
                    async with AUTO_UPLOAD_PRIORITY_LOCK:
                        # Let the canonical resolver re-check /addanime and
                        # selected-channel mappings for every release. Passing a
                        # cached selected_channel here bypasses stale/deleted mapping
                        # cleanup and can route a new RSS episode to a dead channel.
                        # The resolver chooses a valid dedicated channel or Main.
                        result = await get_animes(title, link)
                    if result in ("uploaded", "already_published"):
                        seen_links.add(link)
                        retry_after.pop(link, None)
                        if result == "uploaded":
                            global AUTO_UPLOAD_PRIORITY_COOLDOWN_UNTIL
                            AUTO_UPLOAD_PRIORITY_COOLDOWN_UNTIL = time.monotonic() + 30 * 60
                            await rep.report(
                                "Scheduled ongoing episode uploaded. Holding /uploadchannel for a 30-minute "
                                "quiet window; any newly detected release will upload first and restart this window.",
                                "info",
                                log=False,
                            )
                        await rep.report(
                            f"Scheduled anime processed: {scheduled_title} | {title}",
                            "success",
                            log=False
                        )
                    elif result == "in_progress":
                        retry_after[link] = asyncio.get_running_loop().time() + 90
                    elif result == "paused":
                        # Do not mark the release seen; it will be reconsidered
                        # after the global pause is lifted.
                        retry_after.pop(link, None)
                    elif result == "metadata_unresolved":
                        # Metadata lookup failures are not torrent/encode failures.
                        # Back off for six hours to avoid flooding logs every scan.
                        retry_after[link] = asyncio.get_running_loop().time() + (6 * 60 * 60)
                    else:
                        # Keep failed download/encode/publish items retryable.
                        retry_after[link] = asyncio.get_running_loop().time() + 60
                except asyncio.CancelledError:
                    raise
                except Exception:
                    retry_after[link] = asyncio.get_running_loop().time() + 60
                    await rep.report(
                        f"Scheduled upload failed; will retry after 60s: {title}\n{format_exc()}",
                        "error"
                    )
                finally:
                    AUTO_UPLOAD_PRIORITY_PENDING.clear()

        except asyncio.CancelledError:
            raise
        except Exception as error:
            await rep.report(
                f"Scheduled anime scan error; retrying automatically: {error}\n{format_exc()}",
                "error"
            )

async def get_or_create_anime_channel(name: str, aniInfo):
    """Resolve saved anime destinations; never silently redirect a broken mapping to Main."""
    try:
        base_name = extract_base_anime_name(name)
        adata = getattr(aniInfo, "adata", {}) or {}
        pdata = getattr(aniInfo, "pdata", {}) or {}
        title_data = adata.get("title") or {}
        candidates = [name, base_name, pdata.get("anime_title"),
                      normalize_anime_name_for_search(base_name)]
        if isinstance(title_data, dict):
            candidates.extend(title_data.get(k) for k in ("english", "romaji", "native"))
        candidates.extend(adata.get("synonyms") or [])
        for value in (name, base_name):
            try:
                candidates.extend(await get_all_possible_anime_names(value))
            except Exception as alias_error:
                await rep.report(f"Could not expand saved-channel aliases for '{value}': {alias_error}", "warning", log=False)

        def compact(value):
            return "".join(ch for ch in str(value or "").casefold() if ch.isalnum())

        def series_key(value):
            value = str(value or "").casefold()
            value = re.sub(r"\bseason\s*0*\d+\b|\bs\s*0*\d{1,2}\b", " ", value)
            value = re.sub(r"\b(?:episode|ep)\s*[-._ ]*0*\d+\b", " ", value)
            value = re.sub(r"\b(?:part|cour)\s*0*\d+\b", " ", value)
            return compact(extract_base_anime_name(value))

        candidates = list(dict.fromkeys(str(v).strip() for v in candidates if v and str(v).strip()))
        wanted_exact = list(dict.fromkeys(compact(v) for v in candidates if compact(v)))
        wanted_series = list(dict.fromkeys(series_key(v) for v in candidates if series_key(v)))
        all_channels = await db.get_all_anime_channels()
        records = list((all_channels or {}).items())

        for wanted in wanted_exact:
            ids = {int(cid) for stored, cid in records
                   if compact(stored) == wanted and str(cid).lstrip("-").isdigit()}
            if len(ids) > 1:
                raise RuntimeError(f"Conflicting exact saved mappings for '{base_name}': {sorted(ids)}")
            if ids:
                mapped = next(iter(ids))
                info = await validate_channel_id(mapped)
                if not info:
                    raise RuntimeError(f"Saved /addanime mapping for '{base_name}' points to inaccessible channel {mapped}; refusing Main Channel fallback.")
                await rep.report(f"Automatic RSS destination resolved: {base_name} -> {info.id}", "success", log=False)
                return int(info.id)

        for wanted in wanted_series:
            ids = {int(cid) for stored, cid in records
                   if series_key(stored) == wanted and str(cid).lstrip("-").isdigit()}
            if len(ids) > 1:
                raise RuntimeError(f"Multiple saved channels match '{base_name}': {sorted(ids)}; refusing to guess.")
            if ids:
                mapped = next(iter(ids))
                info = await validate_channel_id(mapped)
                if not info:
                    raise RuntimeError(f"Saved anime channel {mapped} for '{base_name}' is inaccessible; refusing Main Channel fallback.")
                await rep.report(f"Automatic RSS destination resolved by series alias: {base_name} -> {info.id}", "success", log=False)
                return int(info.id)

        selected = await db.list_selected_anime_channels()
        for wanted in wanted_exact:
            ids = {int(row.get("channel_id")) for row in (selected or [])
                   if compact(row.get("anime_name")) == wanted
                   and str(row.get("channel_id", "")).lstrip("-").isdigit()}
            if len(ids) > 1:
                raise RuntimeError(f"Conflicting /uploadchannel selections for '{base_name}': {sorted(ids)}")
            if ids:
                mapped = next(iter(ids))
                info = await validate_channel_id(mapped)
                if not info:
                    raise RuntimeError(f"Selected channel {mapped} for '{base_name}' is inaccessible; refusing Main Channel fallback.")
                return int(info.id)

        await rep.report(f"No saved /addanime or /uploadchannel destination matched '{base_name}'; using Main Channel.", "info", log=False)
        return int(Var.MAIN_CHANNEL)
    except Exception as error:
        await rep.report(f"Anime destination resolution failed for '{name}': {error}. Upload stopped instead of redirecting to Main Channel.", "error")
        raise


async def create_anime_channel(name, aniInfo):
    try:
        if not Var.USER_SESSION:
            await rep.report("User session not available for channel creation", "error")
            return None

        from pyrogram import Client
        user_client = Client("user_session", session_string=Var.USER_SESSION, 
                           api_id=Var.API_ID, api_hash=Var.API_HASH)

        await user_client.start()

        anime_format = (aniInfo.adata.get("format", "") or "").lower()
        is_movie = anime_format == "movie" or (
            hasattr(aniInfo, "is_movie_title") and aniInfo.is_movie_title(name)
        )

        titles = aniInfo.adata.get("title", {})
        channel_name = titles.get("english") or titles.get("romaji") or clean_anime_title(name)
        title = channel_name
        status = aniInfo.adata.get("status", "Unknown").capitalize()
        genres = aniInfo.adata.get("genres", [])[:3]
        genres_formatted = ", ".join(genres) if genres else "Unknown"

        if is_movie:
            description = (
                f"â¢ Movie: {title}\n"
                f"â¢ Status: {status}\n"
                f"â¢ Genres: {genres_formatted}\n\n"
                f"Powered by @{Var.BOT_USERNAME}"
            )
        else:
            description = (
                f"â¢ Anime: {title}\n"
                f"â¢ Status: {status}\n"
                f"â¢ Genres: {genres_formatted}\n\n"
                f"Powered by @{Var.BOT_USERNAME}"
            )

        created = await user_client.create_channel(channel_name, description)
        channel_id = created.id

        poster_url = (
            aniInfo.adata.get("coverImage", {}).get("large")
            or aniInfo.adata.get("coverImage", {}).get("medium")
            or aniInfo.adata.get("coverImage", {}).get("small")
        )
        if poster_url:
            filename = f"/tmp/{channel_id}_logo.jpg"
            filename = download_image(poster_url, filename)
            if filename:
                try:
                    await user_client.set_chat_photo(channel_id, photo=filename)
                    print(f"Set channel photo for {channel_id} successfully!")
                    remove(filename)
                except Exception as e:
                    print(f"Failed to set channel photo: {e}")
                    await rep.report(f"Failed to set channel photo: {e}", "warning")
            else:
                print("Image file was not downloaded or does not exist.")
                await rep.report(f"Image file was not downloaded or does not exist.", "warning")
        else:
            print("No poster URL found in AniList data.")
            await rep.report(f"No poster URL found in AniList data.", "warning")

        try:
            from pyrogram.types import ChatPrivileges
            await user_client.promote_chat_member(
                channel_id,
                Var.CREATION_USERNAME,
                privileges=ChatPrivileges(
                    can_post_messages=True,
                    can_edit_messages=True,
                    can_delete_messages=True,
                    can_invite_users=True,
                    can_change_info=True,
                    can_pin_messages=True,
                    can_manage_chat=True,
                    can_manage_video_chats=False,
                    is_anonymous=False
                )
            )
            await rep.report(f"Successfully added and promoted bot in channel", "info")
        except Exception as e:
            await rep.report(f"Failed to add/promote bot in channel: {e}", "error")

        # Keep the channel clean: do not publish a standalone series-info
        # poster/sticker. The first channel post is the actual ANIME SOUL
        # episode card, matching the proven 16-Nov workflow.

        await db.add_anime_channel_mapping(channel_name, channel_id)

        await asleep(2)

        await user_client.stop()

        await rep.report(f"Successfully created channel: {channel_name} (ID: {channel_id})", "info")
        return channel_id

    except Exception as e:
        await rep.report(f"Failed to create anime channel: {e}", "error")
        return None


async def build_anime_soul_poster(anime_info, anime_name, output_path, episode_label=None, artwork_override=None):
    """Create the ANIME SOUL split-screen streaming thumbnail (16:9)."""
    import io
    import textwrap
    from PIL import Image, ImageDraw, ImageFont, ImageOps, ImageFilter, ImageEnhance

    data = anime_info.adata or {}
    titles = data.get("title") or {}
    title = titles.get("english") or titles.get("romaji") or anime_name

    def clean_value(value, default=""):
        if isinstance(value, list):
            value = value[0] if value else default
        return str(value or default).strip()

    season = clean_value(anime_info.pdata.get("anime_season"), "01")
    episode = clean_value(episode_label or anime_info.pdata.get("episode_number"), "01")
    try:
        season = str(int(season))
    except Exception:
        pass
    try:
        episode = str(int(episode)).zfill(2)
    except Exception:
        pass

    cover_data = data.get("coverImage") or {}
    # Try the explicitly configured anime banner first, then every real AniList
    # artwork field. Never use a generic 404/not-found placeholder as a poster.
    artwork_urls = []
    for candidate in (
        artwork_override,
        cover_data.get("extraLarge"),
        cover_data.get("large"),
        data.get("poster_url"),
        data.get("bannerImage"),
    ):
        candidate = str(candidate or "").strip()
        if (
            candidate
            and candidate not in artwork_urls
            and "not-found" not in candidate.lower()
            and "404" not in candidate.lower()
        ):
            artwork_urls.append(candidate)

    if not artwork_urls:
        await rep.report(
            f"ANIME SOUL artwork URL missing for '{title}'; using generated branded 16:9 fallback.",
            "warning",
            log=False,
        )

    art = None
    last_art_error = None
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(25.0, connect=10.0),
        follow_redirects=True,
    ) as client:
        for artwork_url in artwork_urls:
            try:
                response = await client.get(artwork_url)
                response.raise_for_status()
                # A successful HTTP response can still be an HTML 404 page.
                content_type = response.headers.get("content-type", "").lower()
                if content_type and not (
                    content_type.startswith("image/")
                    or "octet-stream" in content_type
                ):
                    raise ValueError(f"URL returned non-image content ({content_type})")
                candidate_image = Image.open(io.BytesIO(response.content))
                candidate_image.verify()
                candidate_image = Image.open(io.BytesIO(response.content)).convert("RGB")
                candidate_image.load()
                art = candidate_image
                break
            except Exception as exc:
                last_art_error = exc
                await rep.report(
                    f"Artwork source rejected for '{title}' ({artwork_url}): {exc}",
                    "warning",
                    log=False,
                )

    if art is None:
        # Artwork failure must never block a valid episode upload. Build a
        # branded 16:9 fallback background from generated pixels (not a raw
        # portrait poster and not a remote placeholder image).
        await rep.report(
            f"ANIME SOUL artwork unavailable for '{title}'; using generated branded 16:9 fallback. "
            f"Last artwork error: {last_art_error}",
            "warning",
            log=False,
        )
        W, H = 1600, 900
        art = Image.new("RGB", (W, H), (12, 16, 30))
        fallback_draw = ImageDraw.Draw(art)
        for x in range(W):
            blend = x / max(1, W - 1)
            color = (
                int(12 + 28 * blend),
                int(16 + 8 * blend),
                int(30 + 42 * blend),
            )
            fallback_draw.line((x, 0, x, H), fill=color)
        # Subtle geometric accents keep the card intentional and readable.
        for offset in range(-H, W, 180):
            fallback_draw.line(
                (offset, 0, offset + H, H),
                fill=(38, 54, 92),
                width=3,
            )

    W, H = 1600, 900
    split_x = 690
    art = ImageEnhance.Color(art).enhance(1.08)
    art = ImageEnhance.Contrast(art).enhance(1.04)

    # Left: full-height poster artwork, cropped to fill without stretching.
    left_art = ImageOps.fit(
        art, (split_x, H), method=Image.Resampling.LANCZOS,
        centering=(0.5, 0.45),
    )

    # Right: same anime artwork, blurred and washed out under a translucent light panel.
    right_art = ImageOps.fit(
        art, (W - split_x, H), method=Image.Resampling.LANCZOS,
        centering=(0.5, 0.35),
    ).filter(ImageFilter.GaussianBlur(16))
    right_art = ImageEnhance.Brightness(right_art).enhance(1.8)
    right_art = ImageEnhance.Color(right_art).enhance(0.45)

    canvas = Image.new("RGB", (W, H), (245, 246, 250))
    canvas.paste(left_art, (0, 0))
    canvas.paste(right_art, (split_x, 0))
    overlay = Image.new("RGBA", (W - split_x, H), (250, 250, 253, 222))
    canvas.paste(overlay, (split_x, 0), overlay)
    draw = ImageDraw.Draw(canvas)

    regular_candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf",
    ]
    bold_candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf",
    ]
    def font(size, bold=False):
        for path in (bold_candidates if bold else regular_candidates):
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                continue
        return ImageFont.load_default()

    def fit_line(text, fnt, max_width):
        text = str(text)
        while text and draw.textbbox((0, 0), text, font=fnt)[2] > max_width:
            text = text[:-2].rstrip() + "…"
        return text

    def wrapped(text, fnt, max_width, max_lines):
        words = re.sub(r"\\s+", " ", str(text or "")).split()
        lines, current = [], ""
        for word in words:
            candidate = (current + " " + word).strip()
            if draw.textbbox((0, 0), candidate, font=fnt)[2] <= max_width:
                current = candidate
            else:
                if current:
                    lines.append(current)
                current = word
            if len(lines) >= max_lines:
                break
        if current and len(lines) < max_lines:
            lines.append(current)
        if len(lines) == max_lines and len(words) > sum(len(x.split()) for x in lines):
            lines[-1] = fit_line(lines[-1] + "…", fnt, max_width)
        return lines

    def wrap_complete(text, fnt, max_width):
        """Wrap every title word; never drop the tail of a long AniList title."""
        words = re.sub(r"\\s+", " ", str(text or "")).split()
        lines, current = [], ""
        for word in words:
            candidate = (current + " " + word).strip()
            if draw.textbbox((0, 0), candidate, font=fnt)[2] <= max_width:
                current = candidate
            else:
                if current:
                    lines.append(current)
                current = word
        if current:
            lines.append(current)
        return lines

    # Left poster branding and title overlay.
    left_overlay = Image.new("RGBA", (split_x, H), (0, 0, 0, 0))
    left_draw = ImageDraw.Draw(left_overlay)
    for y in range(560, H):
        alpha = int(205 * ((y - 560) / (H - 560)))
        left_draw.line((0, y, split_x, y), fill=(0, 0, 0, alpha))
    canvas.paste(left_overlay, (0, 0), left_overlay)
    draw = ImageDraw.Draw(canvas)

    draw.rounded_rectangle((34, 30, 330, 90), radius=15, fill=(8, 12, 22), outline=(255,255,255), width=2)
    draw.text((55, 45), "ANIME SOUL", font=font(29, True), fill=(255,255,255))
    draw.text((235, 51), "/ STREAM", font=font(16, True), fill=(235,55,70))
    # Show the complete AniList title across lines instead of truncating it.
    left_title_font = font(38, True)
    left_title_lines = wrap_complete(str(title), left_title_font, split_x - 84)
    if len(left_title_lines) == 3:
        left_title_font = font(32, True)
        left_title_lines = wrap_complete(str(title), left_title_font, split_x - 84)
    left_title_y = 720 if len(left_title_lines) <= 2 else 690
    for title_line in left_title_lines:
        draw.text((42, left_title_y), title_line, font=left_title_font,
                  fill=(255,255,255), stroke_width=2, stroke_fill=(0,0,0))
        left_title_y += left_title_font.size + 8
    draw.text((48, 850), f"SEASON {season}   •   EPISODE {episode}",
              font=font(23, True), fill=(255,220,70))

    # Right-side streaming dashboard header and content geometry.
    rx = split_x + 58
    right_w = W - rx - 58
    draw.text((rx, 40), "ANIME SOUL", font=font(25, True), fill=(15,18,27))
    draw.text((rx+210, 45), "/ STREAM", font=font(18), fill=(210,35,55))
    nav = "HOME     ANIME     SCHEDULE     LIBRARY"
    nav_font = font(17, True)
    nav_width = draw.textbbox((0,0), nav, font=nav_font)[2]
    if nav_width < right_w:
        draw.text((W-58-nav_width, 48), nav, font=nav_font, fill=(35,38,48))

    # Wrap the complete AniList title instead of cutting it off with an ellipsis.
    title_font = font(50, True)
    title_lines = wrap_complete(str(title), title_font, right_w)
    if len(title_lines) == 3:
        title_font = font(42, True)
        title_lines = wrap_complete(str(title), title_font, right_w)
    title_y = 150
    for title_line in title_lines:
        draw.text((rx, title_y), title_line, font=title_font, fill=(8,10,18))
        title_y += title_font.size + 10

    rule_y = title_y + 8
    draw.rounded_rectangle((rx, rule_y, rx+right_w, rule_y+8), radius=4, fill=(25,92,190))
    pill_y = rule_y + 32
    draw.rounded_rectangle((rx, pill_y, rx+195, pill_y+56), radius=26, fill=(20,91,190))
    draw.text((rx+25, pill_y+13), f"SEASON {season}", font=font(23, True), fill=(255,255,255))
    draw.rounded_rectangle((rx+215, pill_y, rx+440, pill_y+56), radius=26, outline=(65,70,85), width=2, fill=(255,255,255))
    draw.text((rx+238, pill_y+13), f"EPISODE {episode}", font=font(23, True), fill=(18,20,28))
    draw.rounded_rectangle((rx+right_w-112, pill_y, rx+right_w, pill_y+56), radius=12, outline=(20,24,35), width=2)
    draw.text((rx+right_w-92, pill_y+13), "HD", font=font(25, True), fill=(18,20,28))

    # Place the AniList synopsis below the variable-height title block.
    synopsis = re.sub(r"<[^>]+>", " ", str(data.get("description") or "Discover the story in this anime."))
    synopsis = re.sub(r"\\s+", " ", synopsis).strip()
    syn_font = font(19)
    sy = pill_y + 82
    synopsis_lines = max(2, min(6, (735 - sy) // 29))
    for line in wrapped(synopsis, syn_font, right_w, synopsis_lines):
        draw.text((rx, sy), line, font=syn_font, fill=(35,38,48))
        sy += 29

    # Watch button.
    button_y = min(650, max(sy + 18, pill_y + 145))
    draw.rounded_rectangle((rx, button_y, rx+310, button_y+78), radius=38, fill=(12,14,20))
    draw.polygon([(rx+38,button_y+24),(rx+38,button_y+54),(rx+64,button_y+39)], fill=(255,255,255))
    draw.text((rx+83, button_y+22), "WATCH NOW", font=font(25, True), fill=(255,255,255))
    draw.ellipse((rx+340, button_y+2, rx+416, button_y+78), outline=(75,80,92), width=2)
    draw.text((rx+363, button_y+19), "☆", font=font(38), fill=(20,24,34))

    # Metadata row at the bottom.
    line_y = 770
    draw.line((rx, line_y, W-58, line_y), fill=(130,135,145), width=2)
    studio_nodes = (data.get("studios") or {}).get("nodes") or []
    studio = studio_nodes[0].get("name") if studio_nodes else "Not listed"
    year = (data.get("startDate") or {}).get("year") or data.get("seasonYear") or "—"
    genres = ", ".join((data.get("genres") or [])[:2]) or "Anime"
    status = str(data.get("status") or "—").replace("_", " ").title()
    metadata = [
        ("YEAR", str(year)),
        ("STUDIO", str(studio)),
        ("GENRES", genres),
        ("STATUS", status),
    ]
    col_w = right_w // 4
    for i, (label, value) in enumerate(metadata):
        x = rx + i * col_w
        draw.text((x, 795), label, font=font(14, True), fill=(100,105,115))
        draw.text((x, 823), fit_line(value, font(17, True), col_w-14), font=font(17, True), fill=(15,18,27))

    os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)
    canvas.save(output_path, "JPEG", quality=94, optimize=True, progressive=True)
    return output_path


async def get_animes(name, torrent, force=False, qualities_override=None, destination_channel=None, manual_search=False, mapped_channel=None, defer_main_announcement=False, retry_mode=False):
    # Manual selected-channel batches can hold automatic processing while active.
    mode = await db.get_mode()
    if mode != "anime":
        await rep.report(f"Skipping {name} because mode is not anime (current mode: {mode})", "info")
        return

    try:
        cleaned_name = clean_anime_title(name)
        base_name = extract_base_anime_name(cleaned_name)
        normalized_name = normalize_anime_name_for_search(base_name)
        
        gdrive_status = await db.get_gdrive_upload()
        if gdrive_status == "on":
            print(f"Checking GDrive mapping for: {normalized_name}")
            await asleep(1.5)
            possible_names = await get_all_possible_anime_names(normalized_name)
            
            for check_name in possible_names:
                for quality in Var.QUALS:
                    gdrive_link = await db.get_gdrive_mapping(check_name, quality)
                    if gdrive_link:
                        await rep.report(f"Found GDrive mapping for {check_name} - {quality}p", "info")
                        await db.saveAnime(torrent, "1", quality, None, gdrive_link)
                        break
                    
        upload_mode = await db.get_upload_mode()
        print(f"get_animes: upload_mode={upload_mode}")
        # Manual /search provides one exact selected torrent. The low-end auto mode
        # ignores that torrent and substitutes configured RSS_LOW_END feeds, so use
        # the standard selected-torrent pipeline for manual searches.
        if upload_mode == "low_end" and not manual_search:
            print(f"get_animes: calling process_low_end for {name}")
            return await process_low_end(
                name, torrent, force=force,
                destination_channel=destination_channel, mapped_channel=mapped_channel
            )
    except Exception as e:
        await rep.report(f"Error checking upload mode: {str(e)}", "error")
        return

    if not await is_valid_torrent_url(torrent):
        await rep.report(f"Invalid or non-torrent URL for {name}: {torrent}", "error")
        return

    episode_lock_token = None
    ani_id = ep_no = None
    try:
        aniInfo = TextEditor(name)
        await aniInfo.load_info()
        ani_id, ep_no = aniInfo.adata.get('id'), aniInfo.pdata.get("episode_number")
        if isinstance(ep_no, list):
            ep_no = ep_no[0] if ep_no else None
        ep_no = str(ep_no) if ep_no else None
        if manual_search:
            # /addtask receives an explicit RSS item. Prefer its SxxExx value
            # over AniList's episode_number (which can be absent or refer to
            # a different season/absolute numbering scheme).
            release_episode = extract_release_episode(name)
            if release_episode:
                ep_no = str(int(release_episode))
                aniInfo.pdata["episode_number"] = ep_no

            season_match = re.search(
                r"\bS\s*0*(\d{1,2})\s*(?:E|[-._ ])",
                str(name),
                re.IGNORECASE,
            )
            if season_match:
                aniInfo.pdata["anime_season"] = str(int(season_match.group(1))).zfill(2)

        # Retry AniList matching with the cleaned series title for BOTH scheduled
        # RSS and manual /search releases. A release-group/quality suffix can make
        # the first lookup fail even though the episode number is present.
        if not ani_id:
            fallback_title = extract_base_anime_name(clean_anime_title(name))
            if fallback_title:
                try:
                    fallback_info = TextEditor(fallback_title)
                    await fallback_info.load_info()
                    fallback_id = fallback_info.adata.get("id")
                    if fallback_id:
                        aniInfo = fallback_info
                        ani_id = fallback_id
                except Exception as lookup_error:
                    await rep.report(
                        f"RSS AniList title fallback failed for '{fallback_title}': "
                        f"{lookup_error}", "warning", log=False
                    )

        # Preserve the exact RSS episode and season after a fallback metadata lookup.
        if ep_no:
            aniInfo.pdata["episode_number"] = str(ep_no)
        if manual_search and season_match:
            aniInfo.pdata["anime_season"] = str(int(season_match.group(1))).zfill(2)

        # AniList can legitimately fail to resolve an alternate/transliterated
        # title. A parsed release episode is still safe to process with a stable
        # normalized local ID, shared by scheduled RSS and manual search.
        if ep_no and not ani_id:
            season_match = re.search(
                r"\bS\s*0*(\d{1,2})\s*(?:E|[-._ ])",
                str(name),
                re.IGNORECASE,
            )
            season_key = f"S{int(season_match.group(1)):02d}" if season_match else "S00"
            title_key = normalize_anime_name_for_search(
                extract_base_anime_name(clean_anime_title(name))
            ) or "unknown-anime"
            ani_id = f"manual:{title_key}:{season_key}"

        # Some title-search endpoints return the AniList ID but omit the
        # synopsis/cover fields. Re-fetch the exact media by ID before building
        # the ANIME SOUL poster/caption; never substitute another title's data.
        if str(ani_id).isdigit() and not str(aniInfo.adata.get("description") or "").strip():
            try:
                details_query = """
                query ($id: Int) {
                  Media(id: $id, type: ANIME) {
                    id
                    title { english romaji native }
                    description(asHtml: false)
                    coverImage { extraLarge large }
                    bannerImage
                    genres
                    status
                    format
                    season
                    seasonYear
                    episodes
                    averageScore
                    duration
                    startDate { year month day }
                    endDate { year month day }
                    studios(isMain: true) { nodes { name } }
                    synonyms
                    siteUrl
                  }
                }
                """
                async with httpx.AsyncClient(timeout=httpx.Timeout(20.0, connect=8.0)) as metadata_client:
                    details_response = await metadata_client.post(
                        ANILIST_URL,
                        json={"query": details_query, "variables": {"id": int(ani_id)}},
                        headers={"Accept": "application/json", "Content-Type": "application/json"},
                    )
                    details_response.raise_for_status()
                    exact_data = (details_response.json().get("data") or {}).get("Media") or {}
                if int(exact_data.get("id") or 0) == int(ani_id):
                    aniInfo.adata.update({key: value for key, value in exact_data.items() if value is not None})
                    aniInfo.adata["id"] = int(ani_id)
                    await rep.report(
                        f"Recovered exact AniList synopsis and poster metadata by ID {ani_id} for {name}.",
                        "success", log=False,
                    )
            except Exception as metadata_error:
                await rep.report(
                    f"Exact AniList synopsis refresh failed for {name} (ID {ani_id}): {metadata_error}",
                    "warning", log=False,
                )

        if not ep_no:
            ep_no = extract_release_episode(name)
        if not ep_no:
            await rep.report(
                f"RSS release held: episode number could not be parsed from '{name}'. "
                "No download or channel post was started.",
                "warning",
                log=False,
            )
            return "metadata_unresolved"
        if not ani_id:
            await rep.report(
                f"RSS release held: could not resolve a stable anime identity for '{name}'. "
                "No download or channel post was started.",
                "warning",
                log=False,
            )
            return "metadata_unresolved"

        # Check cache and confirmed channel posts before claiming the global
        # episode lock. Returning "already_published" after claiming used to
        # leak a 12-hour MongoDB lock and make every later /retry return
        # "in_progress" for an otherwise completed episode.
        # Cache state per anime episode, not per series. Using ani_id alone
        # incorrectly blocks later episodes.
        episode_key = f"{ani_id}:{ep_no or 'unknown'}"
        encoding_enabled = await db.get_encoding()
        if not force and episode_key in ani_cache['completed']:
            return "already_published"
        if not force and episode_key in ani_cache['ongoing']:
            return "in_progress"
        ani_cache['ongoing'].add(episode_key)

        # Resolve the actual per-anime destination BEFORE duplicate checks.
        # /addanime mappings live in anime_channels; the resolver checks that
        # collection as well as the newer selected_anime_channels collection.
        target_channel = (
            int(destination_channel)
            if destination_channel is not None
            else int(mapped_channel)
            if mapped_channel is not None
            else int(await get_or_create_anime_channel(name, aniInfo))
        )
        target_channel = await resolve_upload_destination(
            target_channel,
            source="Selected /configured anime destination",
        )

        # The publication branch below uses destination_channel directly. Keep it
        # synchronized with the validated fallback target to avoid sending to a stale ID.
        if destination_channel is not None:
            destination_channel = target_channel
        existing_target_post = (
            await db.getAnimeMainPost(ani_id, ep_no)
            if target_channel == int(Var.MAIN_CHANNEL)
            else await db.getAnimeDestinationPost(ani_id, ep_no, target_channel)
        )
        # Admin-selected /search is an explicit republish request. Do not
        # skip an existing destination post: continue to the FILE_STORE
        # checkpoint, reuse verified qualities, and publish a fresh post with
        # fresh Monkey file-share links.
        if existing_target_post and not (force and manual_search) and not retry_mode:
            # Automatic ongoing RSS uploads must treat a confirmed destination
            # post as terminal: complete its resume record and cache the episode
            # so it is never downloaded, encoded, or retried again.
            await db.markAnimeResumeComplete(ani_id, ep_no)
            ani_cache['completed'].add(episode_key)
            ani_cache['ongoing'].discard(episode_key)
            return "already_published"

        # Claim only after duplicate/complete-post checks. Every path after this
        # point is inside the function's try/finally and releases the token.
        episode_lock_token = uuid.uuid4().hex
        if not await db.claimAnimeEpisode(
            ani_id, ep_no, episode_lock_token, takeover=bool(retry_mode)
        ):
            ani_cache['ongoing'].discard(episode_key)
            return "in_progress"

        # Telegram Bot API accounts cannot read channel history (messages.GetHistory).
        # Duplicate prevention must use the durable MongoDB post checkpoint above.
        # Never call bot.get_chat_history here: it raises BOT_METHOD_INVALID for bots
        # and previously stopped valid uploads before download/encoding.
        #
        # Legacy posts created before checkpoints need a one-time admin migration:
        # record their message IDs in the anime post collection. The bot cannot
        # discover those old posts through the Bot API.
        # Keep the torrent source in MongoDB so a restart can rediscover this
        # episode even after it falls out of the RSS feed window.
        await db.saveAnimeResume(ani_id, ep_no, name, torrent, destination_channel=target_channel)
        
        if force or retry_mode or not existing_target_post:
            
            if "[Batch]" in name or "(Batch)" in name:
                await rep.report(f"Batch torrent detected; processing 720p batch: {name}", "info")
                batch_audio = "Dual" if re.search(r"\bdual\b", name, re.IGNORECASE) else ("Dub" if re.search(r"\b(dub|english)\b", name, re.IGNORECASE) else "Sub")
                await process_batch_anime(name, torrent, batch_audio)
                if 'ani_id' in locals() and 'ep_no' in locals():
                    await db.markAnimeResumeComplete(ani_id, ep_no)
                    ani_cache['completed'].add(episode_key)
                    ani_cache['ongoing'].discard(episode_key)
                return
            
            await rep.report(f"New Anime Torrent Found!\n{name}", "info")
            cleaned_name = clean_anime_title(name)
            channel_to_use = target_channel
            
            channel_valid = False
            for attempt in range(3):
                if await validate_channel_id(channel_to_use):
                    channel_valid = True
                    break
                await asyncio.sleep(2)
            
            if not channel_valid:
                raise RuntimeError(
                    f"Configured destination channel {channel_to_use} is inaccessible; "
                    "upload stopped to prevent publishing to the wrong channel."
                )
            
            post_msg = None
            photo_path = None
            all_banners = await db.list_anime_banners()
            banner_url = None
            
            for banner_key, url in all_banners:
                if banner_key.lower() in name.lower():
                    banner_url = url
                    break
            
            if banner_url:
                photo_url = banner_url
            elif hasattr(Var, 'ANIME') and Var.ANIME in name:
                photo_url = getattr(Var, "CUSTOM_BANNER", None)
            else:
                photo_url = (
                    (aniInfo.adata.get("coverImage") or {}).get("extraLarge")
                    or (aniInfo.adata.get("coverImage") or {}).get("large")
                    or (aniInfo.adata.get("coverImage") or {}).get("medium")
                    or (aniInfo.adata.get("coverImage") or {}).get("small")
                    or aniInfo.adata.get("poster_url")
                    or aniInfo.adata.get("bannerImage")
                )

            poster_path = f"thumbs/anime_soul_{aniInfo.adata.get('id') or hashlib.md5(cleaned_name.encode()).hexdigest()}.jpg"
            try:
                photo_path = await build_anime_soul_poster(
                    aniInfo, cleaned_name, poster_path,
                    episode_label=ep_no,
                    artwork_override=photo_url,
                )
            except Exception as poster_error:
                await rep.report(
                    f"ANIME SOUL poster builder failed for '{cleaned_name}': {poster_error}; "
                    "creating a local branded fallback card.",
                    "warning",
                )
                photo_path = None

            # Final fail-safe: never hold a valid episode because a remote poster,
            # AniList artwork, or the styled-card builder failed. The builder above
            # searches AniList, Kitsu and Jikan first; this local 16:9 card is the
            # last fallback and contains the exact anime/episode identity.
            from PIL import Image as PILImage, ImageDraw as PILImageDraw, ImageFont as PILImageFont
            if not photo_path or not ospath.isfile(photo_path) or ospath.getsize(photo_path) <= 0:
                os.makedirs(os.path.dirname(poster_path) or ".", exist_ok=True)
                fallback = PILImage.new("RGB", (1600, 900), (12, 16, 30))
                draw = PILImageDraw.Draw(fallback)
                for x in range(1600):
                    t = x / 1599
                    draw.line((x, 0, x, 900),
                              fill=(int(12 + 30*t), int(16 + 10*t), int(30 + 48*t)))
                title_font = None
                for font_path in (
                    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
                    "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf",
                ):
                    try:
                        title_font = PILImageFont.truetype(font_path, 58)
                        break
                    except Exception:
                        pass
                title_font = title_font or PILImageFont.load_default()
                small_font = PILImageFont.load_default()
                draw.rounded_rectangle((70, 70, 1530, 830), radius=42,
                                       outline=(65, 105, 190), width=5)
                draw.text((115, 260), "ANIME SOUL", font=title_font, fill=(255, 255, 255))
                draw.text((115, 390), str(aniInfo.adata.get("title", {}).get("english")
                         or aniInfo.adata.get("title", {}).get("romaji")
                         or cleaned_name), font=title_font, fill=(220, 230, 255))
                draw.text((120, 540),
                          f"SEASON {aniInfo.pdata.get('anime_season') or '1'}  •  EPISODE {ep_no or '??'}",
                          font=title_font, fill=(255, 220, 90))
                draw.text((120, 700), "POSTER UNAVAILABLE • EPISODE UPLOAD",
                          font=small_font, fill=(190, 205, 235))
                fallback.save(poster_path, "JPEG", quality=92, optimize=True)
                photo_path = poster_path

            # Verify that the generated upload thumbnail is a real 16:9 image.
            with PILImage.open(photo_path) as generated_card:
                if generated_card.size != (1600, 900):
                    raise RuntimeError(
                        f"Thumbnail fallback produced invalid dimensions for '{cleaned_name}': "
                        f"{generated_card.size}; expected 1600x900."
                    )
            post_msg = None
            stat_msg = await bot.send_message(chat_id=Var.LOG_CHANNEL, text=f"<b>Processing:</b> {name}\nDownloading...")
            
            dl_path = await download_torrent(torrent, name)
            if not dl_path or not ospath.exists(dl_path):
                await rep.report(f"File Download Incomplete for {name}, Try Again", "error")
                await stat_msg.delete()
                raise RuntimeError(f"File download incomplete for {name}; RSS item remains retryable.")

            try:
                language_label = await detect_release_language(dl_path, name)
                aniInfo.pdata["audio_type"] = language_label
                await rep.report(f"Detected release language for {name}: {language_label}", "info", log=False)
            except Exception as language_error:
                aniInfo.pdata["audio_type"] = "Unknown"
                await rep.report(f"Could not detect audio/subtitle language for {name}: {language_error}", "warning", log=False)

            post_id = int(datetime.datetime.now().timestamp() * 1000000)
            ffEvent = Event()
            ff_queued[post_id] = ffEvent
            
            if ffLock.locked():
                await editMessage(stat_msg, f"<blockquote>â£ <b>Anime Name :</b> <b><i>{name}</i></b></blockquote>\n\n<pre><i>Queued to Encode...</i></pre>")
                await rep.report("Added Task to Queue...", "info")
            
            await ffQueue.put(post_id)
            await ffEvent.wait()
            await ffLock.acquire()
            try:
                btns = []
                uploaded_qualities = []
                required_qualities = list(qualities_override) if qualities_override else (list(Var.QUALS) if encoding_enabled else ["HDRi"])
                saved_file_ids = await db.getAnimeFileIds(ani_id, ep_no)

                # Build a searchable index of real Telegram storage messages.
                # Match by season + episode + quality + anime-title aliases, not
                # by MongoDB/AniList IDs or an exact generated filename alone.
                import html
                from difflib import SequenceMatcher

                def _plain_storage_name(value):
                    value = html.unescape(str(value or ""))
                    value = re.sub(r"<[^>]+>", "", value)
                    return ospath.basename(value).strip()

                def _normal_title(value):
                    value = _plain_storage_name(value).casefold()
                    value = re.sub(r"\[[^\]]*\]", " ", value)
                    value = re.sub(r"\b(?:480|720|1080|144|240)p\b|\bhdrip\b|\bhdr[iI]\b", " ", value)
                    value = re.sub(r"\bs\d{1,2}e\d{1,3}\b|\bs\d{1,2}\s*[- ]\s*e?\d{1,3}\b", " ", value)
                    value = re.sub(r"\bs\d{1,2}[- ]\d{1,3}\b", " ", value)
                    value = re.sub(r"@[^\s]+", " ", value)
                    value = re.sub(r"\.(mkv|mp4|avi|webm)$", " ", value)
                    return re.sub(r"[^a-z0-9]+", " ", value).strip()

                def _parse_storage_record(value):
                    raw = _plain_storage_name(value)
                    ep_match = re.search(r"\[?s(\d{1,2})\s*[- ]\s*e?(\d{1,3})\]?", raw, re.I)
                    if not ep_match:
                        return None
                    season_no, episode_no = int(ep_match.group(1)), int(ep_match.group(2))
                    if re.search(r"\bhdrip\b|\[hdri\]", raw, re.I):
                        quality_name = "HDRi"
                    else:
                        quality_match = re.search(r"\[(144|240|480|720|1080)p\]", raw, re.I)
                        if not quality_match:
                            return None
                        quality_name = quality_match.group(1)
                    title = raw[ep_match.end():]
                    title = re.split(r"\[(?:144|240|480|720|1080)p\]|\[hdrip\]|\[hdri\]", title, flags=re.I)[0]
                    return season_no, episode_no, quality_name, _normal_title(title)

                season_value = aniInfo.pdata.get("anime_season", "01")
                if isinstance(season_value, list):
                    season_value = season_value[-1] if season_value else "01"
                season_match = re.search(r"\d+", str(season_value or "01"))
                target_season = int(season_match.group(0)) if season_match else 1
                target_episode = int(ep_no) if str(ep_no or "").isdigit() else None

                title_aliases = [
                    name,
                    cleaned_name,
                    base_name,
                    aniInfo.pdata.get("anime_title"),
                ]
                metadata_title = aniInfo.adata.get("title", {})
                if isinstance(metadata_title, dict):
                    title_aliases.extend(metadata_title.get(key) for key in ("english", "romaji", "native"))
                target_titles = {_normal_title(value) for value in title_aliases if value}
                target_titles.discard("")

                # Bot accounts cannot enumerate chat history. Reuse only durable
                # FILE_STORE message IDs saved in MongoDB; never attempt get_chat_history.
                storage_records = []

                def _find_stored_quality(quality):
                    if target_episode is None or not target_titles:
                        return None
                    wanted_quality = "HDRi" if quality.casefold() in ("hdri", "hdrip") else re.sub(r"p$", "", quality.casefold())
                    for (stored_season, stored_episode, stored_quality, stored_title), stored_id in storage_records:
                        if (stored_season, stored_episode) != (target_season, target_episode):
                            continue
                        if stored_quality.casefold() != wanted_quality:
                            continue
                        if not stored_title:
                            continue
                        for wanted_title in target_titles:
                            if stored_title == wanted_title:
                                return stored_id
                            wanted_tokens = set(wanted_title.split())
                            stored_tokens = set(stored_title.split())
                            overlap = len(wanted_tokens & stored_tokens) / max(1, min(len(wanted_tokens), len(stored_tokens)))
                            similarity = SequenceMatcher(None, wanted_title, stored_title).ratio()
                            if overlap >= 0.75 or similarity >= 0.82:
                                return stored_id
                    return None

                async def add_quality_button(qual, msg_id):
                    link = f"https://telegram.me/{Var.FILE_SHARE_BOT_USERNAME}?start={{}}".format(
                        await encode('get-' + str(int(msg_id) * abs(Var.FILE_STORE)))
                    )
                    label = RAW_BTN if qual == "HDRi" else btn_formatter.get(qual, qual + "p")
                    button = InlineKeyboardButton(label, url=link)
                    if btns and len(btns[-1]) == 1:
                        btns[-1].append(button)
                    else:
                        btns.append([button])

                for qual in required_qualities:
                    filename = await aniInfo.get_upname(qual)
                    saved_msg_id = saved_file_ids.get(qual)

                    # First verify the database checkpoint. A stale ID must not
                    # prevent a fallback search in the actual storage channel.
                    if saved_msg_id:
                        try:
                            stored_msg = await bot.get_messages(
                                Var.FILE_STORE, message_ids=int(saved_msg_id)
                            )
                            if not stored_msg or getattr(stored_msg, "empty", False):
                                saved_msg_id = None
                        except Exception as verify_error:
                            await rep.report(
                                f"Saved {qual} message {saved_msg_id} is unavailable; searching storage by filename: {verify_error}",
                                "warning",
                                log=False,
                            )
                            saved_msg_id = None

                    # Recover by season/episode/quality/title from storage.
                    # This also handles changed AniList IDs and filename aliases.
                    if not saved_msg_id:
                        recovered_id = _find_stored_quality(qual)
                        if recovered_id:
                            try:
                                recovered_msg = await bot.get_messages(
                                    Var.FILE_STORE, message_ids=int(recovered_id)
                                )
                                if recovered_msg and not getattr(recovered_msg, "empty", False):
                                    saved_msg_id = int(recovered_id)
                                    saved_file_ids[qual] = saved_msg_id
                                    await db.saveAnimeFileId(ani_id, ep_no, qual, saved_msg_id)
                                    await db.saveAnime(ani_id, ep_no, qual, None)
                                    await rep.report(
                                        f"Recovered existing {qual} for S{target_season:02d}E{target_episode:02d} from storage; skipping re-encode.",
                                        "info",
                                        log=False,
                                    )
                            except Exception as recover_error:
                                await rep.report(
                                    f"Could not verify recovered {qual} storage message {recovered_id}: {recover_error}",
                                    "warning",
                                    log=False,
                                )

                    if saved_msg_id:
                        await add_quality_button(qual, saved_msg_id)
                        uploaded_qualities.append(qual)
                        await rep.report(
                            f"Resume: reusing existing {qual} upload for {name}; skipping encode.",
                            "info",
                            log=False,
                        )
                        continue

                    anime_format = aniInfo.adata.get("format", "").lower()
                    is_movie = anime_format == "movie"
                    await editMessage(
                        stat_msg,
                        f"<blockquote>‣ <b>Anime Name :</b> <b><i>{name}</i></b></blockquote>\n\n"
                        f"<pre><i>Encoding {qual}...</i></pre>"
                    )
                    await rep.report(f"Starting Encode for {qual}...", "info")

                    out_path = None
                    encode_error = None
                    paused_during_encode = False
                    max_encode_attempts = 3
                    for encode_attempt in range(1, max_encode_attempts + 1):
                        if ani_cache.get("global_pause"):
                            paused_during_encode = True
                            encode_error = "Encoding deferred because /pause is active."
                            break
                        await editMessage(
                            stat_msg,
                            f"<b>Encoding:</b> {name} — {qual}p "
                            f"(attempt {encode_attempt}/{max_encode_attempts})",
                        )
                        encoder = FFEncoder(
                            stat_msg, dl_path, filename, qual,
                            is_movie=is_movie,
                            force_default=(encode_attempt > 1),
                            fallback_mode=encode_attempt - 1,
                            quiet_errors=True,
                        )
                        try:
                            out_path = await encoder.start_encode()
                            if out_path and ospath.exists(out_path) and ospath.getsize(out_path) > 0:
                                encode_error = None
                                break
                            encode_error = getattr(encoder, "last_error", None) or (
                                f"FFmpeg produced no valid {qual}p output."
                            )
                            if ani_cache.get("global_pause") or "pause is active" in str(encode_error).casefold():
                                paused_during_encode = True
                                break
                        except Exception as current_encode_error:
                            encode_error = (
                                f"{type(current_encode_error).__name__}: {current_encode_error}"
                            )
                            out_path = None
                            # FFEncoder may raise when /pause is toggled between
                            # the pre-check and process launch. Treat this as a
                            # defer, not a failed encode or a three-attempt retry.
                            if ani_cache.get("global_pause") or "pause is active" in str(current_encode_error).casefold():
                                paused_during_encode = True
                                break
                        if encode_attempt < max_encode_attempts:
                            await editMessage(
                                stat_msg,
                                f"<b>Encoding retry:</b> {name} — {qual}p "
                                f"(attempt {encode_attempt + 1}/{max_encode_attempts})",
                            )
                            await asyncio.sleep(2 * encode_attempt)

                    if paused_during_encode:
                        # Keep the durable resume record, release locks, and let the
                        # schedule scanner resume only after /pause is cleared.
                        # A pause is not an encoding failure and must not trigger retries.
                        try:
                            await stat_msg.delete()
                        except Exception:
                            pass
                        ani_cache["ongoing"].discard(episode_key)
                        await rep.report(
                            f"Encoding deferred for {name} ({qual}p): /pause is active; "
                            "the scheduled episode remains queued for after resume.",
                            "warning",
                            log=False,
                        )
                        return "paused"

                    if not out_path or not ospath.exists(out_path) or ospath.getsize(out_path) <= 0:
                        raise RuntimeError(
                            f"{qual} encoding failed for {name} after {max_encode_attempts} attempts. "
                            f"Last FFmpeg error: {encode_error or 'no output produced'}. "
                            "Previously uploaded qualities remain saved."
                        )

                    await editMessage(
                        stat_msg,
                        f"<blockquote>‣ <b>Anime Name :</b> <b><i>{filename}</i></b></blockquote>\n\n"
                        f"<pre><i>Uploading {qual}...</i></pre>"
                    )
                    msg = await TgUploader(stat_msg).upload(out_path, qual)
                    if not msg or not getattr(msg, "id", None):
                        raise RuntimeError(f"Telegram did not confirm {qual} upload for {name}.")

                    # Persist immediately after Telegram confirms the upload.
                    await db.saveAnimeFileId(ani_id, ep_no, qual, msg.id)
                    await db.saveAnime(ani_id, ep_no, qual, None)
                    saved_file_ids[qual] = msg.id
                    await add_quality_button(qual, msg.id)
                    uploaded_qualities.append(qual)
                    await rep.report(f"Successfully uploaded and checkpointed {qual} for {name}.", "info")
                    bot_loop.create_task(extra_utils(msg.id, out_path))

            finally:
                ffLock.release()
            
            available_quality_map = {quality: True for quality in uploaded_qualities}
            if int(channel_to_use) == int(Var.MAIN_CHANNEL):
                caption = await build_main_channel_feed_caption(
                    aniInfo, name, ep_no, available_quality_map
                )
            else:
                caption = await build_main_channel_announcement_caption(
                    aniInfo, name, ep_no, available_quality_map
                )
            try:
                fontchanger_status = await db.get_fontchanger()
                if fontchanger_status == "on":
                    caption = obfuscate_text_for_copyright(caption)
            except Exception as e:
                await rep.report(f"Error applying font changer: {e}", "warning")

            await stat_msg.delete()
            if btns:
                markup = InlineKeyboardMarkup(btns)
                # Telegram may temporarily rate-limit the Main Channel post.
                # Retry the publish step without re-uploading the already stored files.
                last_publish_error = None
                if retry_mode and existing_target_post:
                    # A retry resumes missing quality checkpoints on the original
                    # episode card. Never create a second card for the same episode.
                    try:
                        existing_message = await bot.get_messages(
                            chat_id=int(channel_to_use),
                            message_ids=int(existing_target_post),
                        )
                        if not existing_message or getattr(existing_message, "empty", False):
                            raise RuntimeError(
                                f"Existing episode post {existing_target_post} is unavailable "
                                f"in destination {channel_to_use}; refusing to create a duplicate."
                            )
                        try:
                            await bot.edit_message_reply_markup(
                                chat_id=int(channel_to_use),
                                message_id=int(existing_target_post),
                                reply_markup=markup,
                            )
                        except Exception as markup_error:
                            # Telegram returns MESSAGE_NOT_MODIFIED when the
                            # existing card already has the exact same keyboard.
                            # That is an idempotent success, not a publish failure.
                            if "MESSAGE_NOT_MODIFIED" not in str(markup_error).upper():
                                raise
                        post_msg = existing_message

                        # A prior attempt may have published the dedicated episode
                        # card but failed before the Main Channel request card.
                        # Resume only the missing Main announcement; never duplicate it.
                        if int(channel_to_use) != int(Var.MAIN_CHANNEL):
                            existing_main_post = await db.getAnimeMainPost(ani_id, ep_no)
                            if not existing_main_post:
                                announcement_markup = await build_anime_watch_markup(
                                    int(channel_to_use)
                                )
                                # Retry must use the same generated ANIME SOUL
                                # 1600x900 artwork as the first publication. Never
                                # replace the designed thumbnail with the raw poster.
                                if not photo_path or not ospath.isfile(photo_path):
                                    raise RuntimeError(
                                        f"Generated ANIME SOUL thumbnail is unavailable for {name}; "
                                        "refusing to publish a raw-poster fallback."
                                    )
                                with open(photo_path, "rb") as thumbnail_file:
                                    announcement_post = await bot.send_photo(
                                        Var.MAIN_CHANNEL,
                                        photo=thumbnail_file,
                                        caption=caption,
                                        reply_markup=announcement_markup,
                                    )
                                if not announcement_post or not getattr(announcement_post, "id", None):
                                    raise RuntimeError(
                                        f"Main Channel request card was not confirmed for {name}."
                                    )
                                await db.saveAnimeMainPost(
                                    ani_id, ep_no, announcement_post.id
                                )
                        # Existing dedicated card and any existing Main request card
                        # are reused; retries never create duplicate posts.
                    except Exception as retry_post_error:
                        raise RuntimeError(
                            f"Could not safely update existing episode post for {name}: "
                            f"{retry_post_error}"
                        ) from retry_post_error
                for publish_attempt in range(0 if post_msg is not None else 5):
                    try:
                        if destination_channel is not None:
                            # Manual /search and /addtask must publish to the
                            # selected anime channel AND announce it in Main.
                            if int(destination_channel) == int(Var.MAIN_CHANNEL):
                                if photo_path and ospath.exists(photo_path):
                                    with open(photo_path, 'rb') as photo_file:
                                        post_msg = await bot.send_photo(destination_channel, photo=photo_file, caption=caption, reply_markup=markup)
                                else:
                                    raise RuntimeError("Designed ANIME SOUL thumbnail disappeared before publication; raw poster fallback is disabled.")
                            else:
                                if photo_path and ospath.exists(photo_path):
                                    with open(photo_path, 'rb') as photo_file:
                                        episode_post = await bot.send_photo(destination_channel, photo=photo_file, caption=caption, reply_markup=markup)
                                else:
                                    raise RuntimeError("Designed ANIME SOUL thumbnail disappeared before publication; raw poster fallback is disabled.")
                                if not episode_post or not getattr(episode_post, "id", None):
                                    raise RuntimeError(f"Selected anime channel did not confirm post for {name}.")
                                if defer_main_announcement:
                                    # /search batches publish one Main Channel post
                                    # only after every selected episode is uploaded.
                                    post_msg = episode_post
                                else:
                                    # Single-item manual jobs such as /addtask keep
                                    # their immediate Main Channel announcement.
                                    announcement_markup = await build_anime_watch_markup(destination_channel)
                                    if photo_path and ospath.exists(photo_path):
                                        with open(photo_path, 'rb') as photo_file:
                                            post_msg = await bot.send_photo(Var.MAIN_CHANNEL, photo=photo_file, caption=caption, reply_markup=announcement_markup)
                                    else:
                                        raise RuntimeError("Designed ANIME SOUL thumbnail disappeared before Main Channel publication; raw poster fallback is disabled.")
                                    if not post_msg or not getattr(post_msg, "id", None):
                                        raise RuntimeError(f"Main Channel join-request announcement failed for {name}.")
                                await db.saveAnimeDedicatedPost(ani_id, ep_no, episode_post.id)
                                await db.saveAnimeDestinationPost(ani_id, ep_no, destination_channel, episode_post.id)
                        elif channel_to_use != Var.MAIN_CHANNEL:
                            # Automatic RSS releases publish the full episode card
                            # in the mapped anime channel AND a join-request card in
                            # Main Channel. Checkpoint the dedicated post immediately
                            # so a Main Channel failure can resume without duplication.
                            if photo_path and ospath.exists(photo_path):
                                with open(photo_path, 'rb') as photo_file:
                                    episode_post = await bot.send_photo(channel_to_use, photo=photo_file, caption=caption, reply_markup=markup)
                            else:
                                raise RuntimeError("Designed ANIME SOUL thumbnail disappeared before publication; raw poster fallback is disabled.")
                            if not episode_post or not getattr(episode_post, "id", None):
                                raise RuntimeError(
                                    f"Mapped anime channel {channel_to_use} did not confirm episode post for {name}."
                                )
                            await db.saveAnimeDedicatedPost(ani_id, ep_no, episode_post.id)
                            await db.saveAnimeDestinationPost(
                                ani_id, ep_no, channel_to_use, episode_post.id
                            )

                            announcement_markup = await build_anime_watch_markup(
                                int(channel_to_use)
                            )
                            if photo_path and ospath.exists(photo_path):
                                with open(photo_path, 'rb') as photo_file:
                                    post_msg = await bot.send_photo(
                                        Var.MAIN_CHANNEL, photo=photo_file,
                                        caption=caption, reply_markup=announcement_markup
                                    )
                            else:
                                raise RuntimeError("Designed ANIME SOUL thumbnail disappeared before Main Channel publication; raw poster fallback is disabled.")
                            if not post_msg or not getattr(post_msg, "id", None):
                                raise RuntimeError(
                                    f"Main Channel request card was not confirmed for {name}."
                                )
                            await db.saveAnimeMainPost(ani_id, ep_no, post_msg.id)
                        elif photo_path and ospath.exists(photo_path):
                            with open(photo_path, 'rb') as photo_file:
                                post_msg = await bot.send_photo(Var.MAIN_CHANNEL, photo=photo_file, caption=caption, reply_markup=markup)
                        else:
                            raise RuntimeError("Designed ANIME SOUL thumbnail disappeared before publication; raw poster fallback is disabled.")
                        last_publish_error = None
                        break
                    except FloodWait as flood:
                        wait_seconds = max(1, int(flood.value) + 1)
                        await rep.report(
                            f"Main Channel FLOOD_WAIT: retrying publish in {wait_seconds}s "
                            f"(attempt {publish_attempt + 1}/5).", "warning"
                        )
                        await asyncio.sleep(wait_seconds)
                        last_publish_error = flood
                    except Exception as publish_error:
                        last_publish_error = publish_error
                        break

                if last_publish_error is not None or post_msg is None:
                    raise RuntimeError(
                        f"Failed to publish completed episode to Main Channel: {last_publish_error}"
                    )

                # Persist the Main Channel post ID immediately after send succeeds.
                if retry_mode and existing_target_post and int(channel_to_use) != int(Var.MAIN_CHANNEL):
                    await db.saveAnimeDestinationPost(
                        ani_id, ep_no, int(channel_to_use), int(existing_target_post)
                    )
                elif int(channel_to_use) == int(Var.MAIN_CHANNEL):
                    await db.saveAnimeMainPost(ani_id, ep_no, post_msg.id)
                else:
                    # Dedicated-channel publication branches persist the real
                    # episode-card ID immediately after sending it. Here post_msg
                    # may instead be the Main Channel request-card ID; never
                    # overwrite the dedicated checkpoint with that different ID.
                    saved_destination_post = await db.getAnimeDestinationPost(
                        ani_id, ep_no, int(channel_to_use)
                    )
                    if not saved_destination_post:
                        await db.saveAnimeDestinationPost(
                            ani_id, ep_no, int(channel_to_use), post_msg.id
                        )
                for uploaded_qual in uploaded_qualities:
                    await db.saveAnime(ani_id, ep_no, uploaded_qual, post_msg.id)

                # Send stickers only after the episode post is confirmed.
                sticker_targets = []
                if retry_mode:
                    # Updating an existing card is not a new publication.
                    sticker_targets = []
                elif destination_channel is not None:
                    # The dedicated episode post and its Main Channel
                    # join-request announcement each receive the priority sticker.
                    sticker_targets = [int(destination_channel)]
                    if int(destination_channel) != int(Var.MAIN_CHANNEL):
                        sticker_targets.append(int(Var.MAIN_CHANNEL))
                elif channel_to_use != int(Var.MAIN_CHANNEL):
                    # Automatic mapped-channel uploads publish a full card in
                    # the dedicated channel and a request card in Main. Brand both.
                    sticker_targets = [int(channel_to_use), int(Var.MAIN_CHANNEL)]
                else:
                    sticker_targets = [int(Var.MAIN_CHANNEL)]

                for sticker_target in dict.fromkeys(sticker_targets):
                    await asleep(max(0, getattr(Var, "STICKER_INTERVAL", 1)))
                    await send_priority_sticker_with_retry(
                        sticker_target, getattr(Var, "STICKER_ID", None)
                    )

                await db.markAnimeResumeComplete(ani_id, ep_no)

                # Mark complete only after the Main Channel post exists.
                ani_cache['completed'].add(episode_key)
                ani_cache['ongoing'].discard(episode_key)
            else:
                await rep.report(f"No qualities uploaded for {name}; no Main Channel post sent", "warning")
                raise RuntimeError(f"No qualities uploaded for {name}; episode remains retryable")

            if encoding_enabled:
                await aioremove(dl_path)
        else:
            # Existing Main Channel post is already recorded.
            await db.markAnimeResumeComplete(ani_id, ep_no)
            ani_cache['completed'].add(episode_key)
        return "uploaded"
    except Exception as error:
        if 'episode_key' in locals():
            ani_cache['ongoing'].discard(episode_key)
        await rep.report(format_exc(), "error")
        # Propagate the failure to fetch_animes so it does not mark this
        # episode as handled and advance to the next RSS item.
        raise
    finally:
        if episode_lock_token and ani_id is not None and ep_no is not None:
            try:
                await db.releaseAnimeEpisode(ani_id, ep_no, episode_lock_token)
            except Exception as release_error:
                await rep.report(
                    f"Could not release automatic episode lock for {ani_id} E{ep_no}: {release_error}",
                    "warning",
                )

async def extra_utils(msg_id, out_path):
    try:
        msg = await bot.get_messages(Var.FILE_STORE, message_ids=msg_id)

        if hasattr(Var, 'BACKUP_FILE_STORE') and Var.BACKUP_FILE_STORE != 0:
            for chat_id in str(Var.BACKUP_FILE_STORE).split():
                try:
                    await msg.copy(int(chat_id))
                except Exception as e:
                    # BACKUP_FILE_STORE is an optional mirror, not the primary
                    # FILE_STORE upload. An invalid/unreachable mirror must
                    # never make a successfully uploaded episode look failed.
                    error_text = str(e)
                    if "CHANNEL_INVALID" in error_text or "PEER_ID_INVALID" in error_text:
                        LOGS.warning(
                            "Optional BACKUP_FILE_STORE %s is not a valid Telegram peer "
                            "for this bot session; primary FILE_STORE upload is unaffected.",
                            chat_id,
                        )
                    else:
                        await rep.report(
                            f"Optional backup to {chat_id} failed; primary FILE_STORE "
                            f"upload is unaffected: {error_text}",
                            "warning",
                        )
    except Exception as e:
        await rep.report(f"Error in extra_utils: {e}", "error")

def safe_dirname(name):
    return re.sub(r'[\\/*?:"<>|\'\n\r\t]', '_', name)

async def download_torrent(torrent_url, name=""):
    try:
        unique_dir = generate_unique_dir(name, torrent_url)
        
        if os.path.exists(unique_dir):
            shutil.rmtree(unique_dir)
        os.makedirs(unique_dir, exist_ok=True)
        
        downloader = TorDownloader(unique_dir)
        dl_path = await downloader.download(torrent_url)
        
        if not dl_path or not os.path.exists(dl_path):
            await rep.report(f"Failed to download torrent: {torrent_url}", "error")
            return None
        
        print(f"Download directory contents: {os.listdir(unique_dir)}")
        print(f"Successfully downloaded to: {dl_path}")
        return dl_path
    except Exception as e:
        await rep.report(f"Download error: {str(e)}", "error")
        return None

async def upload_file(file_path, quality):
    try:
        uploader = TgUploader() 
        msg = await uploader.upload(file_path, quality)
        return msg
    except Exception as e:
        await rep.report(f"Upload error: {str(e)}", "error")
        return None


# The first builder implements the exact split-screen synopsis/episode design.
# Restore it after legacy duplicate definitions so uploadchannel's
# `info_card=True` call is accepted and renders the intended 16:9 card.
build_anime_soul_poster = _build_anime_soul_poster_with_info_card
