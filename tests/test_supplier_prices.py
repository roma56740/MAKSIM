from __future__ import annotations

import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import aiosqlite
from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.types import CallbackQuery, Chat, Document, Message, Update, User
from openpyxl import Workbook

from callbacks import PricesCb
from db import create_supplier, get_supplier, init_db
from db.catalog import (
    clear_supplier_price, count_products, get_product_by_code, get_supplier_price,
    replace_supplier_price, search_products_by_text, upsert_product_by_code, upsert_supplier_price,
)
from db.kp import add_kp_product


class PriceFixture(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.tmp.name) / 'test.sqlite3')
        await init_db(self.path)
        self.sid = await create_supplier(self.path, 'Supplier <one>', None, None, None, 'Description')
        self.other = await create_supplier(self.path, 'Supplier two', None, None, None, None)
        async with aiosqlite.connect(self.path) as db:
            await db.execute("INSERT INTO users (tg_id,status,created_at,updated_at) VALUES (2,'approved','now','now')")
            await db.execute(
                "INSERT INTO invoices (tg_id,supplier_id,status,deal_amount,reward_amount,created_at,updated_at) "
                "VALUES (2,?,'approved',300,15,'now','now')", (self.sid,),
            )
            await db.execute(
                "INSERT INTO invoice_items (invoice_id,product_name,quantity,unit_price,line_total,created_at) "
                "VALUES (1,'Historical item',3,100,300,'now')"
            )
            await db.commit()
        for sid, code, title in ((self.sid, 'OLD', 'Old wine'), (self.sid, 'KEEP', 'Previous wine'),
                                 (self.other, 'OLD', 'Other supplier wine')):
            await upsert_product_by_code(self.path, sid, code, {
                'title': title, 'description': title, 'price': 100, 'final_price': 90,
            }, overwrite=True)
            await upsert_supplier_price(self.path, sid, 'old-file', 'old.xlsx', 1)
        product = await get_product_by_code(self.path, self.sid, 'OLD')
        await add_kp_product(self.path, 2, self.sid, product['id'])

    async def asyncTearDown(self):
        self.tmp.cleanup()

    async def replace(self, rows):
        return await replace_supplier_price(self.path, self.sid, rows, tg_file_id='new-file',
                                            file_name='new.xlsx', uploaded_by=1)

    async def assert_original(self):
        self.assertEqual(await count_products(self.path, self.sid), 2)
        self.assertEqual((await get_supplier_price(self.path, self.sid))['tg_file_id'], 'old-file')
        self.assertIsNotNone(await get_product_by_code(self.path, self.sid, 'OLD'))
        async with aiosqlite.connect(self.path) as db:
            self.assertIsNotNone((await (await db.execute('SELECT product_id FROM kp_items')).fetchone())[0])

    async def assert_history_and_other_supplier(self):
        self.assertIsNotNone(await get_supplier(self.path, self.sid))
        self.assertEqual(await count_products(self.path, self.other), 1)
        self.assertEqual((await get_supplier_price(self.path, self.other))['file_name'], 'old.xlsx')
        async with aiosqlite.connect(self.path) as db:
            self.assertEqual(await (await db.execute(
                'SELECT supplier_id,status,deal_amount,reward_amount FROM invoices'
            )).fetchall(), [(self.sid, 'approved', 300, 15)])
            self.assertEqual((await (await db.execute('SELECT COUNT(*) FROM invoice_items')).fetchone())[0], 1)
            self.assertEqual(await (await db.execute('SELECT product_id,title,price,qty FROM kp_items')).fetchall(),
                             [(None, 'Old wine', 100, 1)])


