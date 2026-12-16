"""Property-based tests of ``literature``'s invariants (Hypothesis).

The backends are faked in-process (no network): each fake records what it was asked
and answers a generated page, or raises a generated error. The oracles are written out
here, not borrowed from the module: the round-robin order is rebuilt by hand rather than
through ``_merge.interleave``, and the routing rule is "the text before the first colon
names a backend".

Deterministic (``derandomize=True``, no example database) and bounded, as
``test_fuzz_properties`` is, so it runs in the ordinary suite.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest import mock

import httpx
import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import literature
from data_aggregator_mcp.errors import NotFoundError, UpstreamUnavailableError, ValidationError
from data_aggregator_mcp.models import SEARCH_DESC_LIMIT, DataResource

_SETTINGS = settings(
    max_examples=120,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
_NAMES = literature.SUBSOURCES
_ERRORS = (
    RuntimeError("down"),
    ValidationError("past the window"),
    UpstreamUnavailableError("5xx"),
    httpx.ConnectError("refused"),
    NotFoundError("gone"),
)


def _page(name: str, n: int) -> list[DataResource]:
    """``n`` records of backend ``name``, each with what ``compact`` cuts."""
    return [
        DataResource(
            id=f"{name}:{i}",
            source=name,
            kind="publication",
            title=f"{name} {i}",
            description="d" * (SEARCH_DESC_LIMIT + 1 + i),
            files=[{"name": f"{i}.pdf"}],
        )
        for i in range(n)
    ]


# What one backend answers: (total, number of records), or an error it raises.
_ANSWER = st.one_of(
    st.tuples(st.integers(0, 10**9), st.integers(0, 60)),
    st.sampled_from(_ERRORS),
)


@contextmanager
def _backends(answers: dict[str, Any]) -> Iterator[list[tuple[str, str, int, int]]]:
    """Fake every backend's ``search`` with its answer; yield the calls they received."""
    calls: list[tuple[str, str, int, int]] = []

    def fake(name: str):
        async def search(client, query, *, size, offset):
            calls.append((name, query, size, offset))
            answer = answers[name]
            if isinstance(answer, BaseException):
                raise answer
            total, n = answer
            return total, _page(name, n)

        return search

    with (
        mock.patch.object(literature.pubmed, "search", fake("pubmed")),
        mock.patch.object(literature.openaire, "search", fake("openaire")),
    ):
        yield calls


def _run(coro_fn) -> Any:
    async def go() -> Any:
        async with httpx.AsyncClient() as client:
            return await coro_fn(client)

    return asyncio.run(go())


def _round_robin(pages: list[list[str]]) -> list[str]:
    """Rank 0 of every page in page order, then rank 1, ...: the merge, by hand."""
    out: list[str] = []
    for rank in range(max((len(p) for p in pages), default=0)):
        out.extend(p[rank] for p in pages if rank < len(p))
    return out


@_SETTINGS
@given(
    answers=st.fixed_dictionaries({n: _ANSWER for n in _NAMES}),
    size=st.integers(0, 80),
    offset=st.integers(0, 20_000),
    query=st.text(max_size=12),
)
@example(answers={"pubmed": (5, 2), "openaire": (7, 9)}, size=10, offset=0, query="q")
@example(answers={"pubmed": (1, 60), "openaire": (1, 60)}, size=80, offset=0, query="q")
@example(answers={"pubmed": _ERRORS[0], "openaire": _ERRORS[1]}, size=10, offset=0, query="q")
def test_search_is_a_fair_capped_merge_of_the_backends_that_answered(
    answers: dict[str, Any], size: int, offset: int, query: str
) -> None:
    """Every backend is asked once for the same query, the capped size and the same
    offset; the page is the round-robin of the answering backends' records cut to the
    cap, compacted, with their totals summed. Only when every backend fails does it
    raise, and the error names each failure in backend order."""
    capped = min(size, literature.MAX_SIZE)
    answered = [n for n in _NAMES if not isinstance(answers[n], BaseException)]
    with _backends(answers) as calls:
        try:
            total, recs = _run(lambda c: literature.search(c, query, size=size, offset=offset))
        except UpstreamUnavailableError as err:
            assert not answered
            assert str(err) == (
                "[UpstreamUnavailableError] literature search: every backend failed ("
                + "; ".join(f"{n}: {type(answers[n]).__name__}: {answers[n]}" for n in _NAMES)
                + ")"
            )
            raised = True
        else:
            raised = False
    assert sorted(calls) == sorted((n, query, capped, offset) for n in _NAMES)
    if raised:
        return
    assert answered
    assert total == sum(answers[n][0] for n in answered)
    pages = [[f"{n}:{i}" for i in range(answers[n][1])] for n in answered]
    assert [r.id for r in recs] == _round_robin(pages)[:capped]
    assert len(recs) <= capped
    assert all(r.files == [] and len(r.description or "") == SEARCH_DESC_LIMIT for r in recs)


