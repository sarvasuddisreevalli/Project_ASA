from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, Depends, Query, Request, status

from app.agents.security_analyst import (
    investigate_with_analyst,
    propose_code_fix,
)
from app.ai.provider_client import check_ollama_status, default_ai_config
from app.config.settings import settings
from app.middleware.auth import require_session
from app.middleware.security import rate_limit
from app.models.schemas import (
    text_field,
    validate_files,
    validate_project_settings,
)
from app.repositories.auth_repo import auth_repo
from app.repositories.project_repo import project_repo
from app.services.analysis_service import latest_scan, run_scan
from app.services.github_service import import_github_repository
from app.utils.http import fail

router = APIRouter(prefix="/api", tags=["projects"])

EXAMPLE_FILES = [
    {
        "path": "src/transport.ts",
        "body": "export const transportOptions = {\n  rejectUnauthorized: false,\n};\n",
    },
    {
        "path": "src/session.ts",
        "body": 'export const sessionCookie = {\n  httpOnly: false,\n  sameSite: "strict",\n};\n',
    },
]

DEMO_EVENTS = [
    ("Seattle", 47.61, -122.33, "Critical", "Authentication threshold exceeded"),
    ("Frankfurt", 50.11, 8.68, "High", "Repeated sign-in failures"),
    ("Singapore", 1.35, 103.82, "Medium", "Traffic volume anomaly"),
    ("São Paulo", -23.55, -46.63, "Low", "Policy notification"),
]


async def _json_dict(request: Request) -> dict[str, Any]:
    try:
        data = await request.json()
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


async def _summarize_project(project: dict[str, Any]) -> dict[str, Any]:
    last = await latest_scan(int(project["id"]))
    return {
        "id": int(project["id"]),
        "name": project["name"],
        "repo": project["repo"],
        "demo": bool(project.get("demo")),
        "config": project["config"],
        "last": (
            {
                "time": last["time"],
                "count": len(last["findings"]),
                "score": int(last["score"]),
            }
            if last
            else None
        ),
    }


async def _load_project(project_id: int, user: dict[str, Any]) -> dict[str, Any]:
    project = await project_repo.find_project_for_user(project_id, int(user["id"]))
    if not project:
        fail(404, "Project unavailable.")
    return project


@router.get("/me")
async def get_me(user: dict[str, Any] = Depends(require_session)):
    return {
        "id": int(user["id"]),
        "name": user["name"],
        "email": user["email"],
    }


@router.post("/profile")
async def update_profile(
    request: Request, user: dict[str, Any] = Depends(require_session)
):
    body = await _json_dict(request)
    if not text_field(body.get("name"), 80):
        fail(400, "Enter a display name.")
    await auth_repo.update_user_name(int(user["id"]), body["name"].strip())
    return {"ok": True}


@router.get("/import/limits")
async def get_import_limits(_user: dict[str, Any] = Depends(require_session)):
    limits = settings.import_limits
    return {
        "maxFiles": limits.max_files,
        "maxFileBytes": limits.max_file_bytes,
        "maxTotalBytes": limits.max_total_bytes,
        "requestLimitBytes": limits.request_limit_bytes,
    }


@router.get("/projects")
async def list_projects(
    q: str | None = Query(default=None),
    limit: int | None = Query(default=None, ge=1, le=500),
    skip: int = Query(default=0, ge=0),
    user: dict[str, Any] = Depends(require_session),
):
    docs = await project_repo.list_projects(
        int(user["id"]), search=q, limit=limit, skip=skip
    )
    return [await _summarize_project(p) for p in docs]


