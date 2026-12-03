"""Setup → *Projects*: defaults for new projects.

**Turnaround** (`projects.turnaround_days`, default 60): a new project's
desired date is its in date plus this many days. The lab changes it with its
workload, so it lives in Setup rather than in the code (2026-12; it was a
fixed 90 days, then 60). Used by the sample import (the wizard pre-fills
today + turnaround, and an empty desired date becomes in date + turnaround)
and by *new project* on a submitter page.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import TYPE_CHECKING, Any

from sams_web.setup_sections import SETUP_SECTION_PROJECTS

if TYPE_CHECKING:
    from sams_web.setup_store import SetupStore


DEFAULT_TURNAROUND_DAYS = 60
MIN_TURNAROUND_DAYS = 1
MAX_TURNAROUND_DAYS = 730


class ProjectSettingsStore:
    """Setup section `projects`: `{"turnaround_days": 60}`."""

    section_key = SETUP_SECTION_PROJECTS

    def __init__(self, setup_store: "SetupStore") -> None:
        self._store = setup_store

    def load(self) -> dict[str, int]:
        raw = self._store.get_section(self.section_key, default={})
        value = raw.get("turnaround_days") if isinstance(raw, dict) else None
        try:
            days = int(value)
        except (TypeError, ValueError):
            days = DEFAULT_TURNAROUND_DAYS
        return {"turnaround_days": min(max(days, MIN_TURNAROUND_DAYS), MAX_TURNAROUND_DAYS)}

    def turnaround_days(self) -> int:
        return self.load()["turnaround_days"]

    def desired_date(self, in_date: date) -> date:
        """The default desired date of a project that came in on `in_date`."""
        return in_date + timedelta(days=self.turnaround_days())

    def update(self, payload: dict[str, Any]) -> dict[str, int]:
        text = str(payload.get("turnaround_days") or "").strip()
        try:
            days = int(text)
        except ValueError:
            raise ValueError("Enter the turnaround as a whole number of days, e.g. 60.") from None
        if not MIN_TURNAROUND_DAYS <= days <= MAX_TURNAROUND_DAYS:
            raise ValueError(
                f"The turnaround must be between {MIN_TURNAROUND_DAYS} and {MAX_TURNAROUND_DAYS} days"
                f" (you entered {days})."
            )
        raw = self._store.get_section(self.section_key, default={})
        cleaned = {**(raw if isinstance(raw, dict) else {}), "turnaround_days": days}
        self._store.set_section(self.section_key, cleaned)
        return {"turnaround_days": days}