@_SETTINGS
@given(
    subsource=st.sampled_from(_NAMES) | st.text(max_size=12),
    size=st.integers(-60, 80),
    offset=st.integers(-60, 20_000),
    n=st.integers(0, 60),
)
@example(subsource="pubmed", size=0, offset=0, n=0)  # the valid edges
@example(subsource="openaire", size=-1, offset=0, n=1)
@example(subsource="openaire", size=1, offset=-1, n=1)
@example(subsource="", size=10, offset=0, n=1)
@example(subsource="literature/pubmed", size=10, offset=0, n=1)
def test_a_subsource_page_is_that_backends_page_or_a_refusal_that_sends_nothing(
    subsource: str, size: int, offset: int, n: int
) -> None:
    """A listed sub-source with a size and offset of at least 0 is passed to its own
    backend alone, capped at ``MAX_SIZE``, and its records come back compacted in its
    order. Anything else is a ``ValidationError`` and no backend is asked."""
    answers = {name: (n, n) for name in _NAMES}
    valid = subsource in _NAMES and size >= 0 and offset >= 0
    with _backends(answers) as calls:
        if not valid:
            with pytest.raises(ValidationError):
                _run(
                    lambda c: literature.search_subsource(
                        c, subsource, "q", size=size, offset=offset
                    )
                )
            assert calls == []
            return
        total, recs = _run(
            lambda c: literature.search_subsource(c, subsource, "q", size=size, offset=offset)
        )
    assert calls == [(subsource, "q", min(size, literature.MAX_SIZE), offset)]
    assert total == n
    assert [r.id for r in recs] == [f"{subsource}:{i}" for i in range(n)]
    assert all(r.files == [] and len(r.description or "") == SEARCH_DESC_LIMIT for r in recs)


@_SETTINGS
@given(size=st.integers(-100, 80), offset=st.integers(-100, 100))
@example(size=0, offset=0)
@example(size=-1, offset=0)
@example(size=0, offset=-1)
def test_search_refuses_a_negative_size_or_offset_before_asking_any_backend(
    size: int, offset: int
) -> None:
    answers = {name: (1, 1) for name in _NAMES}
    with _backends(answers) as calls:
        if size < 0 or offset < 0:
            bad = ("size", size) if size < 0 else ("offset", offset)
            with pytest.raises(
                ValidationError,
                match=rf"^\[ValidationError\] literature: {bad[0]} must not be negative, "
                rf"got {bad[1]}$",
            ):
                _run(lambda c: literature.search(c, "q", size=size, offset=offset))
            assert calls == []
        else:
            total, recs = _run(lambda c: literature.search(c, "q", size=size, offset=offset))
            assert total == len(_NAMES)
            assert len(recs) == min(size, len(_NAMES))
            assert len(calls) == len(_NAMES)


_ID = st.one_of(
    st.text(max_size=20),
    st.builds(lambda p, rest: f"{p}:{rest}", st.sampled_from(_NAMES), st.text(max_size=20)),
    st.builds(lambda p, rest: f"{p}{rest}", st.sampled_from(_NAMES), st.text(max_size=8)),
)


@_SETTINGS
@given(resource_id=_ID)
@example(resource_id="pubmed:34320281")
@example(resource_id="openaire:doi_dedup___::abc")
@example(resource_id="pubmed")  # no colon: the prefix is the whole id
@example(resource_id="PubMed:1")
@example(resource_id=" pubmed:1")
@example(resource_id=":pubmed")
def test_resolve_hands_the_whole_id_to_the_backend_before_its_first_colon(
    resource_id: str,
) -> None:
    """The text before the first colon picks the backend, which gets the id unchanged
    and whose record is returned as is; any other id is ``NotFoundError`` naming it,
    and no backend is asked."""
    seen: list[tuple[str, str]] = []
    record = DataResource(id="x:1", source="x", kind="publication", title="t")

    def fake(name: str):
        async def resolve(client, rid):
            seen.append((name, rid))
            return record

        return resolve

    with (
        mock.patch.object(literature.pubmed, "resolve", fake("pubmed")),
        mock.patch.object(literature.openaire, "resolve", fake("openaire")),
    ):
        prefix = resource_id.split(":", 1)[0]
        if prefix in _NAMES:
            assert _run(lambda c: literature.resolve(c, resource_id)) is record
            assert seen == [(prefix, resource_id)]
        else:
            with pytest.raises(NotFoundError) as caught:
                _run(lambda c: literature.resolve(c, resource_id))
            assert str(caught.value) == (
                f"[NotFoundError] unroutable literature id {resource_id!r}"
            )
            assert seen == []
