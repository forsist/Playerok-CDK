from aiogram import Router, types, F
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from core.config_manager import save_config
from core.database import is_user_authorized, authorize_user, toggle_setting, get_setting
from bot.states import LoginState, AuthSetup
from core.i18n import get_lang, set_lang, t
from core.fonts import FONT_STYLES, get_font, set_font, apply_font
from bot.keyboards import build_bottom_keyboard, build_main_menu, build_toggles_menu

router = Router()


async def _check_auth(message: types.Message, state: FSMContext) -> bool:
    if await is_user_authorized(message.from_user.id):
        return True
    await state.set_state(LoginState.waiting_password)
    await message.answer("🔐 <b>Доступ закрыт.</b>\nВведите пароль от бота:", parse_mode="HTML")
    return False


@router.message(Command("start"))
async def cmd_start(message: types.Message, state: FSMContext, cfg: dict, pm):
    await state.clear()
    if not await is_user_authorized(message.from_user.id):
        await state.set_state(LoginState.waiting_password)
        return await message.answer(
            "🔐 <b>Добро пожаловать в Playerock CDX!</b>\nВведите пароль для доступа к боту:",
            parse_mode="HTML",
        )

    await message.answer("⌨️ Нижняя панель управления активирована.", reply_markup=build_bottom_keyboard())
    if not cfg.get("playerok_token"):
        kb = InlineKeyboardBuilder()
        kb.button(text="🔑 Подключить аккаунт Playerok", callback_data="auth:start")
        return await message.answer(
            "Нажми кнопку ниже, чтобы привязать аккаунт <b>Playerok</b>:",
            reply_markup=kb.as_markup(),
            parse_mode="HTML",
        )

    await message.answer(
        "⚡ <b>Playerock CDX</b>\nВыберите нужный раздел управления:",
        reply_markup=build_main_menu(pm=pm),
        parse_mode="HTML",
    )


@router.message(LoginState.waiting_password)
async def proc_login_password(message: types.Message, state: FSMContext, cfg: dict, pm):
    pwd = message.text.strip()
    try:
        await message.delete()
    except Exception:
        pass

    if pwd == str(cfg.get("bot_password")):
        await authorize_user(message.from_user.id, message.from_user.username or str(message.from_user.id))
        await state.clear()
        await message.answer(
            "✅ <b>Пароль принят!</b> Нижняя панель кнопок подключена.",
            reply_markup=build_bottom_keyboard(),
            parse_mode="HTML",
        )
        await message.answer(
            "⚡ <b>Playerock CDX</b>\nГлавное меню:",
            reply_markup=build_main_menu(pm=pm),
            parse_mode="HTML",
        )
    else:
        await message.answer("❌ Неверный пароль. Попробуйте ещё раз:")


@router.message(F.text == "🏠 Главное меню")
async def bottom_main_menu(message: types.Message, state: FSMContext, pm):
    if not await _check_auth(message, state):
        return
    await state.clear()
    await message.answer(
        "⚡ <b>Playerock CDX</b>\nВыберите нужный раздел управления:",
        reply_markup=build_main_menu(pm=pm),
        parse_mode="HTML",
    )


@router.message(Command("cnx", "sid"))
async def cmd_show_cnx(message: Message, pm):
    if not await is_user_authorized(message.from_user.id):
        return
    cnx = pm.cnx
    if not cnx:
        return await message.answer('Не удалось прочитать .cnx_identity. Восстановите файл и перезапустите бота.')
    text = (
        "🧬 <b>CORE_NEXUS_FINGERPRINT (CNX)</b>\n"
        "━━━━━━━━━━━━━━━━━━\n"
        "Уникальный системный идентификатор этого бота.\n"
        "Отправь его разработчику при покупке плагина для привязки.\n\n"
        f"🔑 <b>Твой CNX:</b>\n<code>{cnx}</code>\n\n"
        "<i>Нажми на код выше, чтобы скопировать.</i>"
    )
    await message.answer(text, parse_mode="HTML")


