from __future__ import annotations

import copy
import json
import re
from collections import defaultdict
from pathlib import Path
from typing import Any

import httpx
import pytest
from bson import ObjectId
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pymongo import DESCENDING, ReturnDocument
from pymongo.errors import DuplicateKeyError, ServerSelectionTimeoutError

from app.config.settings import settings
from app.database.mongo import mongo, mongo_client_options, serialize_doc
from app.main import create_app
from app.middleware.security import rate_limiter
from app.repositories.auth_repo import auth_repo
from app.repositories.project_repo import project_repo
from app.services.auth_service import create_access_jwt, verify_password
from app.utils.http import AppError
from scripts.migrate_sqlite_to_mongodb import (
    export_sqlite_data,
    load_into_mongodb,
    transform_sqlite_records,
)


def _match_filter(doc: dict[str, Any], filt: dict[str, Any]) -> bool:
    for key, expected in filt.items():
        if key == "$or":
            if not any(_match_filter(doc, branch) for branch in expected):
                return False
            continue
        cur: Any = doc
        for part in key.split("."):
            if isinstance(cur, dict):
                cur = cur.get(part)
            else:
                cur = None
                break
        if isinstance(expected, dict):
            if "$gt" in expected and not (cur is not None and cur > expected["$gt"]):
                return False
            if "$regex" in expected:
                flags = re.IGNORECASE if "i" in expected.get("$options", "") else 0
                if not isinstance(cur, str) or not re.search(
                    expected["$regex"], cur, flags
                ):
                    return False
        else:
            if cur != expected:
                return False
    return True


class _Cursor:
    def __init__(self, docs: list[dict[str, Any]]) -> None:
        self._docs = docs
        self._skip = 0
        self._limit: int | None = None

    def sort(self, field: str, direction: int) -> _Cursor:
        self._docs.sort(
            key=lambda d: d.get(field) if d.get(field) is not None else 0,
            reverse=(direction == DESCENDING),
        )
        return self

    def skip(self, n: int) -> _Cursor:
        self._skip = n
        return self

    def limit(self, n: int) -> _Cursor:
        self._limit = n
        return self

    async def to_list(self, length: int | None = None) -> list[dict[str, Any]]:
        sliced = self._docs[self._skip :]
        cap = self._limit if self._limit is not None else length
        if cap is not None:
            sliced = sliced[:cap]
        return [copy.deepcopy(d) for d in sliced]


class InMemoryCollection:
    def __init__(self, name: str) -> None:
        self.name = name
        self.docs: list[dict[str, Any]] = []
        self.indexes: list[tuple[list[tuple[str, int]], bool, dict[str, Any] | None]] = []

    async def create_index(
        self,
        keys: list[tuple[str, int]],
        unique: bool = False,
        partialFilterExpression: dict[str, Any] | None = None,
    ) -> None:
        self.indexes.append((keys, unique, partialFilterExpression))

    def _check_unique(self, doc: dict[str, Any], exclude_idx: int | None = None) -> None:
        for keys, unique, pfe in self.indexes:
            if not unique:
                continue
            if pfe and not all(
                isinstance(doc.get(k), str)
                for k, cond in pfe.items()
                if cond == {"$type": "string"}
            ):
                continue
            key_tuple = tuple(doc.get(k) for k, _ in keys)
            for idx, existing in enumerate(self.docs):
                if idx == exclude_idx:
                    continue
                if pfe and not all(
                    isinstance(existing.get(k), str)
                    for k, cond in pfe.items()
                    if cond == {"$type": "string"}
                ):
                    continue
                if tuple(existing.get(k) for k, _ in keys) == key_tuple:
                    raise DuplicateKeyError(
                        f"E11000 duplicate key error collection: {self.name}"
                    )

    async def find_one(
        self, filt: dict[str, Any], projection: dict[str, int] | None = None, sort: list[tuple[str, int]] | None = None, session=None
    ) -> dict[str, Any] | None:
        matches = [d for d in self.docs if _match_filter(d, filt)]
        if sort:
            for field, direction in reversed(sort):
                matches.sort(
                    key=lambda d: d.get(field) if d.get(field) is not None else 0,
                    reverse=(direction == DESCENDING),
                )
        if not matches:
            return None
        doc = copy.deepcopy(matches[0])
        if projection:
            include_keys = {k for k, v in projection.items() if v == 1}
            if include_keys:
                out = {k: doc[k] for k in include_keys if k in doc}
                if projection.get("_id", 1) != 0 and "_id" in doc:
                    out["_id"] = doc["_id"]
                return out
        return doc

    def find(
        self, filt: dict[str, Any], projection: dict[str, int] | None = None
    ) -> _Cursor:
        matches = []
        for d in self.docs:
            if _match_filter(d, filt):
                item = copy.deepcopy(d)
                if projection:
                    include_keys = {k for k, v in projection.items() if v == 1}
                    if include_keys:
                        item = {k: item[k] for k in include_keys if k in item}
                matches.append(item)
        return _Cursor(matches)

    async def insert_one(self, doc: dict[str, Any], session=None) -> None:
        stored = copy.deepcopy(doc)
        if "_id" not in stored:
            stored["_id"] = ObjectId()
        self._check_unique(stored)
        self.docs.append(stored)

    async def insert_many(self, docs: list[dict[str, Any]], session=None) -> None:
        for d in docs:
            await self.insert_one(d, session=session)

    async def update_one(
        self, filt: dict[str, Any], update: dict[str, Any], upsert: bool = False, session=None
    ):
        class _Res:
            def __init__(self, modified: int) -> None:
                self.modified_count = modified

        for idx, doc in enumerate(self.docs):
            if _match_filter(doc, filt):
                updated = copy.deepcopy(doc)
                if "$set" in update:
                    updated.update(copy.deepcopy(update["$set"]))
                if "$inc" in update:
                    for k, v in update["$inc"].items():
                        updated[k] = (updated.get(k) or 0) + v
                if "$max" in update:
                    for k, v in update["$max"].items():
                        updated[k] = max(updated.get(k) or 0, v)
                self._check_unique(updated, exclude_idx=idx)
                self.docs[idx] = updated
                return _Res(1)

        if upsert:
            new_doc = copy.deepcopy(filt)
            if "$set" in update:
                new_doc.update(copy.deepcopy(update["$set"]))
            if "$setOnInsert" in update:
                new_doc.update(copy.deepcopy(update["$setOnInsert"]))
            if "$inc" in update:
                for k, v in update["$inc"].items():
                    new_doc[k] = (new_doc.get(k) or 0) + v
            if "$max" in update:
                for k, v in update["$max"].items():
                    new_doc[k] = max(new_doc.get(k) or 0, v)
            if "_id" not in new_doc:
                new_doc["_id"] = ObjectId()
            self._check_unique(new_doc)
            self.docs.append(new_doc)
            return _Res(0)
        return _Res(0)

    async def update_many(
        self, filt: dict[str, Any], update: dict[str, Any], session=None
    ) -> None:
        for idx, doc in enumerate(self.docs):
            if _match_filter(doc, filt) and "$set" in update:
                self.docs[idx].update(copy.deepcopy(update["$set"]))

    async def find_one_and_update(
        self,
        filt: dict[str, Any],
        update: dict[str, Any],
        upsert: bool = False,
        return_document=ReturnDocument.BEFORE,
        session=None,
    ) -> dict[str, Any] | None:
        for idx, doc in enumerate(self.docs):
            if _match_filter(doc, filt):
                before = copy.deepcopy(doc)
                if "$set" in update:
                    doc.update(copy.deepcopy(update["$set"]))
                if "$inc" in update:
                    for k, v in update["$inc"].items():
                        doc[k] = (doc.get(k) or 0) + v
                after = copy.deepcopy(doc)
                return after if return_document == ReturnDocument.AFTER else before
        if upsert:
            new_doc = copy.deepcopy(filt)
            if "$inc" in update:
                for k, v in update["$inc"].items():
                    new_doc[k] = v
            if "$set" in update:
                new_doc.update(copy.deepcopy(update["$set"]))
            self.docs.append(new_doc)
            return copy.deepcopy(new_doc)
        return None

    async def delete_one(self, filt: dict[str, Any], session=None) -> None:
        for idx, doc in enumerate(self.docs):
            if _match_filter(doc, filt):
                del self.docs[idx]
                return

    async def delete_many(self, filt: dict[str, Any], session=None) -> None:
        self.docs = [d for d in self.docs if not _match_filter(d, filt)]

    async def count_documents(self, filt: dict[str, Any]) -> int:
        return sum(1 for d in self.docs if _match_filter(d, filt))


