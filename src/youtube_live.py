from discord.ext import tasks
import aiohttp
import re

GENERAL_CHANNEL_ID = None
YOUTUBE_CHANNELS = []
bot = None

# Video ids already announced, so each stream is posted only once
announced_video_ids = set()

# How many recent messages to search for an existing link after a restart
HISTORY_LOOKBACK = 100

# SOCS cookie skips the EU cookie consent page that would otherwise replace the live page
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
    "Cookie": "SOCS=CAI",
}

CANONICAL_PATTERN = re.compile(
    r'<link rel="canonical" href="https://www\.youtube\.com/watch\?v=([\w-]{11})"')
LIVE_NOW_PATTERN = re.compile(r'"isLiveNow":\s*true')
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


def parse_live_video_id(html):
    """
    A channel's /live page points its canonical link at the stream while the channel is live.
    Scheduled (upcoming) streams also use a watch link, so isLiveNow must be true as well.
    """
    match = CANONICAL_PATTERN.search(html)
    if not match or not LIVE_NOW_PATTERN.search(html):
        return None
    return match.group(1)


async def fetch_live_video_id(session, channel):
    try:
        async with session.get(live_url(channel)) as response:
            if response.status != 200:
                print(f"YouTube returned {response.status} for {channel}")
                return None
            return parse_live_video_id(await response.text())
    except Exception as e:
        print(f"Failed to check {channel}: {e}")
        return None


async def already_posted(channel, video_id):
    try:
        async for msg in channel.history(limit=HISTORY_LOOKBACK):
            if video_id in msg.content:
                return True
    except Exception as e:
        # Without history access a restart may repost a stream, which beats never posting it
        print(f"Failed to read channel history: {e}")
    return False


@tasks.loop(minutes=2)
async def check_livestreams():
    if not YOUTUBE_CHANNELS:
        return

    channel = bot.get_channel(GENERAL_CHANNEL_ID)
    if not channel:
        print(f"GENERAL_CHANNEL_ID {GENERAL_CHANNEL_ID} is invalid or the bot doesn't have access to it.")
        return

    timeout = aiohttp.ClientTimeout(total=20)
    async with aiohttp.ClientSession(headers=HEADERS, timeout=timeout) as session:
        for youtube_channel in YOUTUBE_CHANNELS:
            video_id = await fetch_live_video_id(session, youtube_channel)
            if not video_id or video_id in announced_video_ids:
                continue

            try:
                # After a restart the stream may already have been posted
                if not await already_posted(channel, video_id):
                    await channel.send(f"https://www.youtube.com/watch?v={video_id}")
                    print(f"Posted livestream of {youtube_channel}: {video_id}")
                announced_video_ids.add(video_id)
            except Exception as e:
                print(f"Failed to post livestream of {youtube_channel}: {e}")