class SupplierPriceDatabaseTests(PriceFixture):
    async def test_clear_is_supplier_scoped_and_preserves_history(self):
        self.assertEqual(await clear_supplier_price(self.path, self.sid), 2)
        self.assertEqual(await count_products(self.path, self.sid), 0)
        self.assertIsNone(await get_supplier_price(self.path, self.sid))
        await self.assert_history_and_other_supplier()
        self.assertEqual(await clear_supplier_price(self.path, self.sid), 0)

    async def test_replace_removes_old_products_and_updates_file_and_search(self):
        deleted, created = await self.replace([
            {'code': 'NEW', 'title': 'New champagne', 'price': 200, 'final_price': 180},
            {'code': 'OLD', 'title': 'Correct wine', 'price': 400},
            {'code': 'NEW', 'title': 'New champagne', 'price': 220, 'final_price': 200},
        ])
        self.assertEqual((deleted, created), (2, 2))
        self.assertIsNone(await get_product_by_code(self.path, self.sid, 'KEEP'))
        self.assertEqual((await get_product_by_code(self.path, self.sid, 'NEW'))['price'], 220)
        self.assertEqual((await get_supplier_price(self.path, self.sid))['file_name'], 'new.xlsx')
        self.assertEqual((await search_products_by_text(self.path, self.sid, 'champagne', 10, 0))[0], 1)
        self.assertEqual((await search_products_by_text(self.path, self.sid, 'Previous', 10, 0))[0], 0)
        await self.assert_history_and_other_supplier()

    async def test_empty_or_invalid_price_cannot_erase_old_data(self):
        for rows in ([], [{'code': ' '}], [{'title': 'No code'}]):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                await self.replace(rows)
            await self.assert_original()

    async def test_insert_failure_rolls_back_deletion_and_kp_links(self):
        async with aiosqlite.connect(self.path) as db:
            await db.execute("CREATE TRIGGER reject_bad_product BEFORE INSERT ON products "
                             "WHEN NEW.code='BAD' BEGIN SELECT RAISE(ABORT,'invalid product'); END")
            await db.commit()
        with self.assertRaises(sqlite3.IntegrityError):
            await self.replace([{'code': 'NEW', 'title': 'New'}, {'code': 'BAD', 'title': 'Bad'}])
        await self.assert_original()
        self.assertIsNone(await get_product_by_code(self.path, self.sid, 'NEW'))

    async def test_file_save_failure_rolls_back_all_inserted_products(self):
        async with aiosqlite.connect(self.path) as db:
            await db.execute("CREATE TRIGGER reject_new_file BEFORE INSERT ON supplier_prices "
                             "BEGIN SELECT RAISE(ABORT,'file save failed'); END")
            await db.commit()
        with self.assertRaises(sqlite3.IntegrityError):
            await self.replace([{'code': 'NEW', 'title': 'New'}])
        await self.assert_original()
        self.assertIsNone(await get_product_by_code(self.path, self.sid, 'NEW'))


class PriceSession(BaseSession):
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
        if method.__api_method__ == 'answerCallbackQuery':
            return True
        return Message(message_id=100+len(self.calls), date=datetime.now(timezone.utc),
                       chat=Chat(id=int(getattr(method, 'chat_id', 1)), type='private'),
                       text=getattr(method, 'text', None) or 'Card')


