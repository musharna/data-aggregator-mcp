"""Property tests of trust's invariants (Hypothesis).

- A DOI in any spelling a source writes it in (bare, ``doi:``, ``info:doi/``, a resolver
  URL with or without its scheme, any case, surrounding whitespace) reads as the bare DOI,
  and ``_as_doi`` returns a bare DOI or None for any text, never raises.
- ``_dois_of`` asks about the own DOI first, then each described_in paper, each DOI once
  whatever its case, and nothing a described_in link does not name.
- ``annotate`` combines the per-DOI lookups as the module docstring says: any retraction
  → retracted (the first in ask order names the notice); else any failed lookup →
  unknown; else any found work → not retracted; else unknown. A failed lookup never
  yields ``retracted=False`` and is named in the reason ``annotate`` returns beside the
  signals (None when every lookup answered), and no answer makes ``annotate`` raise.

Deterministic (``derandomize=True``, no example database). No network: Crossref is an
``httpx.MockTransport``; retry backoff is patched out and the rate limit reset per
example.
"""

from __future__ import annotations

import asyncio
import re
from unittest import mock
from urllib.parse import unquote

import httpx
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import _http, _ratelimit, trust
from data_aggregator_mcp.models import DataResource, Link, TrustSignals

_FAST = settings(
    max_examples=150,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)

# A DOI suffix: printable, no whitespace (``\S``). Unicode is in: DOIs allow it. A ``.``
# or ``..`` path segment is out: httpx collapses it in the request path (``_http``'s
# ``doi_path``, not this module), so the DOI asked would not be the DOI read.
_suffix = st.text(
    alphabet=st.characters(blacklist_categories=("Z", "C")), min_size=1, max_size=20
).filter(lambda s: not {".", ".."} & set(s.split("/")))
_bare = st.builds(
    lambda reg, sfx: f"10.{reg}/{sfx}", st.integers(1000, 999_999_999).map(str), _suffix
)
_SCHEMES = [
    "",
    "doi:",
    "doi: ",
    "info:doi/",
    "https://doi.org/",
    "http://doi.org/",
    "https://dx.doi.org/",
    "http://dx.doi.org/",
    "https://www.doi.org/",
    "doi.org/",
    "dx.doi.org/",
]


@st.composite
def _spelled(draw: st.DrawFn, doi: str) -> str:
    """``doi`` in one of the spellings, the scheme in a random case, padded."""
    scheme = draw(st.sampled_from(_SCHEMES))
    scheme = "".join(c.upper() if draw(st.booleans()) else c for c in scheme)
    pad = st.text(alphabet=" \t\n", max_size=2)
    return f"{draw(pad)}{scheme}{doi}{draw(pad)}"


@_FAST
@given(data=st.data(), doi=_bare)
def test_any_spelling_of_a_doi_reads_as_the_bare_doi(data, doi):
    spelled = data.draw(_spelled(doi))
    assert trust._as_doi(spelled) == doi
    assert trust._bare_doi(spelled) == doi
    # positive control: the bare form reads as itself, and a non-DOI is refused
    assert trust._as_doi(doi) == doi
    assert trust._as_doi(f"x{doi}") is None


@_FAST
@given(value=st.text(max_size=40))
@example(value="plant-genomics:taxid:4081")
@example(value="https://doi.org/")
@example(value="10.1234/a b")
@example(value="10.123/x")
def test_as_doi_is_a_bare_doi_or_none_for_any_text(value):
    out = trust._as_doi(value)
    if out is not None:
        assert re.fullmatch(r"10\.\d{4,9}/\S+", out)
        assert out == out.strip() and out in value
    # positive control: a known DOI under a scheme reads
    assert trust._as_doi(f" doi:{'10.1234/x'} ") == "10.1234/x"


def _resource(own: str | None, links: list[Link], ident: str | None = None) -> DataResource:
    r = DataResource(id="x:1", source="x", kind="dataset", title="t", doi=own, links=links)
    if ident is not None:
        r.identifiers["doi"] = ident
    return r


_link = st.one_of(
    st.builds(Link, rel=st.just("described_in"), target_id=st.one_of(_bare, st.text(max_size=12))),
    st.builds(
        Link,
        rel=st.sampled_from(["cites", "landing_page", "is_supplement_to"]),
        target_id=_bare,
    ),
)


@_FAST
@given(own=st.one_of(st.none(), _bare), links=st.lists(_link, max_size=8), data=st.data())
def test_dois_of_asks_own_first_then_each_described_in_paper_once(own, links, data):
    # Re-spell some described_in DOIs and repeat others in another case: still asked once.
    spelled = []
    for lnk in links:
        target = lnk.target_id
        if lnk.rel == "described_in" and trust._as_doi(target) == target:
            target = data.draw(_spelled(target.swapcase() if data.draw(st.booleans()) else target))
        spelled.append(Link(rel=lnk.rel, target_id=target))
    out = trust._dois_of(_resource(own, spelled))

    lowered = [d.lower() for d in out]
    assert len(lowered) == len(set(lowered))  # each DOI once, whatever its case
    papers = [trust._as_doi(lnk.target_id) for lnk in spelled if lnk.rel == "described_in"]
    expected = {d.lower() for d in [own, *papers] if d}
    assert set(lowered) == expected  # every own/paper DOI, and nothing a non-paper link names
    if own:
        assert out[0] == own  # the record's own DOI is asked first, as it is spelled
    assert all(d == d.strip() for d in out)


_OUTCOMES = ["clean", "concern", "retracted", "retracted_concern", "absent", "outage", "malformed"]


