import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import EditMessageText

from handlers.user.bills import _render_user_list


class BillsNavigationTests(unittest.IsolatedAsyncioTestCase):
    async def render(self, error):
        call = SimpleNamespace(message=SimpleNamespace(edit_text=AsyncMock(side_effect=error)), answer=AsyncMock())
        with patch('handlers.user.bills.count_bills', new=AsyncMock(return_value=0)), \
             patch('handlers.user.bills.list_bills', new=AsyncMock(return_value=[])):
            await _render_user_list(call, SimpleNamespace(db_path='unused'), 2, 'all', 1)
        return call

    async def test_repeated_click_is_acknowledged_when_message_did_not_change(self):
        error = TelegramBadRequest(method=EditMessageText(chat_id=2, message_id=1, text='same'),
                                   message='Bad Request: message is not modified')
        call = await self.render(error)
        call.answer.assert_awaited_once()

    async def test_other_telegram_errors_are_not_suppressed(self):
        error = TelegramBadRequest(method=EditMessageText(chat_id=2, message_id=1, text='same'),
                                   message='Bad Request: chat not found')
        with self.assertRaises(TelegramBadRequest):
            await self.render(error)
