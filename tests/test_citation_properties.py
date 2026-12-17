"""Property-based tests of ``citation.render`` (Hypothesis): the invariants its docstring,
the ``resolve`` tool's ``cite`` description and the module's comments state.

- It never raises, whatever the format, the DOI or doi.org's answer. It returns either a
  citation, never blank, or the reason there is none, never both and never neither.
- A record without a DOI gets CSL-JSON built from its own fields for ``csl-json`` (any
  case or padding), nothing for every other format, and doi.org is never asked.
- A record with a well-formed DOI and a well-formed format asks doi.org exactly once:
  GET, the whole DOI as the path, the format's media type (or the style) as Accept. A
  malformed format or DOI asks nothing.
- An answer is a citation only in a media type that carries the format asked for.

Deterministic (``derandomize=True``, no example database), no network: every request is
answered by ``httpx.MockTransport``. ``test_citation_observed.py`` drives the real socket.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Callable
from unittest import mock
from urllib.parse import unquote

import httpx
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import _http, _ratelimit, citation
from data_aggregator_mcp.models import Creator, DataResource

_SETTINGS = settings(
    max_examples=200,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)

_KNOWN = {
    "bibtex": "application/x-bibtex",
    "ris": "application/x-research-info-systems",
    "csl-json": "application/vnd.citationstyles.csl+json",
}
_STYLE_TYPES = ("text/x-bibliography", "text/plain")
# What a header value may hold, written out here rather than read from the module.
_SENDABLE = re.compile(r"[\t\x20-\x7e]*")


async def _no_sleep(*_a: object, **_k: object) -> None:
    return None


def _run(
    resource: DataResource,
    fmt: str,
    answer: Callable[[httpx.Request], httpx.Response],
) -> tuple[tuple[str | None, str | None], list[httpx.Request]]:
    """``render(resource, fmt)`` against ``answer``, with the requests it sent; retry
    backoff off, a fresh rate limiter per example (each example runs its own loop)."""
    sent: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        sent.append(req)
        return answer(req)

    async def go() -> tuple[str | None, str | None]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await citation.render(client, resource, fmt)

    _ratelimit.reset()
    with mock.patch.object(_http.asyncio, "sleep", _no_sleep):
        return asyncio.run(go()), sent


def _rec(doi: str | None, **update: object) -> DataResource:
    base = DataResource(id="x:1", source="x", kind="publication", title="T", doi=doi)
    return base.model_copy(update=update)


_formats = (
    st.sampled_from(["bibtex", "ris", "csl-json", "apa", "vancouver", "apa; locale=fr-FR"])
    | st.text(max_size=12)
).flatmap(
    # any case and padding: render reads " BibTeX " as bibtex
    lambda f: st.tuples(st.just(f), st.booleans(), st.sampled_from(["", " ", "\t", "\n "])).map(
        lambda t: (t[0].upper() if t[1] else t[0]) + t[2]
    )
)
_dois = st.one_of(
    st.none(),
    st.just(""),
    st.builds(
        lambda reg, suffix: f"10.{reg}/{suffix}",
        st.integers(1000, 999999999),
        st.text(min_size=1, max_size=20),
    ),
    st.text(max_size=12),
)
_content_types = st.one_of(
    st.none(),
    st.sampled_from([*_KNOWN.values(), *_STYLE_TYPES, "text/html", "application/json", ""]),
    st.text(st.characters(min_codepoint=0x20, max_codepoint=0x7E), max_size=12),
).flatmap(
    lambda ct: (
        st.just(None)
        if ct is None
        else st.tuples(
            st.just(ct),
            st.booleans(),
            st.sampled_from(["", ";charset=UTF-8", "; charset=utf-8", " ; style=apa"]),
        ).map(lambda t: (t[0].swapcase() if t[1] else t[0]) + t[2])
    )
)


def _answer(status: int, content_type: str | None, body: str):
    headers = {} if content_type is None else {"content-type": content_type}

    def answer(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(status, headers=headers, content=body.encode())

    return answer


def _media(content_type: str | None) -> str:
    return (content_type or "").partition(";")[0].strip().lower()


@_SETTINGS
@given(
    fmt=_formats,
    doi=_dois,
    status=st.sampled_from([200, 201, 204, 301, 400, 404, 406, 429, 500, 503]),
    content_type=_content_types,
    body=st.text(max_size=30),
)
@example(fmt="apa\r\nX: 1", doi="10.1/x", status=200, content_type="text/plain", body="c")
@example(fmt="bibtex", doi="10.1/a\x00b", status=200, content_type=None, body="c")
def test_render_never_raises_and_never_returns_a_blank_citation(
    fmt, doi, status, content_type, body
) -> None:
    (out, why), _sent = _run(_rec(doi), fmt, _answer(status, content_type, body))
    if out is None:
        assert isinstance(why, str) and why
    else:
        assert why is None
        assert isinstance(out, str) and out and out == out.strip()


@_SETTINGS
@given(
    fmt=_formats,
    rid=st.text(max_size=12),
    title=st.text(max_size=20),
    names=st.lists(st.text(max_size=10), max_size=4),
    year=st.none() | st.integers(-3000, 3000),
    kind=st.sampled_from(["publication", "dataset", "software", "study", "sequencing_run"])
    | st.text(max_size=8),
)
def test_without_a_doi_only_csl_json_is_built_and_from_the_record_alone(
    fmt, rid, title, names, year, kind
) -> None:
    rec = _rec(
        None, id=rid, title=title, kind=kind, year=year, creators=[Creator(name=n) for n in names]
    )
    (out, _why), sent = _run(rec, fmt, _answer(500, None, ""))
    assert sent == []
    if fmt.strip().lower() != "csl-json":
        assert out is None
        return
    item = json.loads(out)
    expected_type = {
        "publication": "article-journal",
        "software": "software",
    }.get(kind, "dataset")
    expected: dict = {"id": rid, "type": expected_type, "title": title}
    if names:
        expected["author"] = [{"literal": n} for n in names]
    if year:  # a year of 0 is no year
        expected["issued"] = {"date-parts": [[year]]}
    assert item == expected


@_SETTINGS
@given(
    fmt=_formats,
    reg=st.integers(1000, 999999999),
    suffix=st.text(min_size=1, max_size=24),
)
@example(fmt="bibtex", reg=1002, suffix="(SICI)1097-4636(199706)35:4<477::AID-JBM8>3.0.CO;2-#")
@example(fmt="apa", reg=1000, suffix="a?b=c#d")
@example(fmt="apa", reg=1000, suffix="a\nb")
@example(fmt="ap\u2028a", reg=1000, suffix="x")
@example(fmt="apa\r\nX-Injected: 1", reg=1000, suffix="x")
@example(fmt="ap\x00a", reg=1000, suffix="x")
@example(fmt="ap\x7fa", reg=1000, suffix="x")
@example(fmt="ap\ta", reg=1000, suffix="x")  # HTAB is a legal field-value character
def test_a_doi_record_asks_doi_org_once_for_the_whole_doi_or_not_at_all(fmt, reg, suffix) -> None:
    doi = f"10.{reg}/{suffix}"
    norm = fmt.strip().lower()
    (out, _why), sent = _run(_rec(doi), fmt, _answer(200, "text/plain", "c"))
    if not norm or not _SENDABLE.fullmatch(norm) or not doi.isprintable():
        assert sent == []
        assert out is None
        return
    [req] = sent
    assert req.method == "GET"
    assert (req.url.scheme, req.url.host) == ("https", "doi.org")
    assert req.url.query == b""
    assert req.url.fragment == ""
    assert unquote(req.url.raw_path.decode("ascii")) == "/" + doi
    assert req.headers["Accept"] == _KNOWN.get(norm, f"text/x-bibliography; style={norm}")


@_SETTINGS
@given(
    fmt=st.sampled_from(["bibtex", "ris", "csl-json", "apa", "chicago-author-date"]),
    content_type=_content_types,
    body=st.text(max_size=30),
)
@example(fmt="ris", content_type="application/x-Research-Info-Systems", body="TY  - JOUR")
@example(fmt="bibtex", content_type="application/vnd.citationstyles.csl+json", body="{}")
@example(fmt="apa", content_type="text/plain;charset=UTF-8", body=" Doe, J. ")
@example(fmt="apa", content_type="text/x-bibliography", body=" \n ")
def test_an_answer_is_the_citation_only_in_a_type_that_carries_the_format(
    fmt, content_type, body
) -> None:
    (out, _why), sent = _run(_rec("10.1038/x"), fmt, _answer(200, content_type, body))
    assert len(sent) == 1
    carries = _media(content_type) in ({_KNOWN[fmt]} if fmt in _KNOWN else set(_STYLE_TYPES))
    assert out == ((body.strip() or None) if carries else None)
