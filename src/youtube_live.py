from datetime import datetime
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

# Status ("upcoming" or "live") each stream was last announced with, by video id.
# A stream is posted when it is scheduled and once more when it goes live.
announced = {}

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
# isLive is also in the page data (the viewer counter), which is still there in that case. A scheduled stream
# has that counter too ("2 waiting"), so its "Scheduled for" date has to be ruled out first.
LIVE_NOW_PATTERN = re.compile(r'"isLiveNow":\s*true')
IS_LIVE_PATTERN = re.compile(r'"isLive":\s*true')
UPCOMING_PATTERN = re.compile(r'"isUpcoming":\s*true|"dateText":\s*{"simpleText":\s*"Scheduled for')
BOT_CHECK_PATTERN = re.compile(r'"status":\s*"LOGIN_REQUIRED"|confirm you(?:\'|\\u0027|&#39;)re not a bot')
# When a live stream really started, not when it was scheduled to
START_TIME_PATTERN = re.compile(r'"liveBroadcastDetails":\s*{[^{}]*"startTimestamp":\s*"([^"]+)"')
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


def watch_url(video_id):
    return f'https://www.youtube.com/watch?v={video_id}'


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
    Returns (status, streams, detail) for a channel's /streams page (its Live tab).

    The tab lists scheduled, live and past streams. Only the scheduled and live ones are returned,
    as a dict of video id to "upcoming" or "live".
    """
    match = INITIAL_DATA_PATTERN.search(html)
    if not match:
        return "unrecognized", {}, f"no ytInitialData in the page ({len(html)} bytes)"
    try:
        data, _ = json.JSONDecoder().raw_decode(html, match.end())
    except ValueError as e:
        return "unrecognized", {}, f"ytInitialData isn't valid JSON: {e}"

    # A channel without a Live tab gets its home page instead, which can feature other channels' streams
    tab = next((t for t in find_values(data, "tabRenderer") if t.get("selected")), None)
    if tab is None:
        return "unrecognized", {}, "no selected tab in the page"
    tab_urls = find_values(tab.get("endpoint"), "url")
    if not any(isinstance(url, str) and url.endswith("/streams") for url in tab_urls):
        return "none", {}, None

    streams = {}
    # YouTube is moving from videoRenderer to lockupViewModel, and either can be served
    for video in find_values(tab.get("content"), "videoRenderer"):
        styles = [o.get("style") for o in find_values(video, "thumbnailOverlayTimeStatusRenderer")]
        if "LIVE" in styles:
            streams[video.get("videoId")] = "live"
        elif "upcomingEventData" in video or "UPCOMING" in styles:
            streams[video.get("videoId")] = "upcoming"
    for video in find_values(tab.get("content"), "lockupViewModel"):
        badges = list(find_values(video.get("contentImage"), "thumbnailBadgeViewModel"))
        if any(b.get("badgeStyle") == "THUMBNAIL_OVERLAY_BADGE_STYLE_LIVE" for b in badges):
            streams[video.get("contentId")] = "live"
        elif any(str(b.get("text")).lower() == "upcoming" for b in badges):
            streams[video.get("contentId")] = "upcoming"

    streams.pop(None, None)
    return ("found" if streams else "none"), streams, None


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


async def fetch_streams(session, youtube_channel):
    """
    Returns a channel's scheduled and live streams, as a dict of video id to "upcoming" or "live".

    Neither page is enough alone. /streams lists all of them, but for a few channels it leaves out
    the scheduled ones. /live shows only one stream, and sometimes none while /streams lists some.
    """
    streams = {}

    url = channel_url(youtube_channel) + '/streams'
    html = await fetch_page(session, youtube_channel, url)
    if html is not None:
        try:
            status, found, detail = parse_streams_page(html)
        except Exception as e:
            # A changed layout must not stop the /live check below or the other channels
            status, found, detail = "unrecognized", {}, f"unexpected page layout: {type(e).__name__}: {e}"
        if status == "unrecognized":
            report(url, status, logging.WARNING, f"Couldn't read the streams of {youtube_channel} ({url}): {detail}")
        elif found:
            report(url, status, logging.INFO,
                   f"{youtube_channel} has scheduled or live streams: "
                   f"{', '.join(f'{video_id} ({state})' for video_id, state in found.items())}")
        else:
            report(url, status, logging.INFO, f"{youtube_channel} has no scheduled or live streams on {url}")
        streams.update(found)

    url = channel_url(youtube_channel) + '/live'
    html = await fetch_page(session, youtube_channel, url)
    if html is not None:
        status, video_id, detail = parse_live_page(html)
        if status in ("live", "upcoming"):
            report(url, status, logging.INFO, f"{youtube_channel} has a stream on {url} ({status}): {video_id}")
            # The pages can disagree for a moment while a stream starts, and then it is live
            if status == "live" or video_id not in streams:
                streams[video_id] = status
        elif status in ("offline", "not_live"):
            report(url, "offline", logging.INFO, f"{youtube_channel} has no scheduled or live stream on {url}")
        else:
            report(url, status, logging.WARNING, f"Couldn't read the live page of {youtube_channel} ({url}): {detail}")

    return streams


async def fetch_start_time(session, youtube_channel, video_id):
    """Returns when a live stream started, or None if that can't be read."""
    html = await fetch_page(session, youtube_channel, watch_url(video_id))
    match = START_TIME_PATTERN.search(html or "")
    try:
        return datetime.fromisoformat(match.group(1)) if match else None
    except ValueError:
        return None


async def find_posted(channel, video_ids):
    """Returns when each video id's link was last posted in the Discord channel, for those that were."""
    posted = {}
    try:
        # Newest first, so the first match is the last post
        async for msg in channel.history(limit=HISTORY_LOOKBACK):
            for video_id in video_ids:
                if video_id in msg.content:
                    posted.setdefault(video_id, msg.created_at)
    except Exception:
        # Without history access a restart may repost a stream, which beats never posting it
        log.warning(f"Failed to read the history of #{channel}, so a stream may be posted twice", exc_info=True)
    return posted


async def needs_post(session, youtube_channel, video_id, status, posted_at):
    """Whether a stream this run of the bot hasn't announced yet still has to be posted."""
    if posted_at is None:
        return True
    if status != "live":
        return False
    # The link is already there from before a restart. If it is older than the stream's start,
    # it was posted when the stream was scheduled, and the live post is still missing.
    started_at = await fetch_start_time(session, youtube_channel, video_id)
    if started_at is None:
        log.warning(f"Couldn't read when {video_id} of {youtube_channel} started, so its link isn't posted again")
        return False
    return posted_at < started_at


async def post_streams(session, channel, youtube_channel, streams):
    new = {v: status for v, status in streams.items() if announced.get(v) not in (status, "live")}
    # After a restart the streams may already have been posted
    unknown = [v for v in new if v not in announced]
    posted = await find_posted(channel, unknown) if unknown else {}

    for video_id, status in new.items():
        try:
            if video_id in announced or await needs_post(session, youtube_channel, video_id, status,
                                                         posted.get(video_id)):
                await channel.send(watch_url(video_id))
                log.info(f"Posted livestream of {youtube_channel} to #{channel}: {video_id} ({status})")
            else:
                log.info(f"Livestream {video_id} of {youtube_channel} ({status}) was already posted in #{channel}")
            announced[video_id] = status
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
                streams = await fetch_streams(session, youtube_channel)
                await post_streams(session, channel, youtube_channel, streams)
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
