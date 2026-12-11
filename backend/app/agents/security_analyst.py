from __future__ import annotations

import json
import re
from typing import Any

from app.ai.prompts import ANALYST_SYSTEM_PROMPT, PROPOSAL_SYSTEM_PROMPT
from app.ai.provider_client import infer
from app.models.schemas import text_field
from app.repositories.project_repo import project_repo
from app.services.analysis_service import latest_scan
from app.utils.http import fail


async def build_project_context(
    project: dict[str, Any],
    selected_incident: dict[str, Any] | None = None,
) -> dict[str, Any]:
    latest = await latest_scan(int(project["id"]))
    events = await project_repo.list_events(int(project["id"]), limit=10)
    recent_events = [
        {k: v for k, v in ev.items() if k != "id"} for ev in events
    ]
    context = {
        "project": project["name"],
        "latestFindings": (latest["findings"][:20] if latest else []),
        "recentEvents": recent_events,
    }
    if selected_incident is not None:
        context["selectedIncident"] = {
            "id": selected_incident["id"],
            "timestamp": selected_incident["time"],
            "source": selected_incident.get("source", "Unknown"),
            "category": selected_incident["category"],
            "severity": selected_incident["severity"],
            "approximateLocation": selected_incident.get("location") or None,
            "coordinates": (
                {
                    "latitude": selected_incident.get("lat"),
                    "longitude": selected_incident.get("lng"),
                }
                if selected_incident.get("lat") is not None
                and selected_incident.get("lng") is not None
                else None
            ),
            "upstreamReportedMitigationStatus": selected_incident["status"],
        }
    return context


async def investigate_with_analyst(
    project: dict[str, Any],
    question: str,
    history: list[dict[str, str]],
    api_key: str | None = None,
    selected_incident: dict[str, Any] | None = None,
) -> str:
    context = await build_project_context(project, selected_incident)
    config = dict(project.get("config") or {})
    return await infer(
        {**config, "apiKey": api_key},
        [
            {"role": "system", "content": ANALYST_SYSTEM_PROMPT},
            {"role": "user", "content": json.dumps(context)},
            *history,
            {"role": "user", "content": question},
        ],
    )


PROPOSAL_RESPONSE_SCHEMA = {
    "type": "object",
    "properties": {
        "updated": {"type": "string"},
        "explanation": {"type": "string"},
    },
    "required": ["updated", "explanation"],
}


async def propose_code_fix(
    project: dict[str, Any],
    finding: dict[str, Any],
    original_source: str,
    api_key: str | None = None,
) -> dict[str, str]:
    config = dict(project.get("config") or {})
    raw = await infer(
        {**config, "apiKey": api_key, "responseSchema": PROPOSAL_RESPONSE_SCHEMA},
        [
            {"role": "system", "content": PROPOSAL_SYSTEM_PROMPT},
            {
                "role": "user",
                "content": json.dumps(
                    {"finding": finding, "source": original_source}
                ),
            },
        ],
        json_mode=True,
    )
    return _parse_proposal_response(raw, original_source)


def _parse_proposal_response(raw: str, original_source: str) -> dict[str, str]:
    """Validate and normalize an LLM fix-proposal JSON payload."""
    cleaned = re.sub(r"^```(?:json)?\s*", "", (raw or "").strip(), flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    if not cleaned:
        fail(502, "Model returned an empty proposal response. Retry or check model settings.")
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError:
        fail(502, "Model returned malformed JSON instead of a fix proposal. Retry or check model settings.")
    if not isinstance(parsed, dict):
        fail(502, "Model returned an invalid proposal structure instead of a JSON object.")

    updated = parsed.get("updated")
    if updated is None:
        updated = parsed.get("updatedFile")
    if updated is None:
        updated = parsed.get("updated_file")
    explanation = parsed.get("explanation")

    if not isinstance(updated, str) or not updated.strip():
        fail(422, "Model proposal did not include usable updated file contents.")
    if not isinstance(explanation, str) or not explanation.strip():
        fail(422, "Model proposal did not include a fix explanation.")
    if not text_field(updated, 96000) or not text_field(explanation, 8000):
        fail(422, "Model proposal exceeded allowed field size or text constraints.")
    if updated == original_source or updated.strip() == original_source.strip():
        fail(422, "Model did not produce a code change for this finding.")
    return {"updated": updated, "explanation": explanation.strip()}
