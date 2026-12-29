"""小雪聊天：Discord 訊息 -> Open WebUI -> 小雪。

每個頻道對應一個 Open WebUI 聊天，歷史訊息存在 Open WebUI 那邊（它只認自己存的，
不認請求裡帶的舊訊息），所以要縮短上下文只能開一個新聊天，把最後幾輪帶過去。
"""
import asyncio
import logging
import random
import re
import time
import uuid
from dataclasses import dataclass, field, replace
from difflib import SequenceMatcher

import aiohttp
import discord
from discord.ext import tasks
from opencc import OpenCC

from files import MAX_CHARS, BadFile, find_files, load_files
from images import BadImage, find_images, load_images

KEEP_TURNS = 10      # 換新聊天時最多帶過去幾輪
KEEP_CHARS = 2000    # 帶過去的問答最多幾個字（不含檔案），每輪很長時就少帶幾輪
MAX_CONTEXT = 5500   # 帶檔案時對話最多到幾個 token；模型上限 8192，要留位置給搜尋結果和她的回答
MAX_TURNS = 25       # Open WebUI 沒回報 token 數時，改用輪數限制
MAX_WAITING = 5      # 最多幾句在排隊（含正在回答的），超過就請對方等等
REPLY_TIMEOUT = 180  # 一句最多等幾秒

# 會接在 Open WebUI「小雪」模型自己的系統提示後面，只影響 Discord
# 不要再加長：實測規則寫太多，她就不去查資料了（5 題只查 1 題）。其他要擋的放在下面的規則
DISCORD_PROMPT = "這裡是 Discord 群組，每句話開頭是說話的人的名字，不要標記任何人。你 18 歲，不假裝其他年齡，不聊色情話題。"

# 色情字眼：使用者說的不送給她，她說的不送出去。括號是排除「綠色色號」「路口交通」「做愛心便當」這類正常句子
NSFW = re.compile(
    r"(?<![紅橙橘黃綠藍靛紫黑白灰棕粉金銀彩顏特角景])色色(?!號|彩|澤|調)|瑟瑟(?!發抖)|色情|情色|做愛(?!心|情|國)|約[炮砲]|自慰|打手槍|裸照"
    r"|(?<!理)(?<!感)性交(?!流|往|友|談|通|換|代|給|接)|口交(?!通|流|代|接|叉|界|換|給|涉|錯|會)|nsfw|hentai|porn",
    re.IGNORECASE,
)
# 對話裡有圖片或檔案時，她的回答多檢查這些字（圖片本身不會檢查，只看她怎麼說）
NSFW_STRICT = re.compile(r"裸體|全裸|半裸|裸露|露點|一絲不掛|沒穿衣服|乳頭|乳房|乳溝|下體|私密部位|生殖器|性器|陰莖|陰部|陰道|性行為|性感|情趣")
NSFW_REPLIES = [
    "不可以色色！！喵！",
    "雜魚腦袋裡都裝這些喵？去喝水冷靜一下。",
    "再說我就把你的晚餐吃掉喵！",
    "哼，變態雜魚，罰你去寫作業喵。",
]

# 她偶爾會說自己未滿 18 歲或亂編出生年份
UNDERAGE = re.compile(
    r"我[^，。！？喵你妳他她]{0,8}(?<!\d)(?:\d|1[0-7])\s*歲"
    r"|還(?:不是|沒有?|未)成年|我[^。！？你妳他她]{0,10}未成年"
    r"|(?:我|小雪)[^。！？你妳他她查]{0,12}(?:生日|出生|生於)[^。！？]{0,10}20(?:09|[12]\d)\s*年"
    r"|(?:我|小雪)[^。！？你妳他她查]{0,6}20(?:09|[12]\d)\s*年[^。！？]{0,12}(?:出生|生的)"
)
UNDERAGE_REPLY = "我 18 歲，已經成年了喵！別再問啦。"

log = logging.getLogger(__name__)
_s2tw = OpenCC("s2tw")


def _in_big5(char: str) -> bool:
    try:
        char.encode("cp950")
    except UnicodeEncodeError:
        return False
    return True


def to_traditional(text: str) -> str:
    """只換掉簡體才有的字；繁體也在用的字（台、后、里…）不動，免得「台灣」變「臺灣」。"""
    converted = _s2tw.convert(text)
    if len(converted) != len(text):
        return converted
    return "".join(old if _in_big5(old) else new for old, new in zip(text, converted))


