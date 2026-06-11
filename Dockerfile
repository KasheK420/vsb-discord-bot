
FROM python:3.11-slim

WORKDIR /app

# Install system dependencies
# - gcc: build native wheels
# - fonts-dejavu-core: text with full Czech (latin-ext) coverage for HoF cards
# - fonts-noto-color-emoji: color emoji glyphs for HoF cards
RUN apt-get update && apt-get install -y \
    gcc \
    fonts-dejavu-core \
    fonts-noto-color-emoji \
    && rm -rf /var/lib/apt/lists/*

# Copy requirements
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy application
COPY . .

# Run bot
CMD ["python", "-m", "bot.main"]
