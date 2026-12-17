"""Property-based tests of the Hugging Face adapter's invariants (Hypothesis).

The oracle is what the adapter promises a caller: every record ``_is_dataset`` accepts
normalizes, and the record names the dataset it came from, lists each nameable file at a
URL that requests exactly that file, reads a count only from a number, a year only from an
ISO year and a licence only from a non-empty value; an id ``resolve`` accepts is safe in a
URL path; ``search`` returns one compact hit per dataset, in the Hub's order.

Deterministic and bounded like ``test_fuzz_properties.py``; no network (MockTransport).
"""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any
from urllib.parse import quote, unquote

import httpx
import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import hf_datasets_server, huggingface
from data_aggregator_mcp.errors import NotFoundError
from data_aggregator_mcp.models import local_id

_FAST = settings(
    max_examples=150,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)

_ids = st.from_regex(huggingface._DATASET_ID_RE, fullmatch=True).filter(lambda s: ".." not in s)
# File names: any text, plus the characters a URL treats specially and a lone surrogate,
# which JSON can escape ("\ud800") but no UTF-8 URL can carry.
_name_chars = st.one_of(
    st.characters(), st.sampled_from(["\ud800", "#", "?", "%", " ", "/", ".", "&"])
)
_names = st.one_of(
    st.just(".gitattributes"), st.just(""), st.text(alphabet=_name_chars, max_size=12)
)
_counts = st.one_of(st.none(), st.booleans(), st.integers(min_value=-(2**70), max_value=2**70))
_tags = st.lists(
    st.one_of(
        st.text(max_size=8),
        st.builds(lambda v: f"license:{v}", st.text(max_size=6)),
    ),
    max_size=6,
)
_card_licence = st.one_of(
    st.none(),
    st.text(max_size=6),
    st.lists(st.one_of(st.none(), st.text(max_size=6), st.integers()), max_size=3),
    st.integers(),
)
_created = st.one_of(
    st.none(),
    st.text(max_size=12),
    st.builds(lambda y, rest: f"{y:04d}{rest}", st.integers(0, 9999), st.text(max_size=6)),
)


@st.composite
def _datasets(draw: st.DrawFn, ds_id: str | None = None) -> dict[str, Any]:
    d: dict[str, Any] = {"id": ds_id if ds_id is not None else draw(_ids)}
    optional = {
        "author": st.one_of(st.none(), st.text(max_size=8)),
        "createdAt": _created,
        "lastModified": st.one_of(st.none(), st.text(max_size=8)),
        "cardData": st.one_of(st.none(), st.builds(lambda lic: {"license": lic}, _card_licence)),
        "downloads": _counts,
        "likes": _counts,
        "tags": st.one_of(st.none(), _tags),
        "siblings": st.one_of(
            st.none(), st.lists(st.builds(lambda n: {"rfilename": n}, _names), max_size=6)
        ),
        "gated": st.one_of(st.booleans(), st.sampled_from(["auto", "manual"])),
    }
    for key, strategy in optional.items():
        if draw(st.booleans()):
            d[key] = draw(strategy)
    return d


def _first_licence(tags: list[str], card: dict | None) -> str | None:
    """The reference reading: the first non-empty ``license:`` tag, else the card's
    licence or its first non-empty listed licence."""
    for t in tags:
        if t.startswith("license:") and t[len("license:") :]:
            return t[len("license:") :]
    lic = (card or {}).get("license")
    for x in lic if isinstance(lic, list) else [lic]:
        if isinstance(x, str) and x:
            return x
    return None


@_FAST
@given(_datasets())
@example({"id": "a/b", "createdAt": "²⁰²²-01-01", "downloads": True})
@example({"id": "a/b", "siblings": [{"rfilename": "x\ud800"}, {"rfilename": "ok"}]})
@example({"id": "a/b", "tags": ["license:", "license:mit"], "cardData": {"license": "x"}})
def test_every_accepted_record_normalizes_to_the_dataset_it_names(d: dict[str, Any]) -> None:
    assert huggingface._is_dataset(d)
    rec = huggingface._normalize(d)

    assert rec.id == f"hf:{d['id']}" and rec.title == d["id"]
    assert local_id(rec.id, "hf") == d["id"]
    assert rec.source == "huggingface" and rec.kind == "dataset"

    tags = d.get("tags") or []
    assert rec.subjects == [t for t in tags if ":" not in t]
    assert rec.license == _first_licence(tags, d.get("cardData"))
    assert rec.license != ""
    assert rec.access == ("restricted" if d.get("gated") else "open")

    created = d.get("createdAt") or ""
    iso = re.match(r"[0-9]{4}", created)
    assert rec.year == (int(iso.group()) if iso else None)

    def real(v: object) -> int | None:
        return v if type(v) is int else None

    dls, likes = real(d.get("downloads")), real(d.get("likes"))
    if dls is None and likes is None:
        assert rec.metrics is None
    else:
        assert rec.metrics is not None
        assert (rec.metrics.downloads, rec.metrics.likes) == (dls, likes)


def _utf8(name: str) -> bool:
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


