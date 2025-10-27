import os
import re
import json
import uuid
from urllib.parse import urlparse, urlunparse

from aiogram import Bot, Dispatcher, types
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.utils import executor
import aiohttp
from bs4 import BeautifulSoup

# -------------------------
# Настройки
# -------------------------
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
if not TELEGRAM_TOKEN:
    raise SystemExit("Set TELEGRAM_TOKEN environment variable (and revoke the token you leaked).")

bot = Bot(token=TELEGRAM_TOKEN)
dp = Dispatcher(bot)

INSTAGRAM_DOMAIN_RE = re.compile(r"(?:www\.)?instagram\.com", re.IGNORECASE)

# Временное хранилище описаний: {key: description}
DESC_CACHE = {}

# -------------------------
# Утилиты
# -------------------------
def inject_before_instagram(url: str, insert: str = "kk") -> str:
    parsed = urlparse(url)
    netloc = parsed.netloc
    new_netloc = INSTAGRAM_DOMAIN_RE.sub(f"{insert}instagram.com", netloc)
    new = parsed._replace(netloc=new_netloc)
    return urlunparse(new)

async def fetch_text(session: aiohttp.ClientSession, url: str, headers=None, timeout=15):
    headers = headers or {
        "User-Agent": "Mozilla/5.0 (compatible; Bot/1.0)"
    }
    async with session.get(url, headers=headers, timeout=timeout) as resp:
        resp.raise_for_status()
        return await resp.text()

def extract_json_shareddata(soup: BeautifulSoup):
    # Ищем window._sharedData или application/ld+json
    for script in soup.find_all("script"):
        if script.string and "window._sharedData" in script.string:
            txt = script.string.strip()
            m = re.search(r"window\._sharedData\s*=\s*({.*?});", txt, flags=re.S)
            if m:
                try:
                    return json.loads(m.group(1))
                except json.JSONDecodeError:
                    pass
    tag = soup.find("script", {"type": "application/ld+json"})
    if tag and tag.string:
        try:
            return json.loads(tag.string)
        except json.JSONDecodeError:
            pass
    return None

def parse_media_from_shareddata(shared):
    media_urls = []
    description = None

    try:
        post = (shared.get("entry_data") or {}).get("PostPage")
        if post and isinstance(post, list) and post[0].get("graphql"):
            node = post[0]["graphql"]["shortcode_media"]
            # gallery
            if node.get("edge_sidecar_to_children"):
                edges = node["edge_sidecar_to_children"]["edges"]
                for e in edges:
                    nd = e["node"]
                    if nd.get("is_video"):
                        media_urls.append(nd.get("video_url"))
                    else:
                        media_urls.append(nd.get("display_url"))
            else:
                if node.get("is_video"):
                    media_urls.append(node.get("video_url"))
                else:
                    media_urls.append(node.get("display_url"))
            # description
            if node.get("edge_media_to_caption", {}).get("edges"):
                desc_edge = node["edge_media_to_caption"]["edges"]
                if desc_edge:
                    description = desc_edge[0]["node"].get("text")
    except Exception:
        pass

    # Fallback на ld+json
    if not media_urls:
        try:
            if isinstance(shared, dict):
                if shared.get("image"):
                    if isinstance(shared["image"], list):
                        media_urls.extend(shared["image"])
                    else:
                        media_urls.append(shared["image"])
                if shared.get("description") and not description:
                    description = shared.get("description")
        except Exception:
            pass

    # og: tags fallback will be done by caller if needed
    media_urls = [u for u in dict.fromkeys(media_urls) if u]
    return media_urls, description

# -------------------------
# Хендлеры
# -------------------------
@dp.message_handler(commands=["start", "help"])
async def cmd_start(message: types.Message):
    await message.answer(
        "Присылайте ссылку на Instagram-пост (или любой URL). Бот попытается сразу отправить медиа (изображения/видео).\n"
        "После отправки медиа будет кнопка «Показать описание». Исходное сообщение с ссылкой бот попытается удалить."
    )

