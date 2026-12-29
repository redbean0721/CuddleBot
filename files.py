"""把 Discord 的檔案轉成文字，給小雪看。"""
import asyncio
import codecs
import csv
import io
import logging
import re
import zipfile
from collections.abc import Iterable
from pathlib import PurePath

import aiohttp
import discord
import docx
import openpyxl
import pypdf

MAX_FILES = 3
MAX_CHARS = 3000        # 全部檔案加起來。純 CPU 讀 3000 字大約要 20 秒，再多就太久了
MAX_BYTES = 10 * 1024 * 1024
MAX_UNZIPPED = 100 * 1024 * 1024  # Word 和 Excel 其實是 zip，防止解壓縮後塞爆記憶體
MAX_PAGES = 30
MAX_ROWS = 2000
MAX_COLUMNS = 50
TIMEOUT = 30            # 秒，下載和轉換各自計算

UNSUPPORTED = "這種檔案我看不懂喵，我會看文字檔、程式碼、CSV、PDF、Word（docx）和 Excel（xlsx）。"
BROKEN = "這個檔案我打不開喵，是不是壞掉或有密碼？"

log = logging.getLogger(__name__)


class BadFile(Exception):
    """檔案看不了，內容是要直接回給使用者的話。"""


def find_files(message: discord.Message) -> list[discord.Attachment]:
    return [a for a in message.attachments if not (a.content_type or "").startswith("image/")]


async def load_files(sources: list[discord.Attachment], question: str) -> tuple[str, str]:
    """回傳（給她看的檔案內容, 要提醒使用者的話）。有一個失敗就整個失敗，免得她亂講。

    太長的檔案只挑一部分，question 是用來找相關段落的。
    """
    if not sources:
        return "", ""
    notices = [f"一次最多看 {MAX_FILES} 個檔案，後面的我沒看喵"] if len(sources) > MAX_FILES else []
    sources = sources[:MAX_FILES]
    limit = MAX_CHARS // len(sources)
    if any(s.size > MAX_BYTES for s in sources):
        raise BadFile(f"檔案太大了喵，不能超過 {MAX_BYTES // 1024 // 1024} MB。")
    try:
        async with asyncio.timeout(TIMEOUT):
            contents = await asyncio.gather(*(s.read() for s in sources))
        async with asyncio.timeout(TIMEOUT):
            texts = [await asyncio.to_thread(_extract_part, s.filename, data, limit, question) for s, data in zip(sources, contents)]
    except (discord.DiscordException, aiohttp.ClientError, TimeoutError) as e:
        raise BadFile(BROKEN) from e

    parts = []
    for source, (text, is_partial) in zip(sources, texts):
        if is_partial:
            notices.append(f"{source.filename} 太長，我只看了其中一部分喵")
        parts.append(f"檔案 {source.filename} 的內容：\n```\n{text}\n```")
    return "\n\n".join(parts), "\n".join(notices)


def _extract_part(filename: str, data: bytes, limit: int, question: str) -> tuple[str, bool]:
    text = extract(filename, data)
    return (pick(text, limit, question), True) if len(text) > limit else (text, False)


