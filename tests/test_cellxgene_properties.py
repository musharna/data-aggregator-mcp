"""Property-based tests of ``cellxgene``'s invariants (Hypothesis), plus the table rows
that reach the branches the example tests leave out.

Each property states its oracle independently of the code under test: the search oracle
joins a collection's words with spaces (its vocabulary has no punctuation, case or stop
words, so that is the text the module normalizes); the manifest oracle walks the assets
itself; the id oracle is ``uuid.UUID`` plus "the id's own digits are the UUID's".
Deterministic (``derandomize=True``, no example database) and network-free.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from typing import Any

import httpx
import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import _http, _ratelimit, cellxgene
from data_aggregator_mcp.errors import NotFoundError, UpstreamUnavailableError
from data_aggregator_mcp.models import SEARCH_DESC_LIMIT, compact

_SETTINGS = settings(
    max_examples=150,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)

_A = "af893e86-8e9f-41f1-a474-ef05359b1fb7"
_CANONICAL = re.compile(r"/curation/v1/collections/[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")

# No word is a stop word, an operator or holds punctuation; "lung" is inside "lungs" so
# the substring reading is exercised.
_VOCAB = ["lung", "lungs", "heart", "brain", "kidney", "tendon", "liver", "mouse", "human"]
_words = st.lists(st.sampled_from(_VOCAB), max_size=4)


async def _no_sleep(*_a: object, **_k: object) -> None:
    return None


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_http.asyncio, "sleep", _no_sleep)


def _serve(body: Any, seen: list[str] | None = None) -> httpx.AsyncClient:
    # With sleep patched out, a drained rate bucket busy-waits for its next token (~0.1 s
    # a request): start each example with full buckets, as test_fuzz_properties does.
    _ratelimit.reset()

    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request.url.path)
        return httpx.Response(200, json=body)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _search(collections: list, query: str, **kw: Any):
    async def run():
        async with _serve(collections) as c:
            return await cellxgene.search(c, query, **kw)

    return asyncio.run(run())


def _resolve(body: Any, rid: str, seen: list[str] | None = None):
    async def run():
        async with _serve(body, seen) as c:
            return await cellxgene.resolve(c, rid)

    return asyncio.run(run())


# --- descriptions -----------------------------------------------------------------


@_SETTINGS
@given(st.text(alphabet=st.sampled_from("ab é…\U0001f9ec"), max_size=700))
@example("c" * 600)
@example("a" * 499 + " " + "b")
def test_a_description_fits_the_cap_and_a_cut_one_says_so(text):
    out = cellxgene._truncate(text)
    if not text:
        assert out is None
        return
    assert len(out) <= cellxgene._DESC_CAP <= SEARCH_DESC_LIMIT
    if len(text) <= cellxgene._DESC_CAP:
        assert out == text
    else:
        body = out.removesuffix("…")
        assert out.endswith("…") and text.startswith(body) and body == body.rstrip()
    # A search hit is cut again at SEARCH_DESC_LIMIT: it must not cut this further.
    rec = cellxgene._normalize({"collection_id": _A, "description": text})
    assert compact(rec).description == rec.description == out


# --- resolve ids ------------------------------------------------------------------


@_SETTINGS
@given(
    st.uuids(),
    st.sampled_from(
        [str, lambda u: str(u).upper(), lambda u: u.hex, lambda u: f"{{{u}}}", lambda u: u.urn]
    ),
    st.sampled_from(["", " ", "\t"]),
)
def test_every_spelling_of_a_uuid_resolves_that_uuid(u, spell, pad):
    seen: list[str] = []
    rec = _resolve({"collection_id": str(u)}, f"cellxgene:{pad}{spell(u)}{pad}", seen)
    assert seen == [f"/curation/v1/collections/{u}"] and rec.id == f"cellxgene:{u}"


@_SETTINGS
@given(
    st.text(alphabet=st.sampled_from("0123456789abcdefABCDEF-+_ {}/?.:٠١"), max_size=40)
    | st.text(max_size=40)
)
@example("+f893e86-8e9f-41f1-a474-ef05359b1fb7")
@example("../collections")
def test_an_id_is_refused_offline_or_names_the_uuid_it_fetches(raw):
    """Never another collection than the id's own digits spell, and never a path that
    is not the canonical one."""
    seen: list[str] = []
    try:
        _resolve({"collection_id": _A}, f"cellxgene:{raw}", seen)
    except NotFoundError as err:
        assert "malformed CELLxGENE id" in str(err) and seen == []
        return
    (path,) = seen
    assert _CANONICAL.fullmatch(path)
    digits = path.rsplit("/", 1)[1].replace("-", "")
    assert digits in raw.lower().replace("-", "")
    assert uuid.UUID(raw.strip()) == uuid.UUID(digits)


# --- the file manifest ------------------------------------------------------------

_asset = st.fixed_dictionaries(
    {"url": st.one_of(st.none(), st.just(""), st.just("u")), "filetype": st.just("H5AD")}
)


@_SETTINGS
@given(
    st.lists(
        st.tuples(st.integers(0, 120), st.lists(_asset, max_size=3)),
        max_size=4,
    )
)
def test_the_manifest_is_the_first_capped_files_and_names_the_rest(shape):
    datasets, expected = [], []
    for n, (bulk, extra) in enumerate(shape):
        assets = [{"url": f"https://d/{n}/{i}", "filetype": "H5AD"} for i in range(bulk)]
        assets += [{**a, "url": a["url"] and f"https://d/{n}/x{i}"} for i, a in enumerate(extra)]
        datasets.append({"dataset_id": f"ds{n}", "assets": assets})
        expected += [a["url"] for a in assets if a["url"]]
    rec = _resolve({"collection_id": _A, "datasets": datasets}, f"cellxgene:{_A}")
    cap = cellxgene.MANIFEST_CAP
    assert [f.url for f in rec.files] == expected[:cap]
    assert all(f.source == "cellxgene" and f.checksum is None for f in rec.files)
    if len(expected) > cap:
        assert rec.truncated == {
            "files": f"first {cap} of {len(expected)} files; the collection's CELLxGENE "
            "page lists all"
        }
    else:
        assert rec.truncated == {}


# --- search -----------------------------------------------------------------------

_collection_words = st.tuples(_words, _words, _words)  # name, tissue labels, organism


def _collections(shapes: list) -> list[dict]:
    out = []
    for i, (name, tissue, organism) in enumerate(shapes):
        out.append(
            {
                "collection_id": f"{i:08d}-0000-4000-8000-000000000000",
                "name": " ".join(name),
                "datasets": [
                    {
                        "tissue": [{"label": w} for w in tissue],
                        "organism": [{"label": w} for w in organism],
                    }
                ],
            }
        )
    return out


def _held(shape: tuple, terms: list[str]) -> int:
    text = " ".join(w for part in shape for w in part)
    return sum(t in text for t in terms)


@_SETTINGS
@given(
    st.lists(_collection_words, max_size=8),
    _words,
    st.integers(1, 60),
    st.integers(0, 10),
)
def test_search_returns_a_window_of_the_collections_holding_every_word(
    shapes, query_words, size, offset
):
    cols = _collections(shapes)
    terms = list(dict.fromkeys(query_words))
    query = " ".join(query_words)
    every = [
        c["collection_id"]
        for c, s in zip(cols, shapes, strict=True)
        if _held(s, terms) == len(terms)
    ]
    total, recs = _search(cols, query, size=size, offset=offset)
    assert total == len(every)
    window = every[offset : offset + min(size, cellxgene.MAX_SIZE)]
    assert [r.id for r in recs] == [f"cellxgene:{i}" for i in window]
    # Case does not change what is found.
    assert _search(cols, query.upper(), size=size, offset=offset) == (total, recs)


@_SETTINGS
@given(st.lists(_collection_words, max_size=8), _words)
def test_some_words_is_the_rest_of_the_holders_holding_more_first(shapes, query_words):
    cols = _collections(shapes)
    terms = list(dict.fromkeys(query_words))
    held = {c["collection_id"]: _held(s, terms) for c, s in zip(cols, shapes, strict=True)}
    _, recs = _search(cols, " ".join(query_words), size=50, some_words=True)
    ids = [r.id.removeprefix("cellxgene:") for r in recs]
    assert sorted(ids) == sorted(i for i, n in held.items() if 0 < n < len(terms))
    counts = [held[i] for i in ids]
    assert counts == sorted(counts, reverse=True)


@_SETTINGS
@given(st.lists(st.tuples(_words, _words, _words, _words), max_size=4))
def test_labels_are_unique_in_first_seen_order(datasets):
    col = {
        "collection_id": _A,
        "datasets": [
            {
                "organism": [{"label": w} for w in org],
                "tissue": [{"label": w} for w in tis] + ["not a term"],
                "disease": [{"label": w} for w in dis],
                "assay": [{"label": w} for w in assay],
            }
            for org, tis, dis, assay in datasets
        ],
    }
    rec = cellxgene._normalize(col)
    organisms = [w for org, *_ in datasets for w in org]
    subjects = [
        w for field in (1, 2, 3) for ds in datasets for w in ds[field]
    ]  # tissue, then disease, then assay, across datasets
    assert rec.organism == list(dict.fromkeys(organisms))
    assert rec.subjects == list(dict.fromkeys(subjects))


# --- table rows for the remaining branches ----------------------------------------


def test_an_author_with_no_name_part_is_skipped():
    pm = {"authors": [{"name": None, "family": "", "given": None}, {"given": "Ada"}]}
    assert [c.name for c in cellxgene._creators(pm)] == ["Ada"]
    assert cellxgene._creators({"authors": [{}]}) == []


def test_a_label_in_two_fields_is_one_subject():
    ds = {"tissue": [{"label": "normal"}], "disease": [{"label": "normal"}, {"label": "x"}]}
    assert cellxgene._subjects({"datasets": [ds]}) == ["normal", "x"]


@pytest.mark.parametrize("cid", [5, ["a"], {"id": _A}], ids=["number", "list", "object"])
def test_a_resolved_body_whose_id_is_not_text_is_an_outage(cid):
    """``_check_collection`` sees a truthy id; ``_is_collection`` refuses one that is not
    text, so it is retried and reported, not read as ``cellxgene:5``. Positive control:
    the same body with its text id resolves."""
    assert _resolve({"collection_id": _A}, f"cellxgene:{_A}").id == f"cellxgene:{_A}"
    with pytest.raises(UpstreamUnavailableError, match="no CELLxGENE collection in"):
        _resolve({"collection_id": cid}, f"cellxgene:{_A}")
