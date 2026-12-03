"""Setup section metadata and discovery."""

from __future__ import annotations

from dataclasses import dataclass


SETUP_SECTION_STANDARD_THRESHOLDS = "standard_inventory_thresholds"
SETUP_SECTION_GRAPHITIZATION_SYSTEMS = "graphitization_systems"
SETUP_SECTION_LAB_WARNING_THRESHOLDS = "lab_warning_thresholds"
SETUP_SECTION_IMPORT_HEADINGS = "import_column_headings"
SETUP_SECTION_EMAIL = "email_settings"
SETUP_SECTION_SAMPLE_PHOTOS = "sample_photos"
SETUP_SECTION_EA_CHECKS = "ea_checks"
SETUP_SECTION_LAB_STAFF = "lab_staff"
SETUP_SECTION_ANALYSIS = "analysis"
SETUP_SECTION_PROJECTS = "projects"


@dataclass(frozen=True)
class SetupSection:
    key: str
    title: str
    description: str
    editable: bool
    status: str
    form_action: str | None = None


SETUP_SECTIONS: tuple[SetupSection, ...] = (
    SetupSection(
        key=SETUP_SECTION_STANDARD_THRESHOLDS,
        title="Standard Inventory Thresholds",
        description="Thresholds that control inventory warning colors in the dashboard.",
        editable=True,
        status="active",
        form_action="/setup/standard_inventory_thresholds",
    ),
    SetupSection(
        key=SETUP_SECTION_GRAPHITIZATION_SYSTEMS,
        title="Graphitization Systems",
        description="Configurable system suffixes used to build graph batch names (graph_YYMMDD_system).",
        editable=True,
        status="active",
        form_action="/setup/graphitization_systems",
    ),
    SetupSection(
        key=SETUP_SECTION_LAB_WARNING_THRESHOLDS,
        title="Lab Warning Thresholds",
        description="Quality thresholds that drive in-app warning highlights on lab detail pages.",
        editable=True,
        status="active",
        form_action="/setup/lab_warning_thresholds",
    ),
    SetupSection(
        key=SETUP_SECTION_IMPORT_HEADINGS,
        title="Import Column Headings",
        description="Extra spellings the sample importer accepts for each column, plus additional columns you define yourself, so a customer's own wording is recognised automatically.",
        editable=True,
        status="active",
        form_action="/setup/import_column_headings",
    ),
    SetupSection(
        key=SETUP_SECTION_EMAIL,
        title="E-mail",
        description="Outgoing mail server and the confirmation templates sent to submitters after an import.",
        editable=True,
        status="active",
        form_action="/setup/email_settings",
    ),
    SetupSection(
        key=SETUP_SECTION_SAMPLE_PHOTOS,
        title="Sample Photos",
        description="The shared folder holding the photos taken of each sample on receipt. Files whose name starts with the sample number are shown on that sample's page.",
        editable=True,
        status="active",
        form_action="/setup/sample_photos",
    ),
    SetupSection(
        key=SETUP_SECTION_EA_CHECKS,
        title="EA Checks",
        description="Elemental analyzers, the check standards measured on them (e.g. acetanilide) with reference values and pass windows, and the sign-off reminder.",
        editable=True,
        status="active",
        form_action="/setup/ea_checks",
    ),
    SetupSection(
        key=SETUP_SECTION_LAB_STAFF,
        title="Lab Staff",
        description="People who log lab checks, and who may sign off QC results. Shown as one-click name chips.",
        editable=True,
        status="active",
        form_action="/setup/lab_staff",
    ),
    SetupSection(
        key=SETUP_SECTION_ANALYSIS,
        title="Analysis",
        description="Lab → Analysis: how many magazines the Magazine panel lists, most recently changed first.",
        editable=True,
        status="active",
        form_action="/setup/analysis",
    ),
    SetupSection(
        key=SETUP_SECTION_PROJECTS,
        title="Projects",
        description="Defaults for new projects: the turnaround that sets the desired date (sample import and new project).",
        editable=True,
        status="active",
        form_action="/setup/projects",
    ),
)

SETUP_SECTION_MAP: dict[str, SetupSection] = {section.key: section for section in SETUP_SECTIONS}
