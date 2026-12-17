"""Properties of the Figshare adapter, driven with generated DOIs, pages and answers.

The invariants:
- An article id or version is an ASCII integer the DOI (or page) carries, or nothing.
- A DOI built in each documented shape reads back the id and version it was built
  from; a collection DOI names no article, whatever page it lands on.
- ``_doi_key`` ignores ASCII case, surrounding space and, unversioned, the ``.vN``.
- ``files`` asks only ``/articles/<ascii id>[/versions/<ascii n>]``, and only once per
  try; an answer is either listed, refused as malformed (``UpstreamUnavailableError``)
  or not found (``NotFoundError``), never a bare ``KeyError`` or ``TypeError``.
- An answer that passes ``_check_article`` and carries the requested DOI lists exactly
  its non-link files, in order, each with the computed md5, else the supplied one.

Deterministic (``derandomize=True``, no example database) and bounded, like
``test_fuzz_properties``. No network: every answer comes from ``httpx.MockTransport``.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import _http, figshare
from data_aggregator_mcp.errors import NotFoundError, UpstreamUnavailableError
from data_aggregator_mcp.models import FileEntry

_FAST = settings(
    max_examples=200,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)
_ARTICLE_URL = re.compile(r"^https://api\.figshare\.com/v2/articles/[0-9]+(?:/versions/[0-9]+)?\Z")
_ASCII_DIGITS = re.compile(r"^[0-9]+\Z")

_ids = st.integers(min_value=0, max_value=10**12).map(str)
_versions = st.none() | st.integers(min_value=1, max_value=999).map(str)
# A DOI prefix's registrant code and a portal's code (``ncl``, ``city``, ``ou.rd``).
_prefixes = st.integers(min_value=1000, max_value=99999).map(lambda n: f"10.{n}")
_codes = st.from_regex(r"[a-z][a-z]{0,7}(\.[a-z]{1,4})?", fullmatch=True).filter(
    lambda c: c != "c" and not c.endswith(".c") and "figshare" not in c
)
_v_marks = st.sampled_from(["v", "V"])
# Any text, weighted toward what the patterns read: digits of every script, dots,
# slashes, ``v``, ``c`` and the ``figshare.`` marker.
_doi_text = st.lists(
    st.sampled_from(
        list("0123456789./vVcC -_ab") + ["١", "٢", "１", "２", "১", "\n", "figshare.", "articles/"]
    ),
    max_size=30,
).map("".join) | st.text(max_size=40)


@pytest.fixture(autouse=True)
def instant_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    """No retry backoff and no pacing: hundreds of examples share one rate-limit
    bucket, which would pace them to about a minute; neither is under test here."""

    async def _ns(*_a: object, **_k: object) -> None:
        return None

    monkeypatch.setattr(_http.asyncio, "sleep", _ns)
    monkeypatch.setattr(_http._ratelimit, "acquire", _ns)


def _run_files(
    doi: str,
    answer: Callable[[httpx.Request], httpx.Response],
    landing: str | None = None,
) -> tuple[list[FileEntry] | BaseException, list[str]]:
    """``files(doi)`` against ``answer``: its result or the error it raised, and every
    URL it asked."""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return answer(request)

    async def go() -> list[FileEntry]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await figshare.files(c, doi, landing_url=landing)

    try:
        return asyncio.run(go()), seen
    except (NotFoundError, UpstreamUnavailableError) as exc:
        return exc, seen


# --- the id and version parsers ------------------------------------------------------


@_FAST
@given(_doi_text, st.none() | _doi_text.map(lambda t: "https://h.example/articles/" + t))
@example("10.6084/m9.figshare.١٢٣", None)
@example("10.4225/03/x", "https://h.example/articles/thesis/s/４５/1")
def test_an_article_id_is_an_ascii_integer_the_doi_or_page_carries(
    doi: str, landing: str | None
) -> None:
    aid = figshare._article_id(doi, landing)
    if aid is not None:
        assert _ASCII_DIGITS.match(aid)
        assert aid in doi or (landing is not None and aid in landing)
    version = figshare._version(doi)
    if version is not None:
        assert _ASCII_DIGITS.match(version)
        assert doi.strip().casefold().endswith(f".v{version}")


@_FAST
@given(
    st.sampled_from(["m9", "portal", "after-slash"]),
    _prefixes,
    _codes,
    _ids,
    _versions,
    _v_marks,
)
def test_a_doi_in_each_documented_shape_reads_back_its_id_and_version(
    shape: str, prefix: str, code: str, aid: str, version: str | None, v: str
) -> None:
    base = {
        "m9": f"10.6084/m9.figshare.{aid}",
        "portal": f"{prefix}/{code}.{aid}",
        "after-slash": f"{prefix}/{aid}",
    }[shape]
    doi = base + (f".{v}{version}" if version else "")
    assert figshare._article_id(doi) == aid
    assert figshare._version(doi) == version
    # A page names the id only when the DOI names none: the DOI's id still wins.
    page = "https://h.example/articles/dataset/slug/999999999/1"
    assert figshare._article_id(doi, page) == aid


@_FAST
@given(
    st.sampled_from(["10.6084/m9.figshare", "10.25452/figshare.plus", "10.25383/city", "10.17034"]),
    st.sampled_from(["c", "C"]),
    _ids,
    _versions,
    _v_marks,
)
def test_a_collection_doi_names_no_article_whatever_page_it_lands_on(
    head: str, c: str, cid: str, version: str | None, v: str
) -> None:
    sep = "/" if head == "10.17034" else "."
    doi = f"{head}{sep}{c}.{cid}" + (f".{v}{version}" if version else "")
    page = f"https://h.example/articles/dataset/slug/{cid}/1"
    assert figshare._article_id(doi) is None
    assert figshare._article_id(doi, page) is None
    # Positive control: the same number as an article on the same portal is read.
    assert figshare._article_id(f"{head}{sep}{cid}") == cid


@_FAST
@given(
    st.text(alphabet=st.characters(min_codepoint=0x21, max_codepoint=0x7E), max_size=30),
    st.booleans(),
    st.integers(min_value=1, max_value=99),
    st.sampled_from(["", " ", "\t", "\n "]),
)
def test_a_doi_key_ignores_ascii_case_space_and_an_unasked_version(
    doi: str, versioned: bool, n: int, pad: str
) -> None:
    key = figshare._doi_key(doi, versioned)
    assert figshare._doi_key(doi.upper(), versioned) == key
    assert figshare._doi_key(doi.lower(), versioned) == key
    assert figshare._doi_key(f"{pad}{doi}{pad}", versioned) == key
    bare = f"{doi}x"  # ends in no ``.vN``
    assert figshare._doi_key(f"{bare}.v{n}", False) == figshare._doi_key(bare, False)
    # Versioned, the version is part of the key: another version is another DOI.
    assert figshare._doi_key(f"{bare}.v{n}", True) != figshare._doi_key(f"{bare}.v{n + 1}", True)


@pytest.mark.parametrize(
    ("status", "server", "expected"),
    [
        (403, "awselb/2.0", True),
        (403, "awselb", True),
        (403, "nginx", False),
        (403, "AWSELB/2.0", False),  # the load balancer writes it in lower case
        (403, None, False),
        (401, "awselb/2.0", False),
        (404, "awselb/2.0", False),
        (200, "awselb/2.0", False),
    ],
)
def test_only_a_403_from_the_load_balancer_is_a_refusal(
    monkeypatch: pytest.MonkeyPatch, status: int, server: str | None, expected: bool
) -> None:
    monkeypatch.setattr("ssl.OPENSSL_VERSION_INFO", (3, 5, 0, 5, 0))
    headers = {"server": server} if server is not None else {}
    assert figshare._refused(httpx.Response(status, headers=headers)) is expected


# --- the lister ------------------------------------------------------------------------


@_FAST
@given(_doi_text, st.none() | _doi_text.map(lambda t: "https://h.example/articles/" + t))
@example("10.6084/m9.figshare.١٢٣", None)
@example("10.57831/22306426.v٢", None)
@example("10.57831/22306426", None)
@example("10.4225/03/x", "https://h.example/articles/thesis/s/\uff14\uff15/1")
@example("10.4225/03/x", "https://h.example/articles/thesis/s/45/1")
def test_files_asks_only_for_an_ascii_article_and_reads_a_404_as_not_found(
    doi: str, landing: str | None
) -> None:
    out, seen = _run_files(
        doi, lambda _r: httpx.Response(404, json={"code": "EntityNotFound"}), landing
    )
    assert all(_ARTICLE_URL.match(u) for u in seen), seen
    if figshare._article_id(doi, landing) is None:
        assert (out, seen) == ([], [])
    else:
        assert len(seen) == 1  # a 404 is an answer, not retried
        assert isinstance(out, NotFoundError)


def _json() -> st.SearchStrategy[Any]:
    leaf = (
        st.none()
        | st.booleans()
        | st.integers()
        | st.floats(allow_nan=False, allow_infinity=False)
        | st.text()
    )
    return st.recursive(
        leaf,
        lambda inner: st.lists(inner, max_size=3) | st.dictionaries(st.text(), inner, max_size=3),
        max_leaves=8,
    )


def _file_field_values() -> st.SearchStrategy[dict[str, Any]]:
    """A file record whose every field is a right-typed value, a wrong-typed one, or
    absent: ``_is_file``'s accepted and refused shapes both."""
    any_value = st.none() | st.booleans() | st.integers(-3, 3) | st.text(max_size=4)
    return st.fixed_dictionaries(
        {},
        optional={
            "is_link_only": st.booleans() | any_value,
            "name": st.text(max_size=8) | any_value,
            "download_url": st.just("https://ndownloader.figshare.com/files/1") | any_value,
            "size": st.integers(0, 10**9) | any_value,
            "computed_md5": st.sampled_from(["", "aa", None]) | any_value,
            "supplied_md5": st.sampled_from(["", "bb", None]) | any_value,
        },
    )


