"""Режим «канал-витрина» на подменном Bot API."""

from datetime import UTC, datetime
from pathlib import Path

import pytest

from widget_bot.api import ApiError
from widget_bot.bot import Bot
from widget_bot.catalog import Catalog
from widget_bot.channel import Channel, ChannelStore, Offer, keyboard, post_text, window
from widget_bot.store import Store

ROOT = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 12, 4, 7, 0, tzinfo=UTC)  # пт 04.12, 10:00 по Москве
IRA = {"id": 42, "first_name": "Ира"}
OLEG = {"id": 43, "first_name": "Олег"}
CH = -100500


class FakeApi:
    def __init__(self):
        self.calls = []
        self.next_id = 100
        self.fail: dict[str, str] = {}

    async def __call__(self, method, **params):
        self.calls.append((method, params))
        if method in self.fail:
            raise ApiError(self.fail.pop(method))
        if method.startswith("send"):
            self.next_id += 1
            return {"message_id": self.next_id}
        return True

    def names(self):
        return [c[0] for c in self.calls]

    def last(self, method):
        return [p for m, p in self.calls if m == method][-1]


@pytest.fixture
def offer():
    return Offer.load(ROOT / "data" / "channel.json")


@pytest.fixture
def clock():
    return {"now": NOW}


@pytest.fixture
def setup(tmp_path, offer, clock):
    api = FakeApi()
    ch = Channel(api, offer, ChannelStore(tmp_path / "ch.json"), CH, "demo_bot", lambda: clock["now"])
    bot = Bot(
        api,
        Catalog.load(ROOT / "data" / "catalog.json"),
        Store(tmp_path / "b.json"),
        now=lambda: clock["now"],
        channel=ch,
    )
    return api, ch, bot


def texts(kb):
    return [b["text"] for row in kb["inline_keyboard"] for b in row]


def start(payload, user=IRA):
    text = f"/start {payload}".strip()
    return {"message": {"chat": {"id": user["id"], "type": "private"}, "from": user, "text": text}}


def press(data, user=IRA, chat=None, message_id=500):
    chat = chat or {"id": user["id"], "type": "private"}
    return {
        "callback_query": {"id": "c1", "from": user, "data": data, "message": {"chat": chat, "message_id": message_id}}
    }


# --- пост и кнопки


def test_post_prints_conditions_from_settings(offer):
    text = post_text(offer, "1205", NOW)
    assert "Свободные окна на 05.12, сб" in text
    assert "3 000 ₽" in text and "Предоплата 500 ₽" in text and "за 24 ч — 500 ₽" in text


def test_keyboard_free_busy_past(tmp_path, offer):
    store = ChannelStore(tmp_path / "ch.json")
    store.book("1204", "1300", IRA)
    kb = keyboard(offer, store, "demo_bot", "1204", NOW)  # сейчас 10:00 МСК
    t = texts(kb)
    assert t[:3] == ["08:00 · прошло", "09:30 · прошло", "11:00 ✅ Свободно"]
    assert "13:00 ❌ Занято" in t
    free = kb["inline_keyboard"][1][0]
    assert free["url"] == "https://t.me/demo_bot?start=s_1204_1100"
    assert all(len(row) <= 2 for row in kb["inline_keyboard"])


def test_deep_link_payload_is_valid_for_telegram(offer):
    # start-параметр: до 64 символов A-Z a-z 0-9 _ -
    import re

    for day in window(offer, NOW):
        for h in offer.hhmm():
            assert re.fullmatch(r"[A-Za-z0-9_-]{1,64}", f"s_{day}_{h}")


async def test_sync_posts_each_day_once(setup, offer):
    api, ch, _ = setup
    await ch.sync()
    assert api.names() == ["sendMessage"] * offer.days_ahead
    assert "04.12, пт" in api.calls[0][1]["text"]
    await ch.sync()  # ничего не поменялось — тишина
    assert len(api.calls) == offer.days_ahead


async def test_sync_closes_past_day_and_posts_new(setup, clock, offer):
    api, ch, _ = setup
    await ch.sync()
    ch.store.book("1204", "1900", IRA)
    first = ch.store.posts["1204"]["id"]
    clock["now"] = datetime(2026, 12, 5, 7, 0, tzinfo=UTC)
    api.calls.clear()
    await ch.sync()
    closed = [p for m, p in api.calls if m == "editMessageReplyMarkup" and p["message_id"] == first]
    assert closed and closed[0]["reply_markup"] == {"inline_keyboard": []}
    assert "1204" not in ch.store.posts and "1204_1900" not in ch.store.bookings
    assert [m for m, _ in api.calls].count("sendMessage") == 1  # новый пятый день


