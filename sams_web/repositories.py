"""Database repository classes for SAMS."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, Iterable

from sqlalchemy import String, and_, case, cast, delete, distinct, exists, false, func, or_, select, text, tuple_, union, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, selectinload

from sams_web.models import (
    EaCheck,
    QcSignoff,
    QcSignoffItem,
    Method,
    Preparation,
    Project,
    Sample,
    SampleType,
    Target,
    Submitter,
    calc_sample_table,
    calc_set_table,
    magazine_table,
    measprog_table,
)


# Narrowed *To prep* queues: dashboard / table key -> `sample_t.material`
# (exact value from `material_t`; "cremated bone" is a material of its own
# and is not in *To prep bone*). Shown under *To prep all* (`planned`).
TO_PREP_MATERIAL_QUEUES: dict[str, str] = {
    "to_prep_bone": "bone",
    "to_prep_tooth": "tooth",
}

# Standards (`sample_t.type`) left out of *Waiting for measurement* unless
# Lab → Analysis asks for them (*Include standards*). The dashboard count
# and bar always leave them out. Standards of the excluded projects (798
# CO2 HD has its own oxa / blanks) stay hidden either way.
WAITING_FOR_MEAS_STANDARD_TYPES: tuple[str, ...] = ("oxa2", "blank", "C1", "C2", "C3", "C6", "C7", "C8")
#: Sample numbers below this are standards (Waiting for measurement queue,
#: transfer to samples, magazine list).
FIRST_CUSTOMER_SAMPLE_NR = 10000

# Raw AMS databases by magazine prefix (ADR-0011): the AMS that measures a
# magazine writes its raw data into its own database. Same map as pyBATS'
# `AMS_SCHEMAS`.
AMS_RAW_SYSTEMS: dict[str, str] = {"MA": "db_dc14", "MB": "db_ac14"}


class RawDataError(Exception):
    """Reading the raw AMS data failed (ADR-0011). `code` is the MariaDB
    error number (None when the driver gave none), `detail` its message.
    `raw_currents.describe_problem` turns it into words for the operator."""

    def __init__(self, code: int | None, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail


#: Flags every new preparation / target is created with: the column defaults
#: of `preparation_t` / `target_t`, written explicitly. An unset mapped column
#: is INSERTed as NULL, which overrides the database default, and the lab
#: queues filter on `stop = 0`, so a NULL Discarded flag would drop the new
#: record out of every queue. Used by every + Prep / + Target button and the
#: sample import. `editallowed` 1 is what BATS finds on a target it has not
#: evaluated yet (13 772 of 13 992 unmeasured targets, 2026-12).
NEW_PREPARATION_FLAGS: dict[str, int] = {"stop": 0, "p_no_leftover": 0}
NEW_TARGET_FLAGS: dict[str, int] = {"stop": 0, "combustion": 0, "editallowed": 1}


class SamsRepository:
    """DB repository mirroring core `_dm.pas` data functions."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def list_submitters(self, query: str | None = None, limit: int | None = None) -> list[Submitter]:
        stmt = select(Submitter).order_by(
            case((Submitter.last_name.is_(None), 1), else_=0).asc(),
            Submitter.last_name.asc(),
            case((Submitter.first_name.is_(None), 1), else_=0).asc(),
            Submitter.first_name.asc(),
        )
        if query:
            like = f"%{query}%"
            stmt = stmt.where(
                Submitter.last_name.like(like)
                | Submitter.first_name.like(like)
                | Submitter.organisation.like(like)
                | Submitter.institute.like(like)
            )
        if limit is not None and limit > 0:
            stmt = stmt.limit(limit)
        return list(self.session.scalars(stmt))

    def get_submitter(self, user_nr: int) -> Submitter | None:
        return self.session.get(Submitter, user_nr)

    # `user_t.last_name` is latin1_swedish_ci, where `ä` sorts as its own
    # letter, so `hack` would not find `Häck`. Converting to a Unicode
    # collation folds case and accents (ä = a, é = e, ß = ss). The cast
    # rules out the index, which does not matter on ~3 000 rows.
    _FOLDED_LAST_NAME = "CONVERT(TRIM(user_t.last_name) USING utf8mb4) COLLATE utf8mb4_unicode_ci"
    _FOLDED_PARAM = "CONVERT(:{name} USING utf8mb4) COLLATE utf8mb4_unicode_ci"

    def find_submitter_nrs_by_last_name(self, name: str) -> list[int]:
        """Submitter numbers for a Magic Nav last-name lookup (`sub:meier`).

        Exact last-name matches win; only when there are none does a
        substring match apply. So `roth` opens the one *Roth* even though
        several *Rothe* records exist, while `häc` still finds *Häck*.
        Case and accents are ignored on MySQL; other dialects (the SQLite
        test database) fold case only.
        """
        needle = " ".join(name.split())
        if not needle:
            return []
        escaped = needle.replace("!", "!!").replace("%", "!%").replace("_", "!_")
        pattern = f"%{escaped}%"
        if self.session.get_bind().dialect.name == "mysql":
            exact_clause = text(
                f"{self._FOLDED_LAST_NAME} = {self._FOLDED_PARAM.format(name='needle')}"
            ).bindparams(needle=needle)
            like_clause = text(
                f"{self._FOLDED_LAST_NAME} LIKE {self._FOLDED_PARAM.format(name='pattern')} ESCAPE '!'"
            ).bindparams(pattern=pattern)
        else:
            folded = func.lower(func.trim(Submitter.last_name))
            exact_clause = folded == needle.lower()
            like_clause = folded.like(pattern.lower(), escape="!")
        for clause in (exact_clause, like_clause):
            nrs = list(
                self.session.scalars(
                    select(Submitter.user_nr).where(clause).order_by(Submitter.user_nr)
                )
            )
            if nrs:
                return nrs
        return []

    def get_adjacent_submitter_nrs(self, user_nr: int) -> tuple[int | None, int | None]:
        previous = self.session.scalar(
            select(func.max(Submitter.user_nr)).where(Submitter.user_nr < user_nr)
        )
        following = self.session.scalar(
            select(func.min(Submitter.user_nr)).where(Submitter.user_nr > user_nr)
        )
        return (
            int(previous) if previous is not None else None,
            int(following) if following is not None else None,
        )

    def get_submitter_stats(self) -> tuple[int, int]:
        total_count, max_user_nr = self.session.execute(
            select(
                func.count(Submitter.user_nr),
                func.max(Submitter.user_nr),
            )
        ).one()
        return int(total_count or 0), int(max_user_nr or 0)

    def create_submitter(self, payload: dict[str, Any]) -> Submitter:
        user = Submitter(**payload)
        self.session.add(user)
        self.session.flush()
        return user

    def list_projects_by_submitter(self, user_nr: int) -> list[Project]:
        stmt = (
            select(Project)
            .where(Project.user_nr == user_nr)
            .order_by(
                case((Project.in_date.is_(None), 1), else_=0).asc(),
                Project.in_date.desc(),
                Project.project_nr.desc(),
            )
        )
        return list(self.session.scalars(stmt))

    def project_sample_target_counts(self, project_nrs: list[int]) -> dict[int, dict[str, int]]:
        """Per project: its samples and its measured targets (a target with
        an FM or a C14 age), for the submitter's project table."""
        if not project_nrs:
            return {}
        counts = {nr: {"sample_count": 0, "measured_targets": 0} for nr in project_nrs}
        sample_rows = self.session.execute(
            select(Sample.project_nr, func.count())
            .where(Sample.project_nr.in_(project_nrs))
            .group_by(Sample.project_nr)
        )
        for project_nr, n in sample_rows:
            counts[project_nr]["sample_count"] = int(n)
        measured = or_(Target.fm.is_not(None), Target.c14_age.is_not(None))
        target_rows = self.session.execute(
            select(Sample.project_nr, func.count())
            .select_from(Target)
            .join(Sample, Sample.sample_nr == Target.sample_nr)
            .where(Sample.project_nr.in_(project_nrs), measured)
            .group_by(Sample.project_nr)
        )
        for project_nr, n in target_rows:
            counts[project_nr]["measured_targets"] = int(n)
        return counts

    def list_projects(
        self, query: str | None = None, limit: int | None = None
    ) -> list[Project]:
        stmt = select(Project).options(selectinload(Project.submitter)).order_by(
            case((Project.in_date.is_(None), 1), else_=0).asc(),
            Project.in_date.desc(),
            Project.project_nr.desc(),
        )
        if query:
            like = f"%{query}%"
            # Submitter columns need an explicit join — `selectinload` above
            # is a loader strategy, not a joined FROM clause.
            stmt = stmt.outerjoin(Project.submitter).where(
                Project.project.like(like)
                | Project.status.like(like)
                | Submitter.last_name.like(like)
                | Submitter.first_name.like(like)
                | Submitter.organisation.like(like)
                # A bare number is almost always a project number.
                | (
                    Project.project_nr == int(query.strip())
                    if query.strip().isdigit()
                    else false()
                )
            )
        if limit is not None and limit > 0:
            stmt = stmt.limit(limit)
        return list(self.session.scalars(stmt))

    def count_projects(self, query: str | None = None) -> int:
        stmt = select(func.count()).select_from(Project)
        if query:
            like = f"%{query}%"
            stmt = stmt.outerjoin(Project.submitter).where(
                Project.project.like(like)
                | Project.status.like(like)
                | Submitter.last_name.like(like)
                | Submitter.first_name.like(like)
                | Submitter.organisation.like(like)
                | (
                    Project.project_nr == int(query.strip())
                    if query.strip().isdigit()
                    else false()
                )
            )
        return int(self.session.scalar(stmt) or 0)

    def count_submitters(self, query: str | None = None) -> int:
        stmt = select(func.count()).select_from(Submitter)
        if query:
            like = f"%{query}%"
            stmt = stmt.where(
                Submitter.last_name.like(like)
                | Submitter.first_name.like(like)
                | Submitter.organisation.like(like)
                | Submitter.institute.like(like)
            )
        return int(self.session.scalar(stmt) or 0)

    def get_project(self, project_nr: int) -> Project | None:
        return self.session.get(Project, project_nr)

    def get_adjacent_project_nrs(self, project_nr: int) -> tuple[int | None, int | None]:
        previous = self.session.scalar(
            select(func.max(Project.project_nr)).where(Project.project_nr < project_nr)
        )
        following = self.session.scalar(
            select(func.min(Project.project_nr)).where(Project.project_nr > project_nr)
        )
        return (
            int(previous) if previous is not None else None,
            int(following) if following is not None else None,
        )

    def get_project_stats(self) -> tuple[int, int]:
        total_count, max_project_nr = self.session.execute(
            select(
                func.count(Project.project_nr),
                func.max(Project.project_nr),
            )
        ).one()
        return int(total_count or 0), int(max_project_nr or 0)

    def create_project(self, payload: dict[str, Any]) -> Project:
        project = Project(**payload)
        self.session.add(project)
        self.session.flush()
        return project

    def list_samples_by_project(self, project_nr: int) -> list[Sample]:
        stmt = (
            select(Sample)
            .where(Sample.project_nr == project_nr)
            .order_by(Sample.sample_nr.asc())
        )
        return list(self.session.scalars(stmt))

    def get_sample(self, sample_nr: int) -> Sample | None:
        return self.session.get(Sample, sample_nr)

    def get_adjacent_sample_nrs(self, sample_nr: int) -> tuple[int | None, int | None]:
        previous = self.session.scalar(
            select(func.max(Sample.sample_nr)).where(Sample.sample_nr < sample_nr)
        )
        following = self.session.scalar(
            select(func.min(Sample.sample_nr)).where(Sample.sample_nr > sample_nr)
        )
        return (
            int(previous) if previous is not None else None,
            int(following) if following is not None else None,
        )

    def get_sample_stats(self) -> tuple[int, int]:
        total_count, max_sample_nr = self.session.execute(
            select(
                func.count(Sample.sample_nr),
                func.max(Sample.sample_nr),
            )
        ).one()
        return int(total_count or 0), int(max_sample_nr or 0)

    def create_sample(self, payload: dict[str, Any]) -> Sample:
        sample = Sample(**payload)
        self.session.add(sample)
        self.session.flush()
        return sample

    def create_blank_prep(self, sample_nr: int, prep_nr: int = 1) -> Preparation:
        prep = Preparation(sample_nr=sample_nr, prep_nr=prep_nr, **NEW_PREPARATION_FLAGS)
        self.session.add(prep)
        self.session.flush()
        return prep

    def create_blank_target(self, sample_nr: int, prep_nr: int = 1, target_nr: int = 1) -> Target:
        target = Target(sample_nr=sample_nr, prep_nr=prep_nr, target_nr=target_nr, **NEW_TARGET_FLAGS)
        self.session.add(target)
        self.session.flush()
        return target

    def get_sample_details(self, sample_nr: int) -> dict[str, Any] | None:
        sample = self.get_sample(sample_nr)
        if sample is None:
            return None

        project = self.get_project(sample.project_nr) if sample.project_nr else None
        user = self.get_user(project.user_nr) if project and project.user_nr else None

        prep_stmt = (
            select(Preparation)
            .where(Preparation.sample_nr == sample_nr)
            .order_by(Preparation.prep_nr.asc())
        )
        target_stmt = (
            select(Target)
            .where(Target.sample_nr == sample_nr)
            .order_by(Target.prep_nr.asc(), Target.target_nr.asc())
        )
        preparations = list(self.session.scalars(prep_stmt))
        targets = list(self.session.scalars(target_stmt))

        return {
            "sample": sample,
            "project": project,
            "user": user,
            "preparations": preparations,
            "targets": targets,
        }

    def list_preparations_by_sample(self, sample_nr: int) -> list[Preparation]:
        stmt = (
            select(Preparation)
            .where(Preparation.sample_nr == sample_nr)
            .order_by(Preparation.prep_nr.desc())
        )
        return list(self.session.scalars(stmt))

    def list_preparations_by_samples(self, sample_nrs: list[int]) -> list[Preparation]:
        """Preparations of several samples in one query, in sample then
        prep order."""
        if not sample_nrs:
            return []
        stmt = (
            select(Preparation)
            .where(Preparation.sample_nr.in_(sample_nrs))
            .order_by(Preparation.sample_nr.asc(), Preparation.prep_nr.asc())
        )
        return list(self.session.scalars(stmt))

    def list_planned_queue_rows(self, show_on_hold: bool = False) -> list[dict[str, Any]]:
        return self._fetch_rows(self._sql_planned(show_on_hold=show_on_hold))

    def list_to_prep_queues(self, show_on_hold: bool = False) -> dict[str, list[dict[str, Any]]]:
        """The *To prep* queues: all unprepared samples (`planned`) and,
        under it, the same query narrowed to one material per
        `TO_PREP_MATERIAL_QUEUES` entry. Held samples follow the same
        switch in all of them."""
        queues = {"planned": self.list_planned_queue_rows(show_on_hold=show_on_hold)}
        for key, material in TO_PREP_MATERIAL_QUEUES.items():
            queues[key] = self._fetch_rows(
                self._sql_planned(show_on_hold=show_on_hold, by_material=True),
                {"material": material},
            )
        return queues

    def list_waiting_for_graph_queue_rows(self) -> list[dict[str, Any]]:
        return self._fetch_rows(self._sql_waiting_for_graph_table())

    def get_preparation(self, sample_nr: int, prep_nr: int) -> Preparation | None:
        stmt = select(Preparation).where(
            Preparation.sample_nr == sample_nr,
            Preparation.prep_nr == prep_nr,
        )
        return self.session.scalar(stmt)

    def get_adjacent_prep_nrs(self, sample_nr: int, prep_nr: int) -> tuple[int | None, int | None]:
        previous = self.session.scalar(
            select(func.max(Preparation.prep_nr)).where(
                Preparation.sample_nr == sample_nr,
                Preparation.prep_nr < prep_nr,
            )
        )
        following = self.session.scalar(
            select(func.min(Preparation.prep_nr)).where(
                Preparation.sample_nr == sample_nr,
                Preparation.prep_nr > prep_nr,
            )
        )
        return (
            int(previous) if previous is not None else None,
            int(following) if following is not None else None,
        )

    def get_preparation_stats(self, sample_nr: int) -> tuple[int, int]:
        total_count, max_prep_nr = self.session.execute(
            select(
                func.count(Preparation.prep_nr),
                func.max(Preparation.prep_nr),
            ).where(Preparation.sample_nr == sample_nr)
        ).one()
        return int(total_count or 0), int(max_prep_nr or 0)

    def count_targets_by_sample(self, sample_nr: int, prep_nr: int | None = None) -> int:
        stmt = select(func.count()).select_from(Target).where(Target.sample_nr == sample_nr)
        if prep_nr is not None:
            stmt = stmt.where(Target.prep_nr == prep_nr)
        return int(self.session.scalar(stmt) or 0)

    def count_project_preps_and_targets(self, project_nr: int) -> int:
        """Preparations plus targets of a project's samples (two counts,
        no rows loaded): decides whether the project page lists them."""
        samples = select(Sample.sample_nr).where(Sample.project_nr == project_nr)
        preps = self.session.scalar(
            select(func.count()).select_from(Preparation).where(Preparation.sample_nr.in_(samples))
        )
        targets = self.session.scalar(
            select(func.count()).select_from(Target).where(Target.sample_nr.in_(samples))
        )
        return int(preps or 0) + int(targets or 0)

    def list_targets_by_samples(self, sample_nrs: list[int]) -> list[Target]:
        """Targets of several samples in one query, in sample / prep / target order."""
        if not sample_nrs:
            return []
        stmt = (
            select(Target)
            .where(Target.sample_nr.in_(sample_nrs))
            .order_by(Target.sample_nr.asc(), Target.prep_nr.asc(), Target.target_nr.asc())
        )
        return list(self.session.scalars(stmt))

    def list_targets_by_sample(
        self,
        sample_nr: int,
        prep_nr: int | None = None,
        *,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[Target]:
        stmt = select(Target).where(Target.sample_nr == sample_nr)
        if prep_nr is not None:
            stmt = stmt.where(Target.prep_nr == prep_nr).order_by(Target.target_nr.asc())
        else:
            stmt = stmt.order_by(Target.prep_nr.asc(), Target.target_nr.asc())
        if offset > 0:
            stmt = stmt.offset(offset)
        if limit is not None and limit > 0:
            stmt = stmt.limit(limit)
        return list(self.session.scalars(stmt))

    def get_target(self, sample_nr: int, prep_nr: int, target_nr: int) -> Target | None:
        stmt = select(Target).where(
            Target.sample_nr == sample_nr,
            Target.prep_nr == prep_nr,
            Target.target_nr == target_nr,
        )
        return self.session.scalar(stmt)

    # ---- Target swap (ADR-0008) -------------------------------------------

    def swap_target_values(self, first: Target, second: Target, attributes: Iterable[str]) -> None:
        """Exchange the given attributes between two targets (flushed, not
        committed). Values are moved as they are; nothing is recomputed."""
        for name in attributes:
            first_value = getattr(first, name)
            setattr(first, name, getattr(second, name))
            setattr(second, name, first_value)
        self.session.flush()

    def count_calc_sample_rows(self, sample_nr: int, prep_nr: int, target_nr: int) -> int:
        c = calc_sample_table.c
        stmt = select(func.count()).select_from(calc_sample_table).where(
            c.sample_nr == sample_nr, c.prep_nr == prep_nr, c.target_nr == target_nr
        )
        return int(self.session.scalar(stmt) or 0)

    def swap_calc_sample_rows(self, first: tuple[int, int, int], second: tuple[int, int, int]) -> None:
        """Move BATS' evaluation rows (calc_sample_t) of two targets onto each
        other's key. The key is the primary key, so the first target's rows
        park on a key no target has (-1/-1/-1) while the second's move."""
        c = calc_sample_table.c
        parked = (-1, -1, -1)

        def move(source: tuple[int, int, int], dest: tuple[int, int, int]) -> None:
            self.session.execute(
                update(calc_sample_table)
                .where(c.sample_nr == source[0], c.prep_nr == source[1], c.target_nr == source[2])
                .values(sample_nr=dest[0], prep_nr=dest[1], target_nr=dest[2])
            )

        if self.count_calc_sample_rows(*parked):
            raise ValueError("calc_sample_t holds rows on the parking key -1/-1/-1; clear them in BATS first.")
        move(first, parked)
        move(second, first)
        move(parked, second)
        self.session.flush()

    def get_targets_for_batch_assignment(
        self,
        target_keys: Iterable[tuple[int, int, int]],
    ) -> list[Target]:
        keys = list(target_keys)
        if not keys:
            return []
        stmt = select(Target).where(
            tuple_(Target.sample_nr, Target.prep_nr, Target.target_nr).in_(keys)
        )
        return list(self.session.scalars(stmt))

    def get_adjacent_target_nrs(self, sample_nr: int, prep_nr: int, target_nr: int) -> tuple[int | None, int | None]:
        previous = self.session.scalar(
            select(func.max(Target.target_nr)).where(
                Target.sample_nr == sample_nr,
                Target.prep_nr == prep_nr,
                Target.target_nr < target_nr,
            )
        )
        following = self.session.scalar(
            select(func.min(Target.target_nr)).where(
                Target.sample_nr == sample_nr,
                Target.prep_nr == prep_nr,
                Target.target_nr > target_nr,
            )
        )
        return (
            int(previous) if previous is not None else None,
            int(following) if following is not None else None,
        )

    def get_target_stats(self, sample_nr: int, prep_nr: int) -> tuple[int, int]:
        total_count, max_target_nr = self.session.execute(
            select(
                func.count(Target.target_nr),
                func.max(Target.target_nr),
            ).where(
                Target.sample_nr == sample_nr,
                Target.prep_nr == prep_nr,
            )
        ).one()
        return int(total_count or 0), int(max_target_nr or 0)

    def list_targets_by_magazine(self, magazine_query: str) -> list[dict[str, Any]]:
        query = magazine_query.strip()
        if not query:
            return []

        stmt = (
            select(
                Target.position.label("position"),
                Target.sample_nr.label("sample_nr"),
                Target.prep_nr.label("prep_nr"),
                Target.target_nr.label("target_nr"),
                Sample.user_label.label("user_label"),
                Target.c14_age.label("c14_age"),
                Target.c14_age_sig.label("c14_age_sig"),
                Target.le_curr.label("le_curr"),
                Target.he_curr.label("he_curr"),
                Target.editallowed.label("editallowed"),
                Project.project_nr.label("project_nr"),
                Project.project.label("project"),
                Submitter.user_nr.label("user_nr"),
                Submitter.last_name.label("user_last_name"),
            )
            .select_from(Target)
            .join(Sample, Sample.sample_nr == Target.sample_nr, isouter=True)
            .join(Project, Project.project_nr == Sample.project_nr, isouter=True)
            .join(Submitter, Submitter.user_nr == Project.user_nr, isouter=True)
            .where(Target.magazine.is_not(None), func.lower(func.trim(Target.magazine)) == query.lower())
            .order_by(Target.position.asc(), Target.sample_nr.asc(), Target.prep_nr.asc(), Target.target_nr.asc())
        )
        rows = self.session.execute(stmt).mappings().all()
        return [dict(row) for row in rows]

    def _magazine_names(self):
        """Every magazine name: on a target or in `magazine_t` (a magazine
        still being planned may have no target yet)."""
        on_targets = select(Target.magazine.label("name")).where(
            Target.magazine.is_not(None), func.trim(Target.magazine) != ""
        )
        listed = select(magazine_table.c.name.label("name")).where(func.trim(magazine_table.c.name) != "")
        return union(on_targets, listed).subquery()

    def list_magazines(self) -> list[str]:
        names = self._magazine_names()
        stmt = select(names.c.name).order_by(names.c.name.asc())
        return [value for value in self.session.scalars(stmt) if value is not None]

    def _magazine_name_filter(self, names, find: str | None):
        """Names containing `find`, ignoring case (the legacy list's filter)."""
        text_ = (find or "").strip().lower()
        return func.lower(names.c.name).contains(text_, autoescape=True) if text_ else None

    def list_recent_magazines(self, limit: int, find: str | None = None) -> list[dict[str, Any]]:
        """The magazine list on Lab → Analysis: newest `magazine_t.last_changed`
        first (the database triggers stamp it on every change to the
        magazine's targets or sequence), like the legacy SAMS since two AMS
        made sorting by name useless. Magazines from before `magazine_t`
        existed (2023) have no date and come last.

        Target counts are grouped over `target_t` once and joined: there is
        no index on `target_t.magazine`, and joining the targets per
        magazine took ~15x longer (0.7 s for 200 magazines)."""
        names = self._magazine_names()
        counts = (
            select(
                Target.magazine.label("magazine"),
                func.count().label("target_count"),
                func.sum(case((or_(Target.fm.is_not(None), Target.c14_age.is_not(None)), 1), else_=0)).label(
                    "measured_targets"
                ),
            )
            .where(Target.magazine.is_not(None), Target.magazine != "")
            .group_by(Target.magazine)
            .subquery()
        )
        stmt = (
            select(
                names.c.name.label("magazine"),
                magazine_table.c.last_changed,
                func.coalesce(counts.c.target_count, 0).label("target_count"),
                func.coalesce(counts.c.measured_targets, 0).label("measured_targets"),
            )
            .select_from(names)
            .join(magazine_table, magazine_table.c.name == names.c.name, isouter=True)
            .join(counts, counts.c.magazine == names.c.name, isouter=True)
            .order_by(magazine_table.c.last_changed.desc(), names.c.name.desc())
            .limit(max(int(limit), 1))
        )
        condition = self._magazine_name_filter(names, find)
        if condition is not None:
            stmt = stmt.where(condition)
        rows = [dict(row) for row in self.session.execute(stmt).mappings()]
        transfer = self._magazine_transfer_counts([row["magazine"] for row in rows if row["measured_targets"]])
        for row in rows:
            row["customer_samples"], row["to_transfer"] = transfer.get(row["magazine"], (0, 0))
        return rows

    def _magazine_transfer_counts(self, magazines: list[str]) -> dict[str, tuple[int, int]]:
        """Per magazine: customer samples with a result in it, and how many of
        them have no result of their own yet (`sample_t.c14_age`). Nothing
        records a transfer, so "transferred" is derived from this; a
        re-measured sample still holding its old result counts as
        transferred. Only for the listed magazines: over all of `target_t`
        the join took 0.35 s."""
        if not magazines:
            return {}
        stmt = (
            select(
                Target.magazine,
                func.count(distinct(Target.sample_nr)),
                func.count(distinct(case((Sample.c14_age.is_(None), Target.sample_nr)))),
            )
            .join(Sample, Sample.sample_nr == Target.sample_nr)
            .where(
                Target.magazine.in_(magazines),
                Target.c14_age.is_not(None),
                Sample.sample_nr >= FIRST_CUSTOMER_SAMPLE_NR,
                or_(Sample.type.is_(None), Sample.type.not_in(WAITING_FOR_MEAS_STANDARD_TYPES)),
            )
            .group_by(Target.magazine)
        )
        return {str(name): (int(samples), int(todo)) for name, samples, todo in self.session.execute(stmt).all()}

    def count_magazines(self, find: str | None = None) -> int:
        """How many magazines `list_recent_magazines` could list without its limit."""
        names = self._magazine_names()
        stmt = select(func.count()).select_from(names)
        condition = self._magazine_name_filter(names, find)
        if condition is not None:
            stmt = stmt.where(condition)
        return int(self.session.scalar(stmt) or 0)

    def resolve_existing_magazine(self, magazine_query: str) -> str | None:
        query = magazine_query.strip()
        if not query:
            return None
        names = self._magazine_names()
        stmt = (
            select(names.c.name)
            .where(func.lower(func.trim(names.c.name)) == query.lower())
            .order_by(names.c.name.asc())
            .limit(1)
        )
        value = self.session.scalar(stmt)
        return str(value).strip() if value is not None else None

    # ---- Rename a magazine (ADR-0009, `magazine_rename.py`) -----------------

    MEASURED_TARGET_FIELDS = ("fm", "fm_sig", "c14_age", "c14_age_sig", "dc13", "le_curr", "he_curr")

    def magazine_usage(self, name: str) -> dict[str, Any]:
        """Where a magazine name is written, and whether it was measured."""
        measured = or_(
            *(getattr(Target, field).is_not(None) for field in self.MEASURED_TARGET_FIELDS),
            and_(Target.calcset.is_not(None), func.trim(Target.calcset) != ""),
            Target.editallowed == 2,
        )
        targets, measured_targets = self.session.execute(
            select(func.count(), func.coalesce(func.sum(case((measured, 1), else_=0)), 0)).where(Target.magazine == name)
        ).one()
        sequence = self.session.scalar(
            select(func.count()).select_from(measprog_table).where(measprog_table.c.magazine == name)
        )
        listed = self.session.scalar(
            select(func.count()).select_from(magazine_table).where(magazine_table.c.name == name)
        )
        calcsets = list(self.session.scalars(
            select(calc_set_table.c.calcset).where(calc_set_table.c.magazine == name).order_by(calc_set_table.c.calcset)
        ))
        return {
            "targets": int(targets or 0),
            "measured_targets": int(measured_targets or 0),
            "sequence": int(sequence or 0),
            "listed": int(listed or 0),
            "calcsets": calcsets,
        }

    def magazine_name_taken(self, name: str) -> str | None:
        """The stored spelling when any table already uses `name` as a
        magazine (upper / lower case not told apart), else None."""
        wanted = name.strip().lower()
        sources = (
            (Target.magazine, None),
            (measprog_table.c.magazine, measprog_table),
            (magazine_table.c.name, magazine_table),
            (calc_set_table.c.magazine, calc_set_table),
        )
        for column, table in sources:
            stmt = select(column).where(func.lower(func.trim(column)) == wanted).limit(1)
            if table is not None:
                stmt = stmt.select_from(table)
            found = self.session.scalar(stmt)
            if found is not None:
                return str(found).strip()
        return None

    def rename_magazine(self, old: str, new: str) -> dict[str, int]:
        """Write `new` wherever `old` is the magazine; no commit.

        The live database's triggers add `new` to `magazine_t` as soon as a
        sequence or target row changes, so the old name's row is then
        removed; a magazine with no rows at all gets its `magazine_t` row
        renamed instead (and on a database without the triggers too)."""
        sequence = self.session.execute(
            update(measprog_table).where(measprog_table.c.magazine == old).values(magazine=new)
        ).rowcount
        targets = self.session.execute(
            update(Target.__table__).where(Target.__table__.c.magazine == old).values(magazine=new)
        ).rowcount
        g = magazine_table.c
        if self.session.scalar(select(func.count()).select_from(magazine_table).where(g.name == new)):
            self.session.execute(delete(magazine_table).where(g.name == old))
        else:
            self.session.execute(
                update(magazine_table).where(g.name == old).values(name=new, last_changed=func.now())
            )
        self.session.flush()
        self.session.expire_all()
        return {"sequence": int(sequence or 0), "targets": int(targets or 0)}

    # ---- Raw AMS currents (ADR-0011, `raw_currents.py`) ---------------------

    RAW_CURRENTS_PROCEDURE = "ams_raw_currents"
    RAW_CALL_LOCK_SECONDS = 5
    RAW_CALL_MAX_SECONDS = 15

    def raw_currents_for_magazine(self, magazine: str) -> list[dict[str, Any]]:
        """LE / HE currents of a magazine's targets from the raw database of
        its AMS, through the `ams_raw_currents` procedure
        (docs/sql/0011_ams_raw_currents.sql). Reads only.

        The **only** place the app touches the raw databases. They may be
        missing, locked or unreadable at any time, so: the call is limited
        in time (a locked or slow table ends in an error after seconds,
        never a hanging request), and every database error is rolled back
        and raised as `RawDataError` with its MariaDB code, which the
        caller turns into a message."""
        sql = text(
            f"SET STATEMENT lock_wait_timeout={self.RAW_CALL_LOCK_SECONDS},"
            f" max_statement_time={self.RAW_CALL_MAX_SECONDS}"
            f" FOR CALL {self.RAW_CURRENTS_PROCEDURE}(:magazine)"
        )
        try:
            result = self.session.execute(sql, {"magazine": magazine})
            rows = [dict(row) for row in result.mappings().all()] if result.returns_rows else []
        except DBAPIError as exc:
            self.session.rollback()
            orig = exc.orig
            args = getattr(orig, "args", ()) or ()
            code = args[0] if args and isinstance(args[0], int) else None
            detail = str(args[1]) if len(args) > 1 else str(orig or exc)
            raise RawDataError(code, detail) from exc
        return rows

    def set_target_currents(self, changes: list[dict[str, Any]]) -> int:
        """Write LE / HE currents onto targets; no commit. Each change names
        the target and only the fields to write (`le_curr`, `he_curr`)."""
        written = 0
        table = Target.__table__
        for change in changes:
            values = {key: change[key] for key in ("le_curr", "he_curr") if key in change}
            if not values:
                continue
            written += self.session.execute(
                update(table)
                .where(
                    table.c.sample_nr == change["sample_nr"],
                    table.c.prep_nr == change["prep_nr"],
                    table.c.target_nr == change["target_nr"],
                )
                .values(**values)
            ).rowcount or 0
        self.session.flush()
        self.session.expire_all()
        return written

    # ---- Transfer results to samples (ADR-0002, `sample_transfer.py`) ------

    #: Target results a transfer reads (BATS-owned, ADR-0003: read only).
    TRANSFER_TARGET_FIELDS = (
        "fm", "fm_sig", "dc13", "c14_age", "c14_age_sig", "cal1s_min", "cal1s_max", "cal2s_min", "cal2s_max",
    )
    #: Sample columns a transfer writes.
    TRANSFER_SAMPLE_FIELDS = (
        "c14_age", "c14_age_sig", "av_fm", "av_fm_sig", "av_dc13", "cal1s_min", "cal1s_max", "cal2s_min", "cal2s_max",
    )

    def transfer_sources(self, magazine: str) -> list[dict[str, Any]]:
        """The samples measured in `magazine`, each with its stored results
        and **all** its targets (other preps, other magazines too), because a
        sample's result may be one of them or a mean of several."""
        sample_nrs = select(Target.sample_nr).where(Target.magazine == magazine).distinct()
        samples = self.session.execute(
            select(
                Sample.sample_nr, Sample.user_label, Sample.type,
                *(getattr(Sample, field) for field in self.TRANSFER_SAMPLE_FIELDS),
            )
            .where(Sample.sample_nr.in_(sample_nrs))
            .order_by(Sample.sample_nr)
        ).mappings().all()
        targets = self.session.execute(
            select(
                Target.sample_nr, Target.prep_nr, Target.target_nr, Target.magazine, Target.position,
                Target.stop, Target.editallowed, Target.calcset,
                *(getattr(Target, field) for field in self.TRANSFER_TARGET_FIELDS),
            )
            .where(Target.sample_nr.in_(sample_nrs))
            .order_by(Target.sample_nr, Target.prep_nr, Target.target_nr)
        ).mappings().all()
        by_sample: dict[int, list[dict[str, Any]]] = {}
        for target in targets:
            by_sample.setdefault(int(target["sample_nr"]), []).append(dict(target))
        return [
            {**dict(sample), "targets": by_sample.get(int(sample["sample_nr"]), [])}
            for sample in samples
        ]

    def set_sample_results(self, changes: list[dict[str, Any]]) -> int:
        """Write transferred results onto samples; no commit. Each change
        names the sample and the `TRANSFER_SAMPLE_FIELDS` to write (a None
        value clears the column)."""
        written = 0
        table = Sample.__table__
        for change in changes:
            values = {
                Sample.__mapper__.columns[field].name: change[field]
                for field in self.TRANSFER_SAMPLE_FIELDS
                if field in change
            }
            if not values:
                continue
            written += self.session.execute(
                update(table).where(table.c.sample_nr == change["sample_nr"]).values(**values)
            ).rowcount or 0
        self.session.flush()
        self.session.expire_all()
        return written

    def count_targets_by_prep(self, sample_nr: int) -> dict[int, int]:
        stmt = (
            select(Target.prep_nr, func.count(Target.target_nr))
            .where(Target.sample_nr == sample_nr)
            .group_by(Target.prep_nr)
        )
        return {int(prep_nr): int(count) for prep_nr, count in self.session.execute(stmt).all()}

    def get_dashboard_counts(self, show_on_hold: bool = False) -> dict[str, int]:
        to_prep = self.list_to_prep_queues(show_on_hold=show_on_hold)
        return {
            **{key: len(rows) for key, rows in to_prep.items()},
            "in_prep": self._count_rows(self._sql_in_prep()),
            "waiting_for_graph": self._count_rows(self._sql_waiting_for_graph()),
            "waiting_for_meas": self._count_rows(self._sql_waiting_for_meas()),
            "waiting_express": self._count_rows(self._sql_waiting_express()),
        }

    def get_dashboard_tables(self, show_on_hold: bool = False) -> dict[str, list[dict[str, Any]]]:
        # Order is the dashboard's display order (Queue Tables pills and
        # panels): express first, because those samples jump the queue.
        return {
            "waiting_express": self._fetch_rows(self._sql_waiting_express()),
            **self.list_to_prep_queues(show_on_hold=show_on_hold),
            "in_prep": self._fetch_rows(self._sql_in_prep()),
            "waiting_for_graph": self._fetch_rows(self._sql_waiting_for_graph_table()),
            "waiting_for_meas": self._fetch_rows(self._sql_waiting_for_meas()),
        }

    def get_standard_counts(self) -> dict[str, int]:
        return {
            "oxas": self._count_scalar(
                """
                SELECT COUNT(*)
                FROM target_t
                INNER JOIN sample_t ON sample_t.sample_nr = target_t.sample_nr
                INNER JOIN project_t ON sample_t.project_nr = project_t.project_nr
                INNER JOIN user_t ON project_t.user_nr = user_t.user_nr
                WHERE target_t.magazine IS NULL
                  AND target_t.graphitized IS NOT NULL
                  AND target_t.stop = 0
                  AND sample_t.type LIKE :sample_type
                  AND sample_t.user_label LIKE :user_label
                  AND user_t.user_nr = 129
                """,
                {"sample_type": "oxa%", "user_label": "oxa%"},
            ),
            "blanks": self._count_scalar(
                """
                SELECT COUNT(*)
                FROM target_t
                INNER JOIN sample_t ON sample_t.sample_nr = target_t.sample_nr
                INNER JOIN project_t ON sample_t.project_nr = project_t.project_nr
                INNER JOIN user_t ON project_t.user_nr = user_t.user_nr
                WHERE target_t.magazine IS NULL
                  AND target_t.graphitized IS NOT NULL
                  AND target_t.stop = 0
                  AND sample_t.type LIKE :sample_type
                  AND sample_t.user_label LIKE :user_label
                  AND user_t.user_nr = 129
                """,
                {"sample_type": "blank%", "user_label": "Phthalic%"},
            ),
            "pferde": self._count_scalar(
                """
                SELECT COUNT(*)
                FROM target_t
                INNER JOIN sample_t ON sample_t.sample_nr = target_t.sample_nr
                INNER JOIN project_t ON sample_t.project_nr = project_t.project_nr
                INNER JOIN user_t ON project_t.user_nr = user_t.user_nr
                WHERE target_t.magazine IS NULL
                  AND target_t.graphitized IS NOT NULL
                  AND target_t.stop = 0
                  AND project_t.project_nr = 748
                """
            ),
            "iaea_c6": self._count_scalar(
                """
                SELECT COUNT(*)
                FROM target_t
                INNER JOIN sample_t ON sample_t.sample_nr = target_t.sample_nr
                INNER JOIN project_t ON sample_t.project_nr = project_t.project_nr
                INNER JOIN user_t ON project_t.user_nr = user_t.user_nr
                WHERE target_t.magazine IS NULL
                  AND target_t.graphitized IS NOT NULL
                  AND target_t.stop = 0
                  AND sample_t.type LIKE :sample_type
                """,
                {"sample_type": "C6"},
            ),
            "iaea_c7": self._count_scalar(
                """
                SELECT COUNT(*)
                FROM target_t
                INNER JOIN sample_t ON sample_t.sample_nr = target_t.sample_nr
                INNER JOIN project_t ON sample_t.project_nr = project_t.project_nr
                INNER JOIN user_t ON project_t.user_nr = user_t.user_nr
                WHERE target_t.magazine IS NULL
                  AND target_t.graphitized IS NOT NULL
                  AND target_t.stop = 0
                  AND sample_t.type LIKE :sample_type
                """,
                {"sample_type": "C7"},
            ),
            "iaea_c8": self._count_scalar(
                """
                SELECT COUNT(*)
                FROM target_t
                INNER JOIN sample_t ON sample_t.sample_nr = target_t.sample_nr
                INNER JOIN project_t ON sample_t.project_nr = project_t.project_nr
                INNER JOIN user_t ON project_t.user_nr = user_t.user_nr
                WHERE target_t.magazine IS NULL
                  AND target_t.graphitized IS NOT NULL
                  AND target_t.stop = 0
                  AND sample_t.type LIKE :sample_type
                """,
                {"sample_type": "C8"},
            ),
        }

    # Material / fraction / type lists are alphabetical everywhere: the
    # legacy `indexnr` is insertion order and means nothing to an operator.
    def get_materials(self) -> list[str]:
        stmt = text("SELECT material FROM material_t ORDER BY material")
        return [row[0] for row in self.session.execute(stmt).all()]

    def get_fractions(self) -> list[str]:
        stmt = text("SELECT fraction FROM fraction_t ORDER BY fraction")
        return [row[0] for row in self.session.execute(stmt).all()]

    def get_methods(self) -> list[str]:
        stmt = select(Method.method).order_by(
            case((Method.indexnr.is_(None), 1), else_=0).asc(),
            Method.indexnr.asc(),
            Method.method.asc(),
        )
        return [row[0] for row in self.session.execute(stmt).all()]

    def get_sample_types(self) -> list[str]:
        stmt = select(SampleType.type).order_by(SampleType.type.asc())
        return [row[0] for row in self.session.execute(stmt).all()]

    def get_project_statuses(self) -> list[str]:
        stmt = text(
            """
            SELECT status
            FROM projectstatus_t
            ORDER BY
              CASE WHEN indexnr IS NULL THEN 1 ELSE 0 END ASC,
              indexnr ASC,
              status ASC
            """
        )
        return [row[0] for row in self.session.execute(stmt).all() if row[0] is not None]

    def get_project_types(self) -> list[str]:
        stmt = text(
            """
            SELECT type
            FROM projecttype_t
            ORDER BY
              CASE WHEN indexnr IS NULL THEN 1 ELSE 0 END ASC,
              indexnr ASC,
              type ASC
            """
        )
        return [row[0] for row in self.session.execute(stmt).all() if row[0] is not None]

    def search_table(
        self, table: str, fields: tuple[str, ...], phrase: str, limit: int
    ) -> list[dict[str, Any]]:
        """Rows of `table` whose `fields`, joined, contain `phrase`.

        `table` and `fields` come only from the static `SEARCH_CONTEXTS`
        registry in search.py, never from the request, so interpolating
        them is safe; the user's phrase is always a bound parameter.
        """
        stmt = text(
            f"""
            SELECT *
            FROM {table}
            WHERE CONCAT_WS(';',{",".join(fields)}) LIKE :phrase
            LIMIT :limit
            """
        )
        rows = self.session.execute(stmt, {"phrase": f"%{phrase}%", "limit": limit}).mappings().all()
        return [dict(row) for row in rows]

    def get_research_values(self) -> list[str]:
        stmt = text(
            """
            SELECT research
            FROM research_t
            ORDER BY
              CASE WHEN indexnr IS NULL THEN 1 ELSE 0 END ASC,
              indexnr ASC,
              research ASC
            """
        )
        return [row[0] for row in self.session.execute(stmt).all() if row[0] is not None]

    def get_report_types(self) -> list[str]:
        stmt = text(
            """
            SELECT type
            FROM reporttype_t
            ORDER BY
              CASE WHEN indexnr IS NULL THEN 1 ELSE 0 END ASC,
              indexnr ASC,
              type ASC
            """
        )
        return [row[0] for row in self.session.execute(stmt).all() if row[0] is not None]

    def get_advisors(self) -> list[str]:
        """Supervisors/advisors from `advisor_t`, used for `project_t.supervisor`."""
        stmt = text(
            """
            SELECT advisor
            FROM advisor_t
            ORDER BY
              CASE WHEN indexnr IS NULL THEN 1 ELSE 0 END ASC,
              indexnr ASC,
              advisor ASC
            """
        )
        return [row[0] for row in self.session.execute(stmt).all() if row[0] is not None]

    def find_projects_for_submitter(self, user_nr: int, limit: int = 60) -> list[Project]:
        """Projects already owned by a submitter, newest first.

        Feeds the import wizard's duplicate-project check: an operator
        importing a second batch for the same customer should be able to
        append to the running project instead of creating a near-duplicate.
        """
        stmt = (
            select(Project)
            .where(Project.user_nr == user_nr)
            .order_by(
                case((Project.in_date.is_(None), 1), else_=0).asc(),
                Project.in_date.desc(),
                Project.project_nr.desc(),
            )
            .limit(limit)
        )
        return list(self.session.scalars(stmt))

    def get_projects_in_progress(
        self,
        *,
        days_window: int = 300,
        include_internal: bool = False,
    ) -> list[dict[str, Any]]:
        safe_days_window = max(days_window, 1)
        cutoff_date = date.today() - timedelta(days=safe_days_window)
        stmt = text(
            """
            SELECT
              p.project,
              u.last_name,
              u.first_name,
              p.in_date,
              p.desired_date,
              p.project_nr,
              u.user_nr,
              COALESCE(sc.samples, 0) AS samples,
              COALESCE(pc.discPrep, 0) AS discPrep,
              COALESCE(pc.prepDone, 0) AS prepDone,
              COALESCE(tc.discTarget, 0) AS discTarget,
              COALESCE(tc.graphDone, 0) AS graphDone,
              COALESCE(tc.inMagazine, 0) AS inMagazine,
              COALESCE(sc.measured, 0) AS measured
            FROM project_t p
            INNER JOIN user_t u ON p.user_nr = u.user_nr
            LEFT JOIN (
              SELECT
                project_nr,
                SUM(CASE WHEN c14_age IS NOT NULL THEN 1 ELSE 0 END) AS measured,
                SUM(CASE WHEN not_tobedated = 0 THEN 1 ELSE 0 END) AS samples
              FROM sample_t
              GROUP BY project_nr
            ) sc ON p.project_nr = sc.project_nr
            LEFT JOIN (
              SELECT
                s.project_nr,
                SUM(CASE WHEN prep.stop = 1 THEN 1 ELSE 0 END) AS discPrep,
                SUM(CASE WHEN prep.prep_end IS NOT NULL THEN 1 ELSE 0 END) AS prepDone
              FROM preparation_t prep
              INNER JOIN sample_t s ON prep.sample_nr = s.sample_nr
              GROUP BY s.project_nr
            ) pc ON p.project_nr = pc.project_nr
            LEFT JOIN (
              SELECT
                s.project_nr,
                SUM(CASE WHEN tgt.stop = 1 THEN 1 ELSE 0 END) AS discTarget,
                SUM(CASE WHEN tgt.graphitized IS NOT NULL THEN 1 ELSE 0 END) AS graphDone,
                SUM(CASE WHEN tgt.magazine IS NOT NULL THEN 1 ELSE 0 END) AS inMagazine
              FROM target_t tgt
              INNER JOIN sample_t s ON tgt.sample_nr = s.sample_nr
              GROUP BY s.project_nr
            ) tc ON p.project_nr = tc.project_nr
            WHERE p.in_date > :cutoff_date
              AND (p.out_date IS NULL OR p.out_date < :legacy_open_cutoff)
              AND (:include_internal = 1 OR NOT (u.last_name = 'intern' AND u.first_name = 'intern'))
            ORDER BY p.desired_date, p.project_nr
            """
        )
        rows = self.session.execute(
            stmt,
            {
                "cutoff_date": cutoff_date,
                "legacy_open_cutoff": date(2010, 1, 1),
                "include_internal": 1 if include_internal else 0,
            },
        ).mappings().all()
        return [dict(row) for row in rows]

    def set_project_running_by_sample(self, sample_nr: int) -> bool:
        project_nr = self.session.scalar(select(Sample.project_nr).where(Sample.sample_nr == sample_nr))
        if project_nr is None:
            return False
        project = self.get_project(project_nr)
        if project is None:
            return False
        project.status = "running"
        self.session.flush()
        return True

    def transfer_age_from_target(self, sample_nr: int, prep_nr: int = 1, target_nr: int = 1) -> bool:
        target = self.session.scalar(
            select(Target).where(
                Target.sample_nr == sample_nr,
                Target.prep_nr == prep_nr,
                Target.target_nr == target_nr,
            )
        )
        sample = self.get_sample(sample_nr)
        if target is None or sample is None:
            return False

        sample.c14_age = target.c14_age
        sample.c14_age_sig = target.c14_age_sig
        sample.av_fm = target.fm
        sample.av_fm_sig = target.fm_sig
        sample.av_dc13 = target.dc13
        sample.cal1s_min = target.cal1s_min
        sample.cal1s_max = target.cal1s_max
        sample.cal2s_min = target.cal2s_min
        sample.cal2s_max = target.cal2s_max
        self.session.flush()
        return True

    def check_project_status(self) -> int:
        """Close projects whose `out_date` is set but status is not yet `closed`.

        Per ADR-0004, delivery (`out_date`) is the trigger for closure;
        `prepaid` projects are skipped because that value is a billing
        flag, not a workflow state.
        """
        result = self.session.execute(
            text(
                """
                UPDATE project_t
                SET status = 'closed'
                WHERE out_date IS NOT NULL
                  AND (status IS NULL OR LOWER(status) <> 'closed')
                  AND (status IS NULL OR LOWER(status) <> 'prepaid')
                """
            )
        )
        self.session.flush()
        return int(result.rowcount or 0)

    def _count_rows(self, sql: str) -> int:
        rows = self._fetch_rows(sql)
        return len(rows)

    def _count_scalar(self, sql: str, params: dict[str, Any] | None = None) -> int:
        value = self.session.scalar(text(sql), params or {})
        return int(value or 0)

    def _fetch_rows(self, sql: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        result = self.session.execute(text(sql), params or {}).mappings().all()
        return [dict(row) for row in result]

    @staticmethod
    def _sql_in_prep() -> str:
        return """
        SELECT sample_t.sample_nr, preparation_t.prep_nr, user_label, project_t.project, sample_t.material, user_t.last_name,
               project_t.desired_date, project_t.project_nr, user_t.user_nr,
               DATEDIFF(CURDATE(), preparation_t.prep_start) AS days_in_prep,
               NOT ISNULL(weight_medium) AS in_freeze
        FROM sample_t
        INNER JOIN project_t ON project_t.project_nr = sample_t.project_nr
        INNER JOIN user_t ON user_t.user_nr = project_t.user_nr
        INNER JOIN preparation_t ON preparation_t.sample_nr = sample_t.sample_nr
        WHERE preparation_t.prep_start IS NOT NULL
          AND preparation_t.prep_end IS NULL
          AND preparation_t.stop = 0
        ORDER BY sample_t.sample_nr
        """

    @staticmethod
    def _sql_planned(show_on_hold: bool = False, by_material: bool = False) -> str:
        """Unprepared samples (*To prep all*). With `by_material` the query
        also filters on the bound `:material` parameter (*To prep bone*, …)."""
        sql = """
        SELECT sample_t.sample_nr, preparation_t.prep_nr, user_label, project_t.project, sample_t.material, user_t.last_name,
               project_t.desired_date, project_t.project_nr, user_t.user_nr
        FROM sample_t
        INNER JOIN project_t ON project_t.project_nr = sample_t.project_nr
        INNER JOIN user_t ON user_t.user_nr = project_t.user_nr
        INNER JOIN preparation_t ON preparation_t.sample_nr = sample_t.sample_nr
        WHERE sample_t.sample_nr > 9999
          AND preparation_t.step1_start IS NULL
          AND preparation_t.prep_end IS NULL
          AND sample_t.c14_age IS NULL
          AND sample_t.material <> 'graphite'
          AND preparation_t.stop = 0
          AND preparation_t.prep_start IS NULL
        """
        sql += " AND sample_t.not_tobedated = 1" if show_on_hold else " AND sample_t.not_tobedated = 0"
        if by_material:
            sql += " AND sample_t.material = :material"
        sql += " ORDER BY sample_t.sample_nr, preparation_t.prep_nr"
        return sql

    @staticmethod
    def _sql_waiting_for_graph() -> str:
        return """
        SELECT DISTINCT sample_t.sample_nr, user_label, project_t.project, sample_t.material,
               user_t.last_name, user_t.first_name, project_t.desired_date
        FROM sample_t
        INNER JOIN project_t ON project_t.project_nr = sample_t.project_nr
        INNER JOIN user_t ON user_t.user_nr = project_t.user_nr
        INNER JOIN preparation_t ON preparation_t.sample_nr = sample_t.sample_nr
        INNER JOIN target_t ON target_t.sample_nr = sample_t.sample_nr
        WHERE preparation_t.prep_end IS NOT NULL
          AND target_t.graphitized IS NULL
          AND target_t.target_pressed IS NULL
          AND target_t.calcset IS NULL
          AND sample_t.not_tobedated = 0
          AND preparation_t.stop = 0
          AND target_t.stop = 0
          AND project_t.out_date IS NULL
          AND sample_t.type NOT LIKE 'oxa%'
          AND NOT (user_t.last_name = 'intern' AND user_t.first_name = 'intern')
        ORDER BY sample_t.sample_nr
        """

    @staticmethod
    def _sql_waiting_for_graph_table() -> str:
        return """
        SELECT sample_t.sample_nr, target_t.prep_nr, target_t.target_nr, user_label,
               project_t.project, sample_t.material,
               user_t.last_name, user_t.first_name, project_t.desired_date,
               project_t.project_nr, user_t.user_nr
        FROM sample_t
        INNER JOIN project_t ON project_t.project_nr = sample_t.project_nr
        INNER JOIN user_t ON user_t.user_nr = project_t.user_nr
        INNER JOIN target_t ON target_t.sample_nr = sample_t.sample_nr
        INNER JOIN preparation_t ON preparation_t.sample_nr = target_t.sample_nr
                                 AND preparation_t.prep_nr = target_t.prep_nr
        WHERE preparation_t.prep_end IS NOT NULL
          AND target_t.graphitized IS NULL
          AND target_t.target_pressed IS NULL
          AND target_t.calcset IS NULL
          AND sample_t.not_tobedated = 0
          AND preparation_t.stop = 0
          AND target_t.stop = 0
          AND project_t.out_date IS NULL
          AND sample_t.type NOT LIKE 'oxa%'
          AND NOT (user_t.last_name = 'intern' AND user_t.first_name = 'intern')
        ORDER BY sample_t.sample_nr, target_t.prep_nr, target_t.target_nr
        """

    @staticmethod
    def _sql_waiting_for_meas(include_standards: bool = False) -> str:
        sql = """
        SELECT target_id, type, user_label, user_label_nr, last_name, target_comment,
               co2_final, target_p.desired_date,
               DATEDIFF(target_p.desired_date, CURDATE()) AS days_to_deadline,
               target_p.sample_nr, target_p.prep_nr, target_p.target_nr,
               target_p.project_nr, project_t.user_nr
        FROM target_p
        LEFT JOIN project_t ON project_t.project_nr = target_p.project_nr
        WHERE target_p.sample_nr >= 10000
          AND target_p.graphitized IS NOT NULL
          AND target_p.magazine IS NULL
          AND target_p.target_stop = 0
          AND target_p.not_tobedated = 0
          AND target_p.project_nr NOT IN ('798', '129', '767', '795', '1032', '1083', '1174', '1658', '1759', '2295')
        """
        if not include_standards:
            types = ", ".join(f"'{t}'" for t in WAITING_FOR_MEAS_STANDARD_TYPES)
            sql += f" AND target_p.type NOT IN ({types})"
        return sql + " ORDER BY target_id"

    def list_waiting_for_meas(self, include_standards: bool = False) -> list[dict[str, Any]]:
        return self._fetch_rows(self._sql_waiting_for_meas(include_standards=include_standards))

    @staticmethod
    def _sql_waiting_express() -> str:
        return """
        SELECT DISTINCT sample_t.sample_nr, user_t.last_name, user_label, target_t.graphitized,
               project_t.desired_date, target_t.magazine, project_t.project_nr, user_t.user_nr
        FROM sample_t
        INNER JOIN project_t ON project_t.project_nr = sample_t.project_nr
        INNER JOIN user_t ON user_t.user_nr = project_t.user_nr
        INNER JOIN preparation_t ON preparation_t.sample_nr = sample_t.sample_nr
        INNER JOIN target_t ON target_t.sample_nr = sample_t.sample_nr
        WHERE sample_t.user_label LIKE '%eil%'
          AND target_t.calcset IS NULL
          AND sample_t.not_tobedated = 0
          AND preparation_t.stop = 0
          AND target_t.stop = 0
          AND (project_t.out_date < '1900-01-01' OR project_t.out_date IS NULL)
        ORDER BY sample_t.sample_nr
        """

    # ---- Quality control: EA checks + generic QC sign-off --------------------
    # Tables created by hand on the server (ADR-0005). `qc_tables_available`
    # lets pages degrade to a "not set up yet" notice instead of a 500 while
    # they do not exist.

    QC_TABLES = ("ea_check_t", "qc_signoff_t", "qc_signoff_item_t")
    # Columns that a table created from an earlier version of the DDL may
    # lack (weight_mg came after the first test install). A missing one is
    # reported as "table.column" instead of failing in the ORM.
    QC_LATER_COLUMNS = {"ea_check_t": ("weight_mg",)}

    def missing_qc_tables(self) -> list[str]:
        missing: list[str] = []
        for table in self.QC_TABLES:
            if not self._qc_probe(f"SELECT 1 FROM {table} WHERE 1 = 0"):
                missing.append(table)
                continue
            for column in self.QC_LATER_COLUMNS.get(table, ()):
                if not self._qc_probe(f"SELECT {column} FROM {table} WHERE 1 = 0"):
                    missing.append(f"{table}.{column}")
        return missing

    def _qc_probe(self, sql: str) -> bool:
        try:
            self.session.execute(text(sql))
        except DBAPIError:
            self.session.rollback()
            return False
        return True

    def add_ea_check(self, payload: dict[str, Any]) -> EaCheck:
        check = EaCheck(**payload)
        self.session.add(check)
        self.session.flush()
        return check

    def get_ea_check(self, check_id: int) -> EaCheck | None:
        return self.session.get(EaCheck, check_id)

    def list_ea_checks(
        self,
        *,
        ea: str | None = None,
        standard: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        include_voided: bool = True,
    ) -> list[EaCheck]:
        stmt = select(EaCheck)
        if ea:
            stmt = stmt.where(EaCheck.ea == ea)
        if standard:
            stmt = stmt.where(EaCheck.standard == standard)
        if since is not None:
            stmt = stmt.where(EaCheck.checked_at >= since)
        if until is not None:
            stmt = stmt.where(EaCheck.checked_at <= until)
        if not include_voided:
            stmt = stmt.where(EaCheck.voided == 0)
        stmt = stmt.order_by(EaCheck.checked_at.asc(), EaCheck.id.asc())
        return list(self.session.scalars(stmt))

    def latest_ea_checks(self, *, ea: str, standard: str, limit: int) -> list[EaCheck]:
        """The most recent non-voided checks, oldest first."""
        stmt = (
            select(EaCheck)
            .where(EaCheck.ea == ea, EaCheck.standard == standard, EaCheck.voided == 0)
            .order_by(EaCheck.checked_at.desc(), EaCheck.id.desc())
            .limit(limit)
        )
        return list(reversed(list(self.session.scalars(stmt))))

    def ea_standards_in_use(self) -> set[str]:
        return {str(v) for v in self.session.scalars(select(EaCheck.standard).distinct())}

    def void_ea_check(self, check: EaCheck, *, reason: str, by: str, at: datetime) -> None:
        check.voided = 1
        check.void_reason = reason
        check.voided_by = by
        check.voided_at = at
        self.session.flush()

    def oldest_unsigned_ea_check_at(self, item_type: str) -> dict[str, datetime]:
        """Per EA: when the oldest non-voided, not-yet-signed check was made."""
        signed = exists().where(
            QcSignoffItem.item_type == item_type,
            QcSignoffItem.item_ref == cast(EaCheck.id, String),
        )
        stmt = (
            select(EaCheck.ea, func.min(EaCheck.checked_at))
            .where(EaCheck.voided == 0, ~signed)
            .group_by(EaCheck.ea)
        )
        return {str(ea): at for ea, at in self.session.execute(stmt) if at is not None}

    def signed_item_refs(self, item_type: str, refs: Iterable[str] | None = None) -> dict[str, int]:
        """`item_ref -> signoff_id` for the signed items of a type
        (restricted to `refs` when given)."""
        stmt = select(QcSignoffItem.item_ref, QcSignoffItem.signoff_id).where(
            QcSignoffItem.item_type == item_type
        )
        if refs is not None:
            ref_list = list(refs)
            if not ref_list:
                return {}
            stmt = stmt.where(QcSignoffItem.item_ref.in_(ref_list))
        return {str(ref): int(sid) for ref, sid in self.session.execute(stmt)}

    def create_qc_signoff(
        self,
        payload: dict[str, Any],
        *,
        item_type: str,
        item_refs: list[str],
    ) -> QcSignoff:
        signoff = QcSignoff(**payload)
        self.session.add(signoff)
        self.session.flush()
        for ref in item_refs:
            self.session.add(QcSignoffItem(signoff_id=signoff.id, item_type=item_type, item_ref=ref))
        self.session.flush()
        return signoff

    def list_qc_signoffs(
        self,
        *,
        subject_type: str | None = None,
        subject_key: str | None = None,
    ) -> list[QcSignoff]:
        stmt = select(QcSignoff)
        if subject_type:
            stmt = stmt.where(QcSignoff.subject_type == subject_type)
        if subject_key:
            stmt = stmt.where(QcSignoff.subject_key == subject_key)
        stmt = stmt.order_by(QcSignoff.signed_at.desc(), QcSignoff.id.desc())
        return list(self.session.scalars(stmt))

    def get_qc_signoff(self, signoff_id: int) -> QcSignoff | None:
        return self.session.get(QcSignoff, signoff_id)

    def list_qc_signoff_item_refs(self, signoff_id: int) -> list[str]:
        stmt = select(QcSignoffItem.item_ref).where(QcSignoffItem.signoff_id == signoff_id)
        return [str(ref) for ref in self.session.scalars(stmt)]

