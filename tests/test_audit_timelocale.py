"""Audit: time, time zones, locale and Windows vs POSIX paths (test-only).

Each ``xfail(strict=True)`` test reproduces a defect in the current code; it starts to
XPASS (and so fails the run) the day the defect is fixed, which is the signal to drop
its marker. Every test also asserts the legitimate path, so a test that "passes" for
the wrong reason (a fixture that never reaches the code) shows up as a failed control.
No test here touches the network: HTTP goes through ``httpx.MockTransport``.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path, PureWindowsPath
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
import pytest

from data_aggregator_mcp import _http, dataone, fetch, massive, ro_crate, router
from data_aggregator_mcp.models import DataResource, FileEntry, year_from

_FILE_URL = "https://zenodo.org/api/records/1/files/d.csv/content"
_BODY = b"a,b\n1,2\n"


def _resource(title: str = "t", name: str = "d.csv") -> DataResource:
    return DataResource(
        id="zenodo:1",
        source="zenodo",
        kind="dataset",
        title=title,
        files=[FileEntry(name=name, size=len(_BODY), url=_FILE_URL)],
    )


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, content=_BODY))
    )


# --- Retry-After: an HTTP-date in a zone other than GMT ---------------------------------


def test_retry_after_converts_every_zone_form_an_http_date_can_carry() -> None:
    """RFC 5322 dates (which HTTP-date parsers accept) may name a US zone or a numeric
    offset; each is the same instant, so each is the same wait. A parser that ignored
    the zone (read every date as GMT) would answer 37.0 for PST, not 8 h 37 s."""
    now = datetime(1994, 11, 6, 8, 49, 0, tzinfo=UTC)
    assert _http._retry_after("Sun, 06 Nov 1994 08:49:37 GMT", now) == 37.0  # control
    assert _http._retry_after("Sun, 06 Nov 1994 09:49:37 +0100", now) == 37.0
    assert _http._retry_after("Sun, 06 Nov 1994 04:49:37 EDT", now) == 37.0
    assert _http._retry_after("Sun, 06 Nov 1994 08:49:37 PST", now) == 8 * 3600 + 37.0
    # RFC 5322's "-0000" (zone unknown) parses naive; read as GMT like asctime
    assert _http._retry_after("Sun, 06 Nov 1994 08:49:37 -0000", now) == 37.0
    # ISO 8601 is not an HTTP-date: no wait is read from it, the caller backs off itself
    assert _http._retry_after("1994-11-06T08:49:37Z", now) is None


# --- RO-Crate timestamps across a DST transition -----------------------------------------


def _zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:  # pragma: no cover - host without a tz database
        pytest.skip(f"no tz database entry for {name}")


def test_crate_timestamp_tells_the_two_readings_of_a_repeated_dst_hour_apart() -> None:
    """01:30 happens twice in New York on 2026-11-01 (EDT, then EST). ``fold`` picks
    which; the crate must write the instant, so the two readings are an hour apart in
    UTC. Writing the local wall time (or dropping the zone) gives one string for both."""
    ny = _zone("America/New_York")
    first = datetime(2026, 11, 1, 1, 30, tzinfo=ny, fold=0)
    second = datetime(2026, 11, 1, 1, 30, tzinfo=ny, fold=1)
    assert ro_crate.timestamp(first) == "2026-11-01T05:30:00Z"
    assert ro_crate.timestamp(second) == "2026-11-01T06:30:00Z"
    # the spring-forward side: 03:30 EDT on 2026-03-08 is 07:30 UTC
    assert ro_crate.timestamp(datetime(2026, 3, 8, 3, 30, tzinfo=ny)) == "2026-03-08T07:30:00Z"


def test_crate_date_published_is_the_utc_date_at_a_year_boundary() -> None:
    """A record with no year takes the crate's creation date, in UTC: 20:00 on New
    Year's Eve in New York is already 2027 in UTC."""
    ny = _zone("America/New_York")
    bare = DataResource(id="pdb:4HHB", source="pdb", kind="dataset", title="t")
    eve = datetime(2026, 12, 31, 20, 0, tzinfo=ny)
    root = next(e for e in ro_crate.render(bare, created=eve)["@graph"] if e["@id"] == "./")
    assert root["datePublished"] == "2027-01-01"
    dated = bare.model_copy(update={"year": 2019})  # control: a known year wins
    root = next(e for e in ro_crate.render(dated, created=eve)["@graph"] if e["@id"] == "./")
    assert root["datePublished"] == "2019"


# --- Year parsing across the date formats upstreams send ---------------------------------


