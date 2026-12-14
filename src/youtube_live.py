from discord.ext import tasks
from urllib.parse import urlparse
import aiohttp
import logging
import re

log = logging.getLogger(__name__)

GENERAL_CHANNEL_ID = None
YOUTUBE_CHANNELS = []
bot = None

# Video ids already announced, so each stream is posted only once
announced_video_ids = set()

# Last reported status per YouTube channel, so a problem is logged when it starts, not on every check
last_status = {}

# How often each YouTube channel's /live page is checked
CHECK_INTERVAL_MINUTES = 30

# How many recent messages to search for an existing link after a restart
HISTORY_LOOKBACK = 100

# SOCS cookie skips the EU cookie consent page that would otherwise replace the live page
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
    "Cookie": "SOCS=CAI",
}

CANONICAL_WATCH_PATTERN = re.compile(
    r'<link rel="canonical" href="https://www\.youtube\.com/watch\?v=([\w-]{11})"')
CANONICAL_ANY_PATTERN = re.compile(r'<link rel="canonical" href="([^"]+)"')
# isLiveNow is in the player response, which YouTube leaves out when it asks the server to prove it isn't a bot.
# isLive is also in the page data (the "watching now" counter), which is still there in that case.
LIVE_NOW_PATTERN = re.compile(r'"isLiveNow":\s*true')
IS_LIVE_PATTERN = re.compile(r'"isLive":\s*true')
UPCOMING_PATTERN = re.compile(r'"isUpcoming":\s*true')
BOT_CHECK_PATTERN = re.compile(r'"status":\s*"LOGIN_REQUIRED"|confirm you(?:\'|\\u0027|&#39;)re not a bot')
CHANNEL_ID_PATTERN = re.compile(r'UC[\w-]{22}')


def init_youtube_live(bot_instance, general_channel_id, youtube_channels):
    global GENERAL_CHANNEL_ID
    global YOUTUBE_CHANNELS
    global bot
    GENERAL_CHANNEL_ID = general_channel_id
    YOUTUBE_CHANNELS = parse_channels(youtube_channels)
    bot = bot_instance


def parse_channels(value):
    """
    Accepts a comma separated list of channels in any of these forms:
    @handle, UCxxxxxxxxxxxxxxxxxxxxxx (channel id) or a full channel URL
    """
    if not value:
        return []
    return [c.strip() for c in value.split(',') if c.strip()]


def live_url(channel):
    if channel.startswith('http://') or channel.startswith('https://'):
        return channel.rstrip('/') + '/live'
    if channel.startswith('@'):
        return f'https://www.youtube.com/{channel}/live'
    if CHANNEL_ID_PATTERN.fullmatch(channel):
        return f'https://www.youtube.com/channel/{channel}/live'
    return f'https://www.youtube.com/@{channel}/live'


def parse_live_page(html):
    """
    Returns (status, video_id, detail) for a channel's /live page.

    While the channel is live, the page's canonical link points at the stream.
    A scheduled (upcoming) stream also gets a watch link, so the page must say it is live as well.
    """
    match = CANONICAL_WATCH_PATTERN.search(html)
    if not match:
        canonical = CANONICAL_ANY_PATTERN.search(html)
        if canonical:
            # The channel page itself: nothing is live
            return "offline", None, None
        if BOT_CHECK_PATTERN.search(html):
            return "bot_check", None, "YouTube asked the bot to sign in to prove it isn't a bot"
        return "unrecognized", None, f"no canonical link in the page ({len(html)} bytes)"

    video_id = match.group(1)
    if LIVE_NOW_PATTERN.search(html):
        return "live", video_id, None
    if UPCOMING_PATTERN.search(html):
        return "upcoming", video_id, None
    if IS_LIVE_PATTERN.search(html):
        return "live", video_id, None
    if BOT_CHECK_PATTERN.search(html):
        return "bot_check", video_id, (
            "YouTube asked the bot to sign in to prove it isn't a bot, so it can't tell if the stream is live")
    return "not_live", video_id, None


def parse_live_video_id(html):
    status, video_id, _ = parse_live_page(html)
    return video_id if status == "live" else None


