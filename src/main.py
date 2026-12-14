import discord
from discord.ext import commands
from dotenv import load_dotenv
import logging
import os
import threading
from server import run_dummy_server
from tictactoe import tic_tac_toe, init_tictactoe
from gif import gif, init_gifs, fetch_gifs, daily_gif
from remind import remind, init_remind
from message_handler import handle_message
from youtube_live import init_youtube_live, check_livestreams

load_dotenv()

# Send every module's log to stderr through discord.py's formatter, not only discord.py's own
discord.utils.setup_logging(root=True)
log = logging.getLogger("main")

bot = commands.Bot(command_prefix='!', intents=discord.Intents.all())

bot.add_command(tic_tac_toe)
bot.add_command(gif)
bot.add_command(remind)

init_tictactoe(bot)
init_gifs(bot, int(os.getenv("GIF_CHANNEL_ID")), int(os.getenv("BOT_CHANNEL_ID")))
init_remind(bot)

general_channel_id = os.getenv("GENERAL_CHANNEL_ID")
youtube_channels = os.getenv("YOUTUBE_CHANNELS")
livestream_alerts = bool(general_channel_id and youtube_channels)
if livestream_alerts:
    init_youtube_live(bot, int(general_channel_id), youtube_channels)
else:
    missing = [name for name, value in (("GENERAL_CHANNEL_ID", general_channel_id),
                                        ("YOUTUBE_CHANNELS", youtube_channels)) if not value]
    log.warning(f"Livestream alerts are off because {' and '.join(missing)} "
                f"{'is' if len(missing) == 1 else 'are'} not set")

@bot.event
async def on_ready():
    print("Bot is ready.")
    # on_ready fires again after a reconnect, and starting a running task raises
    if livestream_alerts and not check_livestreams.is_running():
        check_livestreams.start()
    if not fetch_gifs.is_running():
        fetch_gifs.start()
    if not daily_gif.is_running():
        daily_gif.start()

@bot.event
async def on_message(message):
    await handle_message(bot, message)

t1 = threading.Thread(target=run_dummy_server)
t1.start()

bot.run(os.getenv('BOT_TOKEN'), log_handler=None)
