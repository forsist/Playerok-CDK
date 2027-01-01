from html import escape
import os
import sys
import time
import platform
import asyncio
import logging
from core import updater
import aiosqlite
from aiogram import Router, types, F
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import FSInputFile, BotCommand, MenuButtonCommands
from aiogram.utils.keyboard import InlineKeyboardBuilder

from core.database import DB_PATH, is_user_authorized
from core.config_backup import send_backup
from core.error_stats import format_api_errors
from bot.states import LoginState
from bot.keyboards import build_main_menu

router = Router()
BOT_START_TIME = time.time()


async def _check_auth(message: types.Message, state: FSMContext) -> bool:
    if await is_user_authorized(message.from_user.id):
        return True
    await state.set_state(LoginState.waiting_password)
    await message.answer("🔐 <b>Доступ закрыт.</b>\nВведите пароль от бота:", parse_mode="HTML")
    return False


@router.message(Command("diag"))
async def cmd_diag(message: types.Message, state: FSMContext, api, pm, cfg: dict):
    if not await _check_auth(message, state):
        return
    uptime_sec = int(time.time() - BOT_START_TIME)
    hrs, rem = divmod(uptime_sec, 3600)
    mins, secs = divmod(rem, 60)

    conn_map = {
        "healthy": f"🟢 Стабильно (пинг {api.last_latency_ms} мс)",
        "degraded": f"🟡 Плохое соединение ({api.consecutive_failures} сбоев подряд)",
        "fatal": f"🚨 Фатальная ошибка ({api.last_fatal_reason[:45]})",
    }
    api_status = "🔴 Токен не задан"
    if cfg.get("playerok_token"):
        try:
            t0 = time.time()
            info = await api.get_account_info()
            ping = int((time.time() - t0) * 1000)
            api_status = f"🟢 Активен ({info.get('username')}, пинг {ping} мс)"
        except Exception:
            api_status = conn_map.get(api.connection_state, "🔴 Ошибка соединения")

    db_size = round(os.path.getsize(DB_PATH) / 1024, 1) if os.path.exists(DB_PATH) else 0
    await message.answer(
        f"🩺 <b>Диагностика Playerok CDX v1.1.2</b>\n\n"
        f"⏱ <b>Аптайм бота:</b> <code>{hrs}ч {mins}м {secs}с</code>\n"
        f"🐍 <b>Python:</b> <code>{platform.python_version()}</code> ({platform.system()})\n"
        f"🌐 <b>API Playerok:</b> {api_status}\n"
        f"🔌 <b>Активных плагинов:</b> <code>{len(pm.loaded_names)}</code>\n"
        f"🗄 <b>Размер БД:</b> <code>{db_size} КБ</code>\n"
        f"🚨 <b>Ошибок API в буфере:</b> <code>{len(api.api_errors)}</code>",
        parse_mode="HTML",
    )


@router.message(Command("api_errors"))
async def cmd_api_errors(message: types.Message, state: FSMContext, api):
    if not await _check_auth(message, state):
        return
    await message.answer(format_api_errors(api.api_errors), parse_mode="HTML")


@router.message(Command("backup"))
async def cmd_backup(message: types.Message, state: FSMContext):
    if not await _check_auth(message, state):
        return
    await send_backup(message)


@router.message(Command("restart"))
async def cmd_restart(message: types.Message, state: FSMContext):
    if not await _check_auth(message, state):
        return
    await message.answer("🔄 <b>Перезагружаю Playerock CDX...</b> Подождите 3–5 секунд.", parse_mode="HTML")
    os.execv(sys.executable, [sys.executable] + sys.argv)


COMMANDS = [
    ("start", "🏠 Главное меню и панель"),
    ("update", "⬆️ Проверить обновления бота"),
    ("cnx", "🧬 Показать CNX для плагинов"),
    ("diag", "🩺 Диагностика системы"),
    ("api_errors", "🚨 Ошибки API Playerok"),
    ("backup", "💾 Копия настроек и базы"),
    ("restart", "🔄 Перезапустить бота"),
]
_update_lock = asyncio.Lock()


@router.startup()
async def register_commands(bot):
    try:
        await bot.set_my_commands([BotCommand(command=c, description=d) for c, d in COMMANDS])
        await bot.set_chat_menu_button(menu_button=MenuButtonCommands())
    except Exception:
        logging.exception("Не удалось обновить меню команд Telegram")


