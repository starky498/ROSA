# ROSA FastAPI

An Aceteroid-maintained Python REST port of [ROSA](https://github.com/ClementRingot/ROSA).
The upstream MIT license remains at the repository root. This is a separate FastAPI app,
not an MCP server. Data comes from [SAP's Cloudification Repository](https://github.com/SAP/abap-atc-cr-cv-s4hc).
It makes no model calls and does not connect to customer SAP.

From this directory:

~~~sh
python -m pip install -r requirements-dev.txt
python -m pytest -q
python -m uvicorn rosa_api.main:app --host 127.0.0.1 --port 8019
~~~

On the Aceteroid 8018 API this app is mounted at /rosa. Its routes are:

| Path under /rosa | Purpose |
| --- | --- |
| /docs | Interactive Swagger page |
| /health | Process liveness; does not fetch upstream data |
| /api/search?query=purchase+order&object_type=DDLS | Ranked SAP repository objects |
| /api/object?object_type=TABL&object_name=MARA | Exact catalog lookup |
| /api/successor?object_name=MARA&object_type=TABL | SAP-listed alternatives |
| /api/compliance?object_names=TABL:MARA,DDLS:I_PRODUCT | Per-object Clean Core screening, not ATC |
| /api/versions, /api/types, /api/statistics | Catalog coverage |

Set system_type to public_cloud, btp, private_cloud, or on_premise. For the last two,
send the actual release as version when known (see /api/versions). Unsupported versions
are rejected rather than replaced with latest. Search defaults to Level A; set
clean_core_level=B, C, or D to include further catalog classifications. A deprecation is
not counted as compliant even though it is in the Level A release catalog context.
Not listed does not mean missing from a customer's system. A SAP-listed successor does not
establish field-level or business equivalence.

Each catalog response gives the SAP source URL, SHA-256 and load time. Snapshots are cached
per worker (24-hour normal TTL); a failed refresh can serve the last good snapshot for up to
seven days, flagged as stale. A cold upstream failure is HTTP 503, not a negative lookup.
Catalog downloads validate TLS and use fixed SAP GitHub sources only.

For an existing FastAPI parent, copy the package into its import path and mount:

~~~python
from rosa_api.main import app as rosa_app
app.mount("/rosa", rosa_app)
~~~

The parent keeps its routes and OpenAPI. The child has its own /rosa/docs and
/rosa/openapi.json. Pass only public SAP names and generic search terms to a publicly
hosted instance, not FS text or customer identifiers.

The optional ops/deploy_8018.sh is an Aceteroid-specific first-install helper. It tests a
loopback stage with the existing service's Python, backs up the parent and Nginx files,
rolls the Uvicorn workers, and validates the existing OpenAPI and RAG health before exposure.
