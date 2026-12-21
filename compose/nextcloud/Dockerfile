FROM nextcloud:latest

# ffmpeg/ffprobe are required by Nextcloud's Movie preview provider.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*
