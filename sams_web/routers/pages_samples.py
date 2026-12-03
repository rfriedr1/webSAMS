"""Sample list and detail routes."""

from __future__ import annotations

import re

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request

from sams_web.access import Permission, guarded
from fastapi.responses import FileResponse, RedirectResponse

from sams_web.dependencies import get_sample_photos, get_service
from sams_web.detail_page import EditFormState, NavCursor, build_detail_page_context
from sams_web.routers.detail_contexts import build_sample_creation_notice
from sams_web.routers.pages_shared import LAST_SAMPLE_COOKIE, resolve_jump_redirect_url, templates
from sams_web.sample_photos import SamplePhotos, photo_media_type
from sams_web.services import SamsService
from sams_web.viewmodels.detail_sections_sample_lab import SAMPLE_DETAIL_PAGE

router = APIRouter()


def _sample_extra_keys(overview: dict[str, object], creation_notice: str | None) -> dict[str, object]:
    """Page-specific extras for the sample detail page (related entities,
    table joins, optional creation notice). Field values come from
    `SAMPLE_DETAIL_PAGE.sections_builder`, not from this dict."""
    preparations = overview["preparations"]
    return {
        "project": overview["project"],
        "user": overview["user"],
        "preparations": preparations,
        "targets_by_prep": overview["targets_by_prep"],
        "sample_targets_total": overview["sample_targets_total"],
        "targets": overview["targets"],
        "sample_creation_notice": creation_notice,
        "sample_default_target_prep_nr": preparations[0].prep_nr if preparations else None,
    }


def _sample_cursor(overview: dict[str, object]) -> NavCursor:
    return NavCursor(
        previous_nr=overview["previous_sample_nr"],
        next_nr=overview["next_sample_nr"],
        count=overview["sample_count"],
        max_nr=overview["max_sample_nr"],
    )


@router.get("/samples")
def samples_landing_page(
    request: Request,
    service: SamsService = Depends(get_service),
):
    preferred_sample_nr: int | None = None
    cookie_value = (request.cookies.get(LAST_SAMPLE_COOKIE) or "").strip()
    if re.fullmatch(r"\d+", cookie_value):
        preferred_sample_nr = int(cookie_value)

    landing = service.get_samples_landing(preferred_sample_nr=preferred_sample_nr)
    return templates.TemplateResponse(request, "samples_landing.html",
        {
            "request": request,
            "last_sample_nr": landing["last_sample_nr"],
            "newest_sample_nr": landing["newest_sample_nr"],
            "sample_count": landing["sample_count"],
        },
    )


@router.post("/samples/new", dependencies=guarded(Permission.EDIT_RECORDS))
def create_sample_form(
    project_nr: int = Form(...),
    user_label: str = Form(...),
    user_label_nr: str | None = Form(default=None),
    user_desc1: str | None = Form(default=None),
    user_desc2: str | None = Form(default=None),
    type: str | None = Form(default=None),
    material: str | None = Form(default=None),
    fraction: str | None = Form(default=None),
    service: SamsService = Depends(get_service),
):
    sample = service.create_sample(
        {
            "project_nr": project_nr,
            "user_label": user_label,
            "user_label_nr": user_label_nr,
            "user_desc1": user_desc1,
            "user_desc2": user_desc2,
            "type": type,
            "material": material,
            "fraction": fraction,
        },
        with_blank_records=True,
    )
    return RedirectResponse(url=f"/samples/{sample.sample_nr}", status_code=303)


@router.get("/samples/{sample_nr}")
def sample_detail_page(
    request: Request,
    sample_nr: int,
    prep: int | None = Query(default=None),
    target: int | None = Query(default=None),
    jump_sample: str | None = Query(default=None),
    saved: bool = Query(default=False),
    created: str | None = Query(default=None),
    created_prep: int | None = Query(default=None),
    created_target: int | None = Query(default=None),
    service: SamsService = Depends(get_service),
):
    if prep is not None and target is not None:
        return RedirectResponse(
            url=f"/samples/{sample_nr}/preparations/{prep}/targets/{target}",
            status_code=303,
        )
    if prep is not None:
        return RedirectResponse(
            url=f"/samples/{sample_nr}/preparations/{prep}",
            status_code=303,
        )

    overview = service.get_sample_overview(sample_nr)
    if overview is None:
        raise HTTPException(status_code=404, detail="Sample not found")

    if jump_sample is not None:
        fallback_url = f"/samples/{sample_nr}"
        redirect_url = resolve_jump_redirect_url(
            jump_value=jump_sample,
            current_id=sample_nr,
            max_id=int(overview.get("max_sample_nr") or 0),
            fallback_url=fallback_url,
            target_url_for=lambda jump_id: f"/samples/{jump_id}",
            exists_fn=service.sample_exists,
        )
        if redirect_url is not None:
            return RedirectResponse(url=redirect_url, status_code=303)

    creation_notice = build_sample_creation_notice(
        created=created,
        created_prep=created_prep,
        created_target=created_target,
    )
    sample = overview["sample"]
    project = overview["project"]
    response = templates.TemplateResponse(request, "sample_detail.html",
        build_detail_page_context(
            request,
            SAMPLE_DETAIL_PAGE,
            entity=sample,
            cursor=_sample_cursor(overview),
            edit_state=EditFormState(saved=saved),
            service=service,
            sections_kwargs={"project": project},
            extra=_sample_extra_keys(overview, creation_notice),
        ),
    )
    response.set_cookie(
        key=LAST_SAMPLE_COOKIE,
        value=str(sample_nr),
        path="/",
        samesite="lax",
    )
    return response


