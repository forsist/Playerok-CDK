from core.database import get_setting, set_setting

FONT_STYLES = {
    "normal": "Обычный (Default)",
    "bold": "𝐁𝐨𝐥𝐝 (Жирный Unicode)",
    "italic": "𝘐𝘵𝘢𝘭𝘪𝘤 (Курсив Unicode)",
    "mono": "𝙼𝚘𝚗𝚘 (Моноширинный)",
    "small_caps": "Sᴍᴀʟʟ Cᴀᴘs (Малая капитель)",
}

_NORMAL_EN = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
_MAPS = {
    "bold": (
        _NORMAL_EN,
        "𝐀𝐁𝐂𝐃𝐄𝐅𝐆𝐇𝐈𝐉𝐊𝐋𝐌𝐍𝐎𝐏𝐐𝐑𝐒𝐓𝐔𝐕𝐖𝐗𝐘𝐙"
        "𝐚𝐛𝐜𝐝𝐞𝐟𝐠𝐡𝐢𝐣𝐤𝐥𝐦𝐧𝐨𝐩𝐪𝐫𝐬𝐭𝐮𝐯𝐰𝐱𝐲𝐳"
        "𝟎𝟏𝟐𝟑𝟒𝟓𝟔𝟕𝟖𝟗",
    ),
    "italic": (
        "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz",
        "𝘈𝘉𝘊𝘋𝘌𝘍𝘎𝘏𝘐𝘑𝘒𝘓𝘔𝘕𝘖𝘗𝘘𝘙𝘚𝘛𝘜𝘝𝘞𝘟𝘠𝘡"
        "𝘢𝘣𝘤𝘥𝘦𝘧𝘨𝘩𝘪𝘫𝘬𝘭𝘮𝘯𝘰𝘱𝘲𝘳𝘴𝘵𝘶𝘷𝘸𝘹𝘺𝘻",
    ),
    "mono": (
        _NORMAL_EN,
        "𝙰𝙱𝙲𝙳𝙴𝙵𝙶𝙷𝙸𝙹𝙺𝙻𝙼𝙽𝙾𝙿𝚀𝚁𝚂𝚃𝚄𝚅𝚆𝚇𝚈𝚉"
        "𝚊𝚋𝚌𝚍𝚎𝚏𝚐𝚑𝚒𝚓𝚔𝚕𝚖𝚗𝚘𝚙𝚚𝚛𝚜𝚝𝚞𝚟𝚠𝚡𝚢𝚣"
        "𝟶𝟷𝟸𝟹𝟺𝟻𝟼𝟽𝟾𝟿",
    ),
    "small_caps": (
        "abcdefghijklmnopqrstuvwxyz",
        "ᴀʙᴄᴅᴇꜰɢʜɪᴊᴋʟᴍɴᴏᴘǫʀꜱᴛᴜᴠᴡxʏᴢ",
    ),
}


async def get_font() -> str:
    val = (await get_setting("bot_font") or "normal").strip().lower()
    return val if val in FONT_STYLES else "normal"


async def set_font(font: str) -> str:
    font = (font or "normal").strip().lower()
    if font not in FONT_STYLES:
        font = "normal"
    await set_setting("bot_font", font)
    return font


def apply_font(text: str, font: str = "normal") -> str:
    if not text or font == "normal" or font not in _MAPS:
        return text
    src, dst = _MAPS[font]
    table = str.maketrans(src, dst)
    # Не ломаем HTML-теги вроде <b>, </b>, <code>
    out = []
    in_tag = False
    for ch in text:
        if ch == "<":
            in_tag = True
            out.append(ch)
        elif ch == ">":
            in_tag = False
            out.append(ch)
        elif in_tag:
            out.append(ch)
        else:
            out.append(ch.translate(table))
    return "".join(out)