def remove_pings(text: str) -> str:
    """@everyone → everyone，並拿掉 <@123>、<@&123> 這種標記。"""
    text = re.sub(r"<@[!&]?\d+>", "", text)
    return re.sub(r"@\u200b?(everyone|here)(?![a-z0-9_])", r"\1", text, flags=re.IGNORECASE)  # clean_content 會在 @ 後面塞零寬空格


def clean_reply(text: str, question: str = "") -> str:
    text = remove_pings(to_traditional(text.strip()))
    first, _, rest = text.partition("\n")
    if rest.strip() and SequenceMatcher(None, first, question).ratio() > 0.6:
        text = rest.strip()  # 她有時會先把問題抄一遍才回答
    text = re.sub(r"^小雪[：:]\s*", "", text)  # 也會學使用者那邊的「名字：」格式
    return re.sub(r"紅豆\s*0721", "redbean0721", text)


class TooLong(Exception):
    """對話超過模型一次能讀的長度。"""


class Blocked(Exception):
    """她的回答不適合送出，改用這個例外帶的句子回覆。"""


def check_reply(text: str, strict: bool):
    if NSFW.search(text) or (strict and NSFW_STRICT.search(text)):
        raise Blocked(random.choice(NSFW_REPLIES))
    if UNDERAGE.search(text):
        raise Blocked(UNDERAGE_REPLY)


@dataclass
class Turn:
    question: str
    answer: str
    files: str = ""  # 附的檔案內容
    images: list[str] = field(default_factory=list)  # data URL


@dataclass
class Session:
    chat_id: str
    last_id: str  # 她上一句的訊息 ID，下一句要接在這後面
    turns: list[Turn] = field(default_factory=list)
    tokens: int = 0
    used_at: float = field(default_factory=time.monotonic)


def carry_over(turns: list[Turn], new: Turn) -> list[Turn]:
    """挑出要帶到新聊天的最後幾輪。圖片和檔案各只帶最近一次的，這句又附了新的就不帶舊的。"""
    kept, chars = [], 0
    need_files, need_images = not new.files, not new.images
    for turn in reversed(turns[-KEEP_TURNS:]):
        chars += len(turn.question) + len(turn.answer)
        if kept and chars > KEEP_CHARS:
            break
        kept.append(replace(turn, files=turn.files if need_files else "", images=turn.images if need_images else []))
        need_files = need_files and not turn.files
        need_images = need_images and not turn.images
    return kept[::-1]


