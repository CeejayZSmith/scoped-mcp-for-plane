"""Plane v1 REST client.

Plain HTTP over `httpx2`; no SDK. Three rules hold here and nowhere else:

* The `Host` header Plane's proxy routes on is added in exactly one place.
* Endpoint paths are defined together.
* Every non-success response becomes a typed error from `app.plane.errors`.

Nothing in this module knows about MCP, tokens, or allowlists. It is given a
`Settings` and a Plane API key and does what it is told.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Mapping, Set
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import overload

import httpx2
from pydantic import ValidationError

from app.config import Settings
from app.diagnostics import event, plane_outcome
from app.plane.errors import (
    ArchiveNotApplied,
    ArchiveUnavailable,
    PlaneAuthError,
    PlaneNotFound,
    PlaneRateLimited,
    PlaneResponseError,
    PlaneTransportError,
    PlaneUpstreamError,
    PlaneValidationError,
    PlaneWriteUnconfirmed,
    WriteVerificationFailed,
)
from app.plane.pagination import PageFetcher, PageQuery, iter_pages
from app.plane.schemas import Comment, Module, PlaneModel, WorkItem

logger = logging.getLogger(__name__)

# Paths, in one place. `/issues/` and `/work-items/` are aliases on v1.5.1;
# `/issues/` is the legacy spelling.
PROJECTS = "/projects/"
MODULES = "/projects/{project_id}/modules/"
STATES = "/projects/{project_id}/states/"
LABELS = "/projects/{project_id}/labels/"
WORK_ITEMS = "/projects/{project_id}/issues/"
WORK_ITEM = "/projects/{project_id}/issues/{issue_id}/"
COMMENTS = "/projects/{project_id}/issues/{issue_id}/comments/"
# Conditional archive routes; absent from CE v1.5.1's public router.
ARCHIVE = "/projects/{project_id}/issues/{issue_id}/archive/"
# Module membership: the authoritative list of work items in a module.
MODULE_ISSUES = "/projects/{project_id}/modules/{module_id}/module-issues/"
# One membership row: DELETE removes it, leaving the work item itself alone.
MODULE_ISSUE = "/projects/{project_id}/modules/{module_id}/module-issues/{issue_id}/"
# People who may be assigned work in a project.
PROJECT_MEMBERS = "/projects/{project_id}/members/"
# Archived items are their own collection; they are absent from the normal list.
ARCHIVED_WORK_ITEMS = "/projects/{project_id}/archived-issues/"

# Status codes worth retrying: transient at the server or at the proxy.
_RETRY_STATUS = frozenset({408, 429, 500, 502, 503, 504})
_RETRY_TRANSPORT = (httpx2.TimeoutException, httpx2.NetworkError, httpx2.RemoteProtocolError)
_BEFORE_SEND = (httpx2.ConnectError, httpx2.ConnectTimeout, httpx2.PoolTimeout, httpx2.UnsupportedProtocol)
# Per HTTP request, including all of its retries. An upstream request to wait
# longer ends the call rather than making us retry before Plane asked us to.
_RETRY_WAIT_BUDGET = 10.0


def _retry_delay(retry_after: str, fallback: float) -> float:
    value = retry_after.strip()
    if value.isascii() and value.isdecimal():
        return float(value)
    try:
        date = parsedate_to_datetime(value)
        if date.tzinfo is None:
            date = date.replace(tzinfo=UTC)
        return max(0.0, (date - datetime.now(UTC)).total_seconds())
    except (ValueError, OverflowError):
        return fallback


def _status_error(status_code: int, *, read_only: bool) -> PlaneUpstreamError:
    # Gateway and API errors can echo private request data. Report the status
    # and our own guidance; never forward an upstream body or redirect target.
    if 300 <= status_code < 400:
        reason = "unexpected redirect; check the configured Plane API URL"
        if not read_only:
            return PlaneWriteUnconfirmed(status_code, reason)
        return PlaneResponseError(status_code, reason)
    if status_code in (401, 403):
        return PlaneAuthError(status_code, "check the Plane API key and its permissions")
    if status_code == 404:
        return PlaneNotFound(status_code, "resource not found; check its ID and visibility in Plane")
    if status_code == 429:
        return PlaneRateLimited(status_code, "rate limit reached; wait before trying again")
    if status_code in (400, 422):
        return PlaneValidationError(status_code, "request validation failed; check the supplied fields and IDs")
    if status_code == 408 or status_code >= 500:
        if not read_only:
            return PlaneWriteUnconfirmed(status_code, "Plane did not confirm the write")
        return PlaneUpstreamError(status_code, "upstream failure; try again later")
    return PlaneUpstreamError(status_code, "unexpected HTTP status from the Plane API")


class PlaneClient:
    """A context-managed HTTP client bound to one Plane key."""

    def __init__(
        self,
        settings: Settings,
        *,
        api_key: str,
        transport: httpx2.AsyncBaseTransport | None = None,
        client_label: str | None = None,
        upstream_label: str | None = None,
    ) -> None:
        # Wire logging can include response headers and transport exception
        # text. Keep it quiet even when the application's log level is DEBUG.
        for name in ("httpx2", "httpcore2"):
            logging.getLogger(name).setLevel(logging.WARNING)
        self._settings = settings
        self._client_label = client_label
        self._upstream_label = upstream_label
        headers = {"X-API-Key": api_key, "Accept": "application/json"}
        # Let the HTTP client derive Host (including nonstandard ports) unless
        # the operator explicitly selects a reverse proxy's virtual host.
        if settings.plane_host_header is not None:
            headers["Host"] = settings.plane_host_header
        self._http = httpx2.AsyncClient(
            base_url=settings.plane_base_url,
            headers=headers,
            timeout=settings.request_timeout_seconds,
            transport=transport,
            follow_redirects=False,
        )

    async def __aenter__(self) -> PlaneClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._http.aclose()

    def _url(self, path: str) -> str:
        return f"{self._settings.api_prefix}{path}"

    @overload
    async def _request[ModelT: PlaneModel](
        self,
        method: str,
        path: str,
        *,
        response_model: type[ModelT],
        params: PageQuery | None = None,
        json: Mapping[str, object] | None = None,
    ) -> ModelT: ...

    @overload
    async def _request(
        self,
        method: str,
        path: str,
        *,
        allow_empty: bool = False,
        params: PageQuery | None = None,
        json: Mapping[str, object] | None = None,
    ) -> object: ...

    async def _request(
        self,
        method: str,
        path: str,
        *,
        response_model: type[PlaneModel] | None = None,
        allow_empty: bool = False,
        params: PageQuery | None = None,
        json: Mapping[str, object] | None = None,
    ) -> object:
        read_only = method == "GET"
        retries = self._settings.request_retries if read_only else 0
        wait_remaining = _RETRY_WAIT_BUDGET
        attempt = 1
        while True:
            try:
                response = await self._http.request(method, self._url(path), params=params, json=json)
            except httpx2.RequestError as exc:
                if not read_only and not isinstance(exc, _BEFORE_SEND):
                    raise PlaneWriteUnconfirmed(0, "The HTTP request ended without a usable response") from None
                error: PlaneUpstreamError = PlaneTransportError(
                    0, "HTTP request failed; check the Plane connection and try again"
                )
                retryable = isinstance(exc, _RETRY_TRANSPORT)
                delay = 0.2 * attempt
            else:
                status = response.status_code
                if 200 <= status < 300:
                    return _decode_response(response, response_model, allow_empty=allow_empty, read_only=read_only)
                error = _status_error(status, read_only=read_only)
                retryable = status in _RETRY_STATUS
                delay = _retry_delay(response.headers.get("retry-after", ""), 0.5 * attempt)

            if not retryable or attempt > retries or delay > wait_remaining:
                raise error
            logger.debug(
                "%s attempt=%d delay_seconds=%.1f",
                event(
                    "plane_read",
                    "retrying",
                    client=self._client_label,
                    upstream=self._upstream_label,
                    status=error.status_code,
                    reason=plane_outcome(error),
                ),
                attempt,
                delay,
            )
            await asyncio.sleep(delay)
            wait_remaining -= delay
            attempt += 1

    # --- list endpoints ----------------------------------------------------

    def _fetcher(self, path: str) -> PageFetcher:
        async def fetch(params: PageQuery) -> object:
            return await self._request("GET", path, params=params)

        return fetch

    async def list_all(
        self, path: str, *, params: PageQuery | None = None, deduplicate: bool = True
    ) -> list[dict[str, object]]:
        rows: list[dict[str, object]] = []
        async for page in iter_pages(self._fetcher(path), params=params, deduplicate=deduplicate):
            rows.extend(page)
        return rows

    async def list_projects(self) -> list[dict[str, object]]:
        return await self.list_all(PROJECTS)

    async def check_connection(self) -> None:
        """Read one page, even on a large workspace. Never return project data."""
        data = await self._request("GET", PROJECTS, params={"per_page": 1})
        if not isinstance(data, dict) or not isinstance(data.get("results"), list):
            raise PlaneResponseError(200, "unexpected projects response: expected a paginated collection")

    async def list_modules(self, project_id: str) -> list[Module]:
        rows = await self.list_all(MODULES.format(project_id=project_id))
        try:
            return [Module.model_validate(row) for row in rows]
        except ValidationError:
            raise PlaneResponseError(0, "unexpected module payload") from None

    async def list_states(self, project_id: str, *, deduplicate: bool = True) -> list[dict[str, object]]:
        return await self.list_all(STATES.format(project_id=project_id), deduplicate=deduplicate)

    async def list_labels(self, project_id: str) -> list[dict[str, object]]:
        return await self.list_all(LABELS.format(project_id=project_id))

    async def list_members(self, project_id: str) -> list[dict[str, object]]:
        return await self.list_all(PROJECT_MEMBERS.format(project_id=project_id))

    async def list_work_items(self, project_id: str) -> list[dict[str, object]]:
        return [row async for row in self.iter_work_items(project_id)]

    async def iter_work_items(self, project_id: str) -> AsyncIterator[dict[str, object]]:
        async for page in iter_pages(self._fetcher(WORK_ITEMS.format(project_id=project_id))):
            for row in page:
                yield row

    async def list_archived_work_items(self, project_id: str) -> list[dict[str, object]]:
        try:
            return await self.list_all(ARCHIVED_WORK_ITEMS.format(project_id=project_id))
        except PlaneUpstreamError as exc:
            if exc.status_code in (404, 405):
                raise ArchiveUnavailable(exc.status_code, "list archived work items") from exc
            raise

    async def list_comments(self, project_id: str, issue_id: str) -> list[dict[str, object]]:
        return await self.list_all(COMMENTS.format(project_id=project_id, issue_id=issue_id))

    # --- single resources --------------------------------------------------

    async def get_work_item(self, project_id: str, issue_id: str) -> WorkItem:
        return await self._request(
            "GET", WORK_ITEM.format(project_id=project_id, issue_id=issue_id), response_model=WorkItem
        )

    # --- writes --------------------------------------------------------------

    async def create_work_item(self, project_id: str, body: Mapping[str, object]) -> WorkItem:
        return await self._request(
            "POST", WORK_ITEMS.format(project_id=project_id), response_model=WorkItem, json=dict(body)
        )

    async def update_work_item(self, project_id: str, issue_id: str, body: Mapping[str, object]) -> WorkItem:
        return await self._request(
            "PATCH",
            WORK_ITEM.format(project_id=project_id, issue_id=issue_id),
            response_model=WorkItem,
            json=dict(body),
        )

    async def create_comment(self, project_id: str, issue_id: str, body: Mapping[str, object]) -> Comment:
        return await self._request(
            "POST",
            COMMENTS.format(project_id=project_id, issue_id=issue_id),
            response_model=Comment,
            json=dict(body),
        )

    async def archive_work_item(self, project_id: str, issue_id: str) -> WorkItem:
        return await self._change_archive("POST", project_id, issue_id, "archive this work item")

    async def restore_archived_work_item(self, project_id: str, issue_id: str) -> WorkItem:
        return await self._change_archive("DELETE", project_id, issue_id, "restore this work item")

    async def _change_archive(self, method: str, project_id: str, issue_id: str, operation: str) -> WorkItem:
        path = ARCHIVE.format(project_id=project_id, issue_id=issue_id)
        try:
            await self._request(method, path, allow_empty=True)
        except PlaneUpstreamError as exc:
            if exc.status_code in (404, 405):
                raise ArchiveUnavailable(exc.status_code, operation) from exc
            if method == "POST" and isinstance(exc, PlaneValidationError):
                raise PlaneValidationError(
                    exc.status_code,
                    "archive request rejected; check that the item is in a completed or cancelled state",
                ) from exc
            raise
        context = f"Plane accepted the request to {operation} ({issue_id})"
        try:
            item = await self.get_work_item(project_id, issue_id)
        except PlaneUpstreamError as exc:
            raise WriteVerificationFailed(
                f"{context}, but verification failed: {exc}. Check Plane before retrying."
            ) from exc
        archived_at = item.archived_at
        if (
            item.id != issue_id
            or "archived_at" not in item.model_fields_set
            or (archived_at is not None and not archived_at.strip())
        ):
            raise WriteVerificationFailed(
                f"{context}, but read-back did not establish its archive status. Check Plane before retrying."
            )
        is_archived = archived_at is not None
        if is_archived != (method == "POST"):
            status = "archived" if is_archived else "active"
            raise ArchiveNotApplied(f"{context}, but read-back confirms it is still {status}.")
        return item

    # --- module membership ---------------------------------------------------

    async def get_module(self, project_id: str, module_id: str) -> Module:
        path = MODULES.format(project_id=project_id) + f"{module_id}/"
        module = await self._request("GET", path, response_model=Module)
        if module.id != module_id:
            raise PlaneResponseError(0, "unexpected module payload: ID does not match the request")
        return module

    async def _iter_module_members(
        self, project_id: str, module_id: str
    ) -> AsyncIterator[tuple[str, dict[str, object]]]:
        """Deduplicate work item IDs even when relation IDs differ."""
        path = MODULE_ISSUES.format(project_id=project_id, module_id=module_id)
        seen: set[str] = set()
        async for page in iter_pages(self._fetcher(path)):
            for row in page:
                issue_id = _module_work_item_id(row)
                if issue_id not in seen:
                    seen.add(issue_id)
                    yield issue_id, row

    async def iter_module_work_items(self, project_id: str, module_id: str) -> AsyncIterator[WorkItem]:
        async for issue_id, row in self._iter_module_members(project_id, module_id):
            if "issue" in row:
                item = await self.get_work_item(project_id, issue_id)
                if item.id != issue_id:
                    raise PlaneResponseError(0, "unexpected work item payload: ID does not match the request")
            else:
                item = WorkItem.model_validate(row)
            yield item

    async def list_module_work_item_ids(
        self, project_id: str, module_id: str, *, wanted: Set[str] | None = None
    ) -> list[str]:
        """Read membership IDs without hydrating items; stop once all wanted IDs are found."""
        remaining = set(wanted) if wanted is not None else None
        if remaining is not None and not remaining:
            return []
        ids = []
        async for issue_id, _ in self._iter_module_members(project_id, module_id):
            if remaining is None:
                ids.append(issue_id)
            elif issue_id in remaining:
                ids.append(issue_id)
                remaining.remove(issue_id)
                if not remaining:
                    break
        return ids

    async def add_work_item_to_module(self, project_id: str, module_id: str, issue_id: str) -> None:
        """Add a work item to a module through the membership relation."""
        path = MODULE_ISSUES.format(project_id=project_id, module_id=module_id)
        await self._request("POST", path, allow_empty=True, json={"issues": [issue_id]})

    async def remove_work_item_from_module(self, project_id: str, module_id: str, issue_id: str) -> None:
        """Remove a module membership without deleting the work item."""
        path = MODULE_ISSUE.format(project_id=project_id, module_id=module_id, issue_id=issue_id)
        await self._request("DELETE", path, allow_empty=True)

    async def delete_work_item(self, project_id: str, issue_id: str) -> None:
        """Send the DELETE; the service checks the outcome with a separate GET."""
        await self._request("DELETE", WORK_ITEM.format(project_id=project_id, issue_id=issue_id), allow_empty=True)


def _decode_response(
    response: httpx2.Response,
    model: type[PlaneModel] | None,
    *,
    allow_empty: bool,
    read_only: bool,
) -> object:
    if response.status_code == 204 or not response.content:
        if allow_empty:
            return None
        reason = "expected a JSON response but received an empty body"
    else:
        try:
            data: object = response.json()
        except (ValueError, RecursionError):
            reason = "received malformed JSON"
        else:
            if model is None:
                return data
            try:
                return model.model_validate(data)
            except ValidationError:
                reason = "received an unexpected JSON payload"
    if read_only:
        raise PlaneResponseError(response.status_code, reason)
    raise PlaneWriteUnconfirmed(response.status_code, reason)


def _module_work_item_id(row: Mapping[str, object]) -> str:
    # A relation row carries `issue` (ID or object); a work-item row uses `id`.
    issue = row.get("issue", row.get("id"))
    if isinstance(issue, dict):
        issue = issue.get("id")
    if not isinstance(issue, str) or not issue.strip():
        raise PlaneResponseError(0, "unexpected module membership payload: missing work item ID")
    return issue
