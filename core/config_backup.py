import os
from aiogram.types import Message, FSInputFile
from core.database import DB_PATH


async def send_backup(message: Message) -> None:
    await message.answer(
        "💾 <b>Создаю резервную копию конфигурации и базы данных...</b>",
        parse_mode="HTML",
    )
    if os.path.exists("config.json"):
        await message.answer_document(
            FSInputFile("config.json"),
            caption="🔑 Резервная копия config.json",
        )
    if os.path.exists(DB_PATH):
        await message.answer_document(
            FSInputFile(DB_PATH),
            caption=f"🗄 Резервная копия базы данных {DB_PATH}",
        )