@_FAST
@given(_datasets())
@example({"id": "a/b", "siblings": [{"rfilename": "ok #1?.csv"}, {"rfilename": "x\ud800"}]})
@example({"id": "a", "siblings": [{"rfilename": ".gitattributes"}, {"rfilename": ""}]})
def test_files_partition_the_listing_and_each_url_requests_exactly_its_file(
    d: dict[str, Any],
) -> None:
    rec = huggingface._normalize(d)
    listed = [
        s["rfilename"]
        for s in d.get("siblings") or []
        if s["rfilename"] and s["rfilename"] != ".gitattributes"
    ]
    nameable = [n for n in listed if _utf8(n)]
    unnamed = [n for n in listed if n not in nameable]

    assert [f.name for f in rec.files] == nameable  # every nameable file, in order
    if unnamed:
        assert rec.truncated["files"].startswith(f"{len(unnamed)} file(s) left out")
        assert rec.truncated["files"].isascii()
    else:
        assert "files" not in rec.truncated
    prefix = f"/datasets/{d['id']}/resolve/main/"
    for f in rec.files:
        assert f.url is not None
        url = httpx.URL(f.url)
        assert (url.scheme, url.host, url.query, url.fragment) == (
            "https",
            "huggingface.co",
            b"",
            "",
        )
        assert url.raw_path.decode("ascii") == prefix + quote(f.name)
        assert unquote(url.raw_path.decode("ascii")[len(prefix) :]) == f.name


@_FAST
@given(st.text(max_size=40))
@example("a/b/c")
@example("a/../b")
@example("ａ/b")  # fullwidth: \w without re.ASCII would take it
@example("a\n")
@example("-a/b")
@example("a/")
def test_an_accepted_id_is_ascii_and_safe_in_a_url_path(text: str) -> None:
    if not huggingface._is_dataset_id(text):
        return
    assert text.isascii()
    assert quote(text, safe="/") == text  # nothing to escape: it is the path as sent
    parts = text.split("/")
    assert 1 <= len(parts) <= 2 and all(p and p[0].isalnum() for p in parts)
    assert ".." not in text


@_FAST
@given(_ids)
def test_every_well_formed_id_is_accepted(ds_id: str) -> None:
    assert huggingface._is_dataset_id(ds_id)


_WRONG = {
    "author": 1,
    "createdAt": 2022,
    "lastModified": [],
    "cardData": "mit",
    "downloads": "12",
    "likes": 1.5,
    "tags": "biology",
    "siblings": {"rfilename": "x"},
}


@_FAST
@given(_datasets(), st.sampled_from(sorted(_WRONG)))
def test_a_field_of_the_wrong_type_is_a_malformed_record(d: dict[str, Any], key: str) -> None:
    assert huggingface._is_dataset(d)  # positive control: the record as generated
    assert not huggingface._is_dataset({**d, key: _WRONG[key]})


@pytest.mark.parametrize(
    "bad",
    [
        {"id": "a/b", "tags": ["ok", 3]},
        {"id": "a/b", "siblings": [{"rfilename": "x"}, "y"]},
        {"id": "a/b", "siblings": [{"name": "x"}]},
        {"id": "a/../b"},
        {"id": None},
        ["a/b"],
    ],
)
def test_a_malformed_item_inside_a_list_field_is_a_malformed_record(bad: object) -> None:
    assert not huggingface._is_dataset(bad)
    assert huggingface._is_dataset({"id": "a/b", "tags": ["ok"], "siblings": [{"rfilename": "x"}]})


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


@settings(_FAST, max_examples=40)
@given(st.lists(_datasets(), max_size=4), st.integers(min_value=1, max_value=200))
@example([{"id": "a/b", "siblings": [{"rfilename": "x\ud800"}]}, {"id": "c"}], 10)
@example([{"id": "a/b", "createdAt": "²⁰²²", "likes": True}], 51)
def test_search_returns_one_compact_hit_per_dataset_in_the_hubs_order(
    page: list[dict[str, Any]], size: int
) -> None:
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        # json.dumps escapes a lone surrogate as the Hub's JSON would; httpx's json= cannot.
        return httpx.Response(200, content=json.dumps(page).encode("ascii"))

    async def go() -> tuple[int, list[Any]]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await huggingface.search(c, "q", size=size)

    total, hits = _run(go())
    assert total == len(page)
    assert [h.id for h in hits] == [f"hf:{d['id']}" for d in page]
    assert all(h.files == [] for h in hits)  # compact: resolve carries the files
    (req,) = sent
    assert req.url.params["limit"] == str(min(size, huggingface.MAX_SIZE))
    assert req.url.params["full"] == "true"


@_FAST
@given(st.integers().filter(bool))
def test_search_past_page_one_sends_nothing_and_returns_nothing(offset: int) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"page 1 only, but {request.url} was sent")

    async def go() -> tuple[int, list[Any]]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await huggingface.search(c, "q", offset=offset)

    assert _run(go()) == (0, [])


@_FAST
@given(st.text(max_size=30))
def test_resolve_sends_only_an_accepted_id_and_reads_it_back(
    text: str,
) -> None:
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.raw_path.decode("ascii"))
        return httpx.Response(200, json={"id": text, "siblings": [{"rfilename": "a.csv"}]})

    async def no_parquet(client: object, ds_id: str) -> list[Any]:
        return []

    async def go() -> Any:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await huggingface.resolve(c, f"hf:{text}")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(hf_datasets_server, "parquet_files", no_parquet)
        if huggingface._is_dataset_id(text):
            rec = _run(go())
            assert sent == [f"/api/datasets/{text}?full=true"]
            assert rec.id == f"hf:{text}" and [f.name for f in rec.files] == ["a.csv"]
        else:
            with pytest.raises(NotFoundError, match="malformed HuggingFace id"):
                _run(go())
            assert sent == []  # refused before any request