@router.callback_query(F.data == "menu:main")
async def cb_main(call: types.CallbackQuery, state: FSMContext, pm):
    await state.clear()
    await call.message.edit_text(
        "⚡ <b>Playerock CDX</b>\nВыберите нужный раздел управления:",
        reply_markup=build_main_menu(pm=pm),
        parse_mode="HTML",
    )


@router.callback_query(F.data == "menu:toggles")
async def cb_toggles_menu(call: types.CallbackQuery):
    await call.message.edit_text(
        "⚙️ <b>Быстрые переключатели модулей</b>",
        reply_markup=await build_toggles_menu(),
        parse_mode="HTML",
    )


@router.callback_query(F.data.startswith("toggle:"))
async def cb_toggle(call: types.CallbackQuery):
    if not call.message or call.message.chat.type != "private" or not await is_user_authorized(call.from_user.id):
        return await call.answer("Нет доступа", show_alert=True)
    key = call.data.split(":")[1]
    state = await toggle_setting(key)
    await call.answer("🟢 Включено" if state else "🔴 Выключено")
    await call.message.edit_reply_markup(reply_markup=await build_toggles_menu())


@router.callback_query(F.data == "auth:start")
async def cb_auth_start(call: types.CallbackQuery, state: FSMContext):
    await state.set_state(AuthSetup.waiting_token)
    kb = InlineKeyboardBuilder()
    kb.button(text="❌ Отмена", callback_data="menu:main")
    await call.message.edit_text(
        "🔑 <b>Шаг 1 из 2: Ввод Cookie Token</b>\n\n"
        "Открой <code>playerok.com</code> → <code>F12</code> → <b>Application</b> → <b>Cookies</b> → скопируй значение <code>token</code> и отправь сюда:",
        reply_markup=kb.as_markup(),
        parse_mode="HTML",
    )


@router.message(AuthSetup.waiting_token)
async def process_playerok_token(message: types.Message, state: FSMContext):
    token = message.text.strip()
    try:
        await message.delete()
    except Exception:
        pass
    await state.update_data(token=token)
    await state.set_state(AuthSetup.waiting_ua)
    kb = InlineKeyboardBuilder()
    kb.button(text="⏭ Оставить стандартный User-Agent", callback_data="auth:skip_ua")
    await message.answer(
        "🌐 <b>Шаг 2 из 2: Ввод User-Agent</b>\n\nОтправь свой <code>User-Agent</code> или нажми кнопку ниже:",
        reply_markup=kb.as_markup(),
        parse_mode="HTML",
    )


async def _finalize_auth(target_msg: types.Message, state: FSMContext, api, cfg: dict, pm, ua: str = None):
    data = await state.get_data()
    token = data["token"]
    final_ua = ua or cfg["user_agent"]
    api.update_credentials(token, final_ua)
    try:
        info = await api.get_account_info()
        if not info or not info.get("username"):
            raise ValueError("Не удалось получить данные профиля")
        cfg["playerok_token"] = token
        cfg["user_agent"] = final_ua
        save_config(cfg)
        await state.clear()
        bal = info.get("balance", {})
        await target_msg.answer(
            f"✅ <b>Аккаунт {info.get('username')} подключен!</b>\n"
            f"💰 Доступно: <code>{bal.get('available', 0)} ₽</code> | Холд: <code>{bal.get('frozen', 0)} ₽</code>",
            reply_markup=build_main_menu(pm=pm),
            parse_mode="HTML",
        )
    except Exception as e:
        await state.clear()
        kb = InlineKeyboardBuilder()
        kb.button(text="🔄 Попробовать снова", callback_data="auth:start")
        await target_msg.answer(
            f"❌ <b>Ошибка авторизации:</b>\n<code>{e}</code>",
            reply_markup=kb.as_markup(),
            parse_mode="HTML",
        )


