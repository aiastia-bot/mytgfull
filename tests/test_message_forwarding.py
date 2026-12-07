import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.base import BaseSession
from aiogram.enums import ParseMode
from aiogram.methods import DeleteMessage, SendChatAction, SendMessage, SendPhoto
from aiogram.types import Chat, Message, Update
from aiogram.utils.formatting import sizeof

from bot import database
from bot.config import config
from bot.handlers import admin, donate, private_chat


ADMIN_ID = 100
USER_ID = 200
FILE = {"file_id": "file", "file_unique_id": "file-unique"}
PHOTO = {**FILE, "width": 20, "height": 20}


class TelegramSession(BaseSession):
    def __init__(self):
        super().__init__()
        self.calls = []

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        if isinstance(method, (DeleteMessage, SendChatAction)):
            return True
        return Message(
            message_id=len(self.calls),
            date=0,
            chat=Chat(id=method.chat_id, type="private"),
        ).as_(bot)

    async def close(self):
        pass

    async def stream_content(self, *args, **kwargs):
        raise NotImplementedError


class MessageForwardingTests(IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.dispatcher = Dispatcher()
        cls.dispatcher.include_routers(donate.router, admin.router, private_chat.router)

    async def asyncSetUp(self):
        temp_dir = self.enterContext(TemporaryDirectory())
        db_path = Path(temp_dir) / "bot.db"
        with sqlite3.connect(db_path) as conn:
            # 初始化前已有用户表，新版本必须兼容已有的封禁记录。
            conn.execute("""
                CREATE TABLE users (
                    user_id INTEGER PRIMARY KEY, username TEXT, first_name TEXT, last_name TEXT,
                    first_seen TEXT DEFAULT CURRENT_TIMESTAMP, last_active TEXT DEFAULT CURRENT_TIMESTAMP,
                    is_takeover INTEGER DEFAULT 0, is_banned INTEGER DEFAULT 0
                )
            """)
            conn.execute("INSERT INTO users (user_id, first_name, is_banned) VALUES (?, '旧用户', 1)", (201,))
        self.enterContext(patch.object(database, "DB_PATH", db_path))
        self.enterContext(patch.object(config, "ADMIN_ID", ADMIN_ID))
        self.enterContext(patch.object(config, "DONATION_REQUIRED", False))
        self.ask_ai = self.enterContext(patch.object(private_chat, "ask_ai", new_callable=AsyncMock))
        self.ask_ai.return_value = "AI 回复"
        self.enterContext(patch.object(private_chat, "_delete_after", new_callable=AsyncMock))
        await database.init_db()

        self.session = TelegramSession()
        self.bot = Bot("123456:fake-token", session=self.session, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
        self.addAsyncCleanup(self.bot.session.close)
        self.update_id = 0

    async def send_update(self, user_id, **content):
        self.update_id += 1
        update = Update.model_validate({
            "update_id": self.update_id,
            "message": {
                "message_id": 1000 + self.update_id,
                "date": 0,
                "chat": {"id": user_id, "type": "private"},
                "from": {"id": user_id, "first_name": "<访客>", "is_bot": False},
                **content,
            },
        })
        await self.dispatcher.feed_update(self.bot, update)

    async def test_existing_ban_blocks_text_commands_and_all_supported_media(self):
        old_user = 201
        messages = [
            {"text": "被封禁后的文字"},
            {"text": "/start"},
            {"text": "/donate"},
            {"photo": [PHOTO], "caption": "图片说明"},
            {"video": {**PHOTO, "duration": 1}},
            {"animation": {**PHOTO, "duration": 1}},
            {"document": FILE},
            {"voice": {**FILE, "duration": 1}},
            {"audio": {**FILE, "duration": 1}},
            {"sticker": {**PHOTO, "type": "regular", "is_animated": False, "is_video": False}},
            {"video_note": {**FILE, "length": 20, "duration": 1}},
        ]
        for content in messages:
            with self.subTest(content=content):
                self.session.calls.clear()
                await self.send_update(old_user, **content)
                self.assertEqual(len(self.session.calls), 1)
                notice = self.session.calls[0]
                self.assertIsInstance(notice, SendMessage)
                self.assertEqual(notice.chat_id, old_user)
                self.assertIn("已被封禁", notice.text)

        self.ask_ai.assert_not_awaited()
        self.assertEqual(await database.get_user_history(old_user), [])

    async def test_ban_by_id_before_first_message_and_unban(self):
        await self.send_update(ADMIN_ID, text=f"/ban {USER_ID}")
        self.assertTrue(await database.is_user_banned(USER_ID))
        await self.send_update(ADMIN_ID, text="/users")
        self.assertIn("🚫", self.session.calls[-1].text)
        self.assertIn("未活跃", self.session.calls[-1].text)

        self.session.calls.clear()
        await self.send_update(USER_ID, text="已封禁")
        self.assertEqual([call.chat_id for call in self.session.calls], [USER_ID])

        await self.send_update(ADMIN_ID, text=f"/unban {USER_ID}")
        self.assertFalse(await database.is_user_banned(USER_ID))
        self.session.calls.clear()
        await self.send_update(USER_ID, text="已解封")
        forwards = [call for call in self.session.calls if call.chat_id == ADMIN_ID]
        self.assertEqual(len(forwards), 2)
        self.assertIn("已解封", forwards[0].text)
        self.assertEqual(forwards[1].reply_parameters.message_id, 1)
        self.ask_ai.assert_awaited_once()

    async def test_ban_committed_while_preparing_forward_blocks_delivery(self):
        async def ban_before_forward(user_id):
            await database.set_user_banned(user_id, True)
            return None

        with patch.object(private_chat, "get_last_admin_msg_id", side_effect=ban_before_forward):
            await self.send_update(USER_ID, text="准备转发时被封禁")

        self.assertEqual(len(self.session.calls), 1)
        self.assertEqual(self.session.calls[0].chat_id, USER_ID)
        self.assertIn("已被封禁", self.session.calls[0].text)
        self.assertEqual(await database.get_user_history(USER_ID), [])
        self.ask_ai.assert_not_awaited()

    async def test_reply_ban_works_while_ai_is_running(self):
        async def ban_during_ai(user_id, content, *, before_message_id):
            self.assertEqual(await database.get_admin_msg_user_id(1), user_id)
            self.assertEqual(await database.get_chat_history_for_ai(user_id, 10, before_message_id=before_message_id), [])
            await self.send_update(
                ADMIN_ID,
                text="/ban",
                reply_to_message={"message_id": 1, "date": 0, "chat": {"id": ADMIN_ID, "type": "private"}},
            )
            return "不应发出的 AI 回复"

        self.ask_ai.side_effect = ban_during_ai
        await self.send_update(USER_ID, text="开始对话")

        self.assertTrue(await database.is_user_banned(USER_ID))
        self.assertFalse(any("不应发出的" in getattr(call, "text", "") for call in self.session.calls))
        self.assertEqual([row["direction"] for row in await database.get_user_history(USER_ID)], ["in"])

    async def test_donation_locked_user_still_reaches_admin(self):
        with patch.object(config, "DONATION_REQUIRED", True):
            await self.send_update(USER_ID, text="尚未解锁")

        self.assertEqual(self.session.calls[0].chat_id, ADMIN_ID)
        self.assertIn("[未捐赠]", self.session.calls[0].text)
        self.assertEqual(await database.get_admin_msg_user_id(1), USER_ID)
        self.assertIn("需要先支持", self.session.calls[-1].text)
        self.ask_ai.assert_not_awaited()

    async def test_media_caption_keeps_literal_content_and_forward_origin(self):
        await database.ensure_user(USER_ID)
        await database.set_takeover(USER_ID, True)
        await database.save_message(USER_ID, "in", "上条消息", admin_msg_id=55)
        await self.send_update(
            USER_ID,
            photo=[PHOTO],
            caption="<原文> & " + "🙂" * 600,
            forward_origin={"type": "hidden_user", "date": 0, "sender_user_name": "<原作者>"},
        )

        forwarded = self.session.calls[0]
        self.assertIsInstance(forwarded, SendPhoto)
        self.assertEqual(forwarded.chat_id, ADMIN_ID)
        self.assertIn("<原文> &", forwarded.caption)
        self.assertIn("转发自: <原作者>", forwarded.caption)
        self.assertLessEqual(sizeof(forwarded.caption), 1024)
        self.assertIsNone(forwarded.parse_mode)
        self.assertEqual(forwarded.caption_entities[0].url, f"tg://user?id={USER_ID}")
        self.assertEqual(forwarded.reply_parameters.message_id, 55)
        self.assertTrue(forwarded.reply_parameters.allow_sending_without_reply)
        self.assertEqual(await database.get_admin_msg_user_id(1), USER_ID)
        self.ask_ai.assert_not_awaited()
