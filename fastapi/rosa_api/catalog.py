"""Fetch and search SAP's public Cloudification Repository without an SAP session."""

import hashlib
import json
import logging
import re
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import UTC, datetime
from threading import Lock
from urllib.request import Request, urlopen

RAW = "https://raw.githubusercontent.com/SAP/abap-atc-cr-cv-s4hc/main/src/"
FILE_INDEX = "https://api.github.com/repos/SAP/abap-atc-cr-cv-s4hc/contents/src"
CLASSIC_FILE = "objectClassifications_SAP.json"
PCE_NAME = re.compile(r"objectReleaseInfo_PCE(\d{4}(?:_\d{1,2})?)\.json")
NON_WORD = re.compile(r"[^A-Z0-9]")
WORD = re.compile(r"[A-Z0-9]+")
STATE_LEVEL = {
    "released": "A",
    "deprecated": "A",
    "classicAPI": "B",
    "stable": "C",
    "notToBeReleased": "C",
    "noAPI": "D",
}
TYPE_LABELS = {
    "DDLS": "CDS data definition", "CDS": "CDS entity", "CDS_STOB": "CDS entity",
    "TABL": "Table or structure",
    "CLAS": "ABAP class", "INTF": "ABAP interface", "FUGR": "Function group",
    "FUNC": "Function module", "BDEF": "Behavior definition", "DTEL": "Data element",
    "DOMA": "Domain", "SRVD": "Service definition", "SRVB": "Service binding",
    "DDLX": "CDS metadata extension", "SUSO": "Authorization object", "PROG": "Program",
}
CDS_TYPES = ("DDLS", "CDS", "CDS_STOB")
ABBREVIATIONS = {
    "PURCHASE": ("PURCH", "PURCHASING", "PROCUREMENT"), "MATERIAL": ("MATL", "MAT"),
    "DOCUMENT": ("DOC",), "MAINTENANCE": ("MAINT",), "INVOICE": ("INV", "BILLING"),
    "ORGANIZATION": ("ORG",), "QUANTITY": ("QTY",), "ACCOUNT": ("ACCT",), "CUSTOMER": ("CUST",),
}
LOG = logging.getLogger(__name__)


class CatalogUnavailable(Exception):
    pass


class UnsupportedVersion(Exception):
    pass


@dataclass(frozen=True, slots=True)
class Entry:
    kind: str
    name: str
    state: str
    app_component: str
    software_component: str
    source_url: str
    successor_classification: str
    successors: tuple[tuple[str, str], ...]
    successor_concept: str
    compact_name: str
    tadir_kind: str

    @property
    def level(self) -> str:
        return STATE_LEVEL.get(self.state, "C")

    def output(self) -> dict:
        result = dict(
            objectType=self.kind, objectName=self.name, state=self.state, cleanCoreLevel=self.level,
            applicationComponent=self.app_component, softwareComponent=self.software_component,
            typeDescription=TYPE_LABELS.get(self.kind, self.kind), sourceUrl=self.source_url,
            tadirObjectType=self.tadir_kind,
        )
        if self.successor_classification or self.successors or self.successor_concept:
            result["successor"] = {
                "classification": self.successor_classification,
                "objects": [{"objectType": kind, "objectName": name} for kind, name in self.successors],
            }
            if self.successor_concept:
                result["successor"]["conceptName"] = self.successor_concept
        return result


@dataclass(slots=True)
class FileSnapshot:
    value: object
    source: dict
    expires: float
    stale_until: float


def object_key(row: dict) -> tuple[str, str]:
    kind = row.get("objectType") or row.get("tadirObject") or ""
    name = row.get("objectKey") or row.get("tadirObjName") or ""
    return str(kind).strip().upper(), str(name).strip().upper()


def parse_entries(data: object, source: str, field: str) -> dict[tuple[str, str], Entry]:
    rows = data.get(field) if isinstance(data, dict) else None
    if not isinstance(rows, list) or not rows:
        raise ValueError("SAP catalog did not contain its expected nonempty object list")
    entries = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        kind, name = object_key(row)
        state = str(row.get("state") or "").strip()
        if not (kind and name and state):
            continue
        successors = row.get("successors") or ()
        successors = tuple(dict.fromkeys(
            key for item in successors if isinstance(item, dict)
            for key in (object_key(item),) if all(key)
        ))
        entry = Entry(kind, name, state, str(row.get("applicationComponent") or ""),
                      str(row.get("softwareComponent") or ""), source,
                      str(row.get("successorClassification") or ""), successors,
                      str(row.get("successorConceptName") or ""), NON_WORD.sub("", name),
                      str(row.get("tadirObject") or kind).strip().upper())
        old = entries.get((kind, name))
        if old is None or (not old.successors and entry.successors and old.state == entry.state):
            entries[(kind, name)] = entry
    if not entries:
        raise ValueError("SAP catalog contained no usable objects")
    return entries


def parse_versions(data: object) -> tuple[str, ...]:
    if not isinstance(data, list):
        raise ValueError("Unexpected SAP version listing")
    versions = {match[1] for item in data if isinstance(item, dict)
                if (match := PCE_NAME.fullmatch(str(item.get("name", ""))))}
    if not versions:
        raise ValueError("SAP version listing contained no release files")
    return tuple(sorted(versions, key=lambda s: tuple(map(int, s.split("_"))), reverse=True))


def download(url: str) -> bytes:
    request = Request(url, headers={"Accept": "application/json", "User-Agent": "Aceteroid-ROSA-FastAPI"})
    with urlopen(request, timeout=8) as result:  # Default system CA validation stays enabled.
        limit = 32 * 1024 * 1024
        raw = result.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("SAP catalog exceeded the size limit")
    return raw


