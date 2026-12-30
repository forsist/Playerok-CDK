from html import escape


def format_api_errors(api_errors, limit: int = 10) -> str:
    if not api_errors:
        return (
            "✅ <b>Ошибок API Playerok не зафиксировано!</b> "
            "Всё работает стабильно."
        )
    lines = ["🚨 <b>Последние ошибки API Playerok:</b>\n"]
    for err in list(api_errors)[-limit:]:
        lines.append(f"• <code>{escape(str(err)[:250])}</code>")
    return "\n".join(lines)
