from aiogram.fsm.state import State, StatesGroup


class LoginState(StatesGroup):
    waiting_password = State()


class AuthSetup(StatesGroup):
    waiting_token = State()
    waiting_ua = State()


class DeliveryWizard(StatesGroup):
    waiting_keyword = State()
    waiting_content = State()
    waiting_template = State()
    waiting_stock_update = State()
    waiting_template_edit = State()


class FeatureKeywordWizard(StatesGroup):
    waiting_keyword = State()


class ReplyWizard(StatesGroup):
    waiting_trigger = State()
    waiting_response = State()


class SettingsWizard(StatesGroup):
    waiting_reminder_text = State()
    waiting_relist_limit = State()
    waiting_branding_text = State()
    waiting_bump_hours = State()
    waiting_bump_timings = State()


class ChatReplyState(StatesGroup):
    waiting_text = State()


class LotSearchState(StatesGroup):
    waiting_query = State()
