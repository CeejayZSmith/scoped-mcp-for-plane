"""Cursor pagination for Plane's v1 list endpoints.

Paginated v1 endpoints return an envelope:

    {"next_cursor": "20:1:0", "next_page_results": true, "results": [...], ...}

Some collections, including CE v1.5.1 project members, return a bare array.
The specification says "loop while `next_page_results` is true, passing `cursor`
back". That is necessary but not sufficient. Verified against Plane's issue
tracker (see NOTES.md, finding F5):

* `?page=` is ignored on the public v1 API. Only `cursor` advances the list.
* On some CE versions `next_page_results` never becomes false, even past the
  last page, so a naive loop re-fetches page one forever.
* `results` is a list when ungrouped, but a dict of groups (possibly nested)
  when the response is grouped.

So the loop stops when *any* of these is true: the server says there is no
next page, the next cursor is absent or unchanged, a page repeats rows we have
already seen, or a hard page cap is reached. Nothing here trusts a single field.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from typing import Any, Protocol

from app.plane.errors import PlaneUpstreamError

# Plane accepts at most 100 items per page. Values above this are clamped by the
# server; zero and negative values crash it with a 500, so we never send them.
PER_PAGE_MAX = 100
PER_PAGE_DEFAULT = 100

# A runaway guard: no legitimate list in this server will exceed this.
DEFAULT_MAX_PAGES = 100


class PaginationError(PlaneUpstreamError):
    """The upstream paginated envelope cannot be interpreted."""


def _flatten(grouped: Any) -> list[dict[str, Any]]:
    """Turn `results` into a flat list of rows, tolerating grouped envelopes.

    Grouped shape (from Plane's own TypeScript types):

        {"<group>": {"results": [...], "total_results": N}}

    and two levels deep when `sub_grouped_by` is set. A grouped response is a
    normal possibility even though we never ask for it, so it must not crash.
    """
    if isinstance(grouped, list):
        return [row for row in grouped if isinstance(row, dict)]
    if not isinstance(grouped, Mapping):
        raise PaginationError(0, f"unexpected `results` of type {type(grouped).__name__}")

    rows: list[dict[str, Any]] = []
    for bucket in grouped.values():
        if not isinstance(bucket, Mapping):
            continue
        inner = bucket.get("results", [])
        if isinstance(inner, Mapping):
            for sub in inner.values():
                if isinstance(sub, Mapping):
                    rows.extend(row for row in sub.get("results", []) if isinstance(row, dict))
        else:
            rows.extend(row for row in inner if isinstance(row, dict))
    return rows


def page_rows(envelope: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Extract the rows from one page of a list response."""
    if "results" not in envelope:
        raise PaginationError(0, "unexpected list response: missing `results`")
    return _flatten(envelope["results"])


def pages_to_fetch(envelope: Mapping[str, Any]) -> bool:
    """Whether the envelope claims another page exists."""
    return bool(envelope.get("next_page_results"))


async def iter_pages(
    fetch: PageFetcher,
    *,
    params: Mapping[str, Any] | None = None,
    per_page: int = PER_PAGE_DEFAULT,
    max_pages: int = DEFAULT_MAX_PAGES,
) -> AsyncIterator[list[dict[str, Any]]]:
    """Yield each page's rows until the list is exhausted.

    `fetch` is called with the query parameters for one page and returns the
    decoded envelope or array. It is passed in so that this module never imports the
    HTTP client, and the loop can be tested without a network.
    """
    if per_page < 1:
        raise PaginationError(0, "per_page must be at least 1")
    per_page = min(per_page, PER_PAGE_MAX)

    query: dict[str, Any] = {**(params or {}), "per_page": per_page}
    seen_cursors: set[str] = set()
    seen_ids: set[str] = set()
    previous_cursor: str | None = None

    for _ in range(1, max_pages + 1):
        envelope = await fetch(query)
        if isinstance(envelope, list):
            yield _flatten(envelope)
            return
        if not isinstance(envelope, Mapping):
            raise PaginationError(0, "unexpected list response: expected a JSON array or paginated object")
        rows = page_rows(envelope)

        # Some CE versions repeat the first page for every cursor. If a page
        # adds nothing new by id, the rest of the list is a repeat: yield the
        # rows we have not seen, then stop, rather than handing the caller
        # duplicates.
        ids = {str(row["id"]) for row in rows if row.get("id")}
        if ids and ids <= seen_ids:
            return
        seen_ids |= ids
        yield rows

        if not pages_to_fetch(envelope):
            return

        cursor = envelope.get("next_cursor")
        if not cursor or not isinstance(cursor, str):
            # "more pages" claimed but no way to reach them.
            return
        if cursor == previous_cursor or cursor in seen_cursors:
            # The server is handing back a cursor we already followed; this is
            # the infinite-loop case F5 describes. Stop rather than spin.
            return

        seen_cursors.add(cursor)
        previous_cursor = cursor
        query = {**query, "cursor": cursor}
    else:
        # Exhausted the page budget; treat it as a truncation, not a success.
        raise PaginationError(0, f"list exceeded {max_pages} pages and was truncated")


class PageFetcher(Protocol):
    """Callable that returns one page of a list endpoint.

    Declared as a protocol so both the real client and test doubles satisfy it
    structurally.
    """

    async def __call__(self, params: Mapping[str, Any]) -> object: ...