@router.get("/samples/{sample_nr}/photos/{photo_path:path}")
def sample_photo_file(
    sample_nr: int,
    photo_path: str,
    download: bool = Query(default=False),
    photos: SamplePhotos = Depends(get_sample_photos),
):
    """Serve one photo of a sample — inline for the viewer, or as an
    attachment with `?download=1`. `photo_path` is only ever compared with
    the paths the folder scan found for this sample (see `resolve`)."""
    path = photos.resolve(sample_nr, photo_path)
    if path is None:
        raise HTTPException(status_code=404, detail="Photo not found")
    return FileResponse(
        path,
        media_type=photo_media_type(path),
        filename=path.name,
        content_disposition_type="attachment" if download else "inline",
        headers={
            # The URL carries the file's mtime (`?v=`), so a replaced photo
            # gets a new URL and this copy may be kept for a day.
            "Cache-Control": "private, max-age=86400",
            "X-Content-Type-Options": "nosniff",
            # Tells GZipMiddleware to pass the file through. Images are
            # already compressed; gzipping megabytes of JPEG at level 9
            # costs CPU for nothing and drops the Content-Length.
            "Content-Encoding": "identity",
        },
    )


@router.post("/samples/{sample_nr}/add-preparation", dependencies=guarded(Permission.EDIT_RECORDS))
def create_new_preparation_for_sample(
    sample_nr: int,
    return_to: str | None = Form(default=None),
    show_on_hold: str | None = Form(default=None),
    service: SamsService = Depends(get_service),
):
    try:
        prep_nr, target_nr = service.create_next_prep_for_sample(sample_nr)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    destination = (return_to or "").strip().lower()
    if destination == "preparation":
        return RedirectResponse(
            url=f"/samples/{sample_nr}/preparations/{prep_nr}",
            status_code=303,
        )
    if destination == "prep_bench":
        # Back to Lab → Preparation with the new preparation loaded; the
        # bench's "include held samples" switch is carried through.
        hold = "true" if (show_on_hold or "").strip().lower() == "true" else "false"
        return RedirectResponse(
            url=(
                f"/lab/preparation?show_on_hold={hold}&bench_sample_nr={sample_nr}"
                f"&bench_prep_nr={prep_nr}"
                f"&bench_notice=Prep+{prep_nr}+created+with+target+{target_nr}."
            ),
            status_code=303,
        )
    return RedirectResponse(
        url=f"/samples/{sample_nr}?created=prep&created_prep={prep_nr}&created_target={target_nr}",
        status_code=303,
    )


@router.post("/samples/{sample_nr}/add-target", dependencies=guarded(Permission.EDIT_RECORDS))
def create_new_target_for_sample_prep(
    sample_nr: int,
    prep_nr: int = Form(...),
    return_to: str | None = Form(default=None),
    service: SamsService = Depends(get_service),
):
    try:
        target_nr = service.create_next_target_for_sample_prep(sample_nr, prep_nr)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    destination = (return_to or "").strip().lower()
    if destination == "target":
        return RedirectResponse(
            url=f"/samples/{sample_nr}/preparations/{prep_nr}/targets/{target_nr}",
            status_code=303,
        )
    if destination == "graph_bench":
        # Back to Lab → Graphitization with the new target loaded.
        return RedirectResponse(
            url=(
                f"/lab/graphitization?graph_sample_nr={sample_nr}"
                f"&graph_prep_nr={prep_nr}&graph_target_nr={target_nr}"
                f"&graph_notice=Target+{target_nr}+created+in+Prep+{prep_nr}."
            ),
            status_code=303,
        )
    return RedirectResponse(
        url=f"/samples/{sample_nr}?created=target&created_prep={prep_nr}&created_target={target_nr}",
        status_code=303,
    )


@router.post("/samples/{sample_nr}/save", dependencies=guarded(Permission.EDIT_RECORDS))
async def save_sample_detail_page(
    request: Request,
    sample_nr: int,
    service: SamsService = Depends(get_service),
):
    overview = service.get_sample_overview(sample_nr)
    if overview is None:
        raise HTTPException(status_code=404, detail="Sample not found")

    raw_form = await request.form()
    submitted_fields: dict[str, str] = {}
    for key, value in raw_form.items():
        if not key.startswith("sample__"):
            continue
        submitted_fields[key] = value if isinstance(value, str) else str(value)

    saved, field_errors, save_error = service.update_sample_detail(sample_nr, submitted_fields)
    if saved:
        response = RedirectResponse(url=f"/samples/{sample_nr}?saved=true", status_code=303)
        response.set_cookie(
            key=LAST_SAMPLE_COOKIE,
            value=str(sample_nr),
            path="/",
            samesite="lax",
        )
        return response

    response = templates.TemplateResponse(request, "sample_detail.html",
        build_detail_page_context(
            request,
            SAMPLE_DETAIL_PAGE,
            entity=overview["sample"],
            cursor=_sample_cursor(overview),
            edit_state=EditFormState(
                saved=False,
                save_error=save_error,
                field_errors=field_errors,
                form_values=submitted_fields,
            ),
            service=service,
            sections_kwargs={"project": overview["project"]},
            extra=_sample_extra_keys(overview, creation_notice=None),
        ),
        status_code=422,
    )
    response.set_cookie(
        key=LAST_SAMPLE_COOKIE,
        value=str(sample_nr),
        path="/",
        samesite="lax",
    )
    return response
