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

from app.plane.errors import PlaneResponseError

# Plane accepts at most 100 items per page. Values above this are clamped by the
# server; zero and negative values crash it with a 500, so we never send them.
PER_PAGE_MAX = 100
PER_PAGE_DEFAULT = 100

# A runaway guard: no legitimate list in this server will exceed this.
DEFAULT_MAX_PAGES = 100


class PaginationError(PlaneResponseError):
    """The upstream paginated envelope cannot be interpreted."""


def _object_rows(rows: Any) -> list[dict[str, Any]]:
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise PaginationError(0, "unexpected list response: expected an array of objects")
    return rows


def _flatten(grouped: Any) -> list[dict[str, Any]]:
    """Turn `results` into a flat list of rows, tolerating grouped envelopes.

    Grouped shape (from Plane's own TypeScript types):

        {"<group>": {"results": [...], "total_results": N}}

    and two levels deep when `sub_grouped_by` is set. A grouped response is a
    normal possibility even though we never ask for it, so it must not crash.
    """
    if isinstance(grouped, list):
        return _object_rows(grouped)
    if not isinstance(grouped, Mapping):
        raise PaginationError(0, "unexpected list response: expected an array or grouped results")

    rows: list[dict[str, Any]] = []
    for bucket in grouped.values():
        if not isinstance(bucket, Mapping) or "results" not in bucket:
            raise PaginationError(0, "unexpected list response: invalid results group")
        inner = bucket["results"]
        if isinstance(inner, Mapping):
            for sub in inner.values():
                if not isinstance(sub, Mapping) or "results" not in sub:
                    raise PaginationError(0, "unexpected list response: invalid results subgroup")
                rows.extend(_object_rows(sub["results"]))
        else:
            rows.extend(_object_rows(inner))
    return rows


def page_rows(envelope: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Extract the rows from one page of a list response."""
    if "results" not in envelope:
        raise PaginationError(0, "unexpected list response: missing `results`")
    return _flatten(envelope["results"])


def pages_to_fetch(envelope: Mapping[str, Any]) -> bool:
    """Whether the envelope claims another page exists."""
    more = envelope.get("next_page_results", False)
    if not isinstance(more, bool):
        raise PaginationError(0, "unexpected list response: expected a boolean `next_page_results`")
    return more


async def iter_pages(
    fetch: PageFetcher,
    *,
    params: Mapping[str, Any] | None = None,
    per_page: int = PER_PAGE_DEFAULT,
    max_pages: int = DEFAULT_MAX_PAGES,
    deduplicate: bool = True,
) -> AsyncIterator[list[dict[str, Any]]]:
    """Yield each page's rows until the list is exhausted.

    `fetch` is called with the query parameters for one page and returns the
    decoded envelope or array. It is passed in so that this module never imports the
    HTTP client, and the loop can be tested without a network.
    A caller checking ID uniqueness can request all rows, including repeats,
    and continue past duplicate pages subject to the cursor and page limits.
    """
    if per_page < 1:
        raise PaginationError(0, "per_page must be at least 1")
    per_page = min(per_page, PER_PAGE_MAX)

    query: dict[str, Any] = {**(params or {}), "per_page": per_page}
    initial_cursor = query.get("cursor")
    seen_cursors = {initial_cursor} if isinstance(initial_cursor, str) else set()
    seen_ids: set[str] = set()

    for _ in range(1, max_pages + 1):
        envelope = await fetch(query)
        if isinstance(envelope, Mapping):
            rows = page_rows(envelope)
            more = pages_to_fetch(envelope)
            cursor = envelope.get("next_cursor")
        elif isinstance(envelope, list):
            rows = _object_rows(envelope)
            more, cursor = False, None
        else:
            raise PaginationError(0, "unexpected list response: expected a JSON array or paginated object")

        if deduplicate:
            unique_rows = []
            for row in rows:
                row_id = row.get("id")
                if row_id:
                    key = str(row_id)
                    if key in seen_ids:
                        continue
                    seen_ids.add(key)
                unique_rows.append(row)

            # Some CE versions repeat the first page for every cursor. An empty
            # page is different: a new cursor may still lead to more records.
            if rows and not unique_rows:
                return
            rows = unique_rows
        yield rows

        if not more or not isinstance(cursor, str) or not cursor.strip() or cursor in seen_cursors:
            return

        seen_cursors.add(cursor)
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
