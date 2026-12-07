"""Read-only integration probes for a standalone or mounted ROSA app."""

import json
import sys
import time
from urllib.error import HTTPError
from urllib.request import urlopen


def read(base, path, expected=200):
    begin = time.monotonic()
    try:
        response = urlopen(base + path, timeout=25)
    except HTTPError as error:
        response = error
    with response:
        assert response.status == expected, f"{path}: HTTP {response.status}, expected {expected}"
        data = response.read()
    print(f"HTTP {expected} {path} ({time.monotonic() - begin:.2f}s)", flush=True)
    return data.decode() if path == "/docs" else json.loads(data)


base = sys.argv[1].rstrip("/")
assert read(base, "/health")["status"] == "ok"
assert base.endswith("/rosa") == ("/rosa/openapi.json" in read(base, "/docs"))
assert len(read(base, "/openapi.json")["paths"]) == 8
search = read(base, "/api/search?query=purchase+order&object_type=DDLS&state=released&limit=3")
assert search["total"] > 0 and all(x["state"] == "released" for x in search["objects"])
assert len(search["sources"][0]["sha256"]) == 64
print("Top purchase order results:", [entry["objectName"] for entry in search["objects"]], flush=True)
material = read(base, "/api/object?object_type=TABL&object_name=MARA")
assert material["object"]["objectName"] == "MARA"
assert not material["assessment"]["releasedForAbapCloud"]
linked = read(base, "/api/successor?object_name=MARA&object_type=TABL")["results"][0]
assert any(x["objectName"] == "I_PRODUCT" for x in linked["successor"]["objects"])
check = read(base, "/api/compliance?object_names=TABL%3AMARA,DDLS%3AI_PRODUCT,CLAS%3AZ_ROSA_TEST_MISSING")
assert [x["status"] for x in check["results"]] == ["non_compliant", "compliant", "not_listed"]
assert read(base, "/api/object?object_type=CLAS&object_name=Z_ROSA_TEST_MISSING", 404)["status"] == "not_listed"
assert read(base, "/api/types?system_type=btp")["totalTypes"] > 0
versions = read(base, "/api/versions")["versions"]
assert versions
assert read(base, "/api/statistics?system_type=on_premise&clean_core_level=D&version=2025_1")["totalObjects"] > 0
assert read(base, "/api/statistics?system_type=on_premise&version=1999", 422)["error"] == "unsupported_version"
