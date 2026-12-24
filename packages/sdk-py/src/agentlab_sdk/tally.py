"""TallyGraph clients preserve exact values and use the host's action key."""
from __future__ import annotations

from typing import Any, Callable, Generic, TypeVar
from urllib.parse import quote

_T = TypeVar("_T")
Json = dict[str, Any]


def _segment(value: str) -> str:
    if not value or value in {".", ".."} or "/" in value:
        raise ValueError("Expected a single TallyGraph identifier")
    return quote(value, safe="")


class Tally(Generic[_T]):
    """One transport for both the synchronous and asynchronous clients.

    Periods are [start, end). Always retain the original request, plan ID and
    caller-provided key together. Reuse all three when recovering a lost response.
    """

    def __init__(self, request: Callable[..., _T]) -> None:
        self._request = request

    def catalog(self, *, history: bool = False) -> _T:
        return self._request("GET", "/api/tally/catalog", params={"history": history})

    def release(self, uid: str) -> _T:
        return self._request("GET", f"/api/tally/releases/{_segment(uid)}")

    def resolve(self, text: str, *, release_id: str | None = None, source_ids: list[str] | None = None) -> _T:
        return self._request("POST", "/api/tally/resolve",
                             json={"text": text, "release_id": release_id, "source_ids": source_ids or []})

    def plan(self, request: Json) -> _T:
        return self._request("POST", "/api/tally/plan", json=request)

    def execute(self, request: Json, *, plan_id: str, key: str, allow_partial: bool = False) -> _T:
        return self._request("POST", "/api/tally/execute", json={
            "request": request, "plan_id": plan_id, "key": key, "allow_partial": allow_partial})

    def read(self, uid: str) -> _T:
        return self._request("GET", f"/api/tally/records/{_segment(uid)}")

    def verify(self, uid: str) -> _T:
        return self._request("POST", f"/api/tally/records/{_segment(uid)}/verify", json={})

    def overlap(self, uid: str, ids: list[str]) -> _T:
        return self._request("POST", f"/api/tally/records/{_segment(uid)}/overlap", json={"ids": ids})

    def reanalyze(self, request: Json, *, key: str) -> _T:
        return self._request("POST", "/api/tally/reanalyze", json={"request": request, "key": key})

    def plan_supplement(self, uid: str, options: Json) -> _T:
        return self._request("POST", f"/api/tally/records/{_segment(uid)}/supplement/plan", json=options)

    def supplement(self, uid: str, options: Json, *, plan_id: str, key: str) -> _T:
        return self._request("POST", f"/api/tally/records/{_segment(uid)}/supplement",
                             json={"options": options, "plan_id": plan_id, "key": key})

    def leads(self, uid: str) -> _T:
        return self._request("GET", f"/api/tally/records/{_segment(uid)}/investigations")

    def plan_investigation(self, request: Json) -> _T:
        return self._request("POST", "/api/tally/investigations/plan", json=request)

    def investigate(self, request: Json, *, plan_id: str, key: str) -> _T:
        return self._request("POST", "/api/tally/investigations",
                             json={"request": request, "plan_id": plan_id, "key": key})

    def versions(self, request: Json, *, key: str) -> _T:
        return self._request("POST", "/api/tally/versions", json={"request": request, "key": key})