async def show_update(message, expected=None):
    if _update_lock.locked():
        return await message.answer("Проверка обновлений уже идёт.")
    async with _update_lock:
        if (updater.ROOT / updater.PENDING).is_file():
            return await message.answer("Обновление уже загружено. Для установки выполните /restart.")
        progress = await message.answer("Проверяю обновления на GitHub…")
        try:
            digest, count, deps = await asyncio.to_thread(updater.check_update, expected)
        except updater.UpdateError as exc:
            return await progress.edit_text(str(exc))
        except Exception:
            logging.exception("Ошибка обновления")
            return await progress.edit_text("Не удалось подготовить обновление. Проверьте журнал бота.")
        if not count:
            return await progress.edit_text("✅ Установлена актуальная версия бота.")
        if expected:
            text = "Обновление загружено. Для установки выполните /restart."
            if deps:
                text += "\nИзменились зависимости. После остановки бота запустите bash install.sh на Linux или обновите пакеты из requirements.txt через панель."
            return await progress.edit_text(text)
        kb = InlineKeyboardBuilder()
        kb.button(text="⬇️ Загрузить обновление", callback_data=f"update:install:{digest}")
        kb.button(text="Открыть GitHub", url="https://github.com/forsist/Playerok-CDK")
        kb.adjust(1)
        await progress.edit_text(
            f"Доступно обновление. Изменено файлов: {count}.\n"
            "Настройки, база, CNX и плагины сохранятся. Локальные изменения кода будут заменены.",
            reply_markup=kb.as_markup(),
        )


@router.message(Command("update"))
async def cmd_update(message: types.Message, state: FSMContext):
    if await _check_auth(message, state):
        await show_update(message)


@router.callback_query(F.data.regexp(r"^update:install:[a-f0-9]{32}$"))
async def cb_install_update(call: types.CallbackQuery):
    if not await is_user_authorized(call.from_user.id):
        return await call.answer("Доступ закрыт", show_alert=True)
    await call.answer()
    await show_update(call.message, call.data.rsplit(":", 1)[1])


@router.callback_query(F.data == "menu:logs")
async def cb_menu_logs(call: types.CallbackQuery):
    if not os.path.exists("bot.log"):
        return await call.answer("📭 Файл логов пока пуст", show_alert=True)
    await call.answer("Отправляю файл логов...")
    await call.message.answer_document(FSInputFile("bot.log"), caption="📄 Актуальный лог работы Playerock CDX (bot.log)")


@router.callback_query(F.data == "menu:stats")
async def cb_stats(call: types.CallbackQuery, pm):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT COUNT(*), COALESCE(SUM(amount), 0), COALESCE(SUM(net_amount), 0), COALESCE(SUM(quantity), 0) FROM sales_history")
        t_ord, t_sum, t_net, t_qty = await cur.fetchone()
        cur_day = await db.execute("SELECT COUNT(*), COALESCE(SUM(amount), 0), COALESCE(SUM(net_amount), 0) FROM sales_history WHERE DATE(created_at) = DATE('now')")
        d_ord, d_sum, d_net = await cur_day.fetchone()

    text = (
        f"📊 <b>Аналитика продаж</b>\n\n"
        f"📅 <b>Сегодня:</b> {d_ord} заказов | <code>{d_sum:.2f} ₽</code> (чистыми ~<code>{d_net:.2f} ₽</code>)\n"
        f"🏆 <b>Всего:</b> {t_ord} заказов ({t_qty} ед.) | <code>{t_sum:.2f} ₽</code> (чистыми ~<code>{t_net:.2f} ₽</code>)"
    )
    await call.message.edit_text(text, reply_markup=build_main_menu(pm=pm), parse_mode="HTML")


@router.callback_query(F.data == "menu:plugins")
async def cb_plugins(call: types.CallbackQuery, pm):
    await call.answer()
    kb = InlineKeyboardBuilder()
    active = pm.loaded_names
    text = "🔌 <b>Плагины</b>\n\n" + ("Подключены" if active else "Нет подключённых плагинов")
    for filename in active:
        name = os.path.splitext(filename)[0]
        label = "Auto-SMM" if name == "auto_smm" else name
        kb.button(text=f"✅ {label}", callback_data="plugins:status")
    for filename, reason in pm.inactive_plugins().items():
        text += f"\n\n<code>{escape(filename)}</code> — {escape(reason)}"
    kb.button(text="За плагинами обращаться к @xxxhug0", url="https://t.me/xxxhug0")
    kb.button(text="🔙 В главное меню", callback_data="menu:main")
    kb.adjust(1)
    await call.message.edit_text(text, reply_markup=kb.as_markup(), parse_mode="HTML")


@router.callback_query(F.data == "plugins:status")
async def cb_plugin_status(call: types.CallbackQuery):
    await call.answer()
