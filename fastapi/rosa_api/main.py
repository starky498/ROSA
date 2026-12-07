"""ROSA REST API. It can run standalone or be mounted under /rosa."""

import asyncio
import re
from collections import Counter, defaultdict
from typing import Annotated, Literal

from fastapi import FastAPI, Query, Request
from fastapi.responses import JSONResponse

from .catalog import (
    Catalog, CatalogUnavailable, TYPE_LABELS, UnsupportedVersion, normalize_version, search,
)

SystemType = Literal["public_cloud", "btp", "private_cloud", "on_premise"]
Level = Literal["A", "B", "C", "D"]
State = Literal["released", "deprecated", "classicAPI", "stable", "notToBeReleased", "noAPI"]
ObjectType = Annotated[str, Query(min_length=1, max_length=12, pattern=r"^[a-zA-Z0-9_]+$")]
ObjectName = Annotated[str, Query(min_length=1, max_length=120)]
Version = Annotated[str, Query(max_length=18)]
SCOPE = "SAP public catalog only; not a check against a connected SAP system."


def create_app(catalog=None):
    catalog = catalog if catalog is not None else Catalog()
    api = FastAPI(
        title="Aceteroid ROSA — SAP Released Objects",
        version="1.0.0",
        description=SCOPE + " Read-only REST API. No credentials, SAP session, or LLM required.",
        redoc_url=None,
    )
    permits = asyncio.Semaphore(4)

    @api.middleware("http")
    async def bound_catalog_work(request: Request, call_next):
        if not request.url.path.startswith(request.scope.get("root_path", "") + "/api/"):
            return await call_next(request)
        try:
            await asyncio.wait_for(permits.acquire(), timeout=0.25)
        except TimeoutError:
            return JSONResponse({"error": "catalog_busy"}, status_code=503, headers={"Retry-After": "1"})
        try:
            return await call_next(request)
        finally:
            permits.release()

    @api.exception_handler(CatalogUnavailable)
    async def upstream_error(_: Request, exc: CatalogUnavailable):
        return JSONResponse({"error": "catalog_unavailable", "message": str(exc)}, status_code=503)

    @api.exception_handler(UnsupportedVersion)
    async def version_error(_: Request, exc: UnsupportedVersion):
        return JSONResponse({"error": "unsupported_version", "message": str(exc)}, status_code=422)

    def load(system_type, version, level):
        version = normalize_version(version)
        rows, sources = catalog.load(system_type, version, level != "A")
        return rows, dict(system_type=system_type, version=version, sources=sources, evidenceScope=SCOPE)

    @api.get("/health")
    def health():
        return {"status": "ok", "server": "aceteroid-rosa", "version": api.version}

    @api.get("/api/search")
    def search_objects(
        query: Annotated[str, Query(min_length=1, max_length=200)],
        system_type: SystemType = "public_cloud",
        version: Version = "latest",
        clean_core_level: Level = "A",
        object_type: ObjectType | None = None,
        app_component: Annotated[str | None, Query(max_length=40)] = None,
        state: State | None = None,
        limit: Annotated[int, Query(ge=1, le=100)] = 25,
        offset: Annotated[int, Query(ge=0, le=250_000)] = 0,
    ):
        rows, context = load(system_type, version, clean_core_level)
        ranked = search(rows, query, clean_core_level, (object_type or "").upper(),
                        (app_component or "").upper(), state or "")
        page = ranked[offset:offset + limit]
        return {**context, "query": query, "clean_core_level": clean_core_level,
                "total": len(ranked), "offset": offset, "limit": limit,
                "hasMore": offset + len(page) < len(ranked),
                "objects": [{**entry.output(), "relevance": score} for score, entry in page]}

    @api.get("/api/object")
    def get_object(
        object_type: ObjectType, object_name: ObjectName,
        system_type: SystemType = "public_cloud", version: Version = "latest",
        clean_core_level: Level = "D",
    ):
        rows, context = load(system_type, version, clean_core_level)
        item = rows.get(object_type.upper(), object_name.strip().upper())
        if item is None:
            return JSONResponse({**context, "found": False, "status": "not_listed"}, status_code=404)
        if item.level > clean_core_level:
            return JSONResponse({**context, "found": False, "status": "outside_requested_level"},
                                status_code=404)
        return {**context, "found": True, "object": item.output(), "assessment": {
            "level": item.level, "releasedForAbapCloud": item.state == "released",
        }}

    @api.get("/api/successor")
    def successors(
        object_name: ObjectName, object_type: ObjectType | None = None,
        system_type: SystemType = "public_cloud", version: Version = "latest",
    ):
        rows, context = load(system_type, version, "D")
        name = object_name.strip().upper()
        matches = (rows.get(object_type.upper(), name),) if object_type else rows.find_name(name)
        results = []
        for row in matches:
            if row is None:
                continue
            payload = row.output()
            if "successor" in payload:
                for link in payload["successor"]["objects"]:
                    target = rows.get(link["objectType"], link["objectName"])
                    link["catalogStatus"] = target.state if target else "not_listed"
            results.append({**payload, "hasSuccessor": bool(row.successors or row.successor_concept)})
        return {**context, "query": object_name, "results": results,
                "status": "found" if results else "not_listed"}

    @api.get("/api/compliance")
    def compliance(
        object_names: Annotated[str, Query(min_length=1, max_length=4096)],
        target_level: Literal["A", "B"] = "A",
        system_type: SystemType = "public_cloud", version: Version = "latest",
    ):
        names = []
        for name in object_names.split(","):
            label = name.strip()
            kind, separator, identifier = label.upper().rpartition(":")
            if separator and not kind:
                identifier = ""
            names.append((label, kind, identifier))
        if len(names) > 100 or any(not obj or len(obj) > 120 or (kind and not re.fullmatch(r"[A-Z0-9_]{1,12}", kind))
                                  for _, kind, obj in names):
            return JSONResponse({"error": "invalid_objects", "message": "Provide 1–100 NAME or TYPE:NAME entries."},
                                status_code=422)
        rows, context = load(system_type, version, "D")
        untyped = {name for _, kind, name in names if not kind}
        by_name = defaultdict(list)
        if untyped:
            for entry in rows.entries():
                if entry.name in untyped:
                    by_name[entry.name].append(entry)
        results = []
        for label, kind, name in names:
            items = [rows.get(kind, name)] if kind else by_name[name]
            if not items or items[0] is None:
                results.append({"input": label, "status": "not_listed"})
            elif len(items) > 1:
                results.append({"input": label, "status": "ambiguous",
                                "candidates": sorted(row.kind for row in items)})
            else:
                row = items[0]
                permitted = row.state == "released" or (target_level == "B" and row.state == "classicAPI")
                verdict = "compliant" if permitted else "non_compliant" if row.state in (
                    "deprecated", "classicAPI", "stable", "notToBeReleased", "noAPI") else "unknown"
                results.append({"input": label, "status": verdict, **row.output()})
        counts = Counter(row["status"] for row in results)
        return {**context, "targetLevel": target_level, "totalChecked": len(results),
                "compliant": counts["compliant"], "nonCompliant": counts["non_compliant"],
                "notFound": counts["not_listed"], "ambiguous": counts["ambiguous"], "unknown": counts["unknown"],
                "complianceRate": round(100 * counts["compliant"] / len(results), 2), "results": results,
                "note": "Catalog classification only. Use SAP ATC for code-level Clean Core validation."}

    @api.get("/api/versions")
    def versions():
        values, source = catalog.versions()
        return {"total": len(values), "versions": [{"version": name} for name in values],
                "sources": [{key: value for key, value in source.items() if key != "freshUntil"}]}

    @api.get("/api/types")
    def types(system_type: SystemType = "public_cloud", version: Version = "latest", clean_core_level: Level = "A"):
        rows, context = load(system_type, version, clean_core_level)
        grouped = defaultdict(Counter)
        for row in rows.entries():
            if row.level <= clean_core_level:
                grouped[row.kind][row.level] += 1
        return {**context, "clean_core_level": clean_core_level, "totalTypes": len(grouped),
                "types": [{"type": kind, "count": sum(grouped[kind].values()), "byLevel": dict(grouped[kind]),
                           "description": TYPE_LABELS.get(kind, kind)} for kind in sorted(grouped)]}

    @api.get("/api/statistics")
    def stats(system_type: SystemType = "public_cloud", version: Version = "latest", clean_core_level: Level = "A"):
        rows, context = load(system_type, version, clean_core_level)
        levels, states, kinds = Counter(), Counter(), Counter()
        for row in rows.entries():
            if row.level <= clean_core_level:
                levels[row.level] += 1
                states[row.state] += 1
                kinds[row.kind] += 1
        return {**context, "clean_core_level": clean_core_level, "totalObjects": sum(levels.values()),
                "byLevel": dict(levels), "byState": dict(states),
                "topObjectTypes": [{"type": kind, "count": count}
                                   for kind, count in sorted(kinds.items(), key=lambda x: (-x[1], x[0]))[:25]]}

    return api


app = create_app()
