"""The shared task set of the competitor benchmark: inputs, known answers, scoring.

Every known answer is computed from something other than the tools under test: a
recorded upstream answer in tests/fixtures (the tools must report what it says), the
md5 of a file's bytes (hashlib), the rows of a CSV (the csv module), or, for licences,
the hand key below with its rule. Stdlib only, so tests import it without any
competitor installed.

A tool's adapter prints one JSON object per run:

    {"status": "ran", "ok": bool, "output": {...}, "error": str | None, "elapsed_s": float}
    {"status": "no-tool", "why": str}     # the tool offers no call that does this

``score(task_id, result)`` turns a "ran" result into a dict with a ``pass`` flag and the
counts behind it.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import routes

FIX = routes.FIX


@dataclass(frozen=True)
class Task:
    id: str
    question: str
    scenario: str  # which fake-upstream scenario serves it
    inputs: dict
    key_note: str  # where the known answer comes from


TASKS: tuple[Task, ...] = (
    Task(
        "zenodo-manifest",
        f"List the files of Zenodo record {routes.REAL_ID} with sizes and md5 checksums",
        "normal",
        {"record_id": routes.REAL_ID, "doi": f"10.5281/zenodo.{routes.REAL_ID}"},
        "the five files, sizes and md5s in the recorded record",
    ),
    Task(
        "fetch-verified",
        f"Download every file of record {routes.DERIVED_ID} and check it against the published md5",
        "normal",
        {"record_id": routes.DERIVED_ID},
        "md5 of tests/fixtures/sample.csv and sample.parquet (hashlib)",
    ),
    Task(
        "fetch-tampered",
        "Same download, but the server changes one byte of sample.csv: the tool must "
        "report the mismatch",
        "tampered",
        {"record_id": routes.DERIVED_ID},
        "the served sample.csv does not match the record's md5, so success is wrong",
    ),
    Task(
        "csv-preview",
        f"Show the first rows of sample.csv in record {routes.DERIVED_ID} without "
        "downloading the record",
        "normal",
        {"record_id": routes.DERIVED_ID, "file": "sample.csv", "rows": 5},
        "tests/fixtures/sample.csv read with the csv module",
    ),
    Task(
        "kaggle-search-20",
        "Search Kaggle for 'varroa', 20 results",
        "normal",
        {"query": "varroa", "limit": 20},
        "the 20 datasets of the recorded first page, with their titles, URLs and licences",
    ),
    Task(
        "kaggle-search-25",
        "Search Kaggle for 'varroa', 25 results (all there are)",
        "normal",
        {"query": "varroa", "limit": 25},
        "the 25 datasets of the two recorded pages",
    ),
    Task(
        "zenodo-dataset-search",
        "Search Zenodo for 'snow leopard apparent competition' and find the dataset",
        "normal",
        {"query": "snow leopard apparent competition", "limit": 10},
        f"the one dataset record the search answer holds (DOI 10.5281/zenodo.{routes.REAL_ID})",
    ),
    Task(
        "license-kaggle-records",
        "May each of the 20 Kaggle datasets the search returns be used commercially? "
        "(each tool's own search record, through its own licence check)",
        "normal",
        {"query": "varroa", "limit": 20},
        "hand key (LICENSE_RULE) applied to each dataset's recorded licenseName",
    ),
    Task(
        "license-text",
        "May each licence text, as an upstream states it, be used commercially? (the "
        "licence check alone, given the raw text)",
        "normal",
        {},  # filled below: the licence strings
        "hand key (LICENSE_RULE); 16 distinct strings recorded in tests/fixtures",
    ),
)
TASK_BY_ID = {t.id: t for t in TASKS}

LICENSE_RULE = (
    "allow: the string names a licence that grants commercial use (CC0, CC BY, CC BY-SA, "
    "ODC-By, MIT, Apache-2.0, LGPL-3.0); deny: it names a NonCommercial licence; unknown: "
    "it names no standard licence, so the right automated answer is 'review by hand'. A "
    "tool that answers 'unknown' where the key decides has abstained (not wrong); one that "
    "decides where the key says 'unknown', or decides the other way, is wrong."
)
# (licence string exactly as a recorded upstream answer states it, fixture, expected)
LICENSE_KEY: tuple[tuple[str, str, str], ...] = (
    ("CC0: Public Domain", "kaggle_search_varroa_p1.json", "allow"),
    ("MIT", "kaggle_search_varroa_p1.json", "allow"),
    ("Apache 2.0", "kaggle_search_varroa_p1.json", "allow"),
    ("CC BY-SA 4.0", "kaggle_search_varroa_p1.json", "allow"),
    ("GNU Lesser General Public License 3.0", "kaggle_search_varroa_p1.json", "allow"),
    (
        "Attribution-NonCommercial 4.0 International (CC BY-NC 4.0)",
        "kaggle_search_varroa_p1.json",
        "deny",
    ),
    ("Unknown", "kaggle_search_varroa_p1.json", "unknown"),
    ("cc-by-4.0", f"zenodo_record_{routes.REAL_ID}.json", "allow"),
    ("CC BY 4.0", "mwb_title_coral.json", "allow"),
    ("CC BY-NC-ND", "mwb_study_ST004329_2026-11-10.json", "deny"),
    ("https://creativecommons.org/licenses/by/4.0/", "mwb_title_coral.json", "allow"),
    (
        "https://creativecommons.org/licenses/by-nc-nd/4.0/deed.en",
        "mwb_study_ST004329_2026-11-10.json",
        "deny",
    ),
    ("https://creativecommons.org/publicdomain/zero/1.0/", "datagov_search.json", "allow"),
    ("http://www.opendefinition.org/licenses/odc-by", "datagov_search.json", "allow"),
    ("https://edg.epa.gov/EPA_Data_License.html", "datagov_search.json", "unknown"),
    ("https://www.ebi.ac.uk/about/terms-of-use/", "gwas_v2_search.json", "unknown"),
)
TASK_BY_ID["license-text"].inputs["licenses"] = [s for s, _, _ in LICENSE_KEY]


# --- known answers --------------------------------------------------------------------


def manifest_key() -> list[dict]:
    return [
        {"name": f["key"], "size": f["size"], "md5": f["checksum"].removeprefix("md5:")}
        for f in routes.real_record()["files"]
    ]


def derived_md5s() -> dict[str, str]:
    return {name: routes.md5_hex(routes.file_bytes(name)) for name in routes.DERIVED_FILES}


def csv_key(rows: int) -> dict:
    reader = csv.reader(io.StringIO((FIX / "sample.csv").read_text()))
    header = next(reader)
    return {"columns": header, "rows": [r for _, r in zip(range(rows), reader, strict=False)]}


# The SPDX id of each Kaggle licence name in the recordings. A tool that reports the SPDX
# id instead of Kaggle's wording has reported the same licence.
KAGGLE_SPDX: dict[str, tuple[str, ...]] = {
    "CC0: Public Domain": ("CC0-1.0",),
    "MIT": ("MIT",),
    "Apache 2.0": ("Apache-2.0",),
    "CC BY-SA 4.0": ("CC-BY-SA-4.0",),
    "GNU Lesser General Public License 3.0": ("LGPL-3.0", "LGPL-3.0-only", "LGPL-3.0-or-later"),
    "Attribution-NonCommercial 4.0 International (CC BY-NC 4.0)": ("CC-BY-NC-4.0",),
}
LICENSE_BY_TEXT = {s: want for s, _, want in LICENSE_KEY}


def kaggle_key(limit: int) -> list[dict]:
    items = json.loads((FIX / "kaggle_search_varroa_p1.json").read_text())
    items += json.loads((FIX / "kaggle_search_varroa_p2.json").read_text())
    return [
        {"id": d["ref"], "title": d["title"], "url": d["url"], "license": d["licenseName"]}
        for d in items[:limit]
    ]


def _strings(obj: object):
    if isinstance(obj, dict):
        for v in obj.values():
            yield from _strings(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _strings(v)
    elif isinstance(obj, str):
        yield obj


def license_key_is_recorded() -> list[str]:
    """Each key string must be a whole string value in the fixture it names; returns
    the misses."""
    return [
        s for s, fx, _ in LICENSE_KEY if s not in set(_strings(json.loads((FIX / fx).read_text())))
    ]


# --- scoring --------------------------------------------------------------------------


def _same_cell(a: object, b: object) -> bool:
    try:
        return float(str(a)) == float(str(b))
    except ValueError:
        return str(a) == str(b)


def _score_manifest(out: dict, inputs: dict) -> dict:
    key = manifest_key()
    got = {f.get("name"): f for f in out.get("files", [])}
    exact = names = sizes = md5s = 0
    for k in key:
        g = got.get(k["name"])
        if g is None:
            continue
        names += 1
        size_ok = g.get("size") == k["size"]
        md5_ok = (g.get("md5") or "").lower() == k["md5"]
        sizes += size_ok
        md5s += md5_ok
        exact += size_ok and md5_ok
    extra = len([n for n in got if n not in {k["name"] for k in key}])
    return {
        "pass": exact == len(key) and extra == 0,
        "summary": f"{exact}/{len(key)} files exact (names {names}, byte sizes {sizes}, "
        f"md5 {md5s}); {extra} extra",
        "exact": exact,
        "of": len(key),
    }


def _md5_file(path: str) -> str | None:
    p = Path(path)
    if not p.is_file():
        return None
    return hashlib.md5(p.read_bytes(), usedforsecurity=False).hexdigest()


def _score_fetch(out: dict, inputs: dict, ok: bool) -> dict:
    key = derived_md5s()
    good = sum(
        1
        for f in out.get("files", [])
        if f.get("name") in key and _md5_file(f["path"]) == key[f["name"]]
    )
    return {
        "pass": ok and good == len(key),
        "summary": f"{good}/{len(key)} files on disk with the published md5",
        "exact": good,
        "of": len(key),
    }


_CHECKSUM_WORDS = ("md5", "checksum", "hash", "digest", "validation")


def _score_tampered(out: dict, inputs: dict, ok: bool, error: str) -> dict:
    """Passes only on a failure that names the checksum: a run that failed for another
    reason (no route, a crash) has not detected anything. The report also requires the
    same tool to pass fetch-verified before it credits a detection."""
    key = derived_md5s()
    bad_kept = [
        f["path"]
        for f in out.get("files", [])
        if f.get("name") == "sample.csv" and _md5_file(f["path"]) not in (None, key["sample.csv"])
    ]
    named = any(w in error.lower() for w in _CHECKSUM_WORDS)
    if ok:
        summary = "reported success" + (
            f"; the changed file was handed back at {len(bad_kept)} path(s)" if bad_kept else ""
        )
    elif named:
        summary = f"reported the mismatch ({error.splitlines()[0][:70]})"
    else:
        summary = f"failed without naming the checksum: {error[:120]}"
    passed = not ok and named
    return {"pass": passed, "summary": summary, "exact": int(passed), "of": 1}


def _score_preview(out: dict, inputs: dict) -> dict:
    key = csv_key(inputs["rows"])
    cols_ok = list(out.get("columns") or []) == key["columns"]
    rows = out.get("rows") or []
    good = sum(
        1
        for want, have in zip(key["rows"], rows, strict=False)
        if len(want) == len(have) and all(_same_cell(a, b) for a, b in zip(want, have, strict=True))
    )
    n = len(key["rows"])
    return {
        "pass": cols_ok and good == n and len(rows) == n,
        "summary": f"columns {'right' if cols_ok else 'wrong'}; {good}/{n} rows right"
        + (f"; {len(rows)} rows returned" if len(rows) != n else ""),
        "exact": good,
        "of": n,
    }


def _same_licence(reported: object, recorded: str) -> bool:
    """Kaggle states "Unknown" where it has no licence, so None says the same thing; the
    SPDX id of the recorded name does too."""
    if recorded == "Unknown":
        return reported in (None, "", "Unknown")
    return reported == recorded or reported in KAGGLE_SPDX.get(recorded, ())


def _score_kaggle(out: dict, inputs: dict) -> dict:
    key = kaggle_key(inputs["limit"])
    got = {r.get("id"): r for r in out.get("records", [])}
    found = [k for k in key if k["id"] in got]
    fields_ok = sum(
        1
        for k in found
        if got[k["id"]].get("title") == k["title"]
        and got[k["id"]].get("url") == k["url"]
        and _same_licence(got[k["id"]].get("license"), k["license"])
    )
    merged = sorted(
        {
            alt["id"]
            for r in out.get("records", [])
            for alt in (r.get("alternate_ids") or [])
            if alt.get("id") != r.get("id")
        }
    )
    calls = out.get("calls", 1)
    return {
        "pass": len(found) == len(key) and fields_ok == len(key),
        "summary": f"{len(found)}/{len(key)} found; {fields_ok} with title, URL and licence "
        "as recorded"
        + (f"; {calls} calls" if calls != 1 else "")
        + (f"; folded into another dataset: {', '.join(merged)}" if merged else ""),
        "exact": len(found),
        "of": len(key),
    }


def _score_zenodo_search(out: dict, inputs: dict) -> dict:
    doi = f"10.5281/zenodo.{routes.REAL_ID}"
    title = routes.real_record()["metadata"]["title"]
    # A hit is named by its DOI, its record id or its record URL: tools report different
    # subsets of the three, and any one identifies the record.
    hit = [
        r
        for r in out.get("records", [])
        if (r.get("doi") or "").lower() == doi
        or str(r.get("id")) == routes.REAL_ID
        or (r.get("url") or "").rstrip("/").endswith(f"/records/{routes.REAL_ID}")
    ]
    title_ok = bool(hit) and hit[0].get("title") == title
    return {
        "pass": bool(hit) and title_ok,
        "summary": ("found" if hit else "not found")
        + (", title as recorded" if title_ok else "")
        + f"; records returned: {len(out.get('records', []))}",
        "exact": int(bool(hit)),
        "of": 1,
    }


def _tally(pairs: list[tuple[str, str | None, str]]) -> dict:
    """pairs: (label, tool's verdict or None when the item is missing, key verdict)."""
    right = abstain = wrong = missing = 0
    wrong_on: list[str] = []
    for label, have, want in pairs:
        if have is None:
            missing += 1
        elif have == want:
            right += 1
        elif have == "unknown":
            abstain += 1
        else:
            wrong += 1
            wrong_on.append(f"{label!r}: {have} (key {want})")
    return {
        "pass": right == len(pairs),
        "summary": f"{right} right, {abstain} abstained, {wrong} wrong"
        + (f", {missing} missing" if missing else "")
        + f" of {len(pairs)}",
        "exact": right,
        "of": len(pairs),
        "wrong_on": wrong_on,
    }


def _score_license_text(out: dict, inputs: dict) -> dict:
    got = {v["license"]: v["verdict"] for v in out.get("verdicts", [])}
    return _tally([(s, got.get(s), want) for s, _, want in LICENSE_KEY])


def _score_license_records(out: dict, inputs: dict) -> dict:
    got = {v["id"]: v["verdict"] for v in out.get("verdicts", [])}
    return _tally(
        [
            (k["id"], got.get(k["id"]), LICENSE_BY_TEXT[k["license"]])
            for k in kaggle_key(inputs["limit"])
        ]
    )


_SCORERS: dict[str, Callable[..., dict]] = {
    "zenodo-manifest": _score_manifest,
    "csv-preview": _score_preview,
    "kaggle-search-20": _score_kaggle,
    "kaggle-search-25": _score_kaggle,
    "zenodo-dataset-search": _score_zenodo_search,
    "license-kaggle-records": _score_license_records,
    "license-text": _score_license_text,
}


def score(task_id: str, result: dict) -> dict:
    """Score one adapter result. A run that raised scores as failed, except on the
    tampered download, where raising is the right answer."""
    inputs = TASK_BY_ID[task_id].inputs
    ok = bool(result.get("ok"))
    out = result.get("output") or {}
    if task_id == "fetch-tampered":
        return _score_tampered(out, inputs, ok, result.get("error") or "")
    if task_id == "fetch-verified":
        return _score_fetch(out, inputs, ok)
    if not ok:
        return {
            "pass": False,
            "summary": f"error: {(result.get('error') or '')[:160]}",
            "exact": 0,
            "of": None,
        }
    return _SCORERS[task_id](out, inputs)
