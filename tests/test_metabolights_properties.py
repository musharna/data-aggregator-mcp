"""Properties of the MetaboLights file lister over generated listings, hash lists and ids.

The invariants, each from the module's docstrings:

* a page mod_autoindex writes for any set of names lists exactly those files, in order,
  each under the name it has and at the URL of exactly its bytes (UTF-8 or not);
* no href, however written, yields a URL outside the study's directory: it is read as
  one name in it, or the listing is refused as upstream trouble;
* a file's checksum is ``sha256:`` and the 64-hex digest published for its name, or None;
* an id that is not ``MTBLS<digits>`` is refused before any request.

Deterministic (``derandomize=True``, no example database) and bounded, so it is part of
the ordinary suite. No network: every request is answered by ``httpx.MockTransport``.
"""

from __future__ import annotations

import asyncio
import re
from urllib.parse import quote, unquote, unquote_to_bytes

import httpx
import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from data_aggregator_mcp import _ratelimit, metabolights
from data_aggregator_mcp.errors import NotFoundError, UpstreamUnavailableError
from tests.test_metabolights_answers import _NAMES, _PAGE, _apache_href, _with_entry

_SETTINGS = settings(
    max_examples=200,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
_DIR = "https://ftp.ebi.ac.uk/pub/databases/metabolights/studies/public/MTBLS1/"
_APACHE_SAFE = "$-_.+!*'(),:;@&=/~"

# A POSIX file name: any characters but `/` and NUL, never `.` or `..`. Surrogates are
# not characters a name can be encoded from.
_name = st.text(
    st.characters(exclude_characters="/\x00", exclude_categories=("Cs",)), min_size=1
).filter(lambda n: n not in (".", ".."))


def _run(page: str, hashes: object = None, acc: str = "MTBLS1"):
    """``files(acc)`` against a mirror answering ``page`` for the directory and ``hashes``
    as the hash list (404 when None), with the requests it sent."""
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        if request.url.path.endswith("/HASHES/metadata_sha256.json"):
            return httpx.Response(404) if hashes is None else httpx.Response(200, json=hashes)
        return httpx.Response(200, text=page)

    async def go():
        # Each example is a fresh event loop and a fresh mirror: start it with a fresh
        # rate-limit bucket, or 2,000 requests are paced at the real 10/s.
        _ratelimit.reset()
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await metabolights.files(c, acc)

    return asyncio.run(go()), sent


@_SETTINGS
@given(names=st.lists(_name, max_size=6, unique=True), dirs=st.lists(_name, max_size=2))
@example(names=["x:y.txt", "a&b.txt", "100%.txt", "s_é.txt", "a b"], dirs=["FILES"])
def test_a_listing_of_any_names_is_read_back_as_those_files(names, dirs):
    hrefs = [_apache_href(n) for n in names] + [_apache_href(d) + "/" for d in dirs]
    got, _sent = _run(_with_entry(*hrefs))
    extra = got[len(_NAMES) - 1 : len(got) - 1]  # the rows go in before the last file
    assert [f.name for f in extra] == names
    assert [f.url for f in extra] == [_DIR + quote(n) for n in names]
    for f in extra:
        url = httpx.URL(f.url)
        assert (url.scheme, url.host, url.query, url.fragment) == (
            "https",
            "ftp.ebi.ac.uk",
            b"",
            "",
        )
        assert url.path == "/pub/databases/metabolights/studies/public/MTBLS1/" + f.name
    # The verbatim page's own files are around them, unchanged.
    assert [f.name for f in got[: len(_NAMES) - 1]] + [got[-1].name] == _NAMES


@_SETTINGS
@given(
    raw=st.binary(min_size=1, max_size=12).filter(
        lambda b: b"/" not in b and b"\0" not in b and b not in (b".", b"..")
    )
)
@example(raw=b"s_\xe9.txt")
@example(raw=b"\xff\xfe")
def test_a_name_of_any_bytes_is_asked_for_by_those_bytes(raw):
    """mod_autoindex escapes the name's bytes; the URL asks for exactly them, decodable
    as UTF-8 or not, and the name is them decoded (U+FFFD for what is not UTF-8)."""
    href = quote(raw, safe=_APACHE_SAFE).replace("&", "&amp;")
    if b":" in raw:
        href = "./" + href
    got, _sent = _run(_with_entry(href))
    (entry,) = got[len(_NAMES) - 1 : len(got) - 1]
    segment = entry.url.removeprefix(_DIR)
    assert entry.url.startswith(_DIR) and "/" not in segment
    assert unquote_to_bytes(segment) == raw
    assert entry.name == raw.decode("utf-8", errors="replace")


# Characters that steer path resolution, escaping or the URL's parts, plus a letter.
_href = st.text(st.sampled_from("./%2eEfF?#&;:amp x\\"), min_size=1, max_size=12)


@_SETTINGS
@given(href=_href)
@example(href="%2e%2e")
@example(href="./%2E")
@example(href="&#46;&#46;")
@example(href="a%2f..")
def test_no_href_reaches_outside_the_study_directory(href):
    try:
        got, _sent = _run(_with_entry(href))
    except UpstreamUnavailableError as exc:
        assert "is not a name in it" in str(exc)
        return
    for f in got:
        url = httpx.URL(f.url)
        assert (url.scheme, url.host, url.query, url.fragment) == (
            "https",
            "ftp.ebi.ac.uk",
            b"",
            "",
        )
        study, _, leaf = url.raw_path.decode().rpartition("/")
        assert study == "/pub/databases/metabolights/studies/public/MTBLS1"
        assert unquote(leaf) not in ("", ".", "..")


_hex64 = st.text("0123456789abcdefABCDEF", min_size=64, max_size=64)
_slot = st.none() | st.booleans() | st.integers() | st.text(max_size=70) | _hex64


@_SETTINGS
@given(hashes=st.dictionaries(st.sampled_from([*_NAMES, "FILES/raw.zip"]), _slot))
def test_a_checksum_is_the_published_digest_or_none(hashes):
    got, _sent = _run(_PAGE, hashes)
    assert [f.name for f in got] == _NAMES
    for f in got:
        value = hashes.get(f.name)
        if isinstance(value, str) and re.fullmatch(r"[0-9A-Fa-f]{64}", value):
            assert f.checksum == f"sha256:{value}"
        else:
            assert f.checksum is None


@_SETTINGS
@given(acc=st.text(max_size=12) | st.from_regex(r"MTBLS[0-9]{1,6}", fullmatch=True))
@example(acc="MTBLS١")  # an Arabic-Indic digit: a digit, not an ASCII one
@example(acc="MTBLS1\n")
def test_only_a_study_accession_is_asked_for(acc):
    is_study = re.fullmatch(r"MTBLS[0-9]+", acc, flags=re.ASCII) is not None
    page = _PAGE.replace("public/MTBLS1<", f"public/{acc}<") if is_study else _PAGE
    try:
        _got, sent = _run(page, acc=acc)
    except NotFoundError as exc:
        assert not is_study
        assert str(exc) == f"[NotFoundError] not a MetaboLights study accession: {acc!r}"
        return
    assert is_study
    assert str(sent[0].url) == _DIR.replace("MTBLS1", acc)


def test_a_study_index_answer_with_no_files_lists_none():
    """Positive control on the refusal paths above: an index with only subdirectories is
    a study with no top-level files, not upstream trouble."""
    title = "<title>Index of /pub/databases/metabolights/studies/public/MTBLS1</title>"
    got, sent = _run(title + '<a href="FILES/">FILES/</a>')
    assert got == []
    assert [r.url.path for r in sent][-1].endswith("/HASHES/metadata_sha256.json")


@pytest.mark.parametrize("value", ["a" * 64 + "x", "x" + "a" * 64, "a" * 65, "a" * 63])
def test_the_digest_form_is_checked_whole(value):
    """The cases a generated slot seldom hits that split `.fullmatch` from `.match` (a
    digest with more after it) and `.search` (more before it): no checksum from them."""
    got, _sent = _run(_PAGE, {_NAMES[0]: value, _NAMES[1]: "a" * 64})
    # Positive control: the well-formed digest beside it is kept.
    assert [f.checksum for f in got[:2]] == [None, "sha256:" + "a" * 64]
