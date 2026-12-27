"""Self-hosted Miniflux bridge as an MCP server (streamable HTTP).

Tools:
  get_news_by_category(category)  -> {entries, batch_id, total_unread};
      category is required, valid values are listed in the tool description.
      batch_id is HMAC-signed and covers exactly those entries.
  news_actions(batch_id, category, total_unread)
      -> bound to ui://news/actions.html ("mark as read" / "refresh" buttons
      below the agent's text summary); call AFTER the summary.
  mark_read(batch_id)  -> marks exactly those entries read.
  refresh()            -> refreshes all feeds in Miniflux.

Env: MINIFLUX_URL, MINIFLUX_API_KEY, BRIDGE_HOST/PORT (default 0.0.0.0:8080),
FEEDS_FILE (default /data/feeds.json, falls back to feeds.json next to this
file).

Run: python server.py (serves MCP at http://host:8080/mcp); expose behind
Caddy with bearer auth. Requires: pip install -r requirements.txt
"""

import asyncio
import base64
import hashlib
import hmac
import json
import os
import re
from html.parser import HTMLParser
from pathlib import Path
from typing import Literal

import httpx2
import uvicorn
from mcp.server import MCPServer
from mcp.server.apps import Apps
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel

MINIFLUX_URL = os.environ["MINIFLUX_URL"].rstrip("/")
MINIFLUX_API_KEY = os.environ["MINIFLUX_API_KEY"]

PAGE_SIZE = 100

# Categories -> feed URL prefixes: {"<category>": ["https://...", ...]}.
def _feeds_file() -> Path:
    path = Path(os.environ.get("FEEDS_FILE", "/data/feeds.json"))
    if not path.exists():
        path = Path(__file__).with_name("feeds.json")
    return path


CATEGORIES: dict[str, set[str]] = {
    name: {u for u in urls if u.strip()}
    for name, urls in json.loads(_feeds_file().read_text(encoding="utf-8")).items()
}

# Enum of the configured categories for the tool input schema.
Category = Literal[tuple(sorted(CATEGORIES))]

http = httpx2.AsyncClient(
    base_url=MINIFLUX_URL + "/v1",
    headers={"X-Auth-Token": MINIFLUX_API_KEY},
    timeout=httpx2.Timeout(10.0, read=60.0),
)


