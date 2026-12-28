# Discord bot

Python version used: 3.15

Packages are listed in requirements.txt

BOT_TOKEN, GIF_CHANNEL_ID, BOT_CHANNEL_ID should be stored in .env file at root folder or as env variables

GIF_CHANNEL_ID is where the bot can grab all available gifs and display one of them randomly

GENERAL_CHANNEL_ID and YOUTUBE_CHANNELS are optional. When both are set, the bot checks the listed YouTube channels every 20 minutes and posts the livestream link to GENERAL_CHANNEL_ID when a stream is created (scheduled), and again when that stream goes live. A stream that starts without being scheduled is posted once, when it is live. YOUTUBE_CHANNELS is a comma separated list of @handles, channel ids (UC...) or channel URLs, for example:

YOUTUBE_CHANNELS=@somechannel,UCxxxxxxxxxxxxxxxxxxxxxx

No YouTube API key is needed: the bot reads each channel's public /streams and /live pages.

The bot logs when livestream alerts are on or off at startup, each channel's scheduled and live streams when they change, and a warning or error with the reason when a check or a post fails (wrong channel, HTTP error, YouTube's cookie consent or bot check page, missing Discord permissions). See them with `docker logs <container>`.

Project contains server to satisfy google cloud

## Example for running docker

docker build -t dementia2:dev -f Dockerfile.dev .

docker run -d -p 8080:8080 --name dementia2 dementia2:dev
