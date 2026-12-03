"""+ Target on Lab → Graphitization: the shared add-target route sends the
operator back to the bench with the new target loaded."""
from __future__ import annotations

from fastapi.testclient import TestClient

from sams_web.dependencies import get_service
from sams_web.main import app


class _StubService:
    def __init__(self) -> None:
        self.calls: list[tuple[int, int]] = []

    def create_next_target_for_sample_prep(self, sample_nr: int, prep_nr: int) -> int:
        self.calls.append((sample_nr, prep_nr))
        return 3


def _post(return_to: str | None):
    service = _StubService()
    app.dependency_overrides[get_service] = lambda: service
    try:
        data = {"prep_nr": "2"}
        if return_to is not None:
            data["return_to"] = return_to
        response = TestClient(app).post(
            "/samples/48211/add-target", data=data, follow_redirects=False
        )
    finally:
        app.dependency_overrides.pop(get_service, None)
    return service, response


def test_graph_bench_return_loads_new_target_on_bench():
    service, response = _post("graph_bench")
    assert service.calls == [(48211, 2)]
    assert response.status_code == 303
    location = response.headers["location"]
    assert location.startswith("/lab/graphitization?")
    assert "graph_sample_nr=48211" in location
    assert "graph_prep_nr=2" in location
    assert "graph_target_nr=3" in location
    assert "graph_notice=" in location


def test_other_returns_unchanged():
    _, response = _post("target")
    assert response.headers["location"] == "/samples/48211/preparations/2/targets/3"
    _, response = _post(None)
    assert response.headers["location"].startswith("/samples/48211?created=target")
