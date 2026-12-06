# Wanted in Docker.
#   docker run -d --name wanted -p 8787:8787 -v wanted-config:/config --restart unless-stopped \
#     ghcr.io/crc-digital-cooperative/wanted:latest
# Then open http://<this-server>:8787/ and finish setup under Settings.
# config.ini and data/ live in /config, so keep that on a volume.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    WANTED_HOME=/config \
    WANTED_DOCKER=1 \
    TZ=America/Chicago

# Standard library only, plus time zone data so the daily refresh time is right.
RUN pip install --no-cache-dir tzdata \
 && useradd --uid 1000 --create-home --home-dir /home/wanted wanted \
 && mkdir -p /config && chown wanted:wanted /config

WORKDIR /app
COPY --chown=root:root plex_wanted.py config.example.ini PRIVACY.md ./
COPY --chown=root:root wanted ./wanted
COPY --chown=root:root templates ./templates

USER wanted
VOLUME /config
EXPOSE 8787

HEALTHCHECK --interval=60s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request,sys; urllib.request.urlopen('http://127.0.0.1:8787/manifest.webmanifest', timeout=4); sys.exit(0)" || exit 1

# The container always listens on 8787 inside; pick the outside port with -p.
CMD ["python", "plex_wanted.py", "--host", "0.0.0.0", "--port", "8787"]
