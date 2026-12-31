"""Проверка cogs/forms.py в отдельном процессе: модуль подменяет методы discord.py. Запускает tests/smoke.py."""
import asyncio
import logging
import sys
import types
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, sys.argv[1])
import os  # noqa: E402
os.environ.setdefault("DISCORD_TOKEN", "x")
os.environ.setdefault("GUILD_ID", "1")
import config  # noqa: E402
config.DATA_DIR = Path(sys.argv[2])
logging.disable(logging.CRITICAL)
import discord  # noqa: E402
from cogs import forms, janitor  # noqa: E402
janitor.EPH_QUEUE = config.DATA_DIR / "eph.json"
done = []


class Sample(discord.ui.Modal, title="Проба"):
    def __init__(self, oid):
        super().__init__()
        self.oid = oid
        self.text = discord.ui.TextInput(label="Что нужно")
        self.add_item(self.text)

    async def on_submit(self, interaction):
        if self.text.value == "сбой":
            raise RuntimeError("нет сети")
        done.append((self.oid, self.text.value))
        await interaction.response.send_message("готово", ephemeral=True)


forms.find_form = lambda key: Sample if key.endswith("Sample") else None


class Response:
    acked = False

    async def defer(self, **k):
        self.acked = True


def interaction(modal, text, comp):
    sent = []

    async def send(**k):
        sent.append(k)
        return types.SimpleNamespace(id=77)
    i = types.SimpleNamespace(
        extras={}, message=None, guild=None, _state=None, guild_id=None, user=types.SimpleNamespace(id=5), token="t" * 20, application_id=1,
        created_at=datetime.now(timezone.utc), client=types.SimpleNamespace(is_ready=lambda: True), sent=sent,
        data={"custom_id": modal.custom_id, "components": comp(text)},
        followup=types.SimpleNamespace(send=send), response=None)
    i.response = Response()
    return i


def wire(i):
    """Ответы формы идут через настоящие подменённые методы."""
    raw = i.response

    class R:
        async def defer(self, **k):
            if "form" not in i.extras:
                await raw.defer(**k)

        async def send_message(self, content=None, **k):
            await forms.reply(i, content, **k)
    i.response = R()
    return i


async def main():
    modal = Sample(42)
    forms.save(modal)
    cid = modal.text.custom_id
    comp = lambda t: [{"type": 1, "components": [{"type": 4, "custom_id": cid, "value": t}]}]  # noqa: E731
    # 1. ошибка: текст и кнопка вернулись
    i = wire(interaction(modal, "сбой", comp))
    assert await forms.check(modal, i)
    modal.text._value = "сбой"
    await forms.failed(modal, i, RuntimeError("нет сети"))
    k = i.sent[-1]
    assert "сбой" in k["content"] and k["view"].children[0].item.label == "Открыть форму снова", k
    again = await forms.rebuild(forms.record(modal.custom_id), i)
    forms.fill(again, {"Что нужно": "сбой"})
    assert again.oid == 42 and again.text.default == "сбой"
    # 2. форма открыта до перезапуска: бот её не знает, но выполняет; второй раз — нет
    m2 = Sample(43)
    forms.save(m2)
    cid = m2.text.custom_id
    i = wire(interaction(m2, "танки", comp))
    await forms.orphan(i)
    await asyncio.sleep(0.2)
    assert done == [(43, "танки")] and i.sent[-1]["content"] == "готово", (done, i.sent)
    i = wire(interaction(m2, "танки", comp))
    await forms.orphan(i)
    await asyncio.sleep(0.1)
    assert len(done) == 1 and "уже принята" in i.sent[-1]["content"]
    print("OK")

asyncio.run(main())