_DOI = "10.6084/m9.figshare.123"


def _body() -> st.SearchStrategy[Any]:
    article = st.fixed_dictionaries(
        {},
        optional={
            "doi": st.sampled_from([_DOI, f"{_DOI}.v2", "", "10.1/other"]) | _json(),
            "files": st.none() | st.lists(_file_field_values(), max_size=4) | _json(),
            "is_embargoed": st.booleans() | _json(),
        },
    )
    return article | _json()


@_FAST
@given(_body())
def test_any_answer_is_listed_or_refused_as_malformed_never_a_bare_error(body: Any) -> None:
    out, seen = _run_files(_DOI, lambda _r: httpx.Response(200, json=body))
    url = "https://api.figshare.com/v2/articles/123"
    try:
        accepted = isinstance(body, dict) and figshare._check_article(body) is None
    except _http.UpstreamEnvelopeError:
        accepted = False
    if not accepted:
        assert isinstance(out, UpstreamUnavailableError), out
        assert seen == [url] * 3  # retried, then raised
        return
    assert seen == [url]
    assert isinstance(out, list)
    if figshare._doi_key(body["doi"], False) != figshare._doi_key(_DOI, False):
        assert out == []
        return
    expected = [
        FileEntry(
            name=f["name"],
            size=f.get("size"),
            url=f["download_url"],
            checksum=(
                f"md5:{f.get('computed_md5') or f.get('supplied_md5')}"
                if f.get("computed_md5") or f.get("supplied_md5")
                else None
            ),
        )
        for f in body.get("files") or []
        if not f["is_link_only"]
    ]
    assert out == expected


