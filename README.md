# my-miniflux-mcp

MCP server (streamable HTTP) that bridges AI Chat to a
self-hosted Miniflux instance. The Miniflux API key never leaves your host.

## Setup (Docker Compose)

Create `feeds.json` mapping categories to feed/site URL prefixes:
```json
{"tech": ["https://www.heise.de/", "https://www.golem.de/"]}
```

Docker Compose:

```yaml
services:
  bridge:
    image: ghcr.io/knrdl/my-miniflux-mcp:edge
    ports:
        - "8080:8080"  # use reverse proxy instead
    environment:
        MINIFLUX_URL: https://news.example.com
        MINIFLUX_API_KEY: 'XXX'  # Miniflux → Settings → API Keys → Create a new API key
    volumes:
        - ./feeds.json:/data/feeds.json:ro
    restart: unless-stopped
```

## Exposure

Put the server behind a reverse proxy (e.g. Caddy) that enforces bearer auth
on `/mcp` and firewalls Miniflux so only this host can reach it. Clients receive only a bridge token, never the Miniflux API
key.
