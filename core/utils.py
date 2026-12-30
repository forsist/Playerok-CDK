STATUS_ICON_MAP = {
    "APPROVED": "✅",
    "ACTIVE": "✅",
    "PENDING": "🔍",
    "SOLD": "💰",
    "ARCHIVE": "💰",
    "CLOSED": "💰",
    "DECLINED": "⛔",
    "BLOCKED": "⛔",
    "DRAFT": "📄",
    "EXPIRED": "⌛",
}


def format_reg_date(raw: str) -> str:
    if not raw or raw == "—" or "-" not in raw:
        return raw or "—"
    parts = raw.split(" ")
    d_parts = parts[0].split("-")
    if len(d_parts) == 3:
        return f"{d_parts[2]}.{d_parts[1]}.{d_parts[0]} {parts[1] if len(parts) > 1 else ''}".strip()
    return raw


def short_text(text: str, limit: int = 22) -> str:
    s = (text or "").strip()
    return s[:limit] + "..." if len(s) > limit else s