@pytest.mark.parametrize(
    ("value", "year"),
    [
        ("2024/01/01", 2024),  # GEO pdat / createdate
        ("2012/10/15 00:00", 2012),  # PubMed sortpubdate
        ("2026-03-30 13:11:37.0", 2026),  # MassIVE create_time (JDBC Timestamp)
        ("2013-07-19T22:43:24.469Z", 2013),  # DataONE dateUploaded
        ("2021-05-06T16:41:21+00:00", 2021),  # CELLxGENE published_at
        # the record's own calendar year, not the UTC year (that is 2024 here)
        ("2023-12-31T23:30:00-05:00", 2023),
        ("2024", 2024),  # Croissant / DataCite bare year
        ("20190101", 2019),  # ISO 8601 basic format
        ("Mar. 30, 2026, 1:18 PM", None),  # MassIVE `created`: US display format
        ("12/31/2019", None),
        ("R/P1D", None),  # DCAT-US repeating interval in `modified`
        ("unknown", None),  # OpenML upload_date placeholder
        ("", None),
    ],
)
def test_year_from_reads_the_leading_year_of_each_upstream_format(
    value: str, year: int | None
) -> None:
    assert year_from(value) == year
    # control: a later value is consulted only when the first yields no year
    assert year_from(value, "1999-01-01") == (1999 if year is None else year)


@pytest.mark.xfail(
    strict=True,
    reason="year_from: str.isdigit() accepts superscript digits that int() rejects, so a "
    "date like '²⁰²⁴-01-01' raises ValueError out of the adapter's _normalize",
)
def test_a_date_in_superscript_digits_does_not_crash_normalize() -> None:
    doc = {
        "identifier": "doi:10.5063/F1X",
        "title": "t",
        "datePublished": "2014-06-01T00:00:00Z",
        "dateUploaded": "2015-05-01T00:00:00Z",
    }
    assert dataone._normalize(doc).year == 2014  # control: the ISO date is read
    # '²⁰²⁴' is no ASCII 4-digit year: skipped, the next date (dateUploaded) is used
    odd = {**doc, "datePublished": "²⁰²⁴-01-01"}
    assert dataone._normalize(odd).year == 2015


@pytest.mark.xfail(
    strict=True,
    reason="year_from reads the zero date '0000-00-00' as year 0, so a published_before "
    "filter keeps an undated record it is documented to drop",
)
def test_a_zero_date_is_no_year_and_fails_a_year_filter() -> None:
    dated = massive._normalize(
        {"dataset": "MSV000000001", "title": "t", "create_time": "2015-04-01 11:50:09.0"}
    )
    assert dated.year == 2015  # control
    assert router._passes_filters(dated, {"published_before": 2020}) is True
    assert router._passes_filters(dated, {"published_after": 2016}) is False
    # A JDBC/MySQL zero date is "no date", not 1 BC: the record is undated, and an
    # undated record fails any year bound (router._passes_filters' own contract).
    zero = massive._normalize(
        {"dataset": "MSV000000002", "title": "t", "create_time": "0000-00-00 00:00:00.0"}
    )
    assert zero.year is None
    assert router._passes_filters(zero, {"published_before": 2020}) is False


# --- Windows vs POSIX paths ---------------------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    reason="fetch._relative_path keeps a drive-letter component ('C:'), so on Windows "
    "target / rel replaces the cache dir and an uploader's file name writes anywhere on C:",
)
def test_a_windows_drive_in_a_file_name_cannot_leave_the_target_dir() -> None:
    """``_download_one`` writes to ``target / rel``. On Windows ``target`` is a
    WindowsPath, and joining a path that names a drive discards ``target``. The join
    is reproduced with PureWindowsPath, which is the join Windows performs."""
    target = PureWindowsPath("D:/cache/zenodo/1")
    names = ["sub\\data.csv", "..\\..\\up.csv", "\\\\srv\\share\\unc.csv"]
    names += ["C:\\Windows\\evil.dll", "C:evil.dll"]
    planned = fetch._plan_paths(
        [FileEntry(name=n, url=f"https://x/{i}") for i, n in enumerate(names)]
    )
    joined = [str(target / rel) if rel is not None else None for rel in planned]
    # controls: backslash separators, '..' and a UNC root are scrubbed into the target
    assert joined[:3] == [
        r"D:\cache\zenodo\1\sub\data.csv",
        r"D:\cache\zenodo\1\up.csv",
        r"D:\cache\zenodo\1\srv\share\unc.csv",
    ]
    escaped = [
        p for p in joined[3:] if p is not None and not PureWindowsPath(p).is_relative_to(target)
    ]
    assert escaped == [], f"written outside {target}: {escaped}"