class Catalog:
    """Bounded per-process cache. A failed refresh keeps last good evidence with a stale flag."""
    def __init__(self, fetch=download, ttl=86400, stale_ttl=7 * 86400, capacity=4):
        self.fetch = fetch
        self.ttl = ttl
        self.stale_ttl = stale_ttl
        self.capacity = capacity
        self.lock = Lock()
        self.files: OrderedDict[str, FileSnapshot] = OrderedDict()

    def _cached(self, url, parse):
        with self.lock:  # Serialize refreshes to keep cold starts and concurrent misses bounded.
            now = time.monotonic()
            found = self.files.get(url)
            if found and now < found.expires:
                self.files.move_to_end(url)
                return found.value, {**found.source, "stale": now >= found.source["freshUntil"]}
            try:
                raw = self.fetch(url)
                value = parse(json.loads(raw))
                source = dict(url=url, sha256=hashlib.sha256(raw).hexdigest(),
                              loadedAt=datetime.now(UTC).isoformat(), freshUntil=time.monotonic() + self.ttl)
                stamp = FileSnapshot(value, source, source["freshUntil"], time.monotonic() + self.stale_ttl)
            except (OSError, ValueError, TypeError) as exc:
                LOG.warning("SAP catalog refresh failed for %s (%s)", url.rsplit("/", 1)[-1], type(exc).__name__)
                if found and now < found.stale_until:
                    self.files.move_to_end(url)
                    found.expires = min(now + 60, found.stale_until)
                    return found.value, {**found.source, "stale": True}
                raise CatalogUnavailable("SAP's catalog is temporarily unavailable.") from exc
            self.files[url] = stamp
            self.files.move_to_end(url)
            while len(self.files) > self.capacity:
                self.files.popitem(last=False)
            return stamp.value, {**stamp.source, "stale": False}

    def versions(self):
        return self._cached(FILE_INDEX, parse_versions)

    def load(self, system: str, version: str, include_classic: bool):
        if system in ("public_cloud", "btp"):
            if version != "latest":
                raise UnsupportedVersion("Explicit versions apply only to private_cloud and on_premise.")
            file = "objectReleaseInfoLatest.json" if system == "public_cloud" else "objectReleaseInfo_BTPLatest.json"
        else:
            if version != "latest":
                versions, _ = self.versions()
                if version not in versions:
                    raise UnsupportedVersion("That release has no catalog. See /api/versions; latest was not substituted.")
            file = f"objectReleaseInfo_PCE{version if version != 'latest' else 'Latest'}.json"
        url = RAW + file
        entries, source = self._cached(url, lambda d: parse_entries(d, url, "objectReleaseInfo"))
        layers = [entries]
        sources = [source]
        if include_classic and system in ("private_cloud", "on_premise"):
            url = RAW + CLASSIC_FILE
            classifications, classic_source = self._cached(url, lambda d: parse_entries(
                d, url, "objectClassifications" if isinstance(d, dict) and "objectClassifications" in d
                else "objectReleaseInfo"))
            layers.append(classifications)
            sources.append(classic_source)
        return CatalogView(tuple(layers)), [
            {key: value for key, value in source.items() if key != "freshUntil"} for source in sources
        ]


@dataclass(frozen=True)
class CatalogView:
    layers: tuple[dict[tuple[str, str], Entry], ...]

    def get(self, kind, name):
        kinds = (kind,) + tuple(other for other in CDS_TYPES if kind in CDS_TYPES and other != kind)
        return next((layer[(candidate, name)] for layer in self.layers
                     for candidate in kinds if (candidate, name) in layer), None)

    def entries(self):
        for i, layer in enumerate(self.layers):
            for key, item in layer.items():
                if i == 0 or key not in self.layers[0]:
                    yield item

    def find_name(self, name):
        return tuple(row for row in self.entries() if row.name == name)


def normalize_version(value: str) -> str:
    if value.strip().lower() == "latest":
        return "latest"
    match = re.fullmatch(r"(\d{4})(?:[\s_.-]*(?:(?:SP|FPS)[\s_.-]*)?(\d{1,2}))?", value.strip(), re.I)
    if not match:
        raise UnsupportedVersion("Use latest or an SAP release such as 2025_1.")
    return match[1] if match[2] is None else f"{match[1]}_{int(match[2])}"


def search(view: CatalogView, query: str, level: str, kind: str, component: str, state: str):
    tokens = WORD.findall(query.upper())
    if not tokens:
        return []
    phrase = "".join(tokens)
    exact = query.strip().upper()
    result = []
    for row in view.entries():
        if row.level > level or (kind and kind != row.kind and not (kind in CDS_TYPES and row.kind in CDS_TYPES)) \
                or (state and row.state != state):
            continue
        if component and not row.app_component.upper().startswith(component):
            continue
        compact = row.compact_name
        score = 0
        if row.name == exact:
            score = 100
        elif compact == phrase:
            score = 96
        elif len(phrase) >= 3 and phrase in compact:
            score = 90 if compact.startswith(("I" + phrase, "C" + phrase, phrase)) else 84
        else:
            parts = set(WORD.findall(row.name))
            weights = []
            for term in tokens:
                if term in parts:
                    weights.append(72)
                elif len(term) >= 3 and term in compact:
                    weights.append(65)
                elif any(alt in parts or (len(alt) >= 4 and alt in compact)
                         for alt in ABBREVIATIONS.get(term, ())):
                    weights.append(48)
                else:
                    break
            if len(weights) == len(tokens):
                score = sum(weights) // len(weights)
        if score:
            result.append((score, row))
    return sorted(result, key=lambda pair: (-pair[0], pair[1].state != "released",
                                           len(pair[1].name), pair[1].name, pair[1].kind))
