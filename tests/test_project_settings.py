"""Setup → Projects: the turnaround that sets a new project's desired date,
used by the sample import and by *new project* on a submitter page."""
from __future__ import annotations

from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from sams_web.dependencies import get_service
from sams_web.main import app
from sams_web.models import Base, Project, Submitter
from sams_web.project_settings import (
    DEFAULT_TURNAROUND_DAYS,
    MAX_TURNAROUND_DAYS,
    ProjectSettingsStore,
)
from sams_web.sample_import import commit
from sams_web.services import SamsService, TextSanitizer
from sams_web.setup_store import SetupStore
from sams_web.thresholds import ThresholdStore


@pytest.fixture()
def setup_store(tmp_path: Path) -> SetupStore:
    return SetupStore(tmp_path / "setup.json")


def test_default_is_60_days(setup_store):
    store = ProjectSettingsStore(setup_store)
    assert DEFAULT_TURNAROUND_DAYS == 60
    assert store.turnaround_days() == 60
    assert store.desired_date(date(2026, 12, 3)) == date(2027, 2, 1)


def test_update_is_saved_and_used(setup_store):
    store = ProjectSettingsStore(setup_store)
    assert store.update({"turnaround_days": " 45 "}) == {"turnaround_days": 45}
    assert ProjectSettingsStore(setup_store).desired_date(date(2026, 12, 3)) == date(2027, 1, 17)


@pytest.mark.parametrize("typed", ["", "abc", "4.5", "0", str(MAX_TURNAROUND_DAYS + 1)])
def test_update_refuses_bad_values(setup_store, typed):
    with pytest.raises(ValueError):
        ProjectSettingsStore(setup_store).update({"turnaround_days": typed})
    assert ProjectSettingsStore(setup_store).turnaround_days() == DEFAULT_TURNAROUND_DAYS


def test_stored_nonsense_falls_back_or_clamps(setup_store):
    setup_store.set_section("projects", {"turnaround_days": "x"})
    assert ProjectSettingsStore(setup_store).turnaround_days() == DEFAULT_TURNAROUND_DAYS
    setup_store.set_section("projects", {"turnaround_days": 99999})
    assert ProjectSettingsStore(setup_store).turnaround_days() == MAX_TURNAROUND_DAYS


# ---- Used by the import ----------------------------------------------------

class _Repo:
    def __init__(self) -> None:
        self.created: dict | None = None

    get_project_types = get_research_values = get_report_types = get_advisors = staticmethod(lambda: [])

    def create_project(self, payload):
        self.created = payload
        return SimpleNamespace(project_nr=7)


def _resolve(project_input: dict, store: ProjectSettingsStore) -> dict:
    repo = _Repo()
    commit._resolve_project(
        repo,
        SimpleNamespace(flush=lambda: None),
        {"project": project_input},
        project_name="P",
        user_nr=1,
        invoice_nr=None,
        today=date(2026, 12, 3),
        sanitizer=TextSanitizer,
        turnaround=store,
    )
    assert repo.created is not None
    return repo.created


def test_import_empty_desired_date_is_in_date_plus_turnaround(setup_store):
    store = ProjectSettingsStore(setup_store)
    store.update({"turnaround_days": "30"})
    created = _resolve({"in_date": "2026-11-01", "desired_date": ""}, store)
    assert created["desired_date"] == date(2026, 12, 1)


def test_import_keeps_a_typed_desired_date(setup_store):
    created = _resolve({"in_date": "2026-11-01", "desired_date": "2027-05-05"}, ProjectSettingsStore(setup_store))
    assert created["desired_date"] == date(2027, 5, 5)


# ---- Used by "new project" on a submitter page -----------------------------

def test_new_project_route_uses_turnaround(setup_store):
    engine = create_engine(
        "sqlite+pysqlite:///:memory:", future=True,
        connect_args={"check_same_thread": False}, poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, autoflush=False, class_=Session)()
    service = SamsService(session, threshold_store=ThresholdStore(setup_store), setup_store=setup_store)
    session.add(Submitter(user_nr=1, last_name="Miller"))
    session.commit()
    ProjectSettingsStore(setup_store).update({"turnaround_days": "21"})

    app.dependency_overrides[get_service] = lambda: service
    try:
        response = TestClient(app).post(
            "/projects/new", data={"user_nr": "1", "project": "New one"}, follow_redirects=False
        )
    finally:
        app.dependency_overrides.pop(get_service, None)
    assert response.status_code == 303
    project = session.query(Project).one()

    def as_date(value):  # SQLite may hand back a datetime
        return value.date() if hasattr(value, "date") else value

    assert (as_date(project.desired_date) - as_date(project.in_date)).days == 21