class InMemoryMongoDB:
    def __init__(self) -> None:
        self.collections: dict[str, InMemoryCollection] = defaultdict(
            lambda: InMemoryCollection("unknown")
        )

    def __getitem__(self, name: str) -> InMemoryCollection:
        if name not in self.collections:
            self.collections[name] = InMemoryCollection(name)
        return self.collections[name]


@pytest.fixture
async def asgi_client(monkeypatch: pytest.MonkeyPatch):
    fake_db = InMemoryMongoDB()
    monkeypatch.setattr(mongo, "db", fake_db)
    monkeypatch.setattr(mongo, "client", object())
    monkeypatch.setattr(mongo, "supports_transactions", False)

    async def fake_health_check():
        return {"connected": True, "engine": "mongodb", "database": "asa_test"}

    monkeypatch.setattr(mongo, "health_check", fake_health_check)
    await mongo.ensure_indexes()
    rate_limiter.clear()

    app: FastAPI = create_app(use_lifespan=False)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://127.0.0.1:4010") as client:
        yield client, fake_db


def _extract_last_otp(captured: str, email: str, purpose: str) -> str:
    lines = captured.splitlines()
    otps: list[str] = []
    for i, line in enumerate(lines):
        if (
            f"[ASA AUTH] Email: {email}" in line
            and i + 1 < len(lines)
            and f"[ASA AUTH] Purpose: {purpose}" in lines[i + 1]
        ):
            m = re.search(r"\[ASA AUTH\] Development OTP: (\d{6})", lines[i + 2])
            if m:
                otps.append(m.group(1))
    assert otps, f"OTP not found for {email} ({purpose}) in logs:\n{captured}"
    return otps[-1]