@pytest.mark.xfail(
    strict=True,
    reason="fetch._target_dir does not expand '~': dest='~/datasets' writes under a "
    "directory literally named '~' in the server's working directory, not the home dir",
)
async def test_fetch_dest_with_a_tilde_means_the_home_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, cwd = tmp_path / "home", tmp_path / "cwd"
    home.mkdir()
    cwd.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))  # what Path.home() reads on Windows
    monkeypatch.chdir(cwd)
    async with _client() as client:
        plain = await fetch.fetch_files(client, _resource(), dest=str(home / "abs"))
        assert plain.paths == [str(home / "abs" / "zenodo" / "1" / "d.csv")]  # control
        out = await fetch.fetch_files(client, _resource(), dest="~/datasets")
    assert out.paths == [str(home / "datasets" / "zenodo" / "1" / "d.csv")]
    assert not (cwd / "~").exists()


# --- Non-UTF-8 locale ----------------------------------------------------------------------

# The child is ASCII source: under the C locale its argv/-c text is decoded as ASCII.
_CHILD = """
import asyncio, json, sys
import httpx
from data_aggregator_mcp import fetch
from data_aggregator_mcp.models import DataResource, FileEntry

async def main(dest, title):
    r = DataResource(id="zenodo:1", source="zenodo", kind="dataset", title=title,
        files=[FileEntry(name="d.csv", size=2, url="https://zenodo.org/f/d.csv")])
    t = httpx.MockTransport(lambda req: httpx.Response(200, content=b"ok"))
    async with httpx.AsyncClient(transport=t) as c:
        out = await fetch.fetch_files(c, r, dest=dest)
    print(json.dumps(out.paths))

asyncio.run(main(sys.argv[1], sys.argv[2].encode("ascii").decode("unicode_escape")))
"""


def _fetch_under_ascii_locale(
    dest: Path, title_escaped: str, state: Path
) -> subprocess.CompletedProcess:
    """Run a real fetch in a process whose locale encoding is ASCII (POSIX C locale,
    with UTF-8 mode and locale coercion off) — what Python < 3.15 does under a
    non-UTF-8 locale, and the same class as cp1252 on Windows."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("LC_", "LANG", "PYTHONUTF8"))}
    env.update(
        LC_ALL="C",
        PYTHONCOERCECLOCALE="0",
        DATA_AGGREGATOR_MCP_ALLOW_PRIVATE_EGRESS="1",  # fictional host: no DNS lookup
        DATA_AGGREGATOR_MCP_STATE_DIR=str(state),
    )
    return subprocess.run(  # noqa: S603 - fixed argv: this interpreter and a literal script
        [sys.executable, "-X", "utf8=0", "-c", _CHILD, str(dest), title_escaped],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )


@pytest.mark.skipif(sys.platform == "win32", reason="drives the POSIX C locale")
@pytest.mark.xfail(
    strict=True,
    reason="fetch.py writes .dataresource.json with Path.write_text() and no encoding, so "
    "under a non-UTF-8 locale a non-ASCII title raises UnicodeEncodeError after the download",
)
def test_fetch_sidecar_is_utf8_whatever_the_locale(tmp_path: Path) -> None:
    # control: the child really runs with an ASCII locale encoding ...
    probe = subprocess.run(  # noqa: S603 - fixed argv
        [sys.executable, "-X", "utf8=0", "-c", "import locale; print(locale.getencoding())"],
        env={**os.environ, "LC_ALL": "C", "PYTHONCOERCECLOCALE": "0"},
        capture_output=True,
        text=True,
        check=True,
    )
    assert probe.stdout.strip() == "ANSI_X3.4-1968"
    # ... and fetches an ASCII-titled record there
    ok = _fetch_under_ascii_locale(tmp_path / "ascii", "Muller lab", tmp_path)
    assert ok.returncode == 0, ok.stderr[-400:]
    sidecar = tmp_path / "ascii" / "zenodo" / "1" / ".dataresource.json"
    assert json.loads(sidecar.read_bytes().decode("utf-8"))["title"] == "Muller lab"

    title = "\u03b1-synuclein (M\u00fcller lab)"  # α-synuclein (Müller lab)
    run = _fetch_under_ascii_locale(
        tmp_path / "greek", "\\u03b1-synuclein (M\\u00fcller lab)", tmp_path
    )
    assert run.returncode == 0, run.stderr[-400:]
    sidecar = tmp_path / "greek" / "zenodo" / "1" / ".dataresource.json"
    assert json.loads(sidecar.read_bytes().decode("utf-8"))["title"] == title
