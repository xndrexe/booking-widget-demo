"""Макет поста канала-витрины до и после записи — для README и витрины.

Текст и кнопки берутся из той же логики бота (widget_bot.channel): post_text и
keyboard. Это отрисовка в браузере, не снимок настоящего Telegram.

/home/deploy/pw-venv/bin/python tools/shoot_channel.py [папка_снимков]
"""

from __future__ import annotations

import html as H
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from widget_bot.channel import ChannelStore, Offer, keyboard, post_text  # noqa: E402

NOW = datetime(2026, 12, 4, 7, 0, tzinfo=UTC)  # пт 04.12, 10:00 по Москве
DAY = "1205"

CSS = """
body{margin:0;background:#d9e3ea;font:15px/1.4 -apple-system,'Segoe UI',Roboto,sans-serif;color:#000}
.sheet{box-sizing:border-box;width:100%;max-width:452px;padding:16px}
.head{background:#fff;border-radius:10px;padding:10px 14px;margin-bottom:12px}
.head b{display:block}.head span{color:#707579;font-size:13px}
.post{background:#fff;border-radius:12px 12px 12px 4px;padding:10px 14px;white-space:pre-wrap}
.kb{display:grid;grid-template-columns:1fr 1fr;gap:4px;margin-top:4px}
.kb div{box-sizing:border-box;min-height:44px;background:#506578;color:#fff;border-radius:8px;
display:grid;place-content:center;text-align:center;padding:6px 4px;font-weight:500}
.kb div.url{display:flex;align-items:center;justify-content:center;gap:3px}
.kb div.url::after{content:' ↗';font-size:11px;opacity:.8}
.note{color:#435361;font-size:12px;margin-top:10px;text-align:center}
"""


def page(offer: Offer, store: ChannelStore, label: str) -> str:
    text = post_text(offer, DAY, NOW).replace("<b>", "\x00").replace("</b>", "\x01")
    text = H.escape(text).replace("\x00", "<b>").replace("\x01", "</b>")
    kb = keyboard(offer, store, "booking_demo_xndrexe_bot", DAY, NOW)
    buttons = "".join(
        f'<div class="{"url" if "url" in b else ""}">{H.escape(b["text"])}</div>'
        for row in kb["inline_keyboard"]
        for b in row
    )
    return (
        '<!doctype html><html lang="ru"><meta charset=utf-8>'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<style>{CSS}</style><div class=sheet>"
        "<div class=head><b>Запись — демо</b><span>канал · пост публикует бот</span></div>"
        f"<div class=post>{text}</div><div class=kb>{buttons}</div>"
        f"<div class=note>{H.escape(label)} · в живом Telegram не проверено</div></div>"
    )


def main() -> int:
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "docs"
    out.mkdir(parents=True, exist_ok=True)
    offer = Offer.load(ROOT / "data" / "channel.json")
    with tempfile.TemporaryDirectory() as tmp, sync_playwright() as pw:
        store = ChannelStore(Path(tmp) / "ch.json")
        browser = pw.chromium.launch()
        p = browser.new_page(viewport={"width": 390, "height": 844}, device_scale_factor=2)
        for name, label in (("channel-before", "до записи"), ("channel-after", "после записи на 11:00")):
            if name == "channel-after":
                store.book(DAY, "1100", {"id": 42, "first_name": "Ира"})
            src = Path(tmp) / f"{name}.html"
            src.write_text(page(offer, store, label), encoding="utf-8")
            p.goto(src.as_uri())
            p.locator(".sheet").screenshot(path=str(out / f"{name}.png"))
            print(out / f"{name}.png")
        browser.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