@router.post("/projects", status_code=status.HTTP_201_CREATED)
async def create_project(
    request: Request, user: dict[str, Any] = Depends(require_session)
):
    body = await _json_dict(request)
    name = body.get("name")
    mode = body.get("mode")
    repo_input = body.get("repo", "").strip() if isinstance(body.get("repo"), str) else ""

    if not text_field(name, 64) or mode not in ("upload", "github", "demo"):
        fail(400, "Choose a source and a project name.")

    demo = mode == "demo"
    normalized_repo = "Sample workspace" if demo else "Local folder"
    if demo:
        files = EXAMPLE_FILES
    elif mode == "github":
        imported = await import_github_repository(repo_input)
        normalized_repo = imported["repo"]
        files = imported["files"]
    else:
        files = validate_files(body.get("files"))

    default_provider, default_model = default_ai_config()
    config = {
        "stack": (
            "TypeScript · Node.js"
            if demo
            else str(body.get("stack") or "Source snapshot")[:100]
        ),
        "provider": default_provider,
        "model": default_model,
        "serverLocation": "Mumbai" if demo else "",
        "lat": 19.076 if demo else None,
        "lng": 72.878 if demo else None,
        "notifications": True,
        "compact": False,
    }

    db_user = await auth_repo.find_user_by_id(int(user["id"]))
    user_oid = db_user.get("_id") if db_user else None

    project_doc = await project_repo.create_project_with_files(
        user_id=int(user["id"]),
        user_oid=user_oid,
        name=name.strip(),
        repo=normalized_repo,
        demo=demo,
        config=config,
        files=files,
    )
    project_id = int(project_doc["id"])
    project_oid = project_doc.get("_id")

    if demo:
        # Replay three source revisions to populate the sample trend using actual scanner results.
        path = "src/legacy.ts"
        weak = "export const digest = createHash('md5');"
        raw = "export function render(node, text) { node.innerHTML = text; }"
        await project_repo.upsert_file(project_id, project_oid, path, f"{weak}\n{raw}")
        await run_scan(project_id, project_oid)
        await project_repo.upsert_file(project_id, project_oid, path, weak)
        await run_scan(project_id, project_oid)
        await project_repo.delete_file(project_id, path)
        await run_scan(project_id, project_oid)

        now = datetime.now(timezone.utc)
        for index, (location, lat, lng, severity, category) in enumerate(DEMO_EVENTS):
            ev_time = (now - timedelta(minutes=4 - index)).isoformat().replace(
                "+00:00", "Z"
            )
            await project_repo.insert_event(
                project_id=project_id,
                project_oid=project_oid,
                time_iso=ev_time,
                record={
                    "location": location,
                    "lat": lat,
                    "lng": lng,
                    "severity": severity,
                    "category": category,
                    "ip": f"192.0.2.{20 + index}",
                    "status": "Blocked" if index == 0 else "Under investigation",
                    "source": "Demo",
                    "requests": [82, 51, 34, 12][index],
                    "target": "/checkout",
                },
            )

    return {"id": project_id}


@router.get("/p/{project_id}")
async def get_workspace(
    project_id: int, user: dict[str, Any] = Depends(require_session)
):
    project = await _load_project(project_id, user)
    return {
        "project": await _summarize_project(project),
        "scan": await latest_scan(project_id),
        "history": await project_repo.list_scans(project_id),
        "events": await project_repo.list_events(project_id),
        "files": await project_repo.list_file_paths(project_id),
        "chats": await project_repo.list_chats(project_id),
    }


@router.get("/p/{project_id}/events")
async def get_project_events(
    project_id: int,
    severity: str | None = Query(default=None),
    status_filter: str | None = Query(default=None, alias="status"),
    q: str | None = Query(default=None),
    limit: int = Query(default=500, ge=1, le=500),
    user: dict[str, Any] = Depends(require_session),
):
    await _load_project(project_id, user)
    return await project_repo.list_events(
        project_id,
        limit=limit,
        severity=severity,
        status=status_filter,
        search=q,
    )


@router.get("/p/{project_id}/events/{event_id}")
async def get_project_event(
    project_id: int,
    event_id: int,
    user: dict[str, Any] = Depends(require_session),
):
    await _load_project(project_id, user)
    event = await project_repo.get_event(project_id, event_id)
    if not event:
        fail(404, "Incident unavailable in this project.")
    return event


@router.post("/p/{project_id}/token")
async def issue_ingestion_token(
    project_id: int, user: dict[str, Any] = Depends(require_session)
):
    await _load_project(project_id, user)
    token = secrets.token_hex(32)
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    await project_repo.update_project_ingest_token(project_id, token_hash)
    return {"token": token}


@router.post("/p/{project_id}/source")
async def replace_project_source(
    project_id: int,
    request: Request,
    user: dict[str, Any] = Depends(require_session),
):
    project = await _load_project(project_id, user)
    body = await _json_dict(request)
    mode = body.get("mode")
    repo_input = body.get("repo", "").strip() if isinstance(body.get("repo"), str) else ""
    if mode not in ("github", "upload"):
        fail(400, "Choose a source type.")

    normalized_repo = "Local folder"
    if mode == "github":
        imported = await import_github_repository(repo_input)
        normalized_repo = imported["repo"]
        files = imported["files"]
    else:
        files = validate_files(body.get("files"))

    await project_repo.replace_project_files_and_repo(
        project_id=project_id,
        project_oid=project.get("_id"),
        repo=normalized_repo,
        files=files,
    )
    await run_scan(project_id, project.get("_id"))
    return {"ok": True}


@router.post("/p/{project_id}/scan")
async def run_project_scan(
    project_id: int, user: dict[str, Any] = Depends(require_session)
):
    project = await _load_project(project_id, user)
    scan_id = await run_scan(project_id, project.get("_id"))
    return {"id": scan_id}


@router.get("/p/{project_id}/scans/{scan_id}")
async def get_project_scan(
    project_id: int,
    scan_id: int,
    user: dict[str, Any] = Depends(require_session),
):
    await _load_project(project_id, user)
    scan_doc = await project_repo.get_scan(project_id, scan_id)
    if not scan_doc:
        fail(404, "Scan unavailable.")
    return scan_doc