# --- запись из канала в личке


async def test_full_flow_book_then_cancel(setup):
    api, ch, bot = setup
    await ch.sync()
    post = ch.store.posts["1204"]["id"]
    api.calls.clear()

    await bot.on_update(start("s_1204_1900"))
    card = api.last("sendMessage")
    assert "Запись на 04.12, пт в 19:00" in card["text"] and "Предоплата 500 ₽" in card["text"]
    assert card["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == "cc:1204:1900"
    assert "1204_1900" not in ch.store.bookings  # до подтверждения не держим

    await bot.on_update(press("cc:1204:1900"))
    assert ch.store.bookings["1204_1900"]["user"] == 42
    edit = api.last("editMessageReplyMarkup")
    assert edit["chat_id"] == CH and edit["message_id"] == post
    assert "19:00 ❌ Занято" in texts(edit["reply_markup"])
    assert api.last("answerCallbackQuery")["text"] == "Записали"
    assert "Вы записаны" in api.last("editMessageText")["text"]

    await bot.on_update(press("cx:1204:1900"))
    assert "1204_1900" not in ch.store.bookings
    assert "19:00 ✅ Свободно" in texts(api.last("editMessageReplyMarkup")["reply_markup"])
    assert "штраф" in api.last("editMessageText")["text"]  # до занятия меньше суток


async def test_early_cancel_has_no_fee(setup):
    api, ch, bot = setup
    await bot.on_update(press("cc:1208:1100"))
    await bot.on_update(press("cx:1208:1100"))
    assert "отменена" in api.last("editMessageText")["text"]
    assert "штраф" not in api.last("editMessageText")["text"]


async def test_second_user_cannot_take_or_cancel(setup):
    api, ch, bot = setup
    await bot.on_update(press("cc:1205:1100"))
    await bot.on_update(start("s_1205_1100", OLEG))
    assert "уже заняли" in api.last("sendMessage")["text"]
    await bot.on_update(press("cc:1205:1100", OLEG))
    assert api.last("answerCallbackQuery")["text"] == "Только что заняли"
    await bot.on_update(press("cx:1205:1100", OLEG))
    assert api.last("answerCallbackQuery")["text"] == "Записи нет"
    assert ch.store.bookings["1205_1100"]["user"] == 42


async def test_bad_or_late_links(setup):
    api, ch, bot = setup
    for payload in ("s_1204_0800", "s_1231_1100", "s_1205_1015"):  # прошло, вне окна, нет слота
        await bot.on_update(start(payload))
        assert "не записаться" in api.last("sendMessage")["text"]
    assert not ch.store.bookings


async def test_channel_busy_button_answers(setup):
    api, _, bot = setup
    await bot.on_update(press("cb", chat={"id": CH, "type": "channel"}))
    assert api.last("answerCallbackQuery")["text"] == "Это время уже занято"


async def test_deleted_post_is_reposted(setup):
    api, ch, _ = setup
    await ch.sync()
    ch.store.book("1205", "1100", IRA)
    api.fail["editMessageReplyMarkup"] = "Bad Request: message to edit not found"
    with pytest.raises(ApiError):
        await ch.refresh("1205")
    assert "1205" not in ch.store.posts
    await ch.refresh("1205")
    assert api.last("sendMessage")["chat_id"] == CH and "1205" in ch.store.posts


async def test_state_survives_restart(setup, tmp_path, offer):
    _, ch, bot = setup
    await bot.on_update(press("cc:1205:1100"))
    again = ChannelStore(tmp_path / "ch.json")
    assert again.bookings["1205_1100"]["user"] == 42


# --- прежний сценарий в личке не тронут


async def test_plain_start_still_sends_widget(setup):
    api, _, bot = setup
    await bot.on_update(start(""))
    assert api.names() == ["sendWidget"]


async def test_unknown_payload_falls_back_to_widget(setup):
    api, _, bot = setup
    await bot.on_update(start("promo"))
    assert api.names() == ["sendWidget"]
