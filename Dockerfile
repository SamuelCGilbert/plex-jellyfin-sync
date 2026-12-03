FROM python:3.13-alpine
LABEL org.opencontainers.image.source="https://github.com/SamuelCGilbert/plex-jellyfin-sync" \
      org.opencontainers.image.description="Two-way sync of watch state, watchlist and playlists between Plex and Jellyfin" \
      org.opencontainers.image.licenses="GPL-3.0-or-later"
COPY plex_jellyfin_sync.py /app/plex_jellyfin_sync.py
ENV STATE_DIR=/state PYTHONUNBUFFERED=1
VOLUME /state
ENTRYPOINT ["python", "/app/plex_jellyfin_sync.py"]
# one sync every 5 minutes; override with e.g. `--dry-run` for a single test run
CMD ["--loop", "300"]
