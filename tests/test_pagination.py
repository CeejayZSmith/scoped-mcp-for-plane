"""Pagination tests.

The specification's own warning is that reading only the first page silently
truncates results. This suite proves the opposite: every page is followed, and
the known CE failure modes (a `next_page_results` that never ends, a repeated
page, a repeated cursor, grouped results) terminate instead of hanging or
silently dropping data.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import pytest

from app.plane.pagination import (
    PER_PAGE_MAX,
    PaginationError,
    iter_pages,
    page_rows,
    pages_to_fetch,
)


def envelope(
    rows: list[dict[str, Any]],
    *,
    next_cursor: str | None = None,
    next_page_results: bool = False,
    **extra: Any,
) -> dict[str, Any]:
    return {
        "results": rows,
        "next_cursor": next_cursor or "",
        "next_page_results": next_page_results,
        "count": len(rows),
        **extra,
    }


class Scripted:
    """A fetch callable that replays a scripted list of envelopes."""

    def __init__(self, pages: list[object]) -> None:
        self.pages = pages
        self.queries: list[Mapping[str, Any]] = []

    async def __call__(self, params: Mapping[str, Any]) -> object:
        self.queries.append(dict(params))
        index = len(self.queries) - 1
        if index >= len(self.pages):
            raise AssertionError(f"fetch called {index + 1} times, script has {len(self.pages)} pages")
        return self.pages[index]


class EndlessRepeats:
    """Every cursor returns page one again, forever.

    This is the shape of Plane CE issue #9340: `next_page_results` stays true
    and no cursor advances the list. An implementation that trusts
    `next_page_results` alone loops until something kills it.
    """

    def __init__(self) -> None:
        self.calls = 0

    async def __call__(self, params: Mapping[str, Any]) -> Mapping[str, Any]:
        self.calls += 1
        if self.calls > 1_000:
            raise AssertionError("pagination did not terminate within 1000 requests")
        return envelope(
            [{"id": "a"}, {"id": "b"}],
            next_cursor=f"100:{self.calls}:0",
            next_page_results=True,
        )


async def collect(pages: list[object], **kwargs: Any) -> list[dict[str, Any]]:
    fetcher = Scripted(pages)
    rows: list[dict[str, Any]] = []
    async for page in iter_pages(fetcher, **kwargs):
        rows.extend(page)
    return rows


# --- the basic loop ----------------------------------------------------------


async def test_follows_every_page() -> None:
    rows = await collect(
        [
            envelope([{"id": "a"}, {"id": "b"}], next_cursor="2:1:0", next_page_results=True),
            envelope([{"id": "c"}], next_cursor="2:2:0", next_page_results=True),
            envelope([{"id": "d"}], next_cursor="", next_page_results=False),
        ]
    )
    assert [row["id"] for row in rows] == ["a", "b", "c", "d"]


async def test_overlapping_pages_keep_first_occurrence_in_order() -> None:
    first = {"id": "b", "name": "first"}
    rows = await collect(
        [
            envelope([{"id": "a"}, first], next_cursor="1", next_page_results=True),
            envelope([], next_cursor="2", next_page_results=True),
            envelope([{"id": "b", "name": "later"}, {"id": "c"}, {"id": "c"}]),
        ]
    )
    assert rows == [{"id": "a"}, first, {"id": "c"}]


async def test_cursor_is_passed_back() -> None:
    fetcher = Scripted(
        [
            envelope([{"id": "a"}], next_cursor="20:1:0", next_page_results=True),
            envelope([{"id": "b"}]),
        ]
    )
    [page async for page in iter_pages(fetcher)]
    assert fetcher.queries[0].get("cursor") is None
    assert fetcher.queries[1]["cursor"] == "20:1:0"


async def test_single_page_stops_immediately() -> None:
    fetcher = Scripted([envelope([{"id": "a"}])])
    [page async for page in iter_pages(fetcher)]
    assert len(fetcher.queries) == 1


@pytest.mark.parametrize("rows", [[], [{"id": "a"}]])
async def test_array_is_a_complete_collection(rows: list[dict[str, Any]]) -> None:
    assert await collect([rows]) == rows


@pytest.mark.parametrize(
    "payload",
    [
        None,
        {"message": "not a collection"},
        {"results": [], "next_page_results": "false"},
        {"results": {"backlog": []}},
        {"results": {"backlog": {"results": {"subgroup": {"results": [None]}}}}},
    ],
)
async def test_invalid_collection_response_has_a_useful_error(payload: object) -> None:
    with pytest.raises(PaginationError, match="unexpected list response"):
        await collect([payload])


# --- the CE failure modes (NOTES.md F5) -------------------------------------


async def test_never_terminating_next_page_results_stops() -> None:
    """CE can claim another page forever. This must not hang."""
    fetcher = EndlessRepeats()
    rows: list[dict[str, Any]] = []
    async for page in iter_pages(fetcher):
        rows.extend(page)
    assert [row["id"] for row in rows] == ["a", "b"]
    assert fetcher.calls == 2


async def test_repeated_identical_page_stops() -> None:
    """Every distinct cursor returns page one again."""
    same = [{"id": "a"}, {"id": "b"}]
    pages = [
        envelope(same, next_cursor="100:1:0", next_page_results=True),
        envelope(same, next_cursor="100:2:0", next_page_results=True),
        envelope(same, next_cursor="100:3:0", next_page_results=True),
    ]
    fetcher = Scripted(pages)
    rows: list[dict[str, Any]] = []
    async for page in iter_pages(fetcher):
        rows.extend(page)
    # One page accepted, then the duplicate is detected and the loop stops.
    assert [row["id"] for row in rows] == ["a", "b"]
    assert len(fetcher.queries) == 2


async def test_repeated_cursor_stops() -> None:
    pages = [
        envelope([{"id": "a"}], next_cursor="100:1:0", next_page_results=True),
        envelope([{"id": "b"}], next_cursor="100:1:0", next_page_results=True),
    ]
    fetcher = Scripted(pages)
    [page async for page in iter_pages(fetcher)]
    assert len(fetcher.queries) == 2


async def test_more_pages_but_no_cursor_stops() -> None:
    fetcher = Scripted([envelope([{"id": "a"}], next_cursor="", next_page_results=True)])
    [page async for page in iter_pages(fetcher)]
    assert len(fetcher.queries) == 1


async def test_page_cap_raises_rather_than_truncating_silently() -> None:
    pages = [
        envelope(
            [{"id": f"r{page}-{i}"} for i in range(3)],
            next_cursor=f"3:{page + 1}:0",
            next_page_results=True,
        )
        for page in range(50)
    ]
    with pytest.raises(PaginationError, match="truncated"):
        async for _ in iter_pages(Scripted(pages), max_pages=5):
            pass


# --- grouped results ---------------------------------------------------------


def test_grouped_results_are_flattened() -> None:
    grouped = {
        "results": {
            "backlog": {"results": [{"id": "a"}], "total_results": 1},
            "started": {"results": [{"id": "b"}], "total_results": 1},
        }
    }
    assert [row["id"] for row in page_rows(grouped)] == ["a", "b"]


def test_two_level_grouped_results_are_flattened() -> None:
    grouped = {
        "results": {
            "urgent": {
                "results": {
                    "state-1": {"results": [{"id": "a"}], "total_results": 1},
                    "state-2": {"results": [{"id": "b"}], "total_results": 1},
                },
                "total_results": 2,
            }
        }
    }
    assert [row["id"] for row in page_rows(grouped)] == ["a", "b"]


def test_grouped_envelope_still_paginates() -> None:
    grouped = {"backlog": {"results": [{"id": "a"}], "total_results": 1}}
    env = {"results": grouped, "next_cursor": "1:1:0", "next_page_results": True}
    assert pages_to_fetch(env) is True
    assert [row["id"] for row in page_rows(env)] == ["a"]


def test_unexpected_results_type_is_an_error() -> None:
    with pytest.raises(PaginationError):
        page_rows({"results": "nonsense"})


# --- page size ----------------------------------------------------------------


async def test_per_page_is_clamped_to_the_maximum() -> None:
    fetcher = Scripted([envelope([{"id": "a"}])])
    [page async for page in iter_pages(fetcher, per_page=5_000)]
    assert fetcher.queries[0]["per_page"] == PER_PAGE_MAX


async def test_zero_per_page_is_rejected() -> None:
    with pytest.raises(PaginationError, match="at least 1"):
        [page async for page in iter_pages(Scripted([]), per_page=0)]


async def test_extra_params_are_preserved_on_every_page() -> None:
    fetcher = Scripted(
        [
            envelope([{"id": "a"}], next_cursor="20:1:0", next_page_results=True),
            envelope([{"id": "b"}]),
        ]
    )
    [page async for page in iter_pages(fetcher, params={"order_by": "-created_at"})]
    assert all(query["order_by"] == "-created_at" for query in fetcher.queries)