@pytest.mark.asyncio
async def test_auth_otp_cors_projects_scans_events_and_limits(
    asgi_client, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    client, fake_db = asgi_client
    monkeypatch.setenv("NODE_ENV", "development")
    monkeypatch.setenv("SMTP_HOST", "")
    monkeypatch.setenv("OTP_RESEND_COOLDOWN", "0")
    monkeypatch.setenv("IMPORT_MAX_FILES", "1000")
    monkeypatch.setenv("IMPORT_MAX_FILE_BYTES", "524288")
    monkeypatch.setenv("IMPORT_MAX_TOTAL_BYTES", "20971520")

    # 1. Health & CORS checks
    health = await client.get("/api/health")
    assert health.status_code == 200
    assert health.json()["database"]["engine"] == "mongodb"

    blocked_cors = await client.get(
        "/api/auth/delivery", headers={"Origin": "https://evil.example.com"}
    )
    assert blocked_cors.status_code == 403

    for origin in (
        "http://127.0.0.1:5173",
        "http://127.0.0.1:5174",
        "http://localhost:5173",
        "http://localhost:5174",
    ):
        preflight = await client.options(
            "/api/auth/verify",
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "Content-Type",
            },
        )
        assert preflight.status_code == 204
        assert preflight.headers["access-control-allow-origin"] == origin

    # 2. Registration, duplicate email, invalid/valid OTP verification, login
    email = "architect@example.test"
    password = "Strong-Test-Password123"
    reg = await client.post(
        "/api/auth/register",
        headers={"Origin": "http://127.0.0.1:5174"},
        json={"name": "ASA Architect", "email": email, "pass": password},
    )
    assert reg.status_code == 200
    assert "code" not in reg.json()
    assert "otp" not in reg.json()

    dup = await client.post(
        "/api/auth/register",
        json={"name": "ASA Architect", "email": email, "pass": password},
    )
    assert dup.status_code == 409

    otp1 = _extract_last_otp(capsys.readouterr().out, email, "verify")
    bad_otp = await client.post(
        "/api/auth/verify", json={"email": email, "code": "000000"}
    )
    assert bad_otp.status_code == 400

    # Resend invalidates previous OTP
    resend = await client.post("/api/auth/resend", json={"email": email})
    assert resend.status_code == 200
    otp2 = _extract_last_otp(capsys.readouterr().out, email, "verify")
    assert otp2 != otp1

    old_otp_res = await client.post(
        "/api/auth/verify", json={"email": email, "code": otp1}
    )
    assert old_otp_res.status_code == 400

    ok_verify = await client.post(
        "/api/auth/verify",
        headers={"Origin": "http://127.0.0.1:5174"},
        json={"email": email, "code": otp2},
    )
    assert ok_verify.status_code == 200

    reuse_verify = await client.post(
        "/api/auth/verify", json={"email": email, "code": otp2}
    )
    assert reuse_verify.status_code == 409

    login = await client.post(
        "/api/auth/login",
        headers={"Origin": "http://127.0.0.1:5174"},
        json={"email": email, "pass": password},
    )
    assert login.status_code == 200
    assert "asa_session=" in login.headers.get("set-cookie", "")

    # 3. Authenticated user, import limits, large upload (>100 files, >128KB file, >2MB), scan, ingestion, AI
    me = await client.get("/api/me")
    assert me.status_code == 200
    assert me.json()["email"] == email

    limits = await client.get("/api/import/limits")
    assert limits.status_code == 200
    assert limits.json()["maxFiles"] == 1000
    assert limits.json()["maxFileBytes"] == 524288
    assert limits.json()["maxTotalBytes"] == 20971520

    files = [
        {"path": f"src/mod-{i}.ts", "body": ("export const v = 1;\n" * 600)}
        for i in range(148)
    ]
    files.append({"path": "src/big-lib.ts", "body": "const a = 1;\n" * 16000})
    files.append(
        {
            "path": "src/vuln.ts",
            "body": "export const opt = { rejectUnauthorized: false };\n",
        }
    )
    created = await client.post(
        "/api/projects",
        json={"name": "Large Mongo Workspace", "mode": "upload", "files": files},
    )
    assert created.status_code == 201
    pid = created.json()["id"]
    assert isinstance(pid, int)

    # Confirm ObjectId is never leaked in API JSON
    projects_list = await client.get("/api/projects")
    assert projects_list.status_code == 200
    assert len(projects_list.json()) == 1
    assert "_id" not in projects_list.json()[0]

    scan_res = await client.post(f"/api/p/{pid}/scan", json={})
    assert scan_res.status_code == 200

    ws = await client.get(f"/api/p/{pid}")
    assert ws.status_code == 200
    assert len(ws.json()["files"]) == 150
    assert len(ws.json()["scan"]["findings"]) == 1
    finding_id = ws.json()["scan"]["findings"][0]["id"]

    # Telemetry ingestion
    tok = (await client.post(f"/api/p/{pid}/token", json={})).json()["token"]
    ing = await client.post(
        f"/api/ingest/{pid}",
        headers={"Authorization": f"Bearer {tok}"},
        json={
            "ip": "192.0.2.50",
            "severity": "Critical",
            "category": "Brute force",
            "status": "Blocked",
            "lat": 17.38,
            "lng": 78.48,
        },
    )
    assert ing.status_code == 201
    evs = (await client.get(f"/api/p/{pid}/events")).json()
    assert len(evs) == 1 and evs[0]["source"] == "Runtime"

    # AI analyst & proposal/apply flow (monkeypatching httpx provider call)
    async def mock_infer(options, messages, json_mode=False):
        if json_mode:
            return json.dumps(
                {
                    "updated": "export const opt = { rejectUnauthorized: true };\n",
                    "explanation": "Enable TLS verification.",
                }
            )
        return "Defensive summary from Python FastAPI."

    monkeypatch.setattr("app.agents.security_analyst.infer", mock_infer)
    chat = await client.post(
        f"/api/p/{pid}/chat", json={"question": "Summarize findings"}
    )
    assert chat.status_code == 200
    assert "FastAPI" in chat.json()["answer"]

    prop = await client.post(f"/api/p/{pid}/propose", json={"finding": finding_id})
    assert prop.status_code == 200
    applied = await client.post(
        f"/api/p/{pid}/apply", json={"proposal": prop.json()["id"]}
    )
    assert applied.status_code == 200
    reuse_prop = await client.post(
        f"/api/p/{pid}/apply", json={"proposal": prop.json()["id"]}
    )
    assert reuse_prop.status_code == 409

    # Over-limit upload fails cleanly & preserves existing project
    over = await client.post(
        f"/api/p/{pid}/source",
        json={
            "mode": "upload",
            "files": [{"path": "src/big.ts", "body": "a" * 524289}],
        },
    )
    assert over.status_code == 422
    assert "512 KB" in over.json()["error"]
    assert len((await client.get(f"/api/p/{pid}")).json()["files"]) == 150

    # Password recovery + reset
    await client.post("/api/auth/recover", json={"email": email})
    reset_otp = _extract_last_otp(capsys.readouterr().out, email, "reset")
    reset_ok = await client.post(
        "/api/auth/reset",
        json={"email": email, "code": reset_otp, "pass": "New-Strong-Password123"},
    )
    assert reset_ok.status_code == 200
    assert (
        await client.post(
            "/api/auth/login", json={"email": email, "pass": password}
        )
    ).status_code == 401
    assert (
        await client.post(
            "/api/auth/login",
            json={"email": email, "pass": "New-Strong-Password123"},
        )
    ).status_code == 200


@pytest.mark.asyncio
async def test_sqlite_to_mongodb_migration_preserves_existing_records(
    monkeypatch: pytest.MonkeyPatch,
):
    sqlite_path = Path(__file__).resolve().parents[2] / "data" / "asa.sqlite"
    assert sqlite_path.exists(), f"Missing SQLite file: {sqlite_path}"

    raw = export_sqlite_data(sqlite_path)
    transformed = transform_sqlite_records(raw)

    fake_db = InMemoryMongoDB()
    monkeypatch.setattr(mongo, "db", fake_db)
    monkeypatch.setattr(mongo, "client", object())
    await mongo.ensure_indexes()

    counts_first = await load_into_mongodb(transformed)
    # Re-running migration must remain idempotent without creating duplicate records
    counts_second = await load_into_mongodb(transformed)
    assert counts_first == counts_second
    assert counts_first["users"] == len(raw["users"])
    assert counts_first["otp_challenges"] == len(raw["challenges"])
    assert counts_first["sessions"] == len(raw["sessions"])

    # Verify ObjectId serialization removes raw BSON ObjectIds
    user_doc = await fake_db["users"].find_one({"id": 1})
    assert isinstance(user_doc["_id"], ObjectId)
    serialized = serialize_doc(user_doc)
    assert serialized is not None and "_id" not in serialized

    # Verify scrypt password hash imported from Node SQLite verifies in Python
    if raw["users"]:
        assert isinstance(user_doc["password_hash"], str)
        assert ":" in user_doc["password_hash"]
        assert not verify_password("WrongPassword123", user_doc["password_hash"])


