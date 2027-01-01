from datetime import datetime
import html
from typing import Any, Dict, List

SYS_TAG_MAP = {
    "{{ITEM_PAID}}": "💰 Товар оплачен",
    "{{ITEM_SENT}}": "📦 Товар отправлен",
    "{{DEAL_CREATED}}": "📋 Сделка создана",
    "{{DEAL_CONFIRMED}}": "✅ Сделка подтверждена",
    "{{DEAL_ROLLED_BACK}}": "↩️ Вы оформили возврат по сделке",
    "{{DEAL_HAS_PROBLEM}}": "⚠️ По сделке открыт спор / проблема",
    "{{DEAL_PROBLEM_RESOLVED}}": "🛡 Проблема по сделке решена",
}


def _esc(text: str) -> str:
  return html.escape(str(text or "")).strip()


def _translate_sys(text: str) -> str:
  cleaned = str(text or "").strip()
  return SYS_TAG_MAP.get(cleaned, cleaned)


def _fmt_time(iso_str: str) -> str:
  if not iso_str:
    return ""
  try:
    dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
    return dt.strftime("%d.%m %H:%M")
  except Exception:
    return _esc(str(iso_str)[:16].replace("T", " "))


def _is_sys_message(raw_text: str) -> bool:
  cleaned = (raw_text or "").strip()
  return cleaned in SYS_TAG_MAP or cleaned.lower() in {
      "товар оплачен", "товар отправлен", "сделка создана", "сделка подтверждена",
      "возврат по сделке", "открыт спор", "проблема по сделке",
  }


def _is_item_sent(raw_text: str) -> bool:
  cleaned = (raw_text or "").strip()
  return cleaned == "{{ITEM_SENT}}" or cleaned.lower() == "товар отправлен"


def format_incoming_message(
    username: str, text: str, deal_title: str = "", created_at: str = ""
) -> str:
  """Красивое уведомление, когда покупатель или система написали в чат."""
  raw = str(text or "").strip()
  is_sys = raw in SYS_TAG_MAP
  translated = _translate_sys(raw)

  user = _esc(username or ("Система" if is_sys else "Покупатель"))
  msg = _esc(translated or "—")
  t_str = _fmt_time(created_at)

  title_line = (
      "📌 <b>Системное уведомление</b>"
      if is_sys
      else "💌 <b>Новое сообщение</b>"
  )
  lines = [title_line + (f"  <i>({t_str})</i>" if t_str else "")]
  lines.append("━━━━━━━━━━━━━━━━━━")
  if not is_sys:
    lines.append(f"👤 <b>Покупатель:</b> <code>{user}</code>")
  if deal_title:
    lines.append(f"📦 <b>Лот:</b> {_esc(deal_title[:60])}")
  lines.append(f"\n<blockquote>{msg}</blockquote>")
  return "\n".join(lines)


def format_outgoing_message(
    username: str, text: str, is_auto: bool = False
) -> str:
  """Подтверждение, когда ты или бот отправили сообщение покупателю."""
  user = _esc((username or "Покупатель")[:80])
  # Оставляем место под заголовок. Режем до экранирования, целыми символами.
  raw = str(text or "").strip()
  encoded = raw.encode("utf-16-le")
  if len(encoded) > 7200:
    raw = encoded[:7200].decode("utf-16-le", errors="ignore") + "…"
  msg = _esc(raw)
  sender = (
      "🤖 <b>Автоответ отправлен</b>" if is_auto else "✅ <b>Сообщение отправлено</b>"
  )

  return (
      f"{sender}\n"
      "━━━━━━━━━━━━━━━━━━\n"
      f"👤 <b>Кому:</b> <code>{user}</code>\n"
      f"<blockquote>{msg}</blockquote>"
  )


def format_chats_list(chats: List[Dict[str, Any]], my_user_id: str) -> str:
  """Красивый список всех чатов / покупателей."""
  if not chats:
    return "💬 <b>Активные чаты</b>\n\n<i>Пока нет ни одного диалога.</i>"

  lines = [f"💬 <b>Ваши чаты ({len(chats)})</b>", "━━━━━━━━━━━━━━━━━━"]
  for i, ch in enumerate(chats, start=1):
    last_msg = ch.get("lastMessage") or {}
    author = last_msg.get("user") or {}
    author_name = _esc(author.get("username") or "Покупатель")
    is_me = author.get("id") == my_user_id

    raw_text = (last_msg.get("text") or "—").replace("\n", " ").strip()
    if raw_text in SYS_TAG_MAP:
      preview = SYS_TAG_MAP[raw_text]
    else:
      preview = _esc(raw_text[:45] + ("…" if len(raw_text) > 45 else ""))

    badge = "🟢" if not is_me else "▫️"
    prefix = "Вы: " if is_me else ""

    lines.append(
        f"{badge} <b>{i}. {author_name}</b>\n   <i>{prefix}{preview}</i>"
    )
  return "\n".join(lines)