@router.get("/p/{project_id}/file")
async def get_project_file(
    project_id: int,
    path: str = Query(default=""),
    user: dict[str, Any] = Depends(require_session),
):
    await _load_project(project_id, user)
    file_doc = await project_repo.get_file(project_id, path)
    if not file_doc:
        fail(404, "File unavailable.")
    return file_doc


@router.post("/p/{project_id}/settings")
async def update_project_settings(
    project_id: int,
    request: Request,
    user: dict[str, Any] = Depends(require_session),
):
    project = await _load_project(project_id, user)
    body = await _json_dict(request)
    validated = validate_project_settings(body, existing=project)
    if (
        validated.get("scope") == "model"
        and validated["config"]["provider"] == "ollama"
    ):
        ollama_status = await check_ollama_status(timeout_seconds=2.5)
        if not ollama_status["reachable"]:
            fail(
                503,
                ollama_status["error"]
                or "Cannot reach Ollama. Check OLLAMA_URL and that Ollama is running.",
            )
        if validated["config"]["model"] not in ollama_status["models"]:
            fail(
                422,
                f'Ollama model "{validated["config"]["model"]}" is not installed on the server. Refresh installed models and choose an available tag.',
            )
    await project_repo.update_project_settings(
        project_id, validated["name"], validated["config"]
    )
    return {"ok": True}


@router.post(
    "/p/{project_id}/chat",
    dependencies=[Depends(rate_limit(15, "chat"))],
)
async def post_project_chat(
    project_id: int,
    request: Request,
    user: dict[str, Any] = Depends(require_session),
):
    project = await _load_project(project_id, user)
    body = await _json_dict(request)
    raw_question = body.get("question")
    question = raw_question.strip() if isinstance(raw_question, str) else ""
    if not text_field(question, 4000):
        fail(400, "Enter a question under 4,000 characters.")

    incident_id = body.get("incidentId")
    selected_incident = None
    if incident_id is not None:
        if isinstance(incident_id, bool) or not isinstance(incident_id, int):
            fail(400, "Invalid incident selection.")
        selected_incident = await project_repo.get_event(project_id, incident_id)
        if not selected_incident:
            fail(404, "Incident unavailable in this project.")

    history = await project_repo.list_chats(project_id, limit=10, reverse=True)
    answer = await investigate_with_analyst(
        project=project,
        question=question,
        history=history,
        api_key=body.get("apiKey") if isinstance(body.get("apiKey"), str) else None,
        selected_incident=selected_incident,
    )
    await project_repo.append_chat_pair(
        project_id=project_id,
        project_oid=project.get("_id"),
        question=question,
        answer=answer,
    )
    return {"answer": answer}


@router.post(
    "/p/{project_id}/propose",
    dependencies=[Depends(rate_limit(10, "propose"))],
)
async def propose_project_fix(
    project_id: int,
    request: Request,
    user: dict[str, Any] = Depends(require_session),
):
    project = await _load_project(project_id, user)
    body = await _json_dict(request)
    finding_id = body.get("finding")
    latest = await latest_scan(project_id)
    finding = (
        next((f for f in latest["findings"] if f.get("id") == finding_id), None)
        if latest
        else None
    )
    if not finding:
        fail(409, "Finding no longer present. Rescan first.")

    file_doc = await project_repo.get_file(project_id, finding["path"])
    if not file_doc:
        fail(404, "Source file unavailable.")
    original = file_doc["body"]
    if len(original) > 24000:
        fail(422, "File exceeds AI review context limit.")

    proposal = await propose_code_fix(
        project=project,
        finding=finding,
        original_source=original,
        api_key=body.get("apiKey") if isinstance(body.get("apiKey"), str) else None,
    )
    proposal_id = await project_repo.create_proposal(
        project_id=project_id,
        project_oid=project.get("_id"),
        path=finding["path"],
        original=original,
        updated=proposal["updated"],
        explanation=proposal["explanation"],
    )
    return {
        "id": proposal_id,
        "path": finding["path"],
        "original": original,
        "updated": proposal["updated"],
        "explanation": proposal["explanation"],
    }


@router.post("/p/{project_id}/apply")
async def apply_project_fix(
    project_id: int,
    request: Request,
    user: dict[str, Any] = Depends(require_session),
):
    project = await _load_project(project_id, user)
    body = await _json_dict(request)
    raw_prop = body.get("proposal")
    if isinstance(raw_prop, bool) or not isinstance(raw_prop, int):
        fail(409, "Source changed or proposal already used.")

    applied = await project_repo.apply_proposal(project_id, raw_prop)
    if not applied:
        fail(409, "Source changed or proposal already used.")
    await run_scan(project_id, project.get("_id"))
    return {"ok": True}
