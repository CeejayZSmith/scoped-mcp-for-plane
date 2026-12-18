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
from collections.abc import Mapping
from typing import Any

import httpx2

from app.config import Settings
from app.plane.errors import (
    ArchiveUnavailable,
    PlaneAuthError,
    PlaneNotFound,
    PlaneRateLimited,
    PlaneUpstreamError,
)
from app.plane.pagination import PER_PAGE_DEFAULT, PageFetcher, iter_pages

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
_RETRY_STATUS = frozenset({500, 502, 503, 504, 429})


def _message_from(response: httpx2.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return response.text[:500] or f"HTTP {response.status_code}"
    if isinstance(body, dict):
        for key in ("error", "detail", "message"):
            value = body.get(key)
            if isinstance(value, str):
                return value
    return str(body)[:500]


def classify_error(status_code: int, message: str) -> PlaneUpstreamError:
    if status_code in (401, 403):
        return PlaneAuthError(status_code, message)
    if status_code == 404:
        return PlaneNotFound(status_code, message)
    if status_code == 429:
        return PlaneRateLimited(status_code, message)
    return PlaneUpstreamError(status_code, message)


class PlaneClient:
    """One client per request, bound to a single token's Plane key."""

    def __init__(
        self,
        settings: Settings,
        *,
        api_key: str,
        transport: httpx2.AsyncBaseTransport | None = None,
    ) -> None:
        self._settings = settings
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
        )

    async def __aenter__(self) -> PlaneClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._http.aclose()

    def _url(self, path: str) -> str:
        return f"{self._settings.api_prefix}{path}"

    async def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        attempts = self._settings.request_retries + 1
        last: PlaneUpstreamError | None = None
        for attempt in range(attempts):
            try:
                response = await self._http.request(method, self._url(path), **kwargs)
            except httpx2.HTTPError as exc:
                last = PlaneUpstreamError(0, f"transport error: {exc}")
                logger.warning("plane request failed (attempt %d/%d): %s", attempt + 1, attempts, exc)
                if attempt + 1 < attempts:
                    await asyncio.sleep(0.2 * (attempt + 1))
                    continue
                raise last from exc

            if response.status_code < 400:
                if response.status_code == 204 or not response.content:
                    return None
                return response.json()

            error = classify_error(response.status_code, _message_from(response))
            if response.status_code in _RETRY_STATUS and attempt + 1 < attempts:
                retry_after = response.headers.get("retry-after")
                try:
                    delay = float(retry_after) if retry_after else 0.5 * (attempt + 1)
                except ValueError:
                    delay = 0.5 * (attempt + 1)
                logger.warning(
                    "plane returned %s, retrying in %.1fs (attempt %d/%d)",
                    response.status_code,
                    delay,
                    attempt + 1,
                    attempts,
                )
                await asyncio.sleep(delay)
                last = error
                continue
            raise error
        assert last is not None  # pragma: no cover - loop always raises or returns
        raise last

    # --- list endpoints ----------------------------------------------------

    def _fetcher(self, path: str) -> PageFetcher:
        async def fetch(params: Mapping[str, Any]) -> object:
            return await self._request("GET", path, params=dict(params))

        return fetch

    async def list_all(self, path: str, *, params: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        async for page in iter_pages(self._fetcher(path), params=params, per_page=PER_PAGE_DEFAULT):
            rows.extend(page)
        return rows

    async def list_projects(self) -> list[dict[str, Any]]:
        return await self.list_all(PROJECTS)

    async def check_connection(self) -> None:
        """Read one page, even on a large workspace. Never return project data."""
        data = await self._request("GET", PROJECTS, params={"per_page": 1})
        if not isinstance(data, dict) or not isinstance(data.get("results"), list):
            raise PlaneUpstreamError(200, "unexpected projects response")

    async def list_modules(self, project_id: str) -> list[dict[str, Any]]:
        return await self.list_all(MODULES.format(project_id=project_id))

    async def list_states(self, project_id: str) -> list[dict[str, Any]]:
        return await self.list_all(STATES.format(project_id=project_id))

    async def list_labels(self, project_id: str) -> list[dict[str, Any]]:
        return await self.list_all(LABELS.format(project_id=project_id))

    async def list_members(self, project_id: str) -> list[dict[str, Any]]:
        return await self.list_all(PROJECT_MEMBERS.format(project_id=project_id))

    async def list_work_items(self, project_id: str) -> list[dict[str, Any]]:
        return await self.list_all(WORK_ITEMS.format(project_id=project_id))

    async def list_archived_work_items(self, project_id: str) -> list[dict[str, Any]]:
        try:
            return await self.list_all(ARCHIVED_WORK_ITEMS.format(project_id=project_id))
        except PlaneUpstreamError as exc:
            if exc.status_code in (404, 405):
                raise ArchiveUnavailable(exc.status_code, "list archived work items") from exc
            raise

    async def list_comments(self, project_id: str, issue_id: str) -> list[dict[str, Any]]:
        return await self.list_all(COMMENTS.format(project_id=project_id, issue_id=issue_id))

    # --- single resources --------------------------------------------------

    async def get_work_item(self, project_id: str, issue_id: str) -> dict[str, Any]:
        result = await self._request("GET", WORK_ITEM.format(project_id=project_id, issue_id=issue_id))
        if not isinstance(result, dict):
            raise PlaneUpstreamError(0, "unexpected work item payload")
        return result

    # --- writes --------------------------------------------------------------

    async def create_work_item(self, project_id: str, body: Mapping[str, Any]) -> dict[str, Any]:
        result = await self._request("POST", WORK_ITEMS.format(project_id=project_id), json=dict(body))
        if not isinstance(result, dict):
            raise PlaneUpstreamError(0, "unexpected create response")
        return result

    async def update_work_item(self, project_id: str, issue_id: str, body: Mapping[str, Any]) -> dict[str, Any]:
        result = await self._request(
            "PATCH", WORK_ITEM.format(project_id=project_id, issue_id=issue_id), json=dict(body)
        )
        if not isinstance(result, dict):
            raise PlaneUpstreamError(0, "unexpected update response")
        return result

    async def create_comment(self, project_id: str, issue_id: str, body: Mapping[str, Any]) -> dict[str, Any]:
        result = await self._request("POST", COMMENTS.format(project_id=project_id, issue_id=issue_id), json=dict(body))
        if not isinstance(result, dict):
            raise PlaneUpstreamError(0, "unexpected comment response")
        return result

    async def archive_work_item(self, project_id: str, issue_id: str) -> dict[str, Any]:
        return await self._change_archive("POST", project_id, issue_id, "archive this work item")

    async def restore_archived_work_item(self, project_id: str, issue_id: str) -> dict[str, Any]:
        return await self._change_archive("DELETE", project_id, issue_id, "restore this work item")

    async def _change_archive(self, method: str, project_id: str, issue_id: str, operation: str) -> dict[str, Any]:
        path = ARCHIVE.format(project_id=project_id, issue_id=issue_id)
        try:
            await self._request(method, path)
        except PlaneUpstreamError as exc:
            if exc.status_code in (404, 405):
                raise ArchiveUnavailable(exc.status_code, operation) from exc
            raise
        return await self.get_work_item(project_id, issue_id)

    # --- module membership ---------------------------------------------------

    async def list_module_work_items(self, project_id: str, module_id: str) -> list[dict[str, Any]]:
        path = MODULE_ISSUES.format(project_id=project_id, module_id=module_id)
        items = []
        for row in await self.list_all(path):
            if "issue" not in row:
                items.append(row)
            else:
                issue_id = _module_work_item_id(row)
                if issue_id is None:
                    raise PlaneUpstreamError(0, "unexpected module membership payload: missing work item ID")
                items.append(await self.get_work_item(project_id, issue_id))
        return items

    async def list_module_work_item_ids(self, project_id: str, module_id: str) -> list[str]:
        """The ids of the work items in a module: the membership relation.

        Plane's v1 `module-issues/` list has been seen returning two shapes:

        * a *relation* row: ``{"id": <relation id>, "module": ..., "issue": <id or object>}``
          (the shape the add endpoint documents); and
        * a *work item* row: ``{"id": <issue id>, "name": ..., ...}``
          (the shape the list endpoint's own example shows).

        Reading only ``issue`` returns an empty list on the second shape, which
        makes a write that worked look like a write that failed (NOTES.md F10).
        This accepts both: `issue` when present, else the row's own `id`.
        """
        path = MODULE_ISSUES.format(project_id=project_id, module_id=module_id)
        rows = await self.list_all(path)
        return [issue_id for row in rows if (issue_id := _module_work_item_id(row)) is not None]

    async def add_work_item_to_module(self, project_id: str, module_id: str, issue_id: str) -> None:
        """Create the module↔issue relation. Membership is not an issue field."""
        path = MODULE_ISSUES.format(project_id=project_id, module_id=module_id)
        await self._request("POST", path, json={"issues": [issue_id]})

    async def remove_work_item_from_module(self, project_id: str, module_id: str, issue_id: str) -> None:
        """Delete the module↔issue relation. The work item itself is untouched."""
        path = MODULE_ISSUE.format(project_id=project_id, module_id=module_id, issue_id=issue_id)
        await self._request("DELETE", path)

    async def delete_work_item(self, project_id: str, issue_id: str) -> None:
        """Delete a work item.

        CE answers 204 and a later read answers 404. The caller re-reads to
        confirm the item is gone rather than trusting the status alone
        (NOTES.md, F8).
        """
        await self._request("DELETE", WORK_ITEM.format(project_id=project_id, issue_id=issue_id))


def _module_work_item_id(row: Mapping[str, Any]) -> str | None:
    issue = row.get("issue", row.get("id"))
    if isinstance(issue, dict):
        issue = issue.get("id")
    return issue if isinstance(issue, str) and issue else None