@router.callback_query(AuthSetup.waiting_ua, F.data == "auth:skip_ua")
async def cb_skip_ua(call: types.CallbackQuery, state: FSMContext, api, cfg: dict, pm):
    await call.answer("Проверяю сессию...")
    await _finalize_auth(call.message, state, api, cfg, pm, ua=None)


@router.message(AuthSetup.waiting_ua)
async def process_playerok_ua(message: types.Message, state: FSMContext, api, cfg: dict, pm):
    await _finalize_auth(message, state, api, cfg, pm, ua=message.text.strip())


@router.callback_query(F.data == "menu:lang")
async def cb_lang_menu(call: types.CallbackQuery):
    lang = await get_lang()
    kb = InlineKeyboardBuilder()
    kb.button(text=("\u2705 " if lang == "ru" else "") + "\U0001f1f7\U0001f1fa \u0420\u0443\u0441\u0441\u043a\u0438\u0439", callback_data="setlang:ru")
    kb.button(text=("\u2705 " if lang == "en" else "") + "\U0001f1ec\U0001f1e7 English", callback_data="setlang:en")
    kb.button(text=t("btn_back_main", lang), callback_data="menu:main")
    kb.adjust(2, 1)
    await call.message.edit_text(
        t("lang_menu_title", lang),
        reply_markup=kb.as_markup(),
        parse_mode="HTML",
    )


@router.callback_query(F.data.startswith("setlang:"))
async def cb_set_lang(call: types.CallbackQuery, cfg: dict, pm):
    new_lang = call.data.split(":")[1]
    await set_lang(new_lang)
    await call.answer(t("lang_switched", new_lang), show_alert=False)
    await call.message.answer(
        t("bottom_activated", new_lang),
        reply_markup=build_bottom_keyboard(new_lang),
    )
    if not cfg.get("playerok_token"):
        kb = InlineKeyboardBuilder()
        btn_txt = "?? ?????????? ??????? Playerok" if new_lang == "ru" else "?? Connect Playerok account"
        msg_txt = (
            "????? ?????? ????, ????? ????????? ??????? <b>Playerok</b>:"
            if new_lang == "ru"
            else "Click the button below to connect your <b>Playerok</b> account:"
        )
        kb.button(text=btn_txt, callback_data="auth:start")
        return await call.message.edit_text(
            msg_txt,
            reply_markup=kb.as_markup(),
            parse_mode="HTML",
        )
    await call.message.edit_text(
        t("main_menu_title", new_lang),
        reply_markup=build_main_menu(new_lang, pm=pm),
        parse_mode="HTML",
    )


@router.callback_query(F.data == "menu:fonts")
async def cb_fonts_menu(call: types.CallbackQuery):
    lang = await get_lang()
    cur = await get_font()
    kb = InlineKeyboardBuilder()
    for key, label in FONT_STYLES.items():
        mark = "\u2705 " if key == cur else ""
        kb.button(text=f"{mark}{label}", callback_data=f"setfont:{key}")
    kb.button(text=t("btn_back_main", lang), callback_data="menu:main")
    kb.adjust(1)
    title = (
        "?? <b>???????? ????? ?????? ??? ??????? ????:</b>"
        if lang == "ru"
        else "?? <b>Choose a font style for bot texts:</b>"
    )
    preview = apply_font("Playerock CDX ? Auto-Delivery 24/7", cur)
    await call.message.edit_text(
        f"{title}\n\n<i>??????:</i> {preview}",
        reply_markup=kb.as_markup(),
        parse_mode="HTML",
    )


@router.callback_query(F.data.startswith("setfont:"))
async def cb_set_font(call: types.CallbackQuery):
    new_font = call.data.split(":")[1]
    await set_font(new_font)
    await call.answer(f"?? {FONT_STYLES.get(new_font, new_font)}")
    await cb_fonts_menu(call)
