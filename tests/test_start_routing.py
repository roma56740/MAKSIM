from datetime import datetime, timezone
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import aiosqlite
from aiogram import Bot, Dispatcher, Router
from aiogram.client.session.base import BaseSession
from aiogram.types import Chat, Message, MessageEntity, Update, User

from db import init_db
from handlers.user.ai_chat import UserAiChat
from handlers.user.sales_report import UserReportRange
from keyboards.admin import admin_main_kb
from keyboards.user import user_main_kb


class StartSession(BaseSession):
    def __init__(self):
        super().__init__()
        self.calls = []

    async def close(self):
        pass

    async def stream_content(self, *args, **kwargs):
        if False:
            yield b''

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        if method.__api_method__ == 'getMe':
            return User(id=123456, is_bot=True, first_name='Bot', username='local_test_bot')
        if method.__api_method__ in {'deleteMessage', 'sendChatAction'}:
            return True
        return Message(message_id=100+len(self.calls), date=datetime.now(timezone.utc),
                       chat=Chat(id=method.chat_id, type='private'), text=getattr(method, 'text', ''))


class StartRoutingTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        from handlers.start import commands_router, router as registration_router
        from handlers.user.ai_chat import router as ai_router
        from handlers.user.sales_report import router as report_router
        cls.dp = Dispatcher()
        cls.dp.include_router(commands_router)
        cls.dp.include_router(report_router)
        cls.dp.include_router(ai_router)
        # Forms and support chats may consume every message in their active state.
        cls.greedy_handler = AsyncMock()
        form_router = Router()
        async def consume_form_message(message):
            await cls.greedy_handler(message)
        form_router.message.register(consume_form_message)
        cls.dp.include_router(form_router)
        cls.dp.include_router(registration_router)

    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.tmp.name) / 'test.sqlite3')
        await init_db(self.path)
        async with aiosqlite.connect(self.path) as db:
            for uid, status in ((2, 'approved'), (3, 'pending'), (4, 'blocked')):
                await db.execute(
                    'INSERT INTO users (tg_id,status,created_at,updated_at) VALUES (?,?,?,?)',
                    (uid, status, 'now', 'now'),
                )
            await db.commit()
        self.settings = SimpleNamespace(db_path=self.path, admin_ids={1}, site_registration_hook_url='')
        self.session = StartSession()
        self.bot = Bot('123456:FAKE_TEST_TOKEN', session=self.session)
        self.greedy_handler.reset_mock()
        self.ask_gpt = AsyncMock(return_value='Ответ на вопрос')
        self.patch_gpt = patch('handlers.user.ai_chat.ask_gpt_dialog', new=self.ask_gpt)
        self.patch_gpt.start()

    async def asyncTearDown(self):
        self.patch_gpt.stop()
        await self.bot.session.close()
        self.tmp.cleanup()

    async def send(self, text='/start', *, uid=2, state_name=UserAiChat.chatting.state):
        state = self.dp.fsm.get_context(bot=self.bot, user_id=uid, chat_id=uid)
        await state.set_state(state_name)
        await state.set_data({'unfinished_draft': 'old'})
        entities = [MessageEntity(type='bot_command', offset=0, length=len(text.split()[0]))] if text.startswith('/') else None
        message = Message(message_id=10, date=datetime.now(timezone.utc),
                          chat=Chat(id=uid, type='private'), from_user=User(id=uid, is_bot=False, first_name='User'),
                          text=text, entities=entities)
        await self.dp.feed_update(self.bot, Update(update_id=1, message=message), settings=self.settings)
        return state

    def responses(self):
        return [call for call in self.session.calls if call.__api_method__ == 'sendMessage']

    async def test_start_exits_ai_chat_and_shows_manager_menu_without_ai_call(self):
        state = await self.send()
        self.assertIsNone(await state.get_state())
        self.assertEqual(await state.get_data(), {})
        self.assertEqual(self.responses()[-1].reply_markup, user_main_kb())
        self.assertIn('Главное меню', self.responses()[-1].text)
        self.ask_gpt.assert_not_awaited()
        self.greedy_handler.assert_not_awaited()
        async with aiosqlite.connect(self.path) as db:
            self.assertEqual((await (await db.execute('SELECT COUNT(*) FROM ai_dialog_messages')).fetchone())[0], 0)

    async def test_admin_start_overrides_active_form_and_preserves_admin_menu(self):
        state = await self.send(uid=1, state_name='PriceUpload:waiting_excel')
        self.assertIsNone(await state.get_state())
        self.assertEqual(self.responses()[-1].reply_markup, admin_main_kb())
        self.greedy_handler.assert_not_awaited()

    async def test_start_exits_both_report_date_steps_instead_of_reporting_invalid_date(self):
        for step in (UserReportRange.date_from, UserReportRange.date_to):
            with self.subTest(step=step.state):
                state = await self.send(state_name=step.state)
                self.assertIsNone(await state.get_state())
                self.assertEqual(await state.get_data(), {})
                self.assertEqual(self.responses()[-1].reply_markup, user_main_kb())
                self.assertNotIn('Неверная дата', self.responses()[-1].text)
        self.ask_gpt.assert_not_awaited()

    async def test_report_date_validation_and_valid_date_still_work(self):
        state = await self.send('Накладная', state_name=UserReportRange.date_from.state)
        self.assertIn('Неверная дата', self.responses()[-1].text)
        self.assertEqual(await state.get_state(), UserReportRange.date_from.state)
        state = await self.send('01.12.2026', state_name=UserReportRange.date_from.state)
        self.assertEqual(await state.get_state(), UserReportRange.date_to.state)
        self.assertEqual((await state.get_data())['date_from'], '2026-12-01')
        self.ask_gpt.assert_not_awaited()

    async def test_report_can_be_cancelled_in_current_bot_without_restart(self):
        for step in (UserReportRange.date_from, UserReportRange.date_to):
            with self.subTest(step=step.state):
                state = await self.send('❌ Отмена', state_name=step.state)
                self.assertIsNone(await state.get_state())
                self.assertEqual(self.responses()[-1].reply_markup, user_main_kb())
                self.assertIn('Отменено', self.responses()[-1].text)

    async def test_start_respects_pending_and_blocked_access(self):
        for uid, text in ((3, 'Заявка на проверке'), (4, 'Доступ заблокирован')):
            with self.subTest(uid=uid):
                state = await self.send(uid=uid)
                self.assertIsNone(await state.get_state())
                self.assertIn(text, self.responses()[-1].text)
        self.ask_gpt.assert_not_awaited()

    async def test_start_for_new_user_opens_registration(self):
        await self.send(uid=5, state_name=None)
        self.assertIn('не зарегистрированы', self.responses()[-1].text)
        self.greedy_handler.assert_not_awaited()

    async def test_mentioned_start_and_deep_link_keep_working(self):
        state = await self.send('/start@local_test_bot site_manager')
        self.assertIsNone(await state.get_state())
        self.assertTrue(any('Telegram ID' in call.text for call in self.responses()))
        self.assertEqual(self.responses()[-1].reply_markup, user_main_kb())
        self.ask_gpt.assert_not_awaited()

    async def test_ordinary_question_still_goes_to_ai(self):
        state = await self.send('Как подобрать вино?')
        self.assertEqual(await state.get_state(), UserAiChat.chatting.state)
        self.ask_gpt.assert_awaited_once()
        self.assertEqual(self.responses()[-1].text, 'Ответ на вопрос')
        self.greedy_handler.assert_not_awaited()
