from discord.ext import tasks
from urllib.parse import urlparse
import aiohttp
import json
import logging
import re

log = logging.getLogger(__name__)

GENERAL_CHANNEL_ID = None
YOUTUBE_CHANNELS = []
bot = None

# Video ids already announced, so each stream is posted only once
announced_video_ids = set()

# Last reported status per YouTube page, so a problem is logged when it starts, not on every check
last_status = {}

# How often each YouTube channel is checked
CHECK_INTERVAL_MINUTES = 30

# How many recent messages to search for an existing link, so a restart doesn't repost streams.
# A stream can be scheduled weeks ahead, so its link may be far back by the time it ends.
HISTORY_LOOKBACK = 1000

# SOCS cookie skips the EU cookie consent page that would otherwise replace the page.
# PREF asks for English, because the "Upcoming" badge is matched by its text.
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
    "Cookie": "SOCS=CAI; PREF=hl=en",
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
INITIAL_DATA_PATTERN = re.compile(r'ytInitialData\s*=\s*(?={)')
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


def channel_url(channel):
    if channel.startswith('http://') or channel.startswith('https://'):
        return channel.rstrip('/')
    if channel.startswith('@'):
        return f'https://www.youtube.com/{channel}'
    if CHANNEL_ID_PATTERN.fullmatch(channel):
        return f'https://www.youtube.com/channel/{channel}'
    return f'https://www.youtube.com/@{channel}'


def find_values(node, key):
    """Yields every value stored under key, at any depth of parsed JSON."""
    if isinstance(node, dict):
        for k, v in node.items():
            if k == key:
                yield v
            else:
                yield from find_values(v, key)
    elif isinstance(node, list):
        for item in node:
            yield from find_values(item, key)


def parse_streams_page(html):
    """
    Returns (status, video_ids, detail) for a channel's /streams page (its Live tab).

    The tab lists scheduled, live and past streams. Only the scheduled and live ones are returned.
    """
    match = INITIAL_DATA_PATTERN.search(html)
    if not match:
        return "unrecognized", [], f"no ytInitialData in the page ({len(html)} bytes)"
    try:
        data, _ = json.JSONDecoder().raw_decode(html, match.end())
    except ValueError as e:
        return "unrecognized", [], f"ytInitialData isn't valid JSON: {e}"

    # A channel without a Live tab gets its home page instead, which can feature other channels' streams
    tab = next((t for t in find_values(data, "tabRenderer") if t.get("selected")), None)
    if tab is None:
        return "unrecognized", [], "no selected tab in the page"
    tab_urls = find_values(tab.get("endpoint"), "url")
    if not any(isinstance(url, str) and url.endswith("/streams") for url in tab_urls):
        return "none", [], None

    video_ids = []
    # YouTube is moving from videoRenderer to lockupViewModel, and either can be served
    for video in find_values(tab.get("content"), "videoRenderer"):
        styles = [o.get("style") for o in find_values(video, "thumbnailOverlayTimeStatusRenderer")]
        if "upcomingEventData" in video or "UPCOMING" in styles or "LIVE" in styles:
            video_ids.append(video.get("videoId"))
    for video in find_values(tab.get("content"), "lockupViewModel"):
        badges = list(find_values(video.get("contentImage"), "thumbnailBadgeViewModel"))
        if any(str(b.get("text")).lower() == "upcoming" or b.get("badgeStyle") == "THUMBNAIL_OVERLAY_BADGE_STYLE_LIVE"
               for b in badges):
            video_ids.append(video.get("contentId"))

    video_ids = [v for v in dict.fromkeys(video_ids) if v]
    return ("found" if video_ids else "none"), video_ids, None


def parse_live_page(html):
    """
    Returns (status, video_id, detail) for a channel's /live page.

    While the channel is live or has a scheduled stream, the page's canonical link points at that stream.
    """
    match = CANONICAL_WATCH_PATTERN.search(html)
    if not match:
        canonical = CANONICAL_ANY_PATTERN.search(html)
        if canonical:
            # The channel page itself: nothing is live or scheduled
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
            "YouTube asked the bot to sign in to prove it isn't a bot, "
            "so it can't tell if the stream is live or scheduled")
    return "not_live", video_id, None