def _answer(doi: str, outcome: str) -> httpx.Response:
    updates: list[dict] = []
    if outcome.startswith("retracted"):
        updates.append({"type": "retraction", "DOI": f"{doi}.notice"})
    if outcome.endswith("concern"):
        updates.append({"type": "expression_of_concern", "DOI": f"{doi}.eoc"})
    if outcome == "absent":
        return httpx.Response(404, json={})
    if outcome == "outage":
        return httpx.Response(503, json={})
    if outcome == "malformed":
        return httpx.Response(200, json={"message": {"DOI": doi, "updated-by": None}})
    return httpx.Response(200, json={"message": {"DOI": doi, "updated-by": updates}})


def _expected(outcomes: list[str], dois: list[str]) -> TrustSignals:
    """The combination rule as the module docstring states it."""
    found = [(o, d) for o, d in zip(outcomes, dois, strict=True) if o not in _FAILED | {"absent"}]
    failed = any(o in _FAILED for o in outcomes)
    concern = any(o.endswith("concern") for o, _ in found)
    retracted = next((d for o, d in found if o.startswith("retracted")), None)
    if retracted is not None:
        return TrustSignals(
            retracted=True,
            retraction_doi=f"{retracted}.notice",
            concern=True if concern else (None if failed else False),
        )
    if failed or not found:
        return TrustSignals()
    return TrustSignals(retracted=False, concern=concern)


_FAILED = {"outage", "malformed"}


async def _no_sleep(*_a: object, **_k: object) -> None:
    return None


def _annotate(
    resource: DataResource, by_doi: dict[str, str]
) -> tuple[tuple[TrustSignals, str | None], list[str]]:
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        doi = unquote(request.url.path.removeprefix("/works/"))
        asked.append(doi)
        return _answer(doi, by_doi[doi])

    async def go() -> tuple[TrustSignals, str | None]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await trust.annotate(c, resource)

    with mock.patch.object(_http.asyncio, "sleep", _no_sleep):
        _ratelimit.reset()  # each example starts with a full Crossref bucket
        return asyncio.run(go()), asked


@_FAST
@given(outcomes=st.lists(st.sampled_from(_OUTCOMES), min_size=1, max_size=5))
@example(outcomes=["clean", "outage"]).via("a failed paper lookup is never clean")
@example(outcomes=["absent", "retracted", "retracted_concern"]).via("first retraction wins")
@example(outcomes=["absent", "absent"]).via("no Crossref work at all is unknown")
def test_annotate_combines_the_lookups_as_documented(outcomes):
    dois = [f"10.1234/d{i}" for i in range(len(outcomes))]
    resource = _resource(dois[0], [Link(rel="described_in", target_id=d) for d in dois[1:]])
    (out, why), asked = _annotate(resource, dict(zip(dois, outcomes, strict=True)))

    assert out == _expected(outcomes, dois)
    failed = [d for d, o in zip(dois, outcomes, strict=True) if o in _FAILED]
    if failed:
        assert out.retracted is not False  # never a false "clean"
        assert why is not None and all(f"Crossref lookup of {d} failed" in why for d in failed)
    else:
        assert why is None  # every lookup answered: nothing to explain
    assert set(asked) == set(dois)  # every DOI asked; a failure is retried, not skipped
    assert len(asked) == len(dois) + sum(o in _FAILED for o in outcomes) * (trust.MAX_RETRIES - 1)


_json = st.recursive(
    st.none() | st.booleans() | st.integers() | st.text(max_size=12),
    lambda inner: (
        st.lists(inner, max_size=3) | st.dictionaries(st.text(max_size=8), inner, max_size=3)
    ),
    max_leaves=12,
)
_update = st.fixed_dictionaries(
    {"type": st.one_of(st.sampled_from(sorted(trust._RETRACTIONS) + ["correction"]), _json)},
    optional={"DOI": _json},
)
_body = st.one_of(
    _json,
    st.fixed_dictionaries(
        {"message": st.fixed_dictionaries({"DOI": _json}, optional={"updated-by": _json})}
    ),
    st.fixed_dictionaries(
        {
            "message": st.fixed_dictionaries(
                {"DOI": st.text(max_size=8)}, optional={"updated-by": st.lists(_update, max_size=3)}
            )
        }
    ),
)


@_FAST
@given(body=_body)
@example(body={"message": {"DOI": "10.1/x", "updated-by": [{"type": "retraction", "DOI": 7}]}})
def test_annotate_never_raises_and_reads_only_a_well_formed_work(body):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=body)

    async def go() -> tuple[TrustSignals, str | None]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await trust.annotate(c, _resource("10.1234/x", []))

    with mock.patch.object(_http.asyncio, "sleep", _no_sleep):
        _ratelimit.reset()  # each example starts with a full Crossref bucket
        out, why = asyncio.run(go())

    well_formed = isinstance(body, dict)
    if well_formed:
        try:
            trust._check_work(body)
        except _http.UpstreamEnvelopeError:
            well_formed = False
    if not well_formed:
        assert out == TrustSignals()  # an unreadable answer is unknown, never clean
        assert why is not None and why.startswith("Crossref lookup of 10.1234/x failed: ")
        return
    assert why is None  # a well-formed work is read, never reported as a failed lookup
    updates = body["message"].get("updated-by", [])
    types = [u["type"].lower().replace("-", "_") for u in updates]
    assert out.retracted is any(t in trust._RETRACTIONS for t in types)
    assert out.concern is ("expression_of_concern" in types)
    notice = next((u for u, t in zip(updates, types, strict=True) if t in trust._RETRACTIONS), {})
    notice_doi = notice.get("DOI")
    assert out.retraction_doi == (notice_doi if isinstance(notice_doi, str) else None)
