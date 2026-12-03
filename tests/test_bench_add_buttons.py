"""+ Prep on Lab → Preparation and + Target on Lab → Graphitization: the
shared add routes send the operator back to the bench with the new record
loaded, and every new preparation / target carries its flags' defaults."""
from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from sams_web.dependencies import get_service
from sams_web.main import app
from sams_web.models import Base, Preparation, Project, Sample, Submitter, Target
from sams_web.repositories import NEW_PREPARATION_FLAGS, NEW_TARGET_FLAGS
from sams_web.services import SamsService
from sams_web.setup_store import SetupStore
from sams_web.thresholds import ThresholdStore


class _StubService:
    def __init__(self) -> None:
        self.calls: list[tuple[int, int]] = []

    def create_next_target_for_sample_prep(self, sample_nr: int, prep_nr: int) -> int:
        self.calls.append((sample_nr, prep_nr))
        return 3

    def create_next_prep_for_sample(self, sample_nr: int) -> tuple[int, int]:
        self.calls.append((sample_nr, 0))
        return 4, 1


def _post(return_to: str | None, path: str = "add-target", **extra: str):
    service = _StubService()
    app.dependency_overrides[get_service] = lambda: service
    try:
        data = {"prep_nr": "2", **extra}
        if return_to is not None:
            data["return_to"] = return_to
        response = TestClient(app).post(
            f"/samples/48211/{path}", data=data, follow_redirects=False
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


def test_prep_bench_return_loads_new_prep_on_bench():
    service, response = _post("prep_bench", "add-preparation", show_on_hold="true")
    assert service.calls == [(48211, 0)]
    assert response.status_code == 303
    location = response.headers["location"]
    assert location.startswith("/lab/preparation?")
    assert "show_on_hold=true" in location
    assert "bench_sample_nr=48211" in location
    assert "bench_prep_nr=4" in location
    assert "bench_notice=" in location


def test_other_prep_returns_unchanged():
    _, response = _post("preparation", "add-preparation")
    assert response.headers["location"] == "/samples/48211/preparations/4"
    _, response = _post(None, "add-preparation")
    assert response.headers["location"].startswith("/samples/48211?created=prep")


# ---- Flags of new records -------------------------------------------------

@pytest.fixture()
def service(tmp_path: Path) -> SamsService:
    engine = create_engine(
        "sqlite+pysqlite:///:memory:", future=True,
        connect_args={"check_same_thread": False}, poolclass=StaticPool,  # routes run in a worker thread
    )
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, autoflush=False, class_=Session)()
    setup_store = SetupStore(tmp_path / "setup.json")
    svc = SamsService(session, threshold_store=ThresholdStore(setup_store), setup_store=setup_store)
    session.add(Submitter(user_nr=1, last_name="Miller"))
    session.add(Project(project_nr=10, user_nr=1, project="P", in_date=date(2026, 1, 1), desired_date=date(2026, 4, 1)))
    session.add(Sample(sample_nr=100, project_nr=10, user_label="S100"))
    session.commit()
    return svc


def test_flag_defaults_are_the_table_defaults():
    # preparation_t / target_t column defaults (db_dmams, 2026-12).
    assert NEW_PREPARATION_FLAGS == {"stop": 0, "p_no_leftover": 0}
    assert NEW_TARGET_FLAGS == {"stop": 0, "combustion": 0, "editallowed": 1}


def test_new_prep_and_target_carry_flag_defaults(service):
    prep_nr, target_nr = service.create_next_prep_for_sample(100)
    extra_target_nr = service.create_next_target_for_sample_prep(100, prep_nr)
    session = service.session
    session.expire_all()  # read back what was stored, not the objects in memory
    prep = session.get(Preparation, (100, prep_nr))
    for field, value in NEW_PREPARATION_FLAGS.items():
        assert int(getattr(prep, field)) == value, field
    for nr in (target_nr, extra_target_nr):
        target = session.get(Target, (100, prep_nr, nr))
        assert target is not None
        for field, value in NEW_TARGET_FLAGS.items():
            assert int(getattr(target, field)) == value, (nr, field)


def _targets_of(service: SamsService, prep_nr: int) -> list[Target]:
    service.session.expire_all()
    return list(service.session.scalars(
        select(Target).where(Target.sample_nr == 100, Target.prep_nr == prep_nr).order_by(Target.target_nr)
    ))


@pytest.mark.parametrize("return_to", ["prep_bench", "preparation", None])
def test_every_plus_prep_button_creates_the_prep_with_target_1(service, return_to):
    """Bench, preparation page and sample page all post to add-preparation;
    each new preparation comes with exactly one target, #1, flags set."""
    app.dependency_overrides[get_service] = lambda: service
    try:
        client = TestClient(app)
        for expected_prep_nr in (1, 2):
            data = {"return_to": return_to} if return_to else {}
            response = client.post("/samples/100/add-preparation", data=data, follow_redirects=False)
            assert response.status_code == 303
            targets = _targets_of(service, expected_prep_nr)
            assert [t.target_nr for t in targets] == [1]
            for field, value in NEW_TARGET_FLAGS.items():
                assert int(getattr(targets[0], field)) == value, field
    finally:
        app.dependency_overrides.pop(get_service, None)
