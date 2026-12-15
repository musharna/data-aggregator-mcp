"""RO-Crate export on edge records: years ISO 8601 cannot write as given, blank text
that states nothing, and a file listed twice.

Found by a correctness review of ``ro_crate.py`` (2026-12-15). Each test sets the
defect beside the valid input that must still render as before.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from collections import Counter
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from data_aggregator_mcp import ro_crate
from data_aggregator_mcp.models import DataResource, FileEntry, year_from
from tests.test_ro_crate import NOW

_FIXTURES = Path(__file__).parent / "fixtures"
# The crate's own date: NOW is 2026-10-03 21:30 UTC.
_CRATE_DATE = "2026-10-03"


def _record(**fields: Any) -> DataResource:
    return DataResource(
        **{"id": "zenodo:1", "source": "zenodo", "kind": "dataset", "title": "t", **fields}
    )


def _root(crate: dict[str, Any]) -> dict[str, Any]:
    [root] = [e for e in crate["@graph"] if e["@id"] == "./"]
    return root


def _entity(crate: dict[str, Any], eid: str) -> dict[str, Any]:
    [ent] = [e for e in crate["@graph"] if e["@id"] == eid]
    return ent


# --- datePublished: a year is four digits ----------------------------------------
# rocrate-validator's RO-Crate 1.1 check 8.4 (REQUIRED) takes a root datePublished only
# as ISO 8601, whose year is four digits; str(999) is "999". year_from reads the year
# from a date's first four characters, so a placeholder date "0001-01-01" (the minimum
# date many systems store for "unknown") gave year 1 and the crate "1".


@pytest.mark.parametrize(
    ("year", "published"),
    [
        (2024, "2024"),
        (1000, "1000"),
        (9999, "9999"),
        (999, "0999"),
        (1, "0001"),
        # no four-digit year holds these: the record has no usable year, so the crate's
        # date stands in, as for a record with none
        (0, _CRATE_DATE),
        (-3, _CRATE_DATE),
        (10000, _CRATE_DATE),
        (None, _CRATE_DATE),
    ],
)
def test_date_published_is_an_iso_8601_year(year: int | None, published: str) -> None:
    assert _root(ro_crate.render(_record(year=year), created=NOW))["datePublished"] == published


def test_a_placeholder_date_upstream_gives_a_four_digit_year() -> None:
    year = year_from("0001-01-01T00:00:00")
    assert year == 1
    assert _root(ro_crate.render(_record(year=year), created=NOW))["datePublished"] == "0001"
    # control: a real date's year is written as it was
    year = year_from("2021-06-30")
    assert _root(ro_crate.render(_record(year=year), created=NOW))["datePublished"] == "2021"


# --- the real validator, offline --------------------------------------------------

_VALIDATOR = Path(sys.executable).parent / "rocrate-validator"
_CONTEXT = json.loads((_FIXTURES / "ro-crate-1.1-context.json").read_text())


def _validator_failures(crate: dict[str, Any], tmp: Path) -> list[str]:
    """rocrate-validator's REQUIRED-level failures for ``crate``, run with no network.

    The crate's context URL is replaced by the vendored RO-Crate 1.1 context, so the
    validator has nothing to fetch, and its HTTP goes to a closed local port, so a fetch
    it tries anyway fails at once instead of reaching the internet."""
    tmp.mkdir()
    doc = dict(crate, **{"@context": _CONTEXT["@context"]})
    (tmp / "ro-crate-metadata.json").write_text(json.dumps(doc))
    report = tmp / "report.json"
    args = [str(_VALIDATOR), "validate", str(tmp), "-p", "ro-crate-1.1", "-m"]
    args += ["--skip-availability-check", "-l", "required", "-f", "json", "--no-paging"]
    args += ["--cache-path", str(tmp / "cache"), "-o", str(report)]
    dead = "http://127.0.0.1:9"
    env = {**os.environ, "HTTP_PROXY": dead, "HTTPS_PROXY": dead, "NO_PROXY": ""}
    env.update(http_proxy=dead, https_proxy=dead, no_proxy="")
    run = subprocess.run(args, capture_output=True, text=True, timeout=300, check=False, env=env)
    assert report.exists(), run.stdout[-2000:] + run.stderr[-2000:]
    # the report carries terminal colour codes even when written to a file
    parsed = json.loads(re.sub(r"\x1b\[[0-9;]*m", "", report.read_text()))
    return sorted(issue["check"]["identifier"] for issue in parsed["issues"])


def test_the_validator_takes_the_date_of_a_record_from_year_one(tmp_path: Path) -> None:
    assert _validator_failures(ro_crate.render(_record(year=1), created=NOW), tmp_path / "a") == []
    # controls: the same validator passes an ordinary year and fails a three-digit one,
    # so the check reaches datePublished
    good = ro_crate.render(_record(year=2024), created=NOW)
    assert _validator_failures(good, tmp_path / "b") == []
    bad = dict(
        good,
        **{
            "@graph": [
                dict(e, datePublished="999") if e["@id"] == "./" else e for e in good["@graph"]
            ]
        },
    )
    assert _validator_failures(bad, tmp_path / "c") == ["ro-crate-1.1_8.4"]


# --- blank text states nothing ----------------------------------------------------
# _license_entity's docstring: "a record with none says so, never naming a licence the
# source did not". A licence of "  " was named as the licence "  ", "as zenodo states
# it", while license_compat.check, in the same resolve, called it "licence not stated".


@pytest.mark.parametrize("blank", ["", " ", "\t\n", "  "])
def test_a_blank_licence_is_no_licence(blank: str) -> None:
    crate = ro_crate.render(_record(license=blank), created=NOW)
    assert _root(crate)["license"] == {"@id": "#license"}
    assert _entity(crate, "#license") == {
        "@id": "#license",
        "@type": "CreativeWork",
        "name": "No licence stated",
        "description": "zenodo states no licence for this record; ask the source before reuse.",
    }


def test_a_stated_licence_is_kept_verbatim_with_its_spaces() -> None:
    """Positive control: text around a licence is the licence as stated."""
    crate = ro_crate.render(_record(license="  Custom terms v2 "), created=NOW)
    assert _entity(crate, "#license")["name"] == "  Custom terms v2 "
    crate = ro_crate.render(_record(license=" CC-BY-4.0 "), created=NOW)
    assert _root(crate)["license"] == {"@id": "https://spdx.org/licenses/CC-BY-4.0"}


@pytest.mark.parametrize("blank", ["", "   ", "\n\t", "　"])
def test_a_blank_description_gets_the_stand_in(blank: str) -> None:
    root = _root(ro_crate.render(_record(description=blank), created=NOW))
    assert root["description"] == "zenodo record zenodo:1; the source gives no description."


def test_a_description_is_kept_verbatim() -> None:
    root = _root(ro_crate.render(_record(description=" Rice. "), created=NOW))
    assert root["description"] == " Rice. "


# --- one entity per file ----------------------------------------------------------
# RO-Crate 1.1 requires a flattened @graph: one node per @id. A file listed twice under
# one URL (or, without one, one name) became two File nodes with that @id and two
# hasPart references, which a JSON-LD processor merges into one file with two names.


def test_a_file_listed_twice_is_one_entity() -> None:
    r = _record(
        files=[
            FileEntry(name="a.csv", url="https://x/a.csv", size=3),
            FileEntry(name="b.csv", url="https://x/b.csv"),
            FileEntry(name="a copy.csv", url="https://x/a.csv", size=4),
            FileEntry(name="c.txt"),
            FileEntry(name="c.txt", mime="text/plain"),
        ]
    )
    crate = ro_crate.render(r, created=NOW)
    ids = [e["@id"] for e in crate["@graph"]]
    assert [i for i, n in Counter(ids).items() if n > 1] == []
    # the first listing is the entity, as for a creator listed twice under one ORCID
    assert _root(crate)["hasPart"] == [
        {"@id": "https://x/a.csv"},
        {"@id": "https://x/b.csv"},
        {"@id": "c.txt"},
    ]
    assert crate["@graph"][3:] == [
        {"@id": "https://x/a.csv", "@type": "File", "name": "a.csv", "contentSize": 3},
        {"@id": "https://x/b.csv", "@type": "File", "name": "b.csv"},
        {"@id": "c.txt", "@type": "File", "name": "c.txt"},
    ]


def test_distinct_files_each_keep_their_entity() -> None:
    """Positive control: files with different ids are all kept, in order."""
    r = _record(files=[FileEntry(name="a.csv", url="https://x/a.csv"), FileEntry(name="a.csv")])
    crate = ro_crate.render(r, created=NOW)
    assert _root(crate)["hasPart"] == [{"@id": "https://x/a.csv"}, {"@id": "a.csv"}]
    assert [e["@id"] for e in crate["@graph"][3:]] == ["https://x/a.csv", "a.csv"]


# --- timestamp: the same four digits -----------------------------------------------
# strftime("%Y") does not pad on glibc: year 999 was "999-05-01T00:00:00Z", which is
# not the ISO 8601 the docstring promises. Today's callers pass the wall clock, so no
# crate carried it; the function is public to the dossier and run crates.


@pytest.mark.parametrize(
    ("now", "written"),
    [
        (datetime(999, 5, 1, tzinfo=UTC), "0999-05-01T00:00:00Z"),
        (datetime(1, 1, 1, 1, 2, 3, 999_999, tzinfo=UTC), "0001-01-01T01:02:03Z"),
        (datetime(9999, 12, 31, 23, 59, 59, tzinfo=UTC), "9999-12-31T23:59:59Z"),
        # controls: an ordinary instant, and one given in another zone, as before
        (NOW, "2026-10-03T21:30:00Z"),
        (
            datetime(2026, 1, 1, 2, 0, 0, 500, tzinfo=timezone(timedelta(hours=3))),
            "2025-12-31T23:00:00Z",
        ),
    ],
)
def test_timestamp_is_iso_8601_to_the_second_in_utc(now: datetime, written: str) -> None:
    assert ro_crate.timestamp(now) == written