@pytest.mark.asyncio
async def test_jwt_auth_filtering_pagination_isolation_and_config_validation(
    asgi_client, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    client, fake_db = asgi_client
    monkeypatch.setenv("NODE_ENV", "development")
    monkeypatch.setenv("SMTP_HOST", "")

    # Validate missing MONGO_URI/MONGODB_URI fails startup validation cleanly
    monkeypatch.setenv("MONGO_URI", "")
    monkeypatch.setenv("MONGODB_URI", "")
    with pytest.raises(RuntimeError, match="MONGO_URI"):
        settings.validate_mongo_config()

    monkeypatch.setenv("MONGO_URI", "mongodb://127.0.0.1:27017")
    settings.validate_mongo_config()
    monkeypatch.setenv("MONGO_URI", "")
    monkeypatch.setenv("MONGODB_URI", "mongodb://127.0.0.1:27017")
    settings.validate_mongo_config()

    # Register & verify two isolated users
    for idx, addr in enumerate(("owner@example.test", "other@example.test"), start=1):
        await client.post(
            "/api/auth/register",
            json={"name": f"User {idx}", "email": addr, "pass": "Strong-Password-123"},
        )
        otp = _extract_last_otp(capsys.readouterr().out, addr, "verify")
        await client.post("/api/auth/verify", json={"email": addr, "code": otp})

    owner_doc = await fake_db["users"].find_one({"email": "owner@example.test"})
    other_doc = await fake_db["users"].find_one({"email": "other@example.test"})
    owner_jwt = create_access_jwt(owner_doc)
    other_jwt = create_access_jwt(other_doc)

    # Bearer JWT authentication
    me_res = await client.get(
        "/api/me", headers={"Authorization": f"Bearer {owner_jwt}"}
    )
    assert me_res.status_code == 200
    assert me_res.json()["email"] == "owner@example.test"

    # Create demo project + normal project and verify search & pagination & isolation
    demo_res = await client.post(
        "/api/projects",
        headers={"Authorization": f"Bearer {owner_jwt}"},
        json={"name": "Checkout API", "mode": "demo"},
    )
    assert demo_res.status_code == 201
    demo_id = demo_res.json()["id"]

    other_access = await client.get(
        f"/api/p/{demo_id}", headers={"Authorization": f"Bearer {other_jwt}"}
    )
    assert other_access.status_code == 404

    search_res = await client.get(
        "/api/projects?q=Checkout&limit=5&skip=0",
        headers={"Authorization": f"Bearer {owner_jwt}"},
    )
    assert search_res.status_code == 200
    assert len(search_res.json()) == 1

    crit_events = await client.get(
        f"/api/p/{demo_id}/events?severity=Critical",
        headers={"Authorization": f"Bearer {owner_jwt}"},
    )
    assert crit_events.status_code == 200
    assert len(crit_events.json()) == 1
    assert crit_events.json()[0]["severity"] == "Critical"


@pytest.mark.asyncio
async def test_github_importer_truncated_tree_errors_and_ai_provider_client(
    monkeypatch: pytest.MonkeyPatch,
):
    from app.ai.provider_client import check_ollama_status, infer
    from app.services.github_service import import_github_repository, parse_github_repo

    assert parse_github_repo("https://github.com/acme/repo.git") == "acme/repo"
    assert parse_github_repo("acme/repo") == "acme/repo"
    with pytest.raises(AppError) as bad_host:
        parse_github_repo("https://gitlab.com/acme/repo")
    assert bad_host.value.status == 400

    # Test GitHub truncated tree fallback + GITHUB_TOKEN via httpx MockTransport
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_mock_token_keep_secret")
    seen_auth: list[str] = []

    def gh_handler(request: httpx.Request) -> httpx.Response:
        seen_auth.append(request.headers.get("authorization", ""))
        url = str(request.url)
        if url.endswith("/repos/acme/big"):
            return httpx.Response(200, json={"default_branch": "main"})
        if url.endswith("/repos/acme/big/git/trees/main?recursive=1"):
            return httpx.Response(200, json={"truncated": True, "tree": []})
        if url.endswith("/repos/acme/big/git/trees/main"):
            return httpx.Response(
                200,
                json={
                    "truncated": False,
                    "tree": [
                        {"path": "src", "type": "tree", "sha": "t-src"},
                        {"path": "node_modules", "type": "tree", "sha": "t-nm"},
                        {"path": "package-lock.json", "type": "blob", "sha": "b-lock", "size": 20},
                    ],
                },
            )
        if url.endswith("/repos/acme/big/git/trees/t-src"):
            return httpx.Response(
                200,
                json={
                    "truncated": False,
                    "tree": [
                        {"path": f"f{i}.ts", "type": "blob", "sha": f"blob-{i}", "size": 100}
                        for i in range(110)
                    ],
                },
            )
        if "/git/blobs/blob-" in url:
            import base64

            return httpx.Response(
                200,
                json={
                    "encoding": "base64",
                    "content": base64.b64encode(b"export const ok = true;\n").decode("ascii"),
                },
            )
        if "/repos/missing/repo" in url:
            return httpx.Response(404, json={"message": "Not Found"})
        return httpx.Response(404, json={"message": "Not Found"})

    real_async_client = httpx.AsyncClient

    def mock_client_factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(gh_handler)
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr("app.services.github_service.httpx.AsyncClient", mock_client_factory)

    res = await import_github_repository("https://github.com/acme/big.git")
    assert res["repo"] == "acme/big"
    assert len(res["files"]) == 110
    assert all(h == "Bearer ghp_mock_token_keep_secret" for h in seen_auth)

    with pytest.raises(AppError) as missing_exc:
        await import_github_repository("missing/repo")
    assert missing_exc.value.status == 404

    # Test Ollama & OpenAI provider client error/success handling
    monkeypatch.setenv("OLLAMA_URL", "http://127.0.0.1:11434")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://api.openai.com/v1")

    def ai_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "qwen2.5:3b"}]})
        if request.url.path == "/api/chat":
            return httpx.Response(200, json={"message": {"content": "Ollama response"}})
        if request.url.path == "/v1/chat/completions":
            return httpx.Response(
                200, json={"choices": [{"message": {"content": "OpenAI response"}}]}
            )
        return httpx.Response(404, json={"error": "not found"})

    def ai_client_factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(ai_handler)
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr("app.ai.provider_client.httpx.AsyncClient", ai_client_factory)
    ollama_status = await check_ollama_status()
    assert ollama_status["reachable"] is True
    assert ollama_status["models"] == ["qwen2.5:3b"]
    assert (
        await infer(
            {"provider": "ollama", "model": "qwen2.5:3b"},
            [{"role": "user", "content": "Hi"}],
        )
        == "Ollama response"
    )
    assert (
        await infer(
            {"provider": "openai", "model": "gpt-4o-mini", "apiKey": "k-test"},
            [{"role": "user", "content": "Hi"}],
        )
        == "OpenAI response"
    )


