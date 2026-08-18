# The sync server, containerised.
#
# Nothing is compiled and nothing is installed. The server is standard-library
# Python by design, so the whole image is a base image and one file, which is
# why building it for two architectures costs almost nothing.
#
# Debian slim rather than Alpine. Alpine would be a third of the size, but its
# Python is built against musl, and the module this server cannot afford a
# surprise in is sqlite3 — the blobs can be re-uploaded from a client, the
# record store cannot.
FROM python:3.13-slim

# The source label is what links the published package back to its repository
# on ghcr.io, so the image on the Pi and the commit that made it are one click
# apart rather than a guess.
LABEL org.opencontainers.image.title="Victus sync server" \
      org.opencontainers.image.source="https://github.com/IckyKitten/victus-sync"

# Unbuffered, because the only place these logs go is `docker logs`, and a
# server whose output appears in 8 KB gulps is a server you can't watch start.
# No bytecode, because the container runs with a read-only root filesystem and
# Python writing a stray .pyc is the one thing that would notice.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

# /usr/local/bin, the same path install.sh uses, so the two ways of running this
# don't disagree about where the program lives.
COPY victus_sync.py /usr/local/bin/victus_sync.py

# Named here rather than left implicit so that `docker run` with no compose file
# still gets a persistent library instead of quietly writing into the container.
VOLUME ["/data"]
EXPOSE 8787

# The endpoint that deliberately needs no token, which is exactly what a health
# check wants: "is it up?" answered without handing the check a secret. urllib
# rather than curl because the slim image has no curl and adding one would be
# the only package this image installs.
HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
    CMD ["python3", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8787/v1/health', timeout=3)"]

# 0.0.0.0, not the 127.0.0.1 the systemd unit binds. Inside a container
# loopback is the container's own, and a published port cannot reach it — the
# unit's setting would have made this unreachable rather than private. The
# posture is unchanged, one layer out: compose publishes to 127.0.0.1 on the Pi
# and `tailscale serve` is still the only way in.
ENTRYPOINT ["python3", "/usr/local/bin/victus_sync.py", \
            "--root", "/data", "--host", "0.0.0.0", "--port", "8787"]