def report(youtube_channel, status, level, message):
    """Logs a channel's status only when it changes, so the log isn't flooded on every check."""
    key = (status, message) if level >= logging.WARNING else status
    if last_status.get(youtube_channel) == key:
        log.debug(message)
        return
    last_status[youtube_channel] = key
    log.log(level, message)


async def fetch_live_video_id(session, youtube_channel):
    url = live_url(youtube_channel)
    try:
        async with session.get(url) as response:
            if response.status != 200:
                report(youtube_channel, "http_error", logging.WARNING,
                       f"YouTube returned HTTP {response.status} for {youtube_channel} ({url}). "
                       f"Check that the channel in YOUTUBE_CHANNELS is right.")
                return None
            final_host = urlparse(str(response.url)).hostname or ""
            if final_host.startswith("consent."):
                report(youtube_channel, "consent", logging.WARNING,
                       f"YouTube redirected {youtube_channel} to its cookie consent page ({response.url}), "
                       f"so the live status can't be read.")
                return None
            html = await response.text()
    except Exception as e:
        report(youtube_channel, "request_failed", logging.WARNING,
               f"Failed to check {youtube_channel} ({url}): {type(e).__name__}: {e}")
        return None

    status, video_id, detail = parse_live_page(html)
    if status == "live":
        report(youtube_channel, status, logging.INFO, f"{youtube_channel} is live: {video_id}")
        return video_id
    if status in ("offline", "not_live"):
        report(youtube_channel, "offline", logging.INFO, f"{youtube_channel} is not live")
    elif status == "upcoming":
        report(youtube_channel, status, logging.INFO, f"{youtube_channel} has an upcoming stream {video_id}")
    else:
        report(youtube_channel, status, logging.WARNING, f"Couldn't read the live status of {youtube_channel}: {detail}")
    return None


async def already_posted(channel, video_id):
    try:
        async for msg in channel.history(limit=HISTORY_LOOKBACK):
            if video_id in msg.content:
                return True
    except Exception:
        # Without history access a restart may repost a stream, which beats never posting it
        log.warning(f"Failed to read the history of #{channel}, so a stream may be posted twice", exc_info=True)
    return False


async def post_livestream(channel, youtube_channel, video_id):
    try:
        # After a restart the stream may already have been posted
        if await already_posted(channel, video_id):
            log.info(f"Livestream {video_id} of {youtube_channel} was already posted in #{channel}")
        else:
            await channel.send(f"https://www.youtube.com/watch?v={video_id}")
            log.info(f"Posted livestream of {youtube_channel} to #{channel}: {video_id}")
        announced_video_ids.add(video_id)
    except Exception:
        log.exception(f"Failed to post livestream {video_id} of {youtube_channel} to #{channel} "
                      f"(does the bot have Send Messages permission there?)")


@tasks.loop(minutes=CHECK_INTERVAL_MINUTES)
async def check_livestreams():
    if not YOUTUBE_CHANNELS:
        log.warning("No YouTube channels to check, YOUTUBE_CHANNELS is empty")
        return

    # Catch everything: an unhandled error would stop this loop for good
    try:
        channel = bot.get_channel(GENERAL_CHANNEL_ID)
        if not channel:
            log.error(f"GENERAL_CHANNEL_ID {GENERAL_CHANNEL_ID} is invalid or the bot doesn't have access to it")
            return

        log.debug(f"Checking {len(YOUTUBE_CHANNELS)} YouTube channels for livestreams")
        timeout = aiohttp.ClientTimeout(total=20)
        async with aiohttp.ClientSession(headers=HEADERS, timeout=timeout) as session:
            for youtube_channel in YOUTUBE_CHANNELS:
                video_id = await fetch_live_video_id(session, youtube_channel)
                if video_id and video_id not in announced_video_ids:
                    await post_livestream(channel, youtube_channel, video_id)
    except Exception:
        log.exception("Livestream check failed")


@check_livestreams.before_loop
async def before_check_livestreams():
    await bot.wait_until_ready()
    log.info(f"Livestream alerts on: checking {', '.join(YOUTUBE_CHANNELS)} every {CHECK_INTERVAL_MINUTES} minutes, "
             f"posting to channel {GENERAL_CHANNEL_ID}")


@check_livestreams.error
async def check_livestreams_error(error):
    log.error("Livestream checks stopped after an error", exc_info=error)