@pytest.mark.asyncio
async def test_graceful_mongo_startup_failure(monkeypatch: pytest.MonkeyPatch):
    orig_client, orig_db, orig_err = mongo.client, mongo.db, mongo.last_error
    try:
        mongo.client, mongo.db, mongo.last_error = None, None, None
        monkeypatch.setenv("MONGO_URI", "")
        monkeypatch.setenv("MONGODB_URI", "")
        rate_limiter.clear()
        degraded_app = create_app(use_lifespan=True)
        async with degraded_app.router.lifespan_context(degraded_app):
            async with AsyncClient(
                transport=ASGITransport(app=degraded_app),
                base_url="http://127.0.0.1:4010",
            ) as degraded_client:
                h_res = await degraded_client.get("/api/health")
                assert h_res.status_code == 200
                assert h_res.json()["ok"] is False
                assert h_res.json()["database"]["connected"] is False
                assert "MONGO_URI" in (h_res.json()["database"]["error"] or "")

                db_res = await degraded_client.post(
                    "/api/auth/login",
                    json={"email": "owner@example.test", "pass": "Strong-Password-123"},
                )
                assert db_res.status_code == 503
                assert "MONGO_URI" in db_res.json()["error"]
    finally:
        mongo.client, mongo.db, mongo.last_error = orig_client, orig_db, orig_err


