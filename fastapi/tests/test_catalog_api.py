import json
from collections import Counter
from hashlib import sha256

from fastapi import FastAPI
from fastapi.testclient import TestClient

from rosa_api.catalog import CLASSIC_FILE, FILE_INDEX, RAW, Catalog
from rosa_api.main import create_app


def entry(kind, name, state, **more):
    return {"objectType": kind, "objectKey": name, "state": state,
            "softwareComponent": "S4CORE", "applicationComponent": "MM-PUR", **more}


PUBLIC = [
    entry("CDS_STOB", "I_PURCHASEORDERAPI01", "released", tadirObject="DDLS"),
    entry("DDLS", "I_PURCHASEORDERITEMAPI01", "released"),
    entry("TABL", "MARA", "notToBeReleased", successors=[{"objectType": "DDLS", "objectKey": "I_PRODUCT"}]),
    entry("DDLS", "I_PRODUCT", "released"),
    entry("CLAS", "CL_REPLACED", "deprecated"),
    entry("CLAS", "I_PRODUCT", "released"),
]
PCE = PUBLIC + [entry("CLAS", "CL_ONLY_2025", "released")]
CLASSIC = [entry("FUNC", "BAPI_REAL_LOOKUP", "classicAPI"), entry("DDLS", "I_PRODUCT", "noAPI")]


def setup(ttl=3600):
    docs = {
        FILE_INDEX: [{"name": "objectReleaseInfo_PCE2025_1.json"}, {"name": "objectReleaseInfo_PCELatest.json"}],
        RAW + "objectReleaseInfoLatest.json": {"objectReleaseInfo": PUBLIC},
        RAW + "objectReleaseInfo_BTPLatest.json": {"objectReleaseInfo": [entry("CLAS", "CL_ONLY_BTP", "released")]},
        RAW + "objectReleaseInfo_PCE2025_1.json": {"objectReleaseInfo": PCE},
        RAW + CLASSIC_FILE: {"objectClassifications": CLASSIC},
    }
    calls = Counter()

    def fetch(url):
        calls[url] += 1
        if isinstance(docs.get(url), Exception):
            raise docs[url]
        return json.dumps(docs[url]).encode()

    return TestClient(create_app(Catalog(fetch, ttl=ttl))), calls, docs, fetch


def test_search_provenance_and_cache():
    client, calls, docs, _ = setup()
    params = {"query": "purchase order", "object_type": "DDLS", "limit": 1}
    result = client.get("/api/search", params=params).json()
    assert result["total"] == 2 and result["hasMore"]
    assert result["objects"][0]["objectName"] == "I_PURCHASEORDERAPI01"
    assert result["objects"][0]["objectType"] == "CDS_STOB"
    assert result["objects"][0]["tadirObjectType"] == "DDLS"
    assert client.get("/api/object?object_type=DDLS&object_name=I_PURCHASEORDERAPI01").json()["found"]
    assert client.get("/api/object?object_type=CDS_STOB&object_name=I_PURCHASEORDERAPI01").json()["found"]
    assert client.get("/api/search", params={**params, "offset": 1}).json()["objects"][0][
        "objectName"] == "I_PURCHASEORDERITEMAPI01"
    url = RAW + "objectReleaseInfoLatest.json"
    assert result["sources"][0]["sha256"] == sha256(json.dumps(docs[url]).encode()).hexdigest()
    assert calls[url] == 1
    assert client.get("/api/search", params={"query": "irrelevant"}).json()["total"] == 0


def test_exact_lookup_and_successor_have_distinct_evidence():
    client, _, _, _ = setup()
    found = client.get("/api/object?object_type=TABL&object_name=mara").json()
    assert found["object"]["state"] == "notToBeReleased"
    assert not found["assessment"]["releasedForAbapCloud"]
    link = client.get("/api/successor?object_name=MARA").json()["results"][0]["successor"]["objects"][0]
    assert link == {"objectType": "DDLS", "objectName": "I_PRODUCT", "catalogStatus": "released"}
    absent = client.get("/api/object?object_type=TABL&object_name=Z_CUSTOM")
    assert absent.status_code == 404 and absent.json()["status"] == "not_listed"


def test_version_and_classic_apis():
    client, calls, _, _ = setup()
    assert client.get("/api/versions").json()["versions"] == [{"version": "2025_1"}]
    opts = {"system_type": "on_premise", "version": "2025 FPS01"}
    result = client.get("/api/compliance", params={**opts, "target_level": "B",
                        "object_names": "FUNC:BAPI_REAL_LOOKUP,DDLS:I_PRODUCT"}).json()
    assert result["version"] == "2025_1" and result["compliant"] == 2
    assert result["results"][0]["state"] == "classicAPI"
    assert result["results"][1]["state"] == "released"
    assert len(result["sources"]) == 2
    assert client.get("/api/statistics", params={**opts, "version": "2021"}).status_code == 422
    assert all(not url.endswith("PCELatest.json") for url in calls)
    assert client.get("/api/statistics?system_type=btp").json()["totalObjects"] == 1
    assert client.get("/api/statistics?system_type=btp&version=2025").status_code == 422


def test_compliance_deprecated_unknown_ambiguous_and_limits():
    client, _, _, _ = setup()
    params = {"object_names": "CLAS:CL_REPLACED,Z_CUSTOM,I_PRODUCT,DDLS:I_PRODUCT"}
    result = client.get("/api/compliance", params=params).json()
    assert [item["status"] for item in result["results"]] == [
        "non_compliant", "not_listed", "ambiguous", "compliant",
    ]
    assert result["complianceRate"] == 25
    assert client.get("/api/compliance", params={"object_names": ",".join(["X"] * 101)}).status_code == 422
    assert client.get("/api/search?query=mara&limit=101").status_code == 422
    assert client.get("/api/types").json()["totalTypes"] > 0


def test_catalog_outage_is_not_an_object_miss():
    client, _, docs, fetch = setup(ttl=-1)
    url = RAW + "objectReleaseInfoLatest.json"
    client.get("/api/statistics")
    docs[url] = OSError("offline")
    stale = client.get("/api/statistics")
    assert stale.status_code == 200 and stale.json()["sources"][0]["stale"] is True
    stale_again = client.get("/api/statistics")
    assert stale_again.json()["sources"][0]["stale"] is True
    cold = TestClient(create_app(Catalog(fetch))).get("/api/object?object_type=TABL&object_name=MARA")
    assert cold.status_code == 503 and cold.json()["error"] == "catalog_unavailable"


def test_mount_preserves_parent_routes_and_docs_prefix():
    parent = FastAPI()

    @parent.post("/rag/sap-web-ask")
    def existing():
        return {"untouched": True}

    parent.mount("/rosa", create_app())
    client = TestClient(parent)
    assert client.post("/rag/sap-web-ask").json() == {"untouched": True}
    assert client.get("/rosa/health").status_code == 200
    assert "/rosa/openapi.json" in client.get("/rosa/docs").text
    assert "/api/successor" in client.get("/rosa/openapi.json").json()["paths"]
