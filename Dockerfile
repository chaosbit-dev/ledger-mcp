# The ledger connector's image (adjutant#252). Modeled on obsidian-git-mcp's.
# Base images are pinned by digest: a tag can be moved to different content, a digest cannot.
# python:3.13-slim and ghcr.io/astral-sh/uv:0.13.7, the digests obsidian-git-mcp resolved 2026-11-21.
FROM python:3.13-slim@sha256:e48f59cdba69a3cbd9ed2cf0f348d90d45a8d350d98134cf1070bc106ee9ed90 AS builder

WORKDIR /app

COPY --from=ghcr.io/astral-sh/uv:0.13.7@sha256:96f40d3904aad8d0bd010539001d36c8e2188b981e1334471a90c4a1d93bb490 /uv /usr/local/bin/uv

COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src/ src/

RUN uv sync --locked --no-dev --no-editable

FROM python:3.13-slim@sha256:e48f59cdba69a3cbd9ed2cf0f348d90d45a8d350d98134cf1070bc106ee9ed90

WORKDIR /app

COPY --from=builder /app/.venv /app/.venv

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1

# A non-root default. The gonk-infra manifest overrides it with the uid that owns the ledger
# directory on gonk (claudeop, mode 700): the image does not bake in a host's uid.
USER 65532:65532

EXPOSE 8080

# The console script (ledger_mcp.server:main), never `python -m`: that loads the module twice.
CMD ["ledger-mcp"]