def pick(text: str, limit: int, question: str) -> str:
    """留下開頭和跟問題最有關的段落；都沒有相關的就留開頭和結尾。"""
    chunks = re.findall(r"(?s).{1,200}(?:\n|\Z)|.{1,200}", text)
    question = question.lower()
    words = set(re.findall(r"[a-z0-9_]{2,}", question))
    for run in re.findall(r"[\u4e00-\u9fff]{2,}", question):
        words.update(run[i:i + 2] for i in range(len(run) - 1))  # 中文沒有空格，每兩個字當一個詞

    scores = [0.0] * len(chunks)
    lowered = [c.lower() for c in chunks]
    for word in words:
        found = [i for i, c in enumerate(lowered) if word in c]
        for i in found:
            scores[i] += 1 / len(found)  # 越少見的詞越有參考價值
    related = sorted((i for i, score in enumerate(scores) if score), key=lambda i: -scores[i])
    if not related:
        related = range(len(chunks) - 1, len(chunks) - 1 - limit // 600, -1)  # 三分之一留給結尾

    chosen, used = set(), 0
    for i in [0, *related, *range(len(chunks))]:
        if i not in chosen and used + len(chunks[i]) <= limit:
            chosen.add(i)
            used += len(chunks[i])
    parts, last = [], -1
    for i in sorted(chosen):
        if i != last + 1:
            parts.append("\n（省略）\n")
        parts.append(chunks[i])
        last = i
    return "".join(parts) + ("" if last == len(chunks) - 1 else "\n（省略）")


def extract(filename: str, data: bytes) -> str:
    reader = {".pdf": _pdf, ".docx": _docx, ".xlsx": _xlsx, ".xlsm": _xlsx, ".csv": _csv, ".tsv": _csv}.get(PurePath(filename).suffix.lower(), _text)
    try:
        text = reader(data)
    except BadFile:
        raise
    except Exception as e:  # 壞掉的檔案會讓這些套件丟出各種例外
        log.warning("讀不了 %s：%r", filename, e)
        raise BadFile(BROKEN) from e
    text = re.sub(r"\n{3,}", "\n\n", re.sub(r"[ \t\r]+$", "", text, flags=re.MULTILINE)).strip("\n")
    if not text.strip():
        raise BadFile("這個檔案裡沒有文字喵。如果是掃描的，截圖傳給我看。")
    return text


def _text(data: bytes) -> str:
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return data.decode("utf-16")
    if b"\0" not in data:  # 有 \0 的幾乎都不是文字檔
        for encoding in ("utf-8-sig", "cp950"):  # 台灣的舊檔案和 Excel 存的 CSV 常是 cp950
            try:
                return data.decode(encoding)
            except UnicodeDecodeError:
                pass
    raise BadFile(UNSUPPORTED)


def _csv(data: bytes) -> str:
    text = _text(data)
    try:
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    return _table(csv.reader(io.StringIO(text), dialect))


def _pdf(data: bytes) -> str:
    pdf = pypdf.PdfReader(io.BytesIO(data))
    text = "\n\n".join(page.extract_text() for page in pdf.pages[:MAX_PAGES])
    if len(pdf.pages) > MAX_PAGES:
        text += f"\n（共 {len(pdf.pages)} 頁，只有前 {MAX_PAGES} 頁）"
    return text


def _docx(data: bytes) -> str:
    _check_unzipped_size(data)
    parts = []
    for block in docx.Document(io.BytesIO(data)).iter_inner_content():
        parts.append(block.text if isinstance(block, docx.text.paragraph.Paragraph) else _table([c.text for c in row.cells] for row in block.rows))
    return "\n".join(parts)


def _xlsx(data: bytes) -> str:
    _check_unzipped_size(data)
    book = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    parts = []
    for sheet in book.worksheets:
        if table := _table(sheet.iter_rows(max_row=MAX_ROWS, max_col=MAX_COLUMNS, values_only=True)):
            parts.append(f"工作表 {sheet.title}\n{table}")
    return "\n\n".join(parts)


def _check_unzipped_size(data: bytes):
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        if sum(f.file_size for f in z.infolist()) > MAX_UNZIPPED:
            raise BadFile("這個檔案內容太多了喵，拆小一點再給我。")


def _table(rows: Iterable[Iterable]) -> str:
    """排成 Markdown 表格。實測她直接看 CSV 常對錯欄位，排成表格會準很多。"""
    cells = [["" if c is None else re.sub(r"\s+", " ", str(c)).strip() for c in row] for row in rows]
    cells = [row for row in cells if any(row)]
    if not cells:
        return ""
    width = max(len(row) - next(i for i, c in enumerate(reversed(row)) if c) for row in cells)  # 去掉右邊整欄空的
    lines = ["| " + " | ".join((row + [""] * width)[:width]) + " |" for row in cells]
    return "\n".join([lines[0], "|" + "---|" * width, *lines[1:]])
