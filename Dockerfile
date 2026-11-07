FROM python:3.11-slim

WORKDIR /app

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# Install system dependencies
# - gcc: build native wheels
# - fonts-dejavu-core: text with full Czech (latin-ext) coverage for HoF cards
# - fonts-noto-color-emoji: color emoji glyphs for HoF cards
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    fonts-dejavu-core \
    fonts-noto-color-emoji \
    && rm -rf /var/lib/apt/lists/*

# Exact, hash-pinned versions (regenerate with scripts/lock-deps.sh)
COPY requirements.lock .
RUN pip install --no-cache-dir --require-hashes -r requirements.lock

# Unprivileged runtime user. Port 80 still binds: Docker sets
# net.ipv4.ip_unprivileged_port_start=0 inside the container.
RUN useradd --uid 10001 --create-home --shell /usr/sbin/nologin app

# Copy application (the bot writes bot.log, health_msg_id.txt and
# bot/config/moderation.json under /app, so the app user owns it)
COPY --chown=app:app . .
RUN mkdir -p /app/logs && chown app:app /app /app/logs

USER app

# Run bot
CMD ["python", "-m", "bot.main"]