_md5s = st.sampled_from([None, "", "aa", "bb"])


def _good_file() -> st.SearchStrategy[dict[str, Any]]:
    """A file ``_is_file`` accepts: hosted with every field it reads well typed (each
    optional one present or not), or link-only with nulls where a hosted one has values."""
    hosted = st.fixed_dictionaries(
        {
            "is_link_only": st.just(False),
            "name": st.text(max_size=8),
            "download_url": st.integers(1, 10**9).map(
                lambda n: f"https://ndownloader.figshare.com/files/{n}"
            ),
        },
        optional={
            "size": st.none() | st.integers(0, 10**12),
            "computed_md5": _md5s,
            "supplied_md5": _md5s,
        },
    )
    link = st.fixed_dictionaries(
        {"is_link_only": st.just(True)},
        optional={"name": st.none(), "download_url": st.none(), "size": st.none() | st.text()},
    )
    return hosted | link


@_FAST
@given(
    st.sampled_from(
        [_DOI, f"{_DOI}.v2", f"{_DOI}.V7", "10.6084/M9.FIGSHARE.123", "", "10.1/other"]
    ),
    st.lists(_good_file(), max_size=5),
)
def test_a_well_formed_answer_lists_exactly_its_hosted_files_if_it_is_ours(
    doi: str, files: list[dict[str, Any]]
) -> None:
    body = {"doi": doi, "files": files}
    assert figshare._check_article(body) is None
    out, seen = _run_files(_DOI, lambda _r: httpx.Response(200, json=body))
    assert seen == ["https://api.figshare.com/v2/articles/123"]
    if doi in ("", "10.1/other"):  # not shown to be the article asked for
        assert out == []
        return
    expected = []
    for f in files:
        if f["is_link_only"]:
            continue
        md5 = f.get("computed_md5") or f.get("supplied_md5")
        expected.append(
            FileEntry(
                name=f["name"],
                size=f.get("size"),
                url=f["download_url"],
                checksum=f"md5:{md5}" if md5 else None,
            )
        )
    assert out == expected


@_FAST
@given(st.lists(_file_field_values(), min_size=1, max_size=4))
def test_check_article_refuses_only_with_an_envelope_error(files: list[dict[str, Any]]) -> None:
    body = {"doi": _DOI, "files": files}
    try:
        figshare._check_article(body)
    except _http.UpstreamEnvelopeError:
        assert not all(figshare._is_file(f) for f in files)
    else:
        assert all(figshare._is_file(f) for f in files)
    # Positive control: the same list with every file well formed is accepted.
    good = {
        "is_link_only": False,
        "name": "a.csv",
        "download_url": "https://ndownloader.figshare.com/files/1",
    }
    assert figshare._check_article({"doi": _DOI, "files": [good] * len(files)}) is None
