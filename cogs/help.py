"""/помощь — что умеет Прокуратор, с учётом ролей того, кто спрашивает."""
import discord
from discord import app_commands
from discord.ext import commands

import config


def channel(cid: int, fallback: str) -> str:
    return f"<#{cid}>" if cid else fallback


def build_help(member: discord.abc.User) -> discord.Embed:
    from cogs import consulate, operations, registration
    from cogs import warehouses

    admin = consulate.is_admin(member)
    officer = admin or consulate.has_any(member, consulate.officer_roles())
    command_staff = consulate.can_create(member)          # Принцепс, Консулы, Сенат
    reviewer = isinstance(member, discord.Member) and registration.is_reviewer(member)
    wh_on = warehouses.db is not None

    def wh(action: str) -> bool:
        return wh_on and warehouses.has(member, action)

    e = discord.Embed(
        title="🏛️ ПРОКУРАТОР · ПОМОЩЬ",
        description="Секретарь Легиона. Ниже — то, что доступно **вам**.",
        color=discord.Color.dark_red(),
    )

    reg = [
        "Новички подают заявки кнопками в ветке «Регистратум» (в Форуме): "
        "«Вступить в Легион», «Я союзник», «Я варден». Ответ приходит в личные сообщения."
    ]
    if reviewer:
        reg.append("🎖️ Вы рассматриваете заявки в ветке «Принципия» (в Сенате) "
                   "кнопками «Принять» / «Отклонить».")
        reg.append("🧹 По понедельникам туда же приходит список молчащих 30+ дней: «📨 Напомнить» или "
                   "«🪓 Разжаловать» в плебеи. Вручную — `/неактивные`.")
    if admin:
        reg.append("⚙️ `/регистратум` — пересоздать ветку Регистратума с меню.")
    e.add_field(name="📝 Регистратум", value="\n".join(reg), inline=False)

    if wh_on:
        lines = []
        if wh("search"):
            lines.append(f"Панель в {channel(config.SECRETARIUM_CHANNEL_ID, '«Секретариуме»')}: "
                         "«Все склады», «Мои склады». `/склад найти` — поиск по названию, гексу, региону, владельцу.")
        if wh("create"):
            lines.append("➕ `/склад добавить` — зарегистрировать склад (или кнопка на панели).")
        if wh("password"):
            pw = "всех складов, включая офицерские" if wh("officer") else "общих складов"
            lines.append(f"🔑 «⋯ Ещё» → «Пароль склада» на панели — пароль {pw} придёт в личку.")
        lines.append("👤 Владелец склада может менять его данные и пароль; пароль личного склада — только у владельца.")
        lines.append("♻️ После обновления склада в игре жмите «Обновил» — бот напомнит за 12 ч и за 1 ч до удаления.")
        if wh("audit"):
            lines.append("📜 `/склад журнал` — история действий со складом.")
        if wh("perms"):
            lines.append("⚙️ `/склад панель`, `/склад права`, `/склад выдать_право`, `/склад снять_право`, "
                         "`/склад сбросить_права`.")
        e.add_field(name="📦 Секретариум · склады", value="\n".join(lines), inline=False)

    cons = [
        "🗳️ Голосуйте кнопками под голосованием — голос можно менять до конца.",
        "⚔️ Отмечайтесь на операциях: «Приду», «Опоздаю», «Не приду». За 30 минут бот напомнит "
        f"в {channel(config.LEGION_CHAT_CHANNEL_ID, 'чате Легиона')}.",
        "📜 Жмите «Принято» под эдиктами.",
        "🏛️ На выборах: «Выдвинуться» с программой, затем тайный бюллетень кнопкой «Голосовать».",
    ]
    if officer:
        cons.append("👁️ «Кто ознакомился» под эдиктами.")
    if operations.can_create_op(member):
        cons.append("⚔️ `/операция` — объявить операцию; на панели Консулата — также сбор на добычу.")
        cons.append("🗳️ `/голосование` — тайное или открытое, итоги публикуются сами.")
        cons.append("📜 `/эдикт`, `/эдикт_изменить`, `/эдикт_отменить` — эдикты, можно по расписанию.")
        cons.append("🏛️ `/выборы` — выдвижение, тайное голосование, итоги; роль выдаётся после утверждения Принцепсом.")
    if admin:
        cons.append("⚙️ `/консулат` — опубликовать и закрепить панель Консулата.")
    money = ["👛 `/кошелёк` — твои денарии; `/перевести` — отдать легионеру. Жалование — раз в неделю по званию.",
             "💰 Ставки на бои — кнопками на карточке в Арене Колизея (до 2-го раунда); турниры бывают со взносом и призом."]
    if command_staff:
        money.append("⚙️ `/казна` — выдать, снять, жалование, ставка_жалования, выплатить, журнал.")
    from cogs import treasury
    if treasury.db is not None:  # казна пока выключена
        e.add_field(name="🪙 Казна", value="\n".join(money), inline=False)
    e.add_field(name="🏛️ Консулат", value="\n".join(cons), inline=False)

    e.add_field(
        name="🦅 Панель Легиона",
        value="📢 Актуальное · 🎯 Получить задание · профиль, специализация, путь легионера, "
              "связь с командованием, предложения, брейквар — в меню панели.",
        inline=False,
    )
    e.add_field(
        name="🏟️ Колизей",
        value="Панель — в ветке «🏟️ Арена Колизея»: ⚔️ дуэль (или `/дуэль @легионер`) — класс гладиатора, "
              "ярость и 💥 добивание, почти вровень — суд толпы, 🔁 реванш — кнопкой в ветке боя, итоги — таблицей в Арене; вызывать можно и союзников; "
              "победил льва — роль «Гладиатор»; 🦁 лев — тренировка; 📜 последние бои и игры; турниры — быстрые и долгие (Сенат, Принцепс); "
              "🏛️ Своя игра — соло (без рейтинга) или с теми, кого позовёшь: 10 вопросов о Риме в отдельной ветке, 4 варианта кнопками, 10 с на выбор (первый верный +3, "
              "остальные +1). Рейтинги бойцов и знатоков — меню «Колизей…» → «Рейтинги». Сам канал — для мемов и видео."
              + ("\n⚙️ `/своя_игра` — старт, стоп, история, статистика, баллы, вопросы, "
                 "вопрос_добавить / изменить / удалить." if command_staff else ""),
        inline=False,
    )
    prof = [
        "`/профиль` — ваш профиль (кнопка «Изменить профиль»), `/профиль @человек` — чужой. "
        "Или долгое нажатие на человека → Приложения → «Профиль».",
        "🤝 `/спасибо @человек за что` — благодарность (раз в сутки).",
        "🏖️ `/брейквар до:30.11` — уйти в брейквар, `/вернулся` — вернуться.",
    ]
    if operations.can_create_op(member):
        prof.append("🏅 `/наградить`, `/награда_снять` — награды. 📋 Кнопка «Явка» на операции — кто пришёл.")
    if officer:
        prof.append("🏖️ `/брейквары` — кто сейчас в брейкваре. 🎯 `/задание` — выложить открытое задание.")
    e.add_field(name="🪪 Профиль", value="\n".join(prof), inline=False)

    try:
        from cogs import prefecture
        if prefecture.is_worker(member):
            e.add_field(
                name="🏭 Префектура",
                value="Заказ — «➕ Добавить заказ» в ветке «Панель Префектуры» (Фабрумы и выше): цель, что нужно, "
                      "склад, приоритет. В ветке заказа: 🛠️ Приступить · 📝 Отчитаться (отказаться / частично / "
                      "выполнен) · 🔒 Закрыть заказ (заказчик, Консулы и выше). Там же 🧮 Калькулятор.",
                inline=False,
            )
    except Exception:
        pass

    if officer:
        e.add_field(
            name="🏛️ Сенат (офицеры)",
            value=f"Панель в {channel(config.SENATE_CHANNEL_ID, '«Сенате»')}: 📂 личное дело, ⛔ чёрный список, "
                  "⚠️ выговоры, 🎖️ представления к повышению, 👥 кадры, 📊 доклад за неделю.\n`/дело @человек` или долгое нажатие → Приложения → "
                  "«Личное дело». `/представление` — представить одного или нескольких к званию.\n"
                  "📌 `/поручение` — выдать (Принцепс, Консулы, Сенаторы), `/мои_поручения` — свои.",
            inline=False,
        )

    if admin:
        e.add_field(
            name="⚙️ Служебное",
            value=f"💾 `/бэкап` — резервная копия в {channel(config.AUDIT_CHANNEL_ID, '«Инвентариум»')} "
                  "(делается и сама раз в сутки).\n"
                  f"📜 Журнал складов — {channel(config.AUDIT_CHANNEL_ID, '«Инвентариум»')}, "
                  f"журнал Консулата — {channel(config.ARCHIVE_CHANNEL_ID, '«Архивариум»')}.",
            inline=False,
        )

    e.set_footer(text="Показаны возможности для ваших ролей · Senatus Populusque Legionis")
    return e


class Help(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @app_commands.command(name="помощь", description="Что умеет Прокуратор")
    @app_commands.guild_only()
    async def help(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_message(embed=build_help(interaction.user), ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Help(bot))
