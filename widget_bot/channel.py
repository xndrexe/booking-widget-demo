"""Режим «канал-витрина»: пост на каждый день с кнопками-слотами.

Бот сам публикует в канал «Свободные окна на <дата>» и под постом кнопки
«HH:MM ✅ Свободно» / «HH:MM ❌ Занято». Свободная кнопка — ссылка в личку бота
(t.me/<бот>?start=s_MMDD_HHMM), там карточка с условиями и подтверждение.
После записи и после отмены кнопка в канале меняется у всех.

Условия (цена, предоплата, правило отмены) — из data/channel.json.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from .api import ApiError
from .catalog import MSK, slot_start

log = logging.getLogger(__name__)

WEEKDAYS = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")
PAYLOAD = re.compile(r"^s_(\d{4})_(\d{4})$")
LEAD = timedelta(hours=1)  # записаться можно не позже чем за час


@dataclass(frozen=True)
class Offer:
    title: str
    about: str
    days_ahead: int
    slots: tuple[str, ...]  # «HH:MM»
    duration_min: int
    price: int
    prepay: int
    cancel_hours: int
    cancel_fee: int

    @classmethod
    def load(cls, path: Path) -> Offer:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return cls(**{**raw, "slots": tuple(raw["slots"])})

    def hhmm(self) -> list[str]:
        return [s.replace(":", "") for s in self.slots]


def rub(n: int) -> str:
    return f"{n:,}".replace(",", " ") + " ₽"


def window(offer: Offer, now: datetime) -> list[str]:
    today = now.astimezone(MSK).date()
    return [(today + timedelta(days=i)).strftime("%m%d") for i in range(offer.days_ahead)]


def human_day(day: str, now: datetime) -> str:
    start = slot_start(day, "0000", now)
    return f"{day[2:]}.{day[:2]}, {WEEKDAYS[start.weekday()]}" if start else day


def closed(day: str, hhmm: str, now: datetime) -> bool:
    start = slot_start(day, hhmm, now)
    return start is None or start - now < LEAD


def rules(offer: Offer) -> str:
    return (
        f"Занятие {offer.duration_min} мин — {rub(offer.price)}\n"
        f"Предоплата {rub(offer.prepay)}, остаток на месте\n"
        f"Отмена позже чем за {offer.cancel_hours} ч — {rub(offer.cancel_fee)}"
    )


def post_text(offer: Offer, day: str, now: datetime) -> str:
    return (
        f"<b>Свободные окна на {human_day(day, now)}</b>\n"
        f"{offer.title}\n{offer.about}\n\n"
        f"{rules(offer)}\n\n"
        "Нажмите на свободное время, чтобы записаться."
    )


class ChannelStore:
    """Посты по дням и записи по слотам в одном JSON-файле."""

    def __init__(self, path: Path):
        self.path = path
        self.posts: dict[str, dict] = {}  # MMDD → {"id": message_id, "kb": хэш клавиатуры}
        self.bookings: dict[str, dict] = {}  # «MMDD_HHMM» → запись
        if path.exists():
            raw = json.loads(path.read_text(encoding="utf-8"))
            self.posts, self.bookings = raw.get("posts", {}), raw.get("bookings", {})

    def save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        data = {"posts": self.posts, "bookings": self.bookings}
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self.path)

    def book(self, day: str, hhmm: str, user: dict) -> dict | None:
        key = f"{day}_{hhmm}"
        if key in self.bookings:
            return None
        bk = {"user": user.get("id"), "name": user.get("first_name", ""), "n": f"{secrets.randbelow(9000) + 1000}"}
        self.bookings[key] = bk
        self.save()
        return bk

    def cancel(self, day: str, hhmm: str, user_id: int) -> dict | None:
        key = f"{day}_{hhmm}"
        bk = self.bookings.get(key)
        if bk is None or bk["user"] != user_id:
            return None
        del self.bookings[key]
        self.save()
        return bk


def keyboard(offer: Offer, store: ChannelStore, bot_username: str, day: str, now: datetime) -> dict:
    buttons = []
    for slot, hhmm in zip(offer.slots, offer.hhmm(), strict=True):
        if f"{day}_{hhmm}" in store.bookings:
            buttons.append({"text": f"{slot} ❌ Занято", "callback_data": "cb"})
        elif closed(day, hhmm, now):
            buttons.append({"text": f"{slot} · прошло", "callback_data": "cp"})
        else:
            url = f"https://t.me/{bot_username}?start=s_{day}_{hhmm}"
            buttons.append({"text": f"{slot} ✅ Свободно", "url": url})
    return {"inline_keyboard": [buttons[i : i + 2] for i in range(0, len(buttons), 2)]}


def kb_hash(kb: dict) -> str:
    return hashlib.sha1(json.dumps(kb, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:12]


class Channel:
    def __init__(self, api, offer: Offer, store: ChannelStore, chat_id: int | str, bot_username: str, now):
        self.api, self.offer, self.store = api, offer, store
        self.chat_id, self.bot_username, self.now = chat_id, bot_username, now
        self.lock = asyncio.Lock()

    # ── канал ──────────────────────────────────────────────────────────
    async def sync(self) -> None:
        """Опубликовать недостающие дни, обновить кнопки, закрыть ушедшие дни."""
        now = self.now()
        days = window(self.offer, now)
        for day in list(self.store.posts):
            if day not in days:
                await self._close(day)
        for key in [k for k in self.store.bookings if k.split("_")[0] not in days]:
            del self.store.bookings[key]
        for day in days:
            await self.refresh(day)
        self.store.save()

    async def refresh(self, day: str) -> None:
        async with self.lock:
            now = self.now()
            kb = keyboard(self.offer, self.store, self.bot_username, day, now)
            h = kb_hash(kb)
            post = self.store.posts.get(day)
            if post is None:
                sent = await self.api(
                    "sendMessage",
                    chat_id=self.chat_id,
                    text=post_text(self.offer, day, now),
                    parse_mode="HTML",
                    reply_markup=kb,
                )
                self.store.posts[day] = {"id": sent["message_id"], "kb": h}
                self.store.save()
                log.info("channel post day=%s message=%s", day, sent["message_id"])
                return
            if post["kb"] == h:
                return
            try:
                await self.api("editMessageReplyMarkup", chat_id=self.chat_id, message_id=post["id"], reply_markup=kb)
            except ApiError as e:
                if "not modified" not in str(e):
                    if "not found" in str(e):  # пост удалили руками — опубликуем заново
                        del self.store.posts[day]
                        self.store.save()
                    raise
            post["kb"] = h
            self.store.save()

    async def _close(self, day: str) -> None:
        post = self.store.posts.pop(day)
        try:
            await self.api(
                "editMessageReplyMarkup",
                chat_id=self.chat_id,
                message_id=post["id"],
                reply_markup={"inline_keyboard": []},
            )
        except ApiError:
            log.warning("could not close post day=%s", day)

    async def run(self, every: float = 60) -> None:
        while True:
            try:
                await self.sync()
            except Exception:
                log.exception("channel sync failed")
            await asyncio.sleep(every)

    # ── личка ──────────────────────────────────────────────────────────
    def slot_title(self, day: str, hhmm: str) -> str:
        return f"{human_day(day, self.now())} в {hhmm[:2]}:{hhmm[2:]}"

    async def on_start(self, chat_id: int, user: dict, payload: str) -> bool:
        """/start s_MMDD_HHMM из кнопки канала. False — это не наша ссылка."""
        m = PAYLOAD.match(payload)
        if not m:
            return False
        day, hhmm = m.groups()
        now = self.now()
        if day not in window(self.offer, now) or hhmm not in self.offer.hhmm() or closed(day, hhmm, now):
            await self.api(
                "sendMessage", chat_id=chat_id, text="На это время уже не записаться. Свободные окна — в канале."
            )
            return True
        bk = self.store.bookings.get(f"{day}_{hhmm}")
        if bk is not None and bk["user"] == user.get("id"):
            await self._booked_card(chat_id, day, hhmm, bk)
            return True
        if bk is not None:
            await self.api("sendMessage", chat_id=chat_id, text="Это время уже заняли. Свободные окна — в канале.")
            return True
        await self.api(
            "sendMessage",
            chat_id=chat_id,
            text=f"<b>Запись на {self.slot_title(day, hhmm)}</b>\n{self.offer.title}\n\n{rules(self.offer)}",
            parse_mode="HTML",
            reply_markup={
                "inline_keyboard": [
                    [{"text": "Подтвердить запись", "callback_data": f"cc:{day}:{hhmm}"}],
                    [{"text": "Не нужно", "callback_data": "cn"}],
                ]
            },
        )
        return True

    async def _booked_card(self, chat_id: int, day: str, hhmm: str, bk: dict, message_id: int | None = None) -> None:
        text = (
            f"✅ Вы записаны на {self.slot_title(day, hhmm)}, запись №{bk['n']}.\n\n"
            f"{rules(self.offer)}\n\n"
            "Это демо: предоплата и штраф не списываются."
        )
        kb = {"inline_keyboard": [[{"text": "Отменить запись", "callback_data": f"cx:{day}:{hhmm}"}]]}
        if message_id is None:
            await self.api("sendMessage", chat_id=chat_id, text=text, reply_markup=kb)
        else:
            await self.api("editMessageText", chat_id=chat_id, message_id=message_id, text=text, reply_markup=kb)

    async def on_callback(self, cb: dict) -> dict | None:
        """Кнопки канала и карточки в личке. None — колбэк не наш.

        Возвращает, что сказать в answerCallbackQuery, и (для журнала) что случилось.
        """
        data = cb.get("data") or ""
        if data == "cb":
            return {"text": "Это время уже занято"}
        if data == "cp":
            return {"text": "Это время уже прошло"}
        msg = cb.get("message") or {}
        chat_id, message_id = msg.get("chat", {}).get("id"), msg.get("message_id")
        if data == "cn":
            await self.api("editMessageText", chat_id=chat_id, message_id=message_id, text="Хорошо, запись не создана.")
            return {}
        action, _, rest = data.partition(":")
        if action not in ("cc", "cx") or not re.fullmatch(r"\d{4}:\d{4}", rest):
            return None
        day, hhmm = rest.split(":")
        user = cb.get("from") or {}
        if action == "cc":
            return await self._confirm(chat_id, message_id, user, day, hhmm)
        return await self._cancel(chat_id, message_id, user, day, hhmm)

    async def _confirm(self, chat_id, message_id, user, day, hhmm) -> dict:
        now = self.now()
        if day not in window(self.offer, now) or hhmm not in self.offer.hhmm() or closed(day, hhmm, now):
            await self.api(
                "editMessageText", chat_id=chat_id, message_id=message_id, text="На это время уже не записаться."
            )
            return {"text": "Время ушло"}
        bk = self.store.book(day, hhmm, user)
        if bk is None:
            mine = self.store.bookings[f"{day}_{hhmm}"]
            if mine["user"] == user.get("id"):
                return {"text": "Вы уже записаны"}
            await self.api(
                "editMessageText",
                chat_id=chat_id,
                message_id=message_id,
                text="Это время только что заняли. Свободные окна — в канале.",
            )
            return {"text": "Только что заняли", "show_alert": True}
        await self._booked_card(chat_id, day, hhmm, bk, message_id)
        await self._refresh_quiet(day)
        log.info("channel booking day=%s time=%s n=%s", day, hhmm, bk["n"])
        return {"text": "Записали"}

    async def _cancel(self, chat_id, message_id, user, day, hhmm) -> dict:
        start = slot_start(day, hhmm, self.now())
        bk = self.store.cancel(day, hhmm, user.get("id"))
        if bk is None:
            return {"text": "Записи нет"}
        late = start is not None and start - self.now() < timedelta(hours=self.offer.cancel_hours)
        fee = (
            f"\nОтмена позже чем за {self.offer.cancel_hours} ч — по правилам штраф {rub(self.offer.cancel_fee)}"
            " (в демо не списывается)."
            if late
            else ""
        )
        await self.api(
            "editMessageText",
            chat_id=chat_id,
            message_id=message_id,
            text=f"Запись №{bk['n']} на {self.slot_title(day, hhmm)} отменена, время снова свободно.{fee}",
        )
        await self._refresh_quiet(day)
        log.info("channel cancel day=%s time=%s n=%s late=%s", day, hhmm, bk["n"], late)
        return {"text": "Отменено"}

    async def _refresh_quiet(self, day: str) -> None:
        try:
            await self.refresh(day)
        except ApiError:
            log.exception("channel refresh failed day=%s", day)