def format_chat_history(
    messages: List[Dict[str, Any]],
    my_user_id: str,
    buyer_name: str = "Покупатель",
    deal_info: Dict[str, Any] = None,
    max_msg_len: int = 350,
) -> str:
  """Красивая история переписки с объединением лога выдачи и «Товар отправлен»."""
  buyer = _esc(buyer_name[:80])
  lines = [f"💬 <b>Чат с {buyer}</b>"]

  if deal_info:
    title = _esc((deal_info.get("name") or "Товар")[:55])
    price = deal_info.get("price", 0)
    lines.append(f"📦 {title}  •  <b>{price} ₽</b>")

  lines.append("━━━━━━━━━━━━━━━━━━")

  if not messages:
    lines.append("<i>Сообщений пока нет.</i>")
    return "\n".join(lines)

  header_count = len(lines)
  i = 0
  n = len(messages)
  while i < n:
    m = messages[i]
    user_obj = m.get("user") or {}
    u_id = user_obj.get("id")
    u_name = _esc((user_obj.get("username") or buyer_name)[:80])
    t_str = _fmt_time(m.get("createdAt") or "")
    raw_text = (m.get("text") or "").strip() or "Вложение"

    # Склейка А: сначала идёт твоё сообщение с логом, следом — «Товар отправлен»
    if (
        my_user_id and u_id == my_user_id
        and raw_text
        and not _is_sys_message(raw_text)
        and i + 1 < n
    ):
      nxt = messages[i + 1]
      nxt_text = (nxt.get("text") or "").strip()
      if _is_item_sent(nxt_text):
        nxt_t = _fmt_time(nxt.get("createdAt") or "") or t_str
        body = (
            raw_text[:max_msg_len].rstrip() + "…"
            if len(raw_text) > max_msg_len
            else raw_text
        )
        lines.append(
            "\n📌 <i>📦 Товар отправлен</i>"
            + (f" <code>[{nxt_t}]</code>" if nxt_t else "")
            + f"\n<blockquote>{_esc(body)}</blockquote>"
        )
        i += 2
        continue

    # Склейка Б: сначала «Товар отправлен», следом — твоё сообщение с логом
    if _is_item_sent(raw_text) and i + 1 < n:
      nxt = messages[i + 1]
      nxt_uid = (nxt.get("user") or {}).get("id")
      nxt_text = (nxt.get("text") or "").strip()
      if my_user_id and nxt_uid == my_user_id and nxt_text and not _is_sys_message(nxt_text):
        body = (
            nxt_text[:max_msg_len].rstrip() + "…"
            if len(nxt_text) > max_msg_len
            else nxt_text
        )
        lines.append(
            "\n📌 <i>📦 Товар отправлен</i>"
            + (f" <code>[{t_str}]</code>" if t_str else "")
            + f"\n<blockquote>{_esc(body)}</blockquote>"
        )
        i += 2
        continue

    if raw_text in SYS_TAG_MAP:
      lines.append(
          f"\n📌 <i>{SYS_TAG_MAP[raw_text]}</i>"
          + (f" <code>[{t_str}]</code>" if t_str else "")
      )
      i += 1
      continue

    if _is_sys_message(raw_text):
      lines.append(
          f"\n📌 <i>{_esc(raw_text[:max_msg_len])}</i>"
          + (f" <code>[{t_str}]</code>" if t_str else "")
      )
      i += 1
      continue

    if len(raw_text) > max_msg_len:
      raw_text = raw_text[:max_msg_len].rstrip() + "…"
    msg = _esc(raw_text)

    if my_user_id and u_id == my_user_id:
      header = f"🤖 <b>Вы ({u_name})</b>" + (f"  <i>{t_str}</i>" if t_str else "")
      lines.append(f"\n{header}\n<blockquote>{msg}</blockquote>")
    else:
      header = f"👤 <b>{u_name}</b>" + (f"  <i>{t_str}</i>" if t_str else "")
      lines.append(f"\n{header}\n<blockquote>{msg}</blockquote>")
    i += 1

  # Telegram не принимает обрезанные теги. Сохраняем заголовок и последние
  # сообщения целиком, в том числе если внутри цитаты много переносов строк.
  shortened = False
  while len(lines) > header_count + 1 and len("\n".join(lines).encode("utf-16-le")) > 7900:
    del lines[header_count]
    shortened = True
  if shortened:
    lines.insert(header_count, "<i>…предыдущие сообщения скрыты…</i>")
  return "\n".join(lines)