@dp.message_handler()
async def handle_any_message(message: types.Message):
    text = message.text or ""
    url_match = re.search(r"https?://[^\s]+", text)
    if not url_match:
        return await message.reply("Не вижу URL в сообщении. Пришлите ссылку на пост Instagram.")

    orig_url = url_match.group(0)

    # Попытка удалить исходное сообщение пользователя (если бот имеет права)
    try:
        await bot.delete_message(chat_id=message.chat.id, message_id=message.message_id)
    except Exception:
        # Если не получилось — просто продолжим (например, в приватном чате это может не требоваться,
        # в группах обязательно дать боту право delete messages).
        pass

    # Подготовим fetch_url — используем оригинальную ссылку (можно заменять на kkinstagram при желании)
    fetch_url = orig_url

    async with aiohttp.ClientSession() as session:
        try:
            text_html = await fetch_text(session, fetch_url)
        except Exception as e:
            await bot.send_message(chat_id=message.chat.id, text=f"Не удалось получить страницу: {e}")
            return

    soup = BeautifulSoup(text_html, "html.parser")
    shared = extract_json_shareddata(soup)
    media_urls, description = parse_media_from_shareddata(shared or {})

    # fallback: og:image / og:video
    if not media_urls:
        og_video = soup.find("meta", property="og:video")
        og_img = soup.find("meta", property="og:image")
        if og_video and og_video.get("content"):
            media_urls.append(og_video["content"])
        if og_img and og_img.get("content"):
            media_urls.append(og_img["content"])

    if not media_urls:
        await bot.send_message(chat_id=message.chat.id, text="Не удалось найти медиа на странице (возможно, пост приватный или страница изменила структуру).")
        return

    # Отправляем медиа (если больше одного — group)
    media_group = []
    for u in media_urls:
        if re.search(r"\.(mp4|mov|m3u8)(\?|$)", u, re.I) or "video" in u:
            media_group.append(types.InputMediaVideo(media=u))
        else:
            media_group.append(types.InputMediaPhoto(media=u))

    try:
        if len(media_group) == 1:
            m = media_group[0]
            if isinstance(m, types.InputMediaPhoto):
                await bot.send_photo(chat_id=message.chat.id, photo=m.media)
            else:
                await bot.send_video(chat_id=message.chat.id, video=m.media)
        else:
            await bot.send_media_group(chat_id=message.chat.id, media=media_group)
    except Exception:
        # fallback — отправить ссылки
        await bot.send_message(chat_id=message.chat.id, text="Не удалось отправить медиа как файлы — вот прямые ссылки:\n" + "\n".join(media_urls))

    # Подготовим кнопку "Показать описание"
    key = str(uuid.uuid4())
    DESC_CACHE[key] = description  # может быть None

    kb = InlineKeyboardMarkup().add(InlineKeyboardButton("Показать описание", callback_data=f"desc|{key}"))
    await bot.send_message(chat_id=message.chat.id, text="Нажмите, чтобы увидеть описание поста:", reply_markup=kb)

@dp.callback_query_handler(lambda c: c.data and c.data.startswith("desc|"))
async def process_desc_callback(cq: types.CallbackQuery):
    _, key = cq.data.split("|", 1)
    await cq.answer()  # убираем "часики" у пользователя

    desc = DESC_CACHE.pop(key, None)  # достаём и удаляем из кеша
    if desc:
        # Лучше отправлять как простой текст; если длинный — можно отправить как файл
        await bot.send_message(chat_id=cq.message.chat.id, text=f"Описание:\n\n{desc}")
    else:
        await bot.send_message(chat_id=cq.message.chat.id, text="Описание не найдено или больше недоступно.")

# -------------------------
# Запуск
# -------------------------
if __name__ == "__main__":
    executor.start_polling(dp, skip_updates=True)
