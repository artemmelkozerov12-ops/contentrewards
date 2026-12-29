"""Telegram Bot API: сообщения, альбомы, кнопки, приём обновлений. Ошибки не роняют бота — только запись в журнал."""
from __future__ import annotations

import json
import os
from pathlib import Path

import httpx

from .util import log


def _url(method: str) -> str:
    return f"https://api.telegram.org/bot{os.environ['TELEGRAM_BOT_TOKEN']}/{method}"


def call(method: str, files: dict | None = None, wait: float = 60, **data):
    data = {k: json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v for k, v in data.items()}
    try:
        j = httpx.post(_url(method), data=data, files=files, timeout=wait).json()
    except Exception as e:  # тип ошибки без текста: в тексте может быть адрес с токеном
        log(f"Telegram {method}: {type(e).__name__}")
        return None
    if not j.get("ok"):
        log(f"Telegram {method}: {j.get('description')}")
        return None
    return j["result"]


def send(chat: str, text: str, kb: list | None = None, menu: list | None = None, reply_to: int = 0) -> int:
    data = {"chat_id": chat, "text": text[:4096], "parse_mode": "HTML", "disable_web_page_preview": "true"}
    if kb:
        data["reply_markup"] = {"inline_keyboard": kb}
    elif menu:
        data["reply_markup"] = {"keyboard": [[{"text": t} for t in row] for row in menu], "resize_keyboard": True,
                                "is_persistent": True}
    if reply_to:
        data["reply_to_message_id"] = reply_to
    r = call("sendMessage", **data)
    return r["message_id"] if r else 0


def video(chat: str, path: Path, caption: str, kb: list | None = None) -> int:
    """Видео с подписью и кнопками прямо под ним."""
    data = {"reply_markup": {"inline_keyboard": kb}} if kb else {}
    with path.open("rb") as f:
        r = call("sendVideo", files={"video": (path.name, f, "video/mp4")}, wait=600, chat_id=chat, caption=caption[:1024],
                 parse_mode="HTML", supports_streaming="true", width=1080, height=1920, **data)
    return r["message_id"] if r else 0


def set_caption(chat: str, mid: int, caption: str, kb: list) -> None:
    call("editMessageCaption", chat_id=chat, message_id=mid, caption=caption[:1024], parse_mode="HTML",
         reply_markup={"inline_keyboard": kb})


def set_kb(chat: str, mid: int, kb: list) -> None:
    call("editMessageReplyMarkup", chat_id=chat, message_id=mid, reply_markup={"inline_keyboard": kb})


def answer(cb: str, text: str = "") -> None:
    call("answerCallbackQuery", callback_query_id=cb, text=text)


def updates(offset: int) -> list:
    return call("getUpdates", wait=40, offset=offset, timeout=5, allowed_updates=["message", "callback_query"]) or []


def download(file_id: str) -> bytes:
    """Файл от пользователя (Bot API отдаёт до 20 МБ)."""
    r = call("getFile", file_id=file_id)
    if not r:
        return b""
    tok = os.environ["TELEGRAM_BOT_TOKEN"]
    try:
        return httpx.get(f"https://api.telegram.org/file/bot{tok}/{r['file_path']}", timeout=120).content
    except Exception as e:
        log(f"Telegram download: {type(e).__name__}")
        return b""


def delete(chat: str, ids: list[int]) -> None:
    """Удалить сообщения (Telegram разрешает только моложе 48 часов)."""
    for i in ids:
        if i:
            call("deleteMessage", chat_id=chat, message_id=i)


def photo(chat: str, path: Path, caption: str, kb: list) -> int:
    with path.open("rb") as f:
        r = call("sendPhoto", files={"photo": (path.name, f, "image/jpeg")}, chat_id=chat, caption=caption[:1024],
                 parse_mode="HTML", reply_markup={"inline_keyboard": kb})
    return r["message_id"] if r else 0


def edit(chat: str, mid: int, text: str, kb: list | None = None) -> bool:
    """Поменять текст уже отправленного сообщения (ход работы — одной строкой, а не стеной сообщений)."""
    return bool(call("editMessageText", chat_id=chat, message_id=mid, text=text[:4096], parse_mode="HTML",
                     disable_web_page_preview="true", reply_markup={"inline_keyboard": kb or []}))