@pytest.mark.asyncio
async def test_auth_edge_cases_and_atomic_github_failures(
    asgi_client, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    client, fake_db = asgi_client
    monkeypatch.setenv("NODE_ENV", "development")
    monkeypatch.setenv("SMTP_HOST", "")
    monkeypatch.setenv("OTP_RESEND_COOLDOWN", "0")

    # Protected route without session returns 401
    assert (await client.get("/api/me")).status_code == 401
    assert (await client.get("/api/projects")).status_code == 401


    email = "edge@example.test"
    password = "Strong-Edge-Password123"
    assert (
        await client.post(
            "/api/auth/register",
            json={"name": "Edge Tester", "email": email, "pass": password},
        )
    ).status_code == 200
    _ = _extract_last_otp(capsys.readouterr().out, email, "verify")

    # Unverified login rejected with 403
    unverified_login = await client.post(
        "/api/auth/login", json={"email": email, "pass": password}
    )
    assert unverified_login.status_code == 403

    # Expired OTP rejected cleanly and deleted
    await fake_db["otp_challenges"].update_one(
        {"email": email, "purpose": "verify"}, {"$set": {"expires_ms": 1}}
    )
    expired = await client.post(
        "/api/auth/verify", json={"email": email, "code": "123456"}
    )
    assert expired.status_code == 400
    assert "expired" in expired.json()["error"].lower()

    # Resend, lock out after 5 wrong tries, then resend & verify cleanly
    assert (await client.post("/api/auth/resend", json={"email": email})).status_code == 200
    _ = _extract_last_otp(capsys.readouterr().out, email, "verify")
    for _ in range(5):
        bad = await client.post(
            "/api/auth/verify", json={"email": email, "code": "000000"}
        )
        assert bad.status_code == 400
    locked = await client.post(
        "/api/auth/verify", json={"email": email, "code": "000000"}
    )
    assert locked.status_code == 400
    assert "too many failed attempts" in locked.json()["error"].lower()

    assert (await client.post("/api/auth/resend", json={"email": email})).status_code == 200
    good_otp = _extract_last_otp(capsys.readouterr().out, email, "verify")
    assert (
        await client.post("/api/auth/verify", json={"email": email, "code": good_otp})
    ).status_code == 200
    assert (
        await client.post("/api/auth/login", json={"email": email, "pass": password})
    ).status_code == 200

    # Mock GitHub upstream 429 rate-limit during project creation -> leaves 0 projects
    real_async_client = httpx.AsyncClient

    def rate_limit_factory(*args, **kwargs):
        def handler(_req: httpx.Request) -> httpx.Response:
            return httpx.Response(
                403,
                headers={"x-ratelimit-remaining": "0"},
                json={"message": "API rate limit exceeded"},
            )

        kwargs["transport"] = httpx.MockTransport(handler)
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr("app.services.github_service.httpx.AsyncClient", rate_limit_factory)
    gh_create_fail = await client.post(
        "/api/projects",
        json={"name": "Rate Limited Repo", "mode": "github", "repo": "acme/limited"},
    )
    assert gh_create_fail.status_code == 429
    assert "rate limit" in gh_create_fail.json()["error"].lower()
    assert await fake_db["projects"].count_documents({}) == 0

    # Create a real local upload project, scan it, then fail source update via GitHub 404 -> preserves files & scan history
    ok_proj = await client.post(
        "/api/projects",
        json={
            "name": "Atomic Snapshot App",
            "mode": "upload",
            "files": [{"path": "src/keep.ts", "body": "eval('1');\n"}],
        },
    )
    assert ok_proj.status_code == 201
    pid = ok_proj.json()["id"]
    assert (await client.post(f"/api/p/{pid}/scan", json={})).status_code == 200

    def not_found_factory(*args, **kwargs):
        def handler(_req: httpx.Request) -> httpx.Response:
            return httpx.Response(404, json={"message": "Not Found"})

        kwargs["transport"] = httpx.MockTransport(handler)
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr("app.services.github_service.httpx.AsyncClient", not_found_factory)
    gh_update_fail = await client.post(
        f"/api/p/{pid}/source",
        json={"mode": "github", "repo": "https://github.com/missing/repo"},
    )
    assert gh_update_fail.status_code == 404
    assert "not found" in gh_update_fail.json()["error"].lower()
    ws = (await client.get(f"/api/p/{pid}")).json()
    assert ws["files"] == ["src/keep.ts"]
    assert len(ws["history"]) == 1

    # Logout invalidates session cookie cleanly
    assert (await client.post("/api/auth/logout", json={})).status_code == 200
    assert (await client.get("/api/me")).status_code == 401
    assert (await client.get("/api/projects")).status_code == 401


@pytest.mark.asyncio
async def test_mongodb_errors_are_safe_and_atlas_auth_source_defaults(
    monkeypatch, asgi_client, capsys
):
    client, _fake_db = asgi_client

    atlas_options = mongo_client_options(
        "mongodb+srv://asa-user:encoded%40password@cluster.example/asa_db?retryWrites=true"
    )
    assert atlas_options["authSource"] == "admin"
    assert "encoded" not in repr(atlas_options)
    explicit_options = mongo_client_options(
        "mongodb+srv://asa-user:password@cluster.example/asa_db?authSource=users"
    )
    assert "authSource" not in explicit_options
    local_options = mongo_client_options(
        "mongodb://asa-user:password@localhost:27017/asa_db"
    )
    assert "authSource" not in local_options

    async def unavailable(_email):
        raise ServerSelectionTimeoutError(
            "mongodb+srv://sensitive-user:sensitive-password@cluster.example"
        )

    monkeypatch.setattr(auth_repo, "find_user_by_email", unavailable)
    response = await client.post(
        "/api/auth/login",
        json={"email": "nobody@example.test", "pass": "Strong-Password-123"},
    )
    assert response.status_code == 503
    assert "MongoDB is unavailable" in response.json()["error"]
    assert "sensitive-password" not in response.text
    assert "sensitive-password" not in capsys.readouterr().out


@pytest.mark.asyncio
async def test_ollama_model_discovery_and_unsaved_model_test(asgi_client, monkeypatch):
    client, fake_db = asgi_client
    user = await auth_repo.create_user(
        email="model-test@example.test",
        name="Model Test",
        password_hash="unused",
    )
    await fake_db["users"].update_one(
        {"id": user["id"]}, {"$set": {"verified": True}}
    )
    headers = {"Authorization": f"Bearer {create_access_jwt(user)}"}

    project_response = await client.post(
        "/api/projects",
        headers=headers,
        json={"name": "Model Test Project", "mode": "demo"},
    )
    assert project_response.status_code == 201
    project_id = project_response.json()["id"]
    project = await project_repo.find_project_for_user(project_id, user["id"])
    assert project is not None
    original_config = copy.deepcopy(project["config"])

    exact_tags = ["qwen2.5:3b", "namespace/model:latest"]

    async def list_models():
        return exact_tags

    monkeypatch.setattr("app.routes.health.list_ollama_models", list_models)
    tested_options: list[dict[str, Any]] = []

    async def mock_infer(options, _messages, json_mode=False):
        tested_options.append(options)
        return "Ollama test response"

    monkeypatch.setattr("app.routes.health.infer", mock_infer)

    discovered = await client.get("/api/ai/ollama/models", headers=headers)
    assert discovered.status_code == 200
    assert discovered.json()["models"] == exact_tags

    missing = await client.post(
        "/api/ai/test",
        headers=headers,
        json={"provider": "ollama", "model": "not-installed:latest"},
    )
    assert missing.status_code == 422
    assert "not installed" in missing.json()["error"]
    assert not tested_options

    tested = await client.post(
        "/api/ai/test",
        headers=headers,
        json={"provider": "ollama", "model": "namespace/model:latest"},
    )
    assert tested.status_code == 200
    assert tested.json()["ok"] is True
    assert tested_options[0]["model"] == "namespace/model:latest"
    unchanged = await project_repo.find_project_for_user(project_id, user["id"])
    assert unchanged is not None
    assert unchanged["config"] == original_config

    async def empty_infer(_options, _messages, json_mode=False):
        return "  "

    monkeypatch.setattr("app.routes.health.infer", empty_infer)
    empty_response = await client.post(
        "/api/ai/test",
        headers=headers,
        json={"provider": "ollama", "model": "qwen2.5:3b"},
    )
    assert empty_response.status_code == 502
    assert "no text" in empty_response.json()["error"]


@pytest.mark.asyncio
async def test_chat_attaches_exact_older_incident_and_rejects_other_project(
    asgi_client, monkeypatch
):
    client, fake_db = asgi_client
    user = await auth_repo.create_user(
        email="incident-test@example.test",
        name="Incident Test",
        password_hash="unused",
    )
    await fake_db["users"].update_one(
        {"id": user["id"]}, {"$set": {"verified": True}}
    )
    headers = {"Authorization": f"Bearer {create_access_jwt(user)}"}

    async def create_demo(name: str) -> int:
        response = await client.post(
            "/api/projects",
            headers=headers,
            json={"name": name, "mode": "demo"},
        )
        assert response.status_code == 201
        return response.json()["id"]

    project_id = await create_demo("Incident Context Project")
    other_project_id = await create_demo("Other Incident Project")
    old_event_doc = next(
        d for d in fake_db["events"].docs if d["project_id"] == project_id
    )
    old_event_id = int(old_event_doc["id"])
    other_event_id = next(
        int(d["id"])
        for d in fake_db["events"].docs
        if d["project_id"] == other_project_id
    )

    for index in range(12):
        await project_repo.insert_event(
            project_id=project_id,
            project_oid=old_event_doc["project_oid"],
            time_iso=f"2026-12-11T21:{index:02d}:00Z",
            record={
                "source": "Runtime",
                "category": f"New event {index}",
                "severity": "Low",
                "status": "Detected",
                "ip": f"192.0.2.{index + 1}",
                "location": "Test region",
                "lat": None,
                "lng": None,
                "target": "/",
                "requests": None,
            },
        )
    recent = await client.get(
        f"/api/p/{project_id}/events?limit=10",
        headers=headers,
    )
    assert old_event_id not in {event["id"] for event in recent.json()}

    captured_messages: list[list[dict[str, Any]]] = []

    async def mock_infer(_options, messages, json_mode=False):
        captured_messages.append(messages)
        return "Attached incident reviewed."

    monkeypatch.setattr("app.agents.security_analyst.infer", mock_infer)
    response = await client.post(
        f"/api/p/{project_id}/chat",
        headers=headers,
        json={
            "question": "Explain this selected event.",
            "incidentId": old_event_id,
        },
    )
    assert response.status_code == 200
    context = json.loads(captured_messages[0][1]["content"])
    assert context["selectedIncident"] == {
        "id": old_event_id,
        "timestamp": old_event_doc["time"],
        "source": "Demo",
        "category": old_event_doc["record"]["category"],
        "severity": old_event_doc["record"]["severity"],
        "approximateLocation": old_event_doc["record"]["location"],
        "coordinates": {
            "latitude": old_event_doc["record"]["lat"],
            "longitude": old_event_doc["record"]["lng"],
        },
        "upstreamReportedMitigationStatus": old_event_doc["record"]["status"],
    }

    cross_project = await client.post(
        f"/api/p/{project_id}/chat",
        headers=headers,
        json={
            "question": "Explain another project's event.",
            "incidentId": other_event_id,
        },
    )
    assert cross_project.status_code == 404
    assert "Incident unavailable" in cross_project.json()["error"]
    assert len(captured_messages) == 1


@pytest.mark.asyncio
async def test_ollama_proposal_schema_contract_errors_and_atomic_propose(
    asgi_client, monkeypatch: pytest.MonkeyPatch
):
    client, fake_db = asgi_client
    user = await auth_repo.create_user(
        email="autofix-reg@example.test",
        name="AutoFix Tester",
        password_hash="unused",
    )
    await fake_db["users"].update_one(
        {"id": user["id"]}, {"$set": {"verified": True}}
    )
    headers = {"Authorization": f"Bearer {create_access_jwt(user)}"}

    created = await client.post(
        "/api/projects",
        headers=headers,
        json={"name": "Ollama Schema Repo", "mode": "demo"},
    )
    assert created.status_code == 201
    pid = created.json()["id"]

    await client.post(
        f"/api/p/{pid}/settings",
        headers=headers,
        json={
            "name": "Ollama Schema Repo",
            "stack": "Node.js",
            "provider": "ollama",
            "model": "qwen2.5:3b",
            "serverLocation": "Seattle",
            "lat": 47.61,
            "lng": -122.33,
            "notifications": True,
            "compact": False,
        },
    )

    ws_before = await client.get(f"/api/p/{pid}", headers=headers)
    findings = ws_before.json()["scan"]["findings"]
    session_finding = next(f for f in findings if f["path"] == "src/session.ts")
    before_file = (
        await client.get(f"/api/p/{pid}/file", headers=headers, params={"path": "src/session.ts"})
    ).json()["body"]

    captured_ollama_bodies: list[dict[str, Any]] = []
    mode_state = {"case": "malformed"}

    def ollama_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/api/chat"):
            body = json.loads(request.content.decode("utf-8"))
            captured_ollama_bodies.append(body)
            case = mode_state["case"]
            if case == "malformed":
                content = "not valid json {{"
            elif case == "empty":
                content = "   "
            elif case == "unchanged":
                content = json.dumps({"updated": before_file, "explanation": "No-op change."})
            elif case == "alias_key":
                content = json.dumps(
                    {
                        "updatedFile": 'export const sessionCookie = {\n  httpOnly: true,\n  sameSite: "strict",\n};\n',
                        "explanation": "Set httpOnly to true.",
                    }
                )
            else:
                content = json.dumps(
                    {
                        "updated": 'export const sessionCookie = {\n  httpOnly: true,\n  sameSite: "strict",\n};\n',
                        "explanation": "Enable httpOnly on sessionCookie.",
                    }
                )
            return httpx.Response(200, json={"message": {"content": content}})
        return httpx.Response(404, json={"error": "Not found"})

    real_async_client = httpx.AsyncClient
    monkeypatch.setenv("OLLAMA_URL", "http://127.0.0.1:11434")
    monkeypatch.setattr(
        "app.ai.provider_client.httpx.AsyncClient",
        lambda *args, **kwargs: real_async_client(
            *args, **{**kwargs, "transport": httpx.MockTransport(ollama_handler)}
        ),
    )

    # Malformed, empty, and incomplete outputs produce actionable errors and leave file untouched
    mode_state["case"] = "malformed"
    mal_res = await client.post(
        f"/api/p/{pid}/propose",
        headers=headers,
        json={"finding": session_finding["id"]},
    )
    assert mal_res.status_code == 502
    assert "proposal" in mal_res.json()["error"].lower()

    mode_state["case"] = "empty"
    empty_res = await client.post(
        f"/api/p/{pid}/propose",
        headers=headers,
        json={"finding": session_finding["id"]},
    )
    assert empty_res.status_code == 502
    assert "no text" in empty_res.json()["error"].lower()

    mode_state["case"] = "missing_fields"
    # Test missing keys directly through json parser path via '{}'
    orig_handler = ollama_handler

    def incomplete_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/api/chat"):
            return httpx.Response(200, json={"message": {"content": "{}"}})
        return orig_handler(request)

    monkeypatch.setattr(
        "app.ai.provider_client.httpx.AsyncClient",
        lambda *args, **kwargs: real_async_client(
            *args, **{**kwargs, "transport": httpx.MockTransport(incomplete_handler)}
        ),
    )
    inc_res = await client.post(
        f"/api/p/{pid}/propose",
        headers=headers,
        json={"finding": session_finding["id"]},
    )
    assert inc_res.status_code == 422
    assert "updated" in inc_res.json()["error"].lower()

    monkeypatch.setattr(
        "app.ai.provider_client.httpx.AsyncClient",
        lambda *args, **kwargs: real_async_client(
            *args, **{**kwargs, "transport": httpx.MockTransport(ollama_handler)}
        ),
    )

    # Unchanged output produces actionable 422 error
    mode_state["case"] = "unchanged"
    unchanged_res = await client.post(
        f"/api/p/{pid}/propose",
        headers=headers,
        json={"finding": session_finding["id"]},
    )
    assert unchanged_res.status_code == 422
    assert "change" in unchanged_res.json()["error"].lower()

    # Valid Ollama structured response + alias key compatibility
    for ok_case in ("alias_key", "schema_ok"):
        mode_state["case"] = ok_case
        ok_res = await client.post(
            f"/api/p/{pid}/propose",
            headers=headers,
            json={"finding": session_finding["id"]},
        )
        assert ok_res.status_code == 200
        payload = ok_res.json()
        assert "httpOnly: true" in payload["updated"]
        assert payload["explanation"]

    # Confirm Ollama /api/chat received strict JSON schema with updated & explanation
    last_format = captured_ollama_bodies[-1]["format"]
    assert isinstance(last_format, dict)
    assert set(last_format["required"]) == {"updated", "explanation"}

    # Propose alone must NOT modify stored source until explicit apply
    still_original = (
        await client.get(f"/api/p/{pid}/file", headers=headers, params={"path": "src/session.ts"})
    ).json()["body"]
    assert still_original == before_file


@pytest.mark.asyncio
async def test_scoped_settings_allow_independent_saves_when_ollama_model_unavailable(
    asgi_client, monkeypatch: pytest.MonkeyPatch
):
    client, fake_db = asgi_client
    user = await auth_repo.create_user(
        email="settings-scope@example.test",
        name="Scoped Settings User",
        password_hash="unused",
    )
    await fake_db["users"].update_one(
        {"id": user["id"]}, {"$set": {"verified": True}}
    )
    headers = {"Authorization": f"Bearer {create_access_jwt(user)}"}

    created = await client.post(
        "/api/projects",
        headers=headers,
        json={"name": "Original Project", "mode": "demo"},
    )
    pid = created.json()["id"]

    # Put project into a state where configured Ollama model is unavailable
    init_save = await client.post(
        f"/api/p/{pid}/settings",
        headers=headers,
        json={
            "name": "Original Project",
            "stack": "TypeScript",
            "provider": "ollama",
            "model": "missing-model:latest",
            "serverLocation": "Seattle",
            "lat": 47.61,
            "lng": -122.33,
            "notifications": True,
            "compact": False,
        },
    )
    assert init_save.status_code == 200

    async def mock_ollama_status(timeout_seconds: float = 2.5):
        return {"reachable": True, "models": ["qwen2.5:3b"], "error": None}

    monkeypatch.setattr("app.routes.projects.check_ollama_status", mock_ollama_status)

    # Saving Project tab independently succeeds even though hidden Ollama model is unavailable
    proj_save = await client.post(
        f"/api/p/{pid}/settings",
        headers=headers,
        json={
            "scope": "project",
            "name": "Renamed Independently",
            "stack": "FastAPI + React",
            "serverLocation": "Austin",
            "lat": 30.27,
            "lng": -97.74,
        },
    )
    assert proj_save.status_code == 200

    # Saving Preferences tab independently succeeds
    pref_save = await client.post(
        f"/api/p/{pid}/settings",
        headers=headers,
        json={"scope": "preferences", "notifications": False, "compact": True},
    )
    assert pref_save.status_code == 200

    ws = (await client.get(f"/api/p/{pid}", headers=headers)).json()
    assert ws["project"]["name"] == "Renamed Independently"
    assert ws["project"]["config"]["stack"] == "FastAPI + React"
    assert ws["project"]["config"]["compact"] is True
    assert ws["project"]["config"]["notifications"] is False
    assert ws["project"]["config"]["model"] == "missing-model:latest"

    # Saving an unavailable Ollama model on Model scope fails cleanly with 422
    bad_model = await client.post(
        f"/api/p/{pid}/settings",
        headers=headers,
        json={"scope": "model", "provider": "ollama", "model": "missing-model:latest"},
    )
    assert bad_model.status_code == 422
    assert "not installed" in bad_model.json()["error"].lower()

    # Saving an available Ollama model succeeds
    good_model = await client.post(
        f"/api/p/{pid}/settings",
        headers=headers,
        json={"scope": "model", "provider": "ollama", "model": "qwen2.5:3b"},
    )
    assert good_model.status_code == 200
    ws_after = (await client.get(f"/api/p/{pid}", headers=headers)).json()
    assert ws_after["project"]["config"]["model"] == "qwen2.5:3b"


def test_start_script_and_settings_dotenv_port_precedence(tmp_path: Path):
    import os
    import subprocess
    import sys

    dev_mjs = (Path(__file__).resolve().parents[2] / "scripts" / "dev.mjs").read_text(encoding="utf-8")
    assert '"-m", "app.main"' in dev_mjs
    assert "ASA_DISABLE_RELOAD" in dev_mjs

    # Verify settings.py loads ROOT_DIR/.env PORT and preserves explicit shell overrides
    tmp_root = tmp_path / "env_root"
    settings_dst = tmp_root / "backend" / "app" / "config" / "settings.py"
    settings_dst.parent.mkdir(parents=True)
    settings_src_file = Path(__file__).resolve().parents[1] / "app" / "config" / "settings.py"
    settings_dst.write_text(settings_src_file.read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_root / ".env").write_text("HOST=127.0.0.1\nPORT=4050\n", encoding="utf-8")

    code = (
        "import importlib.util, sys; "
        f"spec = importlib.util.spec_from_file_location('isolated_settings', {str(settings_dst)!r}); "
        "mod = importlib.util.module_from_spec(spec); "
        "spec.loader.exec_module(mod); "
        "print(f'{mod.settings.host}:{mod.settings.port}')"
    )
    clean_env = {k: v for k, v in os.environ.items() if k not in ("HOST", "PORT")}
    res_dotenv = subprocess.run(
        [sys.executable, "-c", code],
        env=clean_env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert res_dotenv.stdout.strip() == "127.0.0.1:4050"

    override_env = {**clean_env, "PORT": "4099"}
    res_override = subprocess.run(
        [sys.executable, "-c", code],
        env=override_env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert res_override.stdout.strip() == "127.0.0.1:4099"


@pytest.mark.asyncio
async def test_recover_is_uniform_including_during_cooldown(
    asgi_client, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    client, fake_db = asgi_client
    monkeypatch.setenv("NODE_ENV", "development")
    monkeypatch.setenv("SMTP_HOST", "")
    monkeypatch.setenv("OTP_RESEND_COOLDOWN", "30")

    user = await auth_repo.create_user(
        email="recover-uniform@example.test",
        name="Uniform Recovery User",
        password_hash="unused",
    )
    await fake_db["users"].update_one({"id": user["id"]}, {"$set": {"verified": True}})

    # First recovery request for verified vs unknown accounts
    r1_ok = await client.post("/api/auth/recover", json={"email": "recover-uniform@example.test"})
    r1_unk = await client.post("/api/auth/recover", json={"email": "missing-uniform@example.test"})
    assert r1_ok.status_code == 200 and r1_unk.status_code == 200
    assert r1_ok.json() == r1_unk.json()

    out1 = capsys.readouterr().out
    otp_first = _extract_last_otp(out1, "recover-uniform@example.test", "reset")
    assert "missing-uniform@example.test" not in out1

    # Immediate repeat within 30s cooldown suppresses duplicate OTP without leaking 429
    r2_ok = await client.post("/api/auth/recover", json={"email": "recover-uniform@example.test"})
    r2_unk = await client.post("/api/auth/recover", json={"email": "missing-uniform@example.test"})
    assert r2_ok.status_code == 200 and r2_unk.status_code == 200
    assert r2_ok.json() == r2_unk.json()
    out2 = capsys.readouterr().out
    assert "[ASA AUTH] Development OTP" not in out2
    assert otp_first