def report(page, status, level, message):
    """Logs a page's status only when it changes, so the log isn't flooded on every check."""
    key = (status, message)
    if last_status.get(page) == key:
        log.debug(message)
        return
    last_status[page] = key
    log.log(level, message)


async def fetch_page(session, youtube_channel, url):
    """Returns the page's HTML, or None after logging why it couldn't be read."""
    try:
        async with session.get(url) as response:
            if response.status != 200:
                report(url, "http_error", logging.WARNING,
                       f"YouTube returned HTTP {response.status} for {youtube_channel} ({url}). "
                       f"Check that the channel in YOUTUBE_CHANNELS is right.")
                return None
            final_host = urlparse(str(response.url)).hostname or ""
            if final_host.startswith("consent."):
                report(url, "consent", logging.WARNING,
                       f"YouTube redirected {youtube_channel} to its cookie consent page ({response.url}), "
                       f"so its streams can't be read.")
                return None
            return await response.text()
    except Exception as e:
        report(url, "request_failed", logging.WARNING,
               f"Failed to check {youtube_channel} ({url}): {type(e).__name__}: {e}")
        return None


async def fetch_stream_ids(session, youtube_channel):
    """
    Returns the video ids of a channel's scheduled and live streams.

    Neither page is enough alone. /streams lists all of them, but for a few channels it leaves out
    the scheduled ones. /live shows only one stream, and sometimes none while /streams lists some.
    """
    video_ids = []

    url = channel_url(youtube_channel) + '/streams'
    html = await fetch_page(session, youtube_channel, url)
    if html is not None:
        try:
            status, found, detail = parse_streams_page(html)
        except Exception as e:
            # A changed layout must not stop the /live check below or the other channels
            status, found, detail = "unrecognized", [], f"unexpected page layout: {type(e).__name__}: {e}"
        if status == "unrecognized":
            report(url, status, logging.WARNING, f"Couldn't read the streams of {youtube_channel} ({url}): {detail}")
        elif found:
            report(url, status, logging.INFO,
                   f"{youtube_channel} has scheduled or live streams: {', '.join(found)}")
        else:
            report(url, status, logging.INFO, f"{youtube_channel} has no scheduled or live streams on {url}")
        video_ids += found

    url = channel_url(youtube_channel) + '/live'
    html = await fetch_page(session, youtube_channel, url)
    if html is not None:
        status, video_id, detail = parse_live_page(html)
        if status in ("live", "upcoming"):
            report(url, status, logging.INFO, f"{youtube_channel} has a stream on {url} ({status}): {video_id}")
            video_ids.append(video_id)
        elif status in ("offline", "not_live"):
            report(url, "offline", logging.INFO, f"{youtube_channel} has no scheduled or live stream on {url}")
        else:
            report(url, status, logging.WARNING, f"Couldn't read the live page of {youtube_channel} ({url}): {detail}")

    return list(dict.fromkeys(video_ids))


async def find_posted(channel, video_ids):
    """Returns which of the video ids already have a link in the Discord channel's recent messages."""
    posted = set()
    try:
        async for msg in channel.history(limit=HISTORY_LOOKBACK):
            posted.update(v for v in video_ids if v in msg.content)
    except Exception:
        # Without history access a restart may repost a stream, which beats never posting it
        log.warning(f"Failed to read the history of #{channel}, so a stream may be posted twice", exc_info=True)
    return posted


async def post_new_streams(channel, youtube_channel, video_ids):
    new_ids = [v for v in video_ids if v not in announced_video_ids]
    if not new_ids:
        return

    # After a restart the streams may already have been posted
    posted = await find_posted(channel, new_ids)
    for video_id in new_ids:
        try:
            if video_id in posted:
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
                video_ids = await fetch_stream_ids(session, youtube_channel)
                await post_new_streams(channel, youtube_channel, video_ids)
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
