"""Вложения Playerok. Сессия CDN никогда не получает Cookie аккаунта."""
import json
from urllib.parse import urlsplit
from uuid import uuid4

import aiohttp
from curl_cffi import CurlMime
from curl_cffi.requests import AsyncSession

MAX_IMAGE = 8 * 1024 * 1024


def image_type(data):
    if not data or len(data) > MAX_IMAGE:
        raise ValueError("Размер скриншота должен быть от 1 байта до 8 МБ.")
    if data.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "webp"
    raise ValueError("Пришлите изображение JPEG, PNG или WebP.")


def normalize_media(message):
    if not message:
        return message
    attachments = [*(message.get("images") or []), message.get("file")]
    attachments.extend({"url": url} for url in message.get("imageLinks") or [])
    by_url = {}
    for entry in attachments:
        if isinstance(entry, dict) and isinstance(entry.get("url"), str) and entry["url"]:
            by_url.setdefault(entry["url"], entry)
    message["images"] = list(by_url.values())
    message["file"] = next(iter(by_url.values()), None)
    return message


async def download_image(url):
    address = urlsplit(url)
    host = address.hostname or ""
    if (address.scheme != "https" or address.username is not None or address.port not in (443, None)
            or not (host == "playerok.com" or host.endswith(".playerok.com"))):
        raise ValueError("Откройте вложение на сайте Playerok.")
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=18)) as session:
        async with session.get(url, allow_redirects=False) as response:
            if response.status != 200:
                raise ValueError("Ссылка на изображение недоступна. Обновите чат.")
            data = bytearray()
            async for chunk in response.content.iter_chunked(65536):
                if len(data) + len(chunk) > MAX_IMAGE:
                    raise ValueError("Скриншот больше 8 МБ.")
                data.extend(chunk)
            image_type(data)
            return bytes(data)


async def upload_image(api, chat_id, data, caption):
    kind = image_type(data)
    await api._ensure_fresh_access()
    operation = "uploadChatImageIntoTemporaryStore"
    client_id = str(uuid4())
    payload = {
        "operationName": operation,
        "query": """mutation uploadChatImageIntoTemporaryStore($file: Upload!, $input: UploadTemporaryAttachmentInput!) {
          uploadChatImageIntoTemporaryStore(input: $input, file: $file) { id chatId clientAttachmentId }
        }""",
        "variables": {"file": None, "input": {"chatId": chat_id, "clientAttachmentId": client_id}},
    }
    headers = {k: v for k, v in api.headers.items() if k.lower() != "content-type"}
    headers["x-gql-op"] = operation
    proxies = {"https": api.proxy, "http": api.proxy} if api.proxy else None
    mime = CurlMime()
    try:
        mime.addpart(name="operations", data=json.dumps(payload).encode())
        mime.addpart(name="map", data=b'{"1":["variables.file"]}')
        mime.addpart(name="1", filename="screen." + kind, content_type="image/" + kind, data=data)
        async with AsyncSession(impersonate="chrome124", timeout=35) as session:
            response = await session.post(api.url, multipart=mime, headers=headers, proxies=proxies)
            if api._absorb_auth_cookies(response):
                await api._notify_cookies_update()
            if response.status_code != 200:
                raise RuntimeError("Playerok отклонил загрузку скриншота.")
            body = response.json()
    finally:
        mime.close()
    uploaded = (body.get("data") or {}).get(operation) or {}
    if (body.get("errors") or not uploaded.get("id")
            or uploaded.get("chatId", chat_id) != chat_id
            or uploaded.get("clientAttachmentId", client_id) != client_id):
        raise RuntimeError("Playerok не подтвердил загрузку скриншота.")
    return await api._create_message(chat_id, caption or "", [uploaded["id"]])