def _b64encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64decode(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _pack_ids(entry_ids: list[int]) -> bytes:
    """Pack entry IDs as unsigned LEB128 varints (sorted, first absolute, then deltas)."""
    out = bytearray()
    prev = 0
    for n, i in enumerate(sorted(entry_ids)):
        if i < 0:
            raise ValueError("invalid entry id")
        delta = i if n == 0 else i - prev
        prev = i
        while True:
            b = delta & 0x7F
            delta >>= 7
            if delta > 0:
                out.append(b | 0x80)
            else:
                out.append(b)
                break
    return bytes(out)


def _unpack_ids(data: bytes) -> list[int]:
    """Inverse of _pack_ids; returns the IDs sorted ascending."""
    values, value, shift = [], 0, 0
    for b in data:
        value |= (b & 0x7F) << shift
        if b & 0x80:
            shift += 7
        else:
            values.append(value)
            value, shift = 0, 0
    if shift > 0:
        raise ValueError("truncated varint")
    ids, prev = [], 0
    for n, v in enumerate(values):
        prev = v if n == 0 else prev + v
        ids.append(prev)
    return ids


def make_batch_id(entry_ids: list[int]) -> str:
    payload = _pack_ids(entry_ids)
    sig = hmac.new(MINIFLUX_API_KEY.encode(), payload, hashlib.sha256).digest()
    return f"{_b64encode(payload)}.{_b64encode(sig)}"


def verify_batch_id(batch_id: str) -> list[int]:
    try:
        payload_b64, sig_b64 = batch_id.rsplit(".", 1)
        payload = _b64decode(payload_b64)
        sig = _b64decode(sig_b64)
    except ValueError:
        raise ValueError("invalid batch_id")
    expected = hmac.new(MINIFLUX_API_KEY.encode(), payload, hashlib.sha256).digest()
    if not hmac.compare_digest(sig, expected):
        raise ValueError("invalid batch_id signature")
    try:
        return _unpack_ids(payload)
    except ValueError:
        raise ValueError("invalid batch_id")


class HTMLParserTextOnly(HTMLParser):
    BREAK_AFTER = {"p", "div", "li", "ul", "ol", "tr", "table",
                   "blockquote", "section", "article", "header",
                   "h1", "h2", "h3", "h4", "h5", "h6", "pre"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag in ("br", "hr"):
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self.BREAK_AFTER:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def html_to_text(content: str | None) -> str:
    if not content:
        return ""
    p = HTMLParserTextOnly()
    p.feed(content)
    p.close()
    text = "".join(p.parts)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    text = re.sub(r"\n{2,}", "\n", text)
    return text.strip()


async def find_feeds(category: Category) -> list[dict]:
    wanted = {u.strip().lower() for u in CATEGORIES[category] if u.strip()}
    feeds = (await http.get("/feeds")).raise_for_status().json()
    return [
        f for f in feeds
        if any((f.get("site_url") or "").lower().startswith(w) for w in wanted)
        or any((f.get("feed_url") or "").lower().startswith(w) for w in wanted)
    ]


async def fetch_unread_for_feed(feed_id: int) -> list[dict]:
    entries, offset = [], 0
    while True:
        resp = await http.get("/entries", params={
            "feed_id": feed_id, "status": "unread", "starred": "false",
            "order": "published_at", "direction": "desc",
            "limit": PAGE_SIZE, "offset": offset,
        })
        resp.raise_for_status()
        data = resp.json()
        batch = data.get("entries", [])
        entries.extend(batch)
        offset += len(batch)
        if not batch or offset >= int(data.get("total", len(entries))):
            break
    return entries


class NewsResult(BaseModel):
    batch_id: str
    category: Category
    total_unread: int
    entries: list[dict]


class NewsActionsResult(BaseModel):
    batch_id: str
    category: Category
    total_unread: int


class MarkReadResult(BaseModel):
    marked_read: int


class RefreshResult(BaseModel):
    refreshed: bool


apps = Apps()

# actions.html: "mark as read" / "refresh" buttons below the agent's summary,
# bound to news_actions; the view calls tools back over postMessage.
ACTIONS_HTML = Path(__file__).with_name("actions.html").read_text(encoding="utf-8")

apps.add_html_resource(
    "ui://news/actions.html",
    ACTIONS_HTML,
    name="news-actions",
    title="News",
    description="Mark-as-read and refresh buttons shown below the agent's text summary (no entry listing).",
)


@apps.tool(resource_uri="ui://news/actions.html")
async def news_actions(batch_id: str, category: Category, total_unread: int) -> NewsActionsResult:
    """Show the "mark as read" and "refresh" buttons below the agent's text
    summary. Call AFTER the summary with the values from get_news_by_category."""
    verify_batch_id(batch_id)
    return NewsActionsResult(
        batch_id=batch_id, category=category, total_unread=total_unread
    )


# After all @apps.tool / apps.add_html_resource calls: __init__ consumes the extension.
mcp = MCPServer("miniflux-bridge", extensions=[apps])


async def get_news_by_category(category: Category) -> NewsResult:
    if category not in CATEGORIES:
        raise ValueError(
            f"unknown category {category!r}; valid ones: {sorted(CATEGORIES)}"
        )
    feeds = await find_feeds(category)
    sem = asyncio.Semaphore(3)

    async def bounded(feed_id: int) -> list[dict]:
        async with sem:
            return await fetch_unread_for_feed(feed_id)

    results = await asyncio.gather(*(bounded(f["id"]) for f in feeds))

    all_entries: list[dict] = []
    for feed, feed_entries in zip(feeds, results):
        for e in feed_entries:
            all_entries.append({
                "id": e["id"],
                "title": e["title"],
                "url": e["url"],
                "published_at": e.get("published_at"),
                "feed": feed["title"],
                "content": html_to_text(e.get("content")),
            })
    all_entries.sort(key=lambda e: e["published_at"] or "", reverse=True)

    batch_id = make_batch_id([e["id"] for e in all_entries])
    return NewsResult(
        batch_id=batch_id,
        category=category,
        total_unread=len(all_entries),
        entries=[{k: v for k, v in e.items() if k != "id"} for e in all_entries],
    )


# Set the docstring (with the actual categories) before mcp.tool() reads it.
_category_list = ", ".join(f'"{c}"' for c in sorted(CATEGORIES))
get_news_by_category.__doc__ = f"""Fetch ALL unread, HTML-cleaned news for a category in one call.

Available categories: {_category_list}.

The category parameter is required. If the user did not name a category,
ask which one they want first (e.g. via ask_user_question with the
categories above as options), then call this tool with the chosen category.

Returns the entries, a signed batch_id covering exactly those entries, and
total_unread. No UI is bound to this tool; call news_actions afterwards to
show the action buttons below the text summary."""

mcp.tool()(get_news_by_category)


@mcp.tool()
async def mark_read(batch_id: str) -> MarkReadResult:
    """Mark exactly the batch_id's entry IDs as read in Miniflux (idempotent)."""
    entry_ids = verify_batch_id(batch_id)
    resp = await http.put("/entries", json={"entry_ids": entry_ids, "status": "read"})
    resp.raise_for_status()
    return MarkReadResult(marked_read=len(entry_ids))


@mcp.tool()
async def refresh() -> RefreshResult:
    """Trigger a refresh of all feeds in Miniflux so new entries are fetched."""
    resp = await http.put("/feeds/refresh")
    resp.raise_for_status()
    return RefreshResult(refreshed=True)


if __name__ == "__main__":
    host = os.environ.get("BRIDGE_HOST", "0.0.0.0")
    port = int(os.environ.get("BRIDGE_PORT", "8080"))
    app = mcp.streamable_http_app(
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=False,
        ),
    )
    uvicorn.run(app, host=host, port=port)
