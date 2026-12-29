"""把 Discord 的圖片縮小、轉成 JPEG，給小雪看。"""
import asyncio
import base64
import io

import aiohttp
import discord
from PIL import Image, ImageOps

MAX_IMAGES = 3              # 一則訊息最多看幾張
MAX_BYTES = 25 * 1024 * 1024
DOWNLOAD_TIMEOUT = 30       # 秒
MAX_PIXELS = 52_000_000     # 5000 萬畫素的手機照片可以，再大會吃太多記憶體
MAX_RATIO = 20              # 太細長的圖縮小後什麼都看不到
TARGET_PIXELS = 512 * 512   # 純 CPU 看圖很慢，圖越大越久；實測縮到這樣截圖的字還看得清楚
FORMATS = ("PNG", "JPEG", "GIF", "WEBP", "BMP", "AVIF")


class BadImage(Exception):
    """圖片打不開、太大，或是不支援的格式。"""


def find_images(message: discord.Message) -> list[discord.Attachment | discord.StickerItem]:
    images = [a for a in message.attachments if (a.content_type or "").startswith("image/")]
    images += [s for s in message.stickers if s.format is not discord.StickerFormatType.lottie]  # lottie 是向量動畫，不是圖檔
    return images[:MAX_IMAGES]


async def load_images(sources: list[discord.Attachment | discord.StickerItem]) -> list[str]:
    """下載並縮小，回傳 data URL。有一張失敗就整個失敗，免得她對著缺的那張亂講。"""
    if any(getattr(s, "size", 0) > MAX_BYTES for s in sources):
        raise BadImage("檔案太大")
    try:
        async with asyncio.timeout(DOWNLOAD_TIMEOUT):
            files = await asyncio.gather(*(s.read() for s in sources))
    except (discord.DiscordException, aiohttp.ClientError, TimeoutError) as e:
        raise BadImage(f"下載失敗：{e}") from e
    return [await asyncio.to_thread(shrink, data) for data in files]


def shrink(data: bytes) -> str:
    try:
        with Image.open(io.BytesIO(data), formats=FORMATS) as im:  # 動圖只看第一格
            w, h = im.size
            if w * h > MAX_PIXELS or max(w, h) > MAX_RATIO * min(w, h):
                raise BadImage(f"尺寸不支援：{w}x{h}")
            im.draft("RGB", (1024, 1024))  # 大張 JPEG 直接用較小的尺寸解碼，省記憶體
            picture = _flatten(ImageOps.exif_transpose(im))
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as e:
        raise BadImage(f"打不開：{e}") from e

    scale = (TARGET_PIXELS / (picture.width * picture.height)) ** 0.5
    if scale < 1:
        picture = picture.resize((max(1, round(picture.width * scale)), max(1, round(picture.height * scale))), Image.Resampling.LANCZOS)
    out = io.BytesIO()
    picture.save(out, "JPEG", quality=90)
    return "data:image/jpeg;base64," + base64.b64encode(out.getvalue()).decode()


def _flatten(im: Image.Image) -> Image.Image:
    """透明的地方補成白色，不然轉 JPEG 會變黑。"""
    if not im.has_transparency_data:
        return im.convert("RGB")
    im = im.convert("RGBA")
    flat = Image.new("RGB", im.size, "white")
    flat.paste(im, mask=im.getchannel("A"))
    return flat
