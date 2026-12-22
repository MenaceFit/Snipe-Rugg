FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install .

# What the radar finds is kept in /data: mount a volume there.
RUN useradd --create-home radar && mkdir /data && chown radar /data
USER radar
WORKDIR /data
VOLUME /data

# The Discord bot, which includes the radar (needs DISCORD_TOKEN and DISCORD_ALERT_CHANNEL_ID).
# Without a bot: docker run ... snipe-rugg run
CMD ["snipe-rugg", "bot"]
