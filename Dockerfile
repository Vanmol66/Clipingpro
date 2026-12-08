FROM python:3.11-slim

# Install system dependencies: ffmpeg, nodejs (for yt-dlp JS challenge solver), and clean fonts for Reels subtitles
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    nodejs \
    fonts-liberation \
    fonts-dejavu-core \
    git \
    curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Copy requirement definitions first
COPY requirements.txt .

# Install Python packages
RUN pip install --no-cache-dir -r requirements.txt gunicorn

# Copy all project code
COPY . .

# Create persistent storage directories
RUN mkdir -p downloads clips jobs_store

# Expose HTTP port
EXPOSE 5000

ENV PORT=5000
ENV PYTHONUNBUFFERED=1

# Single worker with 8 threads keeps in-memory/disk jobs consistent and renders smoothly within Render RAM limits
CMD gunicorn app:app --workers 1 --threads 8 --timeout 300 --bind 0.0.0.0:${PORT:-5000}
