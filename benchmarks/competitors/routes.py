"""The fake upstream every tool in the competitor benchmark talks to.

No request in the benchmark reaches the network. Each tool runs with HTTPS_PROXY set to a
local mitmproxy whose addon (``upstream_addon.py``) asks :func:`answer` for a response.
A request no route claims is answered 599 and logged as a MISS, so a tool that needs an
upstream answer this repo has not recorded fails visibly instead of being scored on a
guess.

Every route names its provenance:

- ``recorded``: the body is a verbatim upstream answer already in ``tests/fixtures``
  (the test that captured it says when).
- ``derived``: the body is built from a recorded answer, in the shape of a neighbouring
  endpoint the recording does not include (say what was assumed in ``note``).
- ``public-file``: the bytes of a file in this repository, served as a Zenodo file.

The routes and their notes are printed in the results so a reader can weigh each task by
what stands behind it. This module is stdlib only: the scorer and the tests import it
without mitmproxy installed.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

REPO = Path(__file__).resolve().parents[2]
FIX = REPO / "tests" / "fixtures"

REAL_ID = "21887007"  # recorded 2026-10-07 (tests/test_deposit_identity.py)
REAL_CONCEPT = "15003684"
# A record id Zenodo has not issued (ids are below 3e7 in 2026). Its files are this
# repository's sample.csv and sample.parquet, so their checksums are known exactly.
DERIVED_ID = "900000001"
DERIVED_CONCEPT = "900000000"
DERIVED_FILES = ("sample.csv", "sample.parquet")

# In the "tampered" scenario sample.csv is served with one byte changed (same size), so
# its md5 no longer matches the record. A tool that verifies must notice.
TAMPER_FROM, TAMPER_TO = b"29.5", b"29.6"


@dataclass(frozen=True)
class Answer:
    status: int
    body: bytes
    headers: Mapping[str, str]
    route: str


@dataclass(frozen=True)
class Route:
    id: str
    host: str
    path: re.Pattern[str]
    provenance: str
    note: str
    handler: Callable[[re.Match[str], dict[str, str], str, Mapping[str, str], str], Answer | None]
    methods: tuple[str, ...] = field(default=("GET",))


def _json(route: str, obj: object, status: int = 200) -> Answer:
    return Answer(status, json.dumps(obj).encode(), {"content-type": "application/json"}, route)


def _swap_ids(obj: object, pairs: tuple[tuple[str, str], ...]) -> object:
    if isinstance(obj, dict):
        return {k: _swap_ids(v, pairs) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_swap_ids(v, pairs) for v in obj]
    if isinstance(obj, str):
        for old, new in pairs:
            obj = obj.replace(old, new)
        return obj
    if isinstance(obj, int) and not isinstance(obj, bool):
        for old, new in pairs:
            if str(obj) == old:
                return int(new)
    return obj


@cache
def real_record() -> dict:
    return json.loads((FIX / f"zenodo_record_{REAL_ID}.json").read_text())


def file_bytes(name: str, scenario: str = "normal") -> bytes:
    data = (FIX / name).read_bytes()
    if scenario == "tampered" and name == "sample.csv":
        assert TAMPER_FROM in data, "sample.csv no longer holds the byte the tamper changes"
        data = data.replace(TAMPER_FROM, TAMPER_TO, 1)
    return data


def md5_hex(data: bytes) -> str:
    return hashlib.md5(data, usedforsecurity=False).hexdigest()


@cache
def derived_record() -> dict:
    """The recorded record with its ids moved to DERIVED_ID and its files replaced by
    this repository's sample files (true sizes and md5s)."""
    rec = _swap_ids(
        copy.deepcopy(real_record()), ((REAL_ID, DERIVED_ID), (REAL_CONCEPT, DERIVED_CONCEPT))
    )
    assert isinstance(rec, dict)
    rec["title"] = rec["metadata"]["title"] = "Benchmark-derived record (not a Zenodo record)"
    rec["files"] = []
    for name in DERIVED_FILES:
        data = file_bytes(name)
        rec["files"].append(
            {
                "id": hashlib.sha256(name.encode()).hexdigest()[:32],
                "key": name,
                "size": len(data),
                "checksum": f"md5:{md5_hex(data)}",
                "links": {
                    "self": f"https://zenodo.org/api/records/{DERIVED_ID}/files/{name}/content"
                },
            }
        )
    return rec


def _record(rid: str) -> dict:
    return real_record() if rid == REAL_ID else derived_record()


def _files_listing(rec: dict) -> dict:
    """InvenioRDM's /files listing, built from the record's own files array: same keys,
    sizes and checksums; file_id/version_id/created/updated filled from the record."""
    base = rec["links"]["self"]
    entries = [
        {
            "key": f["key"],
            "file_id": f["id"],
            "version_id": f["id"],
            "bucket_id": "benchmark",
            "checksum": f["checksum"],
            "size": f["size"],
            "mimetype": "application/octet-stream",
            "status": "completed",
            "storage_class": "L",
            "created": rec["created"],
            "updated": rec["updated"],
            "metadata": None,
            "links": {
                "self": f"{base}/files/{f['key']}",
                "content": f"{base}/files/{f['key']}/content",
            },
        }
        for f in rec["files"]
    ]
    return {
        "enabled": True,
        "entries": entries,
        "default_preview": None,
        "order": [],
        "links": {"self": f"{base}/files", "archive": f"{base}/files-archive"},
    }


def _zenodo_record(m, params, method, headers, scenario):
    return _json("zenodo-record", _record(m["rid"]))