class SupplierPriceFlowTests(PriceFixture):
    @classmethod
    def setUpClass(cls):
        from handlers.admin.prices import router
        cls.dp = Dispatcher()
        cls.dp.include_router(router)

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.settings = SimpleNamespace(db_path=self.path, admin_ids={1})
        self.session = PriceSession()
        self.bot = Bot('123456:FAKE_TEST_TOKEN', session=self.session)
        for uid in (1, 2):
            await self.dp.fsm.get_context(bot=self.bot, user_id=uid, chat_id=uid).clear()

    async def asyncTearDown(self):
        await self.bot.session.close()
        await super().asyncTearDown()

    async def click(self, action, *, supplier=None, mode='', uid=1):
        data = PricesCb(action=action, page=0, supplier_id=self.sid if supplier is None else supplier, mode=mode).pack()
        msg = Message(message_id=10, date=datetime.now(timezone.utc), chat=Chat(id=uid, type='private'), text='Card')
        call = CallbackQuery(id='test', from_user=User(id=uid, is_bot=False, first_name='Admin'),
                             chat_instance='test', message=msg, data=data)
        await self.dp.feed_update(self.bot, Update(update_id=1, callback_query=call), settings=self.settings)

    def confirmation_token(self):
        message = next(call for call in reversed(self.session.calls) if call.__api_method__ == 'sendMessage')
        for row in message.reply_markup.inline_keyboard:
            for button in row:
                data = PricesCb.unpack(button.callback_data)
                if data.action == 'clear_ok':
                    return data.mode
        self.fail('Confirmation button not found')

    async def upload(self, rows, *, uid=1, broken=False):
        payload = Path(self.tmp.name) / 'incoming.xlsx'
        if broken:
            payload.write_text('broken excel')
        else:
            book = Workbook()
            book.active.append(['Код', 'Наименование', 'Цена', 'Остаток'])
            for row in rows:
                book.active.append(row)
            book.save(payload)
            book.close()
        async def download(document, *, destination):
            Path(destination).write_bytes(payload.read_bytes())
        msg = Message(message_id=20, date=datetime.now(timezone.utc), chat=Chat(id=uid, type='private'),
                      from_user=User(id=uid, is_bot=False, first_name='Admin'),
                      document=Document(file_id='new-file', file_unique_id='new', file_name='new<&>.xlsx'))
        with patch.object(self.bot, 'download', new=AsyncMock(side_effect=download)):
            await self.dp.feed_update(self.bot, Update(update_id=2, message=msg), settings=self.settings)

    async def test_supplier_card_shows_file_count_and_clear_button(self):
        await self.click('view')
        message = next(c for c in self.session.calls if c.__api_method__ == 'sendMessage')
        self.assertIn('old.xlsx', message.text)
        self.assertIn('Supplier &lt;one&gt;', message.text)
        self.assertIn('Товаров: <b>2</b>', message.text)
        self.assertTrue(any(PricesCb.unpack(b.callback_data).action == 'clear'
                            for row in message.reply_markup.inline_keyboard for b in row))

    async def test_clear_requires_confirmation_and_old_button_cannot_clear_new_price(self):
        await self.click('clear')
        token = self.confirmation_token()
        await self.assert_original()
        await self.click('clear_ok', mode=token)
        self.assertEqual(await count_products(self.path, self.sid), 0)
        await self.replace([{'code': 'NEW', 'title': 'Correct wine'}])
        await self.click('clear_ok', mode=token)
        self.assertEqual(await count_products(self.path, self.sid), 1)
        self.assertEqual(self.session.calls[-1].show_alert, True)

    async def test_cancel_invalidates_confirmation(self):
        await self.click('clear')
        token = self.confirmation_token()
        await self.click('view')
        await self.click('clear_ok', mode=token)
        await self.assert_original()

    async def test_confirmation_cannot_target_another_supplier(self):
        await self.click('clear')
        await self.click('clear_ok', supplier=self.other, mode=self.confirmation_token())
        self.assertEqual(await count_products(self.path, self.other), 1)
        await self.assert_original()

    async def test_manager_cannot_clear_or_replace_even_with_old_buttons(self):
        for action, mode in (('clear', ''), ('clear_ok', 'forged'), ('mode', 'replace')):
            await self.click(action, mode=mode, uid=2)
            self.assertTrue(self.session.calls[-1].show_alert)
        await self.assert_original()

    async def test_replace_real_excel_removes_old_rows_and_keeps_history(self):
        await self.click('mode', mode='replace')
        await self.upload([['NEW', 'New wine', 200, 3], ['OTHER', 'Another wine', 300, 5]])
        self.assertEqual(await count_products(self.path, self.sid), 2)
        self.assertIsNone(await get_product_by_code(self.path, self.sid, 'OLD'))
        self.assertEqual((await get_product_by_code(self.path, self.sid, 'NEW'))['price'], 200)
        self.assertEqual((await get_supplier_price(self.path, self.sid))['file_name'], 'new<&>.xlsx')
        self.assertIn('полностью заменён', self.session.calls[-1].text)
        await self.assert_history_and_other_supplier()

    async def test_empty_and_broken_excel_preserve_previous_price(self):
        await self.click('mode', mode='replace')
        await self.upload([])
        await self.assert_original()
        with self.assertLogs(level='ERROR'):
            await self.upload([], broken=True)
        await self.assert_original()
        # A failed upload keeps the wizard open so a corrected file can be sent immediately.
        await self.upload([['NEW', 'Correct wine', 200, 3]])
        self.assertEqual(await count_products(self.path, self.sid), 1)

    async def test_invalid_product_cancels_entire_replacement(self):
        await self.click('mode', mode='replace')
        parsed = ([{'code': 'NEW', 'title': 'Valid', 'price': 200},
                   {'code': '', 'title': 'Invalid', 'price': 100}],
                  {'columns': {'title': 1, 'price': 2}, 'sheet': 'Prices', 'header_row': 1})
        with patch('handlers.admin.prices.parse_products_auto_excel', return_value=parsed), self.assertLogs(level='ERROR'):
            await self.upload([])
        await self.assert_original()
        self.assertIn('замена отменена', self.session.calls[-1].text)

    async def test_revoked_admin_cannot_upload_in_previously_opened_wizard(self):
        await self.click('mode', mode='replace')
        self.settings.admin_ids = set()
        await self.upload([['NEW', 'Correct wine', 200, 3]])
        await self.assert_original()

    async def test_legacy_add_and_update_modes_keep_missing_rows(self):
        for mode, expected_price in (('add_missing', 100), ('upsert', 500)):
            await self.click('mode', mode=mode)
            await self.upload([['OLD', 'Updated wine', 500, 7], ['NEW', 'New wine', 200, 2]])
            self.assertEqual(await count_products(self.path, self.sid), 3)
            self.assertEqual((await get_product_by_code(self.path, self.sid, 'OLD'))['price'], expected_price)
            self.assertIsNotNone(await get_product_by_code(self.path, self.sid, 'KEEP'))
