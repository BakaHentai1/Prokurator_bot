"""Прокуратор — секретарь Легиона. Точка запуска."""
import logging
import sys

import discord
from discord.ext import commands

import config

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("prokurator")

EXTENSIONS = ["cogs.janitor", "cogs.forms", "cogs.registration", "cogs.warehouses", "cogs.consulate", "cogs.operations", "cogs.warmap", "cogs.edicts", "cogs.elections", "cogs.role_log", "cogs.profiles", "cogs.senate", "cogs.tasks", "cogs.prefecture", "cogs.industry", "cogs.calc", "cogs.damage", "cogs.compact", "cogs.clans", "cogs.panels", "cogs.plans", "cogs.legion", "cogs.colosseum", "cogs.certamen", "cogs.snow", "cogs.forum", "cogs.roles_setup", "cogs.reports", "cogs.purge", "cogs.backup", "cogs.control", "cogs.help", "cogs.holiday"]
# Готовы, но ждут «да» Павла (2026-12-31): "cogs.guard", "cogs.voice", "cogs.tiger" — вместе с colosseum.TIGER_ON


class Prokurator(commands.Bot):
    def __init__(self, content: bool = True) -> None:
        intents = discord.Intents.default()
        intents.members = True  # нужно, чтобы бот видел, кто зашёл на сервер
        intents.message_content = content  # скриншоты складов через Ctrl+V в чат
        super().__init__(command_prefix="!", intents=intents)

    async def setup_hook(self) -> None:
        for ext in EXTENSIONS:
            await self.load_extension(ext)
            log.info("Модуль загружен: %s", ext)

        self.tree.on_error = self.on_app_command_error

        guild = discord.Object(id=config.GUILD_ID)
        self.tree.copy_global_to(guild=guild)
        synced = await self.tree.sync(guild=guild)
        log.info("Слэш-команд зарегистрировано: %d", len(synced))

    async def on_app_command_error(
        self, interaction: discord.Interaction, error: discord.app_commands.AppCommandError
    ) -> None:
        log.exception("Ошибка в команде /%s", interaction.command.name if interaction.command else "?", exc_info=error)
        text = f"⚠️ Ошибка: {error.__class__.__name__}: {getattr(error, 'original', error)}"
        try:
            if interaction.response.is_done():
                await interaction.followup.send(text, ephemeral=True)
            else:
                await interaction.response.send_message(text, ephemeral=True)
        except discord.HTTPException:
            pass

    async def on_ready(self) -> None:
        log.info("Прокуратор на посту как %s (id %s)", self.user, self.user.id)


def single_instance():
    """Второй Прокуратор не запускается (иначе двойные сообщения и кнопки). Код выхода 3."""
    try:
        import fcntl
    except ImportError:   # Windows
        return None
    lock = open(config.DATA_DIR / "bot.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("⛔ Прокуратор уже запущен. Второй не запускаю.")
        sys.exit(3)
    return lock


def main() -> None:
    config.check()
    config.DATA_DIR.mkdir(exist_ok=True)
    _lock = single_instance()   # держим открытым, пока бот работает
    try:
        Prokurator().run(config.TOKEN, log_handler=None)
    except discord.PrivilegedIntentsRequired:
        log.warning("В Discord Developer Portal выключен «Message Content Intent» — скриншоты через Ctrl+V "
                    "в чат недоступны, остаётся загрузка файлом. Запускаюсь без него.")
        Prokurator(content=False).run(config.TOKEN, log_handler=None)


if __name__ == "__main__":
    main()