def _zenodo_latest(m, params, method, headers, scenario):
    return _json("zenodo-latest", _record(m["rid"]))


def _zenodo_files(m, params, method, headers, scenario):
    return _json("zenodo-files", _files_listing(_record(m["rid"])))


def _zenodo_content(m, params, method, headers, scenario):
    name = m["key"]
    if name not in DERIVED_FILES:
        return None  # only the sample files have bytes here
    data = file_bytes(name, scenario)
    size = len(data)
    base = {
        "content-type": "text/csv" if name.endswith(".csv") else "application/octet-stream",
        "accept-ranges": "bytes",
        "etag": f'"{md5_hex(data)}"',
        "last-modified": "Tue, 11 Aug 2026 00:00:00 GMT",
        "content-disposition": f'attachment; filename="{name}"',
    }
    rng = {k.lower(): v for k, v in headers.items()}.get("range", "")
    if hit := re.fullmatch(r"bytes=(\d*)-(\d*)", rng.strip()):
        lo_s, hi_s = hit.groups()
        if lo_s:
            lo, hi = int(lo_s), min(int(hi_s) if hi_s else size - 1, size - 1)
        else:  # suffix range: the last N bytes
            lo, hi = max(size - int(hi_s), 0), size - 1
        if lo > hi or lo >= size:
            return Answer(416, b"", {**base, "content-range": f"bytes */{size}"}, "zenodo-content")
        part = data[lo : hi + 1]
        body = b"" if method == "HEAD" else part
        return Answer(
            206,
            body,
            {**base, "content-range": f"bytes {lo}-{hi}/{size}", "content-length": str(len(part))},
            "zenodo-content",
        )
    body = b"" if method == "HEAD" else data
    return Answer(200, body, {**base, "content-length": str(size)}, "zenodo-content")


def _zenodo_search(m, params, method, headers, scenario):
    # Zenodo applies a `type` filter: a dataset is not a hit for type=publication.
    hits = [real_record()] if params.get("type", "dataset") == "dataset" else []
    return _json(
        "zenodo-search",
        {"hits": {"hits": hits, "total": len(hits)}, "aggregations": {}, "links": {}},
    )


_KAGGLE_PAGES = {
    "1": "kaggle_search_varroa_p1.json",
    "2": "kaggle_search_varroa_p2.json",
}


def _kaggle_list(m, params, method, headers, scenario):
    if params.get("search") != "varroa":
        return None
    name = _KAGGLE_PAGES.get(params.get("page", "1"), "kaggle_search_empty.json")
    return Answer(
        200, (FIX / name).read_bytes(), {"content-type": "application/json"}, "kaggle-list"
    )


ROUTES: tuple[Route, ...] = (
    Route(
        "zenodo-record",
        "zenodo.org",
        re.compile(rf"/api/records/(?P<rid>{REAL_ID}|{DERIVED_ID})"),
        "recorded",
        f"record {REAL_ID} verbatim (captured 2026-10-07); record {DERIVED_ID} is that "
        "record with its ids moved and its files replaced by tests/fixtures/sample.csv "
        "and sample.parquet",
        _zenodo_record,
    ),
    Route(
        "zenodo-latest",
        "zenodo.org",
        re.compile(rf"/api/records/(?P<rid>{REAL_ID}|{DERIVED_ID})/versions/latest"),
        "derived",
        "answers with the record itself, i.e. assumes it is its concept's latest version "
        "(not recorded; only the version flags of a resolve depend on it)",
        _zenodo_latest,
    ),
    Route(
        "zenodo-files",
        "zenodo.org",
        re.compile(rf"/api/records/(?P<rid>{REAL_ID}|{DERIVED_ID})/files"),
        "derived",
        "InvenioRDM /files listing built from the record's files array (same keys, sizes, "
        "md5s); file_id, version_id, created and updated are filled from the record",
        _zenodo_files,
    ),
    Route(
        "zenodo-content",
        "zenodo.org",
        re.compile(rf"/api/records/(?P<rid>{DERIVED_ID})/files/(?P<key>[^/]+)/content"),
        "public-file",
        "the bytes of tests/fixtures/sample.csv and sample.parquet, with HTTP Range "
        "support; in the tampered scenario one byte of sample.csv is changed",
        _zenodo_content,
        ("GET", "HEAD"),
    ),
    Route(
        "zenodo-search",
        "zenodo.org",
        re.compile(r"/api/records/?"),
        "derived",
        f"a one-hit search envelope around recorded record {REAL_ID}; honours Zenodo's "
        "`type` filter (the record is a dataset, so type=publication returns no hits); the "
        "query text is not inspected",
        _zenodo_search,
    ),
    Route(
        "kaggle-list",
        "www.kaggle.com",
        re.compile(r"/api/v1/datasets/list"),
        "recorded",
        "datasets/list?search=varroa pages 1 (20 rows) and 2 (5 rows) and the empty page "
        "after them, verbatim (captured 2026-10-17); `pageSize` is ignored, as Kaggle did "
        "when captured (tests/test_kaggle.py)",
        _kaggle_list,
    ),
)


def answer(method: str, url: str, headers: Mapping[str, str], scenario: str) -> Answer | None:
    parts = urlsplit(url)
    params = {k: v[0] for k, v in parse_qs(parts.query).items()}
    for r in ROUTES:
        if parts.hostname != r.host or method not in r.methods:
            continue
        if m := r.path.fullmatch(parts.path):
            return r.handler(m, params, method, headers, scenario)
    return None