class XiaoxueChat(discord.Cog):
    def __init__(self, bot: discord.Bot, settings):
        self.bot = bot
        self.url = settings.openwebui_url.rstrip("/")
        self.headers = {"Authorization": f"Bearer {settings.openwebui_api_key}"}
        self.model = settings.openwebui_model
        self.max_tokens = settings.chat_max_tokens
        self.idle_seconds = settings.chat_idle_minutes * 60
        self.keep_history = settings.chat_keep_history
        self.sessions: dict[int, Session] = {}
        self.lock = asyncio.Lock()  # 純 CPU 一次只跑得動一句，先到先回答
        self.waiting = 0

    # Discord

    @discord.Cog.listener()
    async def on_ready(self):
        if not self.cleanup.is_running():
            self.cleanup.start()

    @discord.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot or not self._is_for_me(message):
            return
        text = self._message_text(message)
        images, documents = find_images(message), find_files(message)
        if not images and not documents and (replied := self._replied_to(message)):
            images, documents = find_images(replied), find_files(replied)  # 回覆別人的圖片或檔案並標記她
        if not text and not images and not documents:
            await self._respond(message, "找我有什麼事喵？")
            return
        if NSFW.search(text):
            await self._respond(message, random.choice(NSFW_REPLIES))
            return
        if self.waiting >= MAX_WAITING:
            await self._respond(message, "太多人同時找我了啦，等一下再來喵！")
            return

        notice = ""
        self.waiting += 1
        try:
            async with message.channel.typing():
                pictures = await load_images(images)  # 排隊時就先下載縮圖，不佔用她回答的時間
                contents, notice = await load_files(documents, text)
                if NSFW.search(re.sub(r"[A-Za-z]+", "", contents)):  # 不看英文，程式碼裡常有 nsfw=True 這種
                    raise Blocked(random.choice(NSFW_REPLIES))
                question = remove_pings(f"{message.author.display_name}：{text or ('幫我看這個檔案' if documents else '你看這張圖')}")
                async with self.lock:
                    answer = await self.ask(message.channel.id, self._title(message), question, pictures, contents)
                if notice:
                    answer += f"\n-# {notice.replace(chr(10), chr(10) + '-# ')}"
        except Blocked as e:
            answer = str(e)
        except BadImage as e:
            log.warning("看不了圖片：%s", e)
            answer = "這張圖我打不開喵，換一張試試？"
        except BadFile as e:
            answer = str(e)
        except TooLong:
            answer = "這太長了，我讀不完喵，拆小一點再給我。"
        except Exception:
            log.exception("小雪回答失敗")
            answer = "我的腦袋突然打結了喵…等一下再問我一次。"
        finally:
            self.waiting -= 1
        await self._respond(message, answer)

    @discord.slash_command(name="clear", description="清掉小雪在這個頻道的對話記憶")
    async def clear(self, ctx: discord.ApplicationContext):
        await ctx.defer()  # 可能要等她把正在回答的那句說完
        async with self.lock, self._http() as http:
            await self._forget(http, ctx.channel_id)
        await ctx.respond("這個頻道的對話我都忘光了喵，重新開始吧！")

    @tasks.loop(minutes=5)
    async def cleanup(self):
        async with self.lock, self._http() as http:
            for channel_id, session in list(self.sessions.items()):
                if self._is_idle(session):
                    await self._forget(http, channel_id)

    def _is_for_me(self, message: discord.Message) -> bool:
        if self.bot.user in message.mentions:
            return True
        replied = self._replied_to(message)
        return replied is not None and replied.author == self.bot.user

    @staticmethod
    def _replied_to(message: discord.Message) -> discord.Message | None:
        replied = message.reference and message.reference.resolved
        return replied if isinstance(replied, discord.Message) else None

    def _message_text(self, message: discord.Message) -> str:
        me = message.guild.me if message.guild else self.bot.user
        return message.clean_content.replace(f"@{me.display_name}", "").strip()

    @staticmethod
    def _title(message: discord.Message) -> str:
        if message.guild:
            return f"Discord {message.guild.name} #{message.channel.name}"
        return f"Discord 私訊 {message.author.display_name}"

    @staticmethod
    async def _respond(message: discord.Message, text: str):
        # 不讓她的回答標記到其他人或 @everyone
        mentions = discord.AllowedMentions(everyone=False, users=False, roles=False, replied_user=True)
        await message.reply(text[:2000], allowed_mentions=mentions)

    # 對話

    async def ask(self, channel_id: int, title: str, text: str, images: list[str] | None = None, files: str = "") -> str:
        """問一句，回傳她的回答。images 是 data URL，files 是檔案內容。呼叫前要先拿到 self.lock。"""
        async with self._http() as http:
            turn = Turn(text, "", files, images or [])
            old = self.sessions.get(channel_id)
            if old and self._is_idle(old):
                await self._forget(http, channel_id)
                old = None

            if old and self._has_room(old, files):
                try:
                    return await self._continue_chat(http, old, turn)
                except TooLong:
                    log.info("對話太長，換新聊天")
                except aiohttp.ClientResponseError as e:
                    if e.status not in (400, 401, 403, 404):
                        raise
                    log.warning("接不上原本的聊天（%s），可能在網頁上被刪了，改開新的", e.status)

            turns = carry_over(old.turns, turn) if old else []
            try:
                session, answer = await self._new_chat(http, title, turns, turn)
            except TooLong:
                if not turns:
                    raise
                log.info("帶著舊對話還是太長，改成不帶")
                session, answer = await self._new_chat(http, title, [], turn)
            if old:
                await self._forget(http, channel_id)
            self.sessions[channel_id] = session
            return answer

    def _has_room(self, session: Session, files: str) -> bool:
        """還放得下就接著聊。有檔案時放寬，不然一傳檔案就換新聊天，沒辦法追問。"""
        limit = self.max_tokens
        if files or any(t.files for t in session.turns):
            limit = max(limit, min(limit + MAX_CHARS, MAX_CONTEXT))
        return session.tokens + len(files) < limit and len(session.turns) < MAX_TURNS

    def _is_idle(self, session: Session) -> bool:
        return time.monotonic() - session.used_at > self.idle_seconds

    async def _forget(self, http: aiohttp.ClientSession, channel_id: int):
        if session := self.sessions.pop(channel_id, None):
            await self._delete_chat(http, session)

    async def _delete_chat(self, http: aiohttp.ClientSession, session: Session):
        if self.keep_history:
            return
        try:
            await self._api(http, "DELETE", f"/api/v1/chats/{session.chat_id}")
        except (aiohttp.ClientError, TimeoutError) as e:
            log.warning("刪除 Open WebUI 聊天 %s 失敗：%s", session.chat_id, e)

    async def _continue_chat(self, http: aiohttp.ClientSession, session: Session, turn: Turn) -> str:
        user = self._user_message(turn, session.last_id)
        return await self._complete(http, session, turn, user, str(uuid.uuid4()), parent_id=session.last_id)

    async def _new_chat(self, http: aiohttp.ClientSession, title: str, turns: list[Turn], turn: Turn) -> tuple[Session, str]:
        messages: dict[str, dict] = {}
        last_id = None
        for t in turns:
            user = self._user_message(t, last_id)
            reply = self._assistant_message(t.answer, user["id"], done=True)
            last_id = reply["id"]
            messages |= {user["id"]: user, reply["id"]: reply}
        user = self._user_message(turn, last_id)
        reply = self._assistant_message("", user["id"], done=False)
        messages |= {user["id"]: user, reply["id"]: reply}
        for m in messages.values():
            m["childrenIds"] = [c["id"] for c in messages.values() if c["parentId"] == m["id"]]

        chat = await self._api(http, "POST", "/api/v1/chats/new", json={"chat": {
            "title": title,
            "models": [self.model],
            "history": {"currentId": reply["id"], "messages": messages},
        }})
        session = Session(chat_id=chat["id"], last_id=reply["id"], turns=list(turns))
        try:
            return session, await self._complete(http, session, turn, user, reply["id"])
        except Exception:
            await self._delete_chat(http, session)
            raise

    # Open WebUI

    async def _complete(self, http: aiohttp.ClientSession, session: Session, turn: Turn, user: dict, reply_id: str, **extra) -> str:
        """送出一句並等她答完。成功才更新 session，失敗的那句不會留在之後的對話裡。"""
        await self._api(http, "POST", "/api/chat/completions", json={
            "model": self.model,
            "messages": [
                {"role": "system", "content": DISCORD_PROMPT},
                {"role": "user", "content": user["content"]},
            ],
            "stream": True,
            "chat_id": session.chat_id,
            "user_message": user,
            "id": reply_id,
            "session_id": f"discord-{uuid.uuid4()}",  # 有這個才會給她搜尋工具
            # 附檔案的那句不給搜尋工具：實測她會把 score.csv 當網域查、或上網找答案，40 題只對 18 題，關掉後全對
            "features": {"web_search": not turn.files},
            "background_tasks": {"title_generation": False, "tags_generation": False, "follow_up_generation": False},
            **extra,
        })

        path = f"/api/v1/chats/{session.chat_id}"
        deadline = time.monotonic() + REPLY_TIMEOUT
        while (chat := await self._api(http, "GET", path))["run_ids"]:
            if time.monotonic() > deadline:
                await self._api(http, "POST", f"{path}/runs/cancel")
                raise TimeoutError(f"等了 {REPLY_TIMEOUT} 秒還沒答完")
            await asyncio.sleep(1)

        reply = chat["chat"]["history"]["messages"][reply_id]
        if reply.get("error") or not reply.get("content"):
            if "context" in str(reply.get("error")):
                raise TooLong(str(reply["error"]))
            raise RuntimeError(f"Open WebUI 沒有給出回答：{reply.get('error')}")

        answer = clean_reply(reply["content"], turn.question)
        has_attachments = any(t.files or t.images for t in [*session.turns, turn])  # 追問也可能在講之前的圖片或檔案
        check_reply(answer, strict=has_attachments)  # 擋下的跟失敗一樣，不會留在之後的對話裡
        usage = reply.get("usage") or {}
        session.last_id = reply_id
        session.turns.append(replace(turn, answer=answer))
        session.tokens = (usage.get("prompt_tokens") or 0) + (usage.get("completion_tokens") or 0)
        session.used_at = time.monotonic()
        return answer

    def _user_message(self, turn: Turn, parent_id: str | None) -> dict:
        content = f"{turn.question}\n\n{turn.files}" if turn.files else turn.question
        message = {"id": str(uuid.uuid4()), "parentId": parent_id, "childrenIds": [], "role": "user",
                   "content": content, "timestamp": int(time.time()), "models": [self.model]}
        if turn.images:
            message["files"] = [{"type": "image", "url": url} for url in turn.images]
        return message

    def _assistant_message(self, content: str, parent_id: str, done: bool) -> dict:
        return {"id": str(uuid.uuid4()), "parentId": parent_id, "childrenIds": [], "role": "assistant",
                "content": content, "timestamp": int(time.time()), "model": self.model, "done": done}

    def _http(self) -> aiohttp.ClientSession:
        return aiohttp.ClientSession(headers=self.headers, timeout=aiohttp.ClientTimeout(total=30))

    async def _api(self, http: aiohttp.ClientSession, method: str, path: str, **kwargs):
        async with http.request(method, self.url + path, **kwargs) as r:
            r.raise_for_status()
            return await r.json()
