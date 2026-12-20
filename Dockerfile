FROM ghcr.io/astral-sh/uv:0.14.0-python3.14-trixie-slim

ENV UV_LINK_MODE=copy
WORKDIR /app

# WeasyPrint prints the invoice to PDF, which is what the buyer is sent. It sets text with
# Pango, which it loads from the system rather than from its wheel, and embeds only the
# glyphs a document uses through HarfBuzz's subsetter.
#
# The fonts are not optional. Nothing here declares a font of its own, so the document asks
# for the default sans-serif stack, and a slim image satisfies none of it; Liberation Sans
# carries the Arial metrics that stack ends in, along with the Polish diacritics.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        libpango-1.0-0 libpangoft2-1.0-0 libharfbuzz-subset0 fonts-liberation \
    && rm -rf /var/lib/apt/lists/*

COPY uv.lock pyproject.toml /app/

RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --no-install-project --locked --no-default-groups

COPY . /app

RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-default-groups

ENV PATH=/app/.venv/bin:$PATH

# The database goes on the volume attached at /app/data: anywhere else the user below can't create it, or it would go
# with the container.
ENV WAD_DB_PATH=/app/data/db.sqlite3

RUN chmod +x /app/run.sh

# The app never needs root, and the volume it writes to is the only thing it must own.
# /app/data is created here so the mount point belongs to the user before the volume is
# attached over it, and the static files are collected at startup into a directory this
# user can write.
RUN useradd --create-home --uid 10001 wad \
    && mkdir -p /app/data /app/staticfiles \
    && chown -R wad:wad /app/data /app/staticfiles

USER wad

CMD ["/app/run.sh"]
