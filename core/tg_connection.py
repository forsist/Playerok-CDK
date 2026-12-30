import os
from typing import Optional
from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from .proxy_utils import normalize_proxy


def build_tg_bot(cfg: dict) -> tuple[Bot, Optional[str]]:
    token = (os.environ.get("TG_BOT_TOKEN") or cfg.get("tg_token") or "").strip()
    if not token:
        raise RuntimeError("Не задан TG_BOT_TOKEN")

    proxy = normalize_proxy(os.environ.get("TG_PROXY") or cfg.get("tg_proxy") or "")
    api_base = (os.environ.get("TG_API_BASE") or cfg.get("tg_api_base") or "").strip().rstrip("/")

    session_kwargs = {}
    if proxy:
        session_kwargs["proxy"] = proxy
    if api_base and "api.telegram.org" not in api_base:
        session_kwargs["api"] = TelegramAPIServer.from_base(api_base)

    session = AiohttpSession(**session_kwargs) if session_kwargs else None
    bot = Bot(token=token, session=session)
    return bot, (proxy or None)
