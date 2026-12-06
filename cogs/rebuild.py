"""Пересоздание веток-панелей начисто — чтобы в них не висели неудаляемые «добавляет/удаляет … к ветке».

Кнопка — в меню «Панели Консулата» («🔄 Пересоздать ветки»), только для Принцепса и администраторов.
Пересоздаются: панели Консулата, Сената, калькулятора урона, кланов, Префектуры, Арена Колизея и Регистратум.
Не трогаются (в них живые данные): ветки складов, заказов, Принципия с анкетами.
Каждая новая ветка получает панель и пинг своих ролей — люди сразу видят её у себя слева.
"""
import logging

import discord

from cogs.util import get_thread, is_admin, has_any

log = logging.getLogger("rebuild")


def can_rebuild(member) -> bool:
    import config
    return is_admin(member) or has_any(member, {config.PRINCEPS_ROLE_ID} - {0, None})


async def _drop(thread) -> None:
    if thread is not None:
        try:
            await thread.delete()
        except discord.HTTPException as e:
            log.warning("Старая ветка %s не удалена: %s", getattr(thread, "name", thread), e)


async def rebuild_panel(client: discord.Client, key: str) -> str:
    from cogs import panels
    old = await get_thread(client, panels._get(key).get("thread"))
    panels._put(key, {})
    data = panels._seen()
    data.pop(key, None)
    try:
        panels.SEEN_FILE.write_text(__import__("json").dumps(data), encoding="utf-8")
    except OSError:
        pass
    await _drop(old)
    thread = await panels.ensure(client, key)
    if key == "clans" and thread is not None:
        from cogs.clans import repost_cards
        await repost_cards(client)
    return f"{'✅' if thread else '⚠️'} {panels._spec(key, client)['name']}"


async def rebuild_prefecture(client: discord.Client) -> str:
    from cogs import prefecture as P
    old = await P.panel_thread(client)
    for k in ("panel_thread", "panel_msg", "panel_ping", "panel_pinged"):
        P.db.conn.execute("DELETE FROM meta WHERE key = ?", (k,))
    P.db.conn.commit()
    await _drop(old)
    channel = client.get_channel(P.prefecture_channel_id() or 0)
    if channel is None:
        return "⚠️ Префектура — канал не найден"
    thread = await P.ensure_panel_thread(client, channel)
    await P.update_orders_list(client)
    return f"{'✅' if thread else '⚠️'} Панель Префектуры"


async def rebuild_arena(client: discord.Client) -> str:
    from cogs import colosseum as C
    old = await get_thread(client, C.db.meta("arena_thread"))
    for k in ("arena_thread", "arena_panel", "arena_top", "arena_pinged", "arena_ping", "arena_ping_v2"):
        C.db.x("DELETE FROM meta WHERE key = ?", (k,))
    await _drop(old)
    thread = await C.arena_thread(client)
    return f"{'✅' if thread else '⚠️'} Арена Колизея"


async def rebuild_registratum(client: discord.Client) -> str:
    from cogs import registration as R
    data = R._threads()
    old = await get_thread(client, data.get("registratum"))
    for k in ("registratum", "top_v1", "top_v2", "reg_ping", "arrivals", "reg_pinged"):
        data.pop(k, None)
    R._save_threads(data)
    await _drop(old)
    thread = await R.registratum(client)
    try:  # в напоминании Форума — ссылка на новую ветку
        from cogs import forum
        state = forum._load()
        state["v"] = 0
        forum._save(state)
        await forum.post_reminder(client)
    except Exception as e:
        log.warning("Напоминание Форума: %s", e)
    return f"{'✅' if isinstance(thread, discord.Thread) else '⚠️'} Регистратум"


async def rebuild_all(client: discord.Client) -> list[str]:
    """Консулат — последним: из его панели нажимают кнопку."""
    done = []
    steps = [lambda: rebuild_panel(client, "senate"), lambda: rebuild_panel(client, "damage"),
             lambda: rebuild_panel(client, "clans"), lambda: rebuild_prefecture(client),
             lambda: rebuild_arena(client), lambda: rebuild_registratum(client),
             lambda: rebuild_panel(client, "consulate")]
    for step in steps:
        try:
            done.append(await step())
        except Exception as e:
            log.exception("Пересоздание веток")
            done.append(f"⚠️ ошибка: {e}"[:200])
    return done


class RebuildModal(discord.ui.Modal, title="🔄 Пересоздать ветки начисто"):
    confirm = discord.ui.TextInput(label="Для подтверждения напишите: ПЕРЕСОЗДАТЬ", max_length=12)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not can_rebuild(interaction.user):
            await interaction.response.send_message("⛔ Только Принцепс и администраторы.", ephemeral=True)
            return
        if self.confirm.value.strip().upper() != "ПЕРЕСОЗДАТЬ":
            await interaction.response.send_message("Отменено: подтверждение не совпало.", ephemeral=True)
            return
        await interaction.response.send_message("⏳ Пересоздаю ветки… Итог придёт в личные сообщения.", ephemeral=True)
        done = await rebuild_all(interaction.client)
        text = "🔄 **Ветки пересозданы**\n" + "\n".join(done) + \
               "\n\nНе тронуты (живые данные): склады, заказы, Принципия."
        try:
            await interaction.user.send(text)
        except discord.HTTPException:
            pass
        try:
            from cogs.consulate import archive
            await archive(interaction.client, f"🔄 {interaction.user.mention} пересоздал ветки панелей.")
        except Exception:
            pass
