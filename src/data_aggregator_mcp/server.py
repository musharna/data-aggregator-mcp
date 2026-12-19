"""MCP server — exposes search/resolve/fetch/list_sources over stdio or HTTP.

Transport is chosen at the CLI: bare invocation serves stdio (unchanged),
``--transport http`` serves streamable HTTP via ``http_transport``. Both share
this module's ``server`` object and every handler below; only the stream pair
differs. See ``http_transport`` for the HTTP security posture and for how
``fetch`` semantics change when the server is not a local child of the client.

search/resolve fan out through the multi-source router (Zenodo + DataCite +
NCBI omics + literature: PubMed/OpenAIRE). fetch streams files for Zenodo,
SRA (ENA FASTQ, md5-verified), GEO supplementary records, and DataCite-discovered
Figshare/Dataverse/OSF deposits (md5-verified), and open-access literature full text
(EuropePMC XML / Unpaywall PDF, unverified); a DataCite Dryad id is manifest-only
(resolve lists files, fetch fails loud), and other DataCite repos plus paywalled/non-OA
literature ids fail loud.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import functools
import json
import logging
import re
import sys
from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from typing import Any

import httpx
import jsonschema
from mcp import MCPError, types
from mcp.server import Server, ServerRequestContext
from mcp.server.stdio import stdio_server
from mcp_types.jsonrpc import INTERNAL_ERROR, INVALID_PARAMS
from pydantic_core import to_jsonable_python

from data_aggregator_mcp import (
    __version__,
    citation,
    egress,
    elicitation,
    fetch_gate,
    operate,
    router,
    run_crate,
    sources,
    tool_specs,
    zenodo,
)
from data_aggregator_mcp import croissant as croissant_mod
from data_aggregator_mcp import dossier as dossier_mod
from data_aggregator_mcp import embeddings as embeddings_mod
from data_aggregator_mcp import fair as fair_mod
from data_aggregator_mcp import fetch as fetch_mod
from data_aggregator_mcp import health as health_mod
from data_aggregator_mcp import license_compat as license_mod
from data_aggregator_mcp import resources as resources_mod
from data_aggregator_mcp import ro_crate as ro_crate_mod
from data_aggregator_mcp import skills as skills_mod
from data_aggregator_mcp import trust as trust_mod
from data_aggregator_mcp.errors import (
    DataAggregatorError,
    FetchNotSupportedError,
    ValidationError,
)
from data_aggregator_mcp.models import DataResource

logger = logging.getLogger(__name__)

# The fetch gate lives in fetch_gate — resolve's access_modes and operate ask it too —
# and is re-exported here under its historical names.
_FETCHABLE_SOURCES = fetch_gate.FETCHABLE_PREFIXES
_is_fetchable = fetch_gate.id_has_backend
_DATACITE_FETCHABLE = fetch_gate.DATACITE_FETCHABLE
_LITERATURE_PREFIXES = fetch_gate.LITERATURE_PREFIXES
_ensure_repo_fetchable = fetch_gate.ensure_repo_fetchable
_ensure_gbif_fetchable = fetch_gate.ensure_gbif_fetchable
_ensure_datagov_fetchable = fetch_gate.ensure_datagov_fetchable
_ensure_omicsdi_fetchable = fetch_gate.ensure_omicsdi_fetchable
_ensure_fulltext_available = fetch_gate.ensure_fulltext_available
# The time an export is made. Every renderer converts it to UTC, so the zone given here
# cannot change what they write: a module constant, which mutmut leaves alone.
_utc_now = functools.partial(datetime.now, UTC)


# The catalog advertised by list_sources. Defined once, per-source, in sources.py —
# alongside the routing/fetch data it must stay consistent with.
_SOURCES: list[dict[str, Any]] = sources.CATALOG

# Static wire specs live in tool_specs; re-exported here under their historical names.
TOOLS: list[types.Tool] = tool_specs.TOOLS

# httpx pools connections per client, so a client per dispatch re-does DNS + TLS to
# every host on every call — a cost sequential calls (paging, resolve-after-search)
# pay again and again. A serve session owns one client for its whole lifetime; see
# `_http_client`.
_SHARED_CLIENT: httpx.AsyncClient | None = None


@contextlib.asynccontextmanager
async def shared_http_client() -> AsyncGenerator[None]:
    """Install one HTTP client for the enclosing serve session (both transports).

    Not reentrant: the client is bound to the running event loop, and a nested
    session would close a client the outer one is still handing out.
    """
    global _SHARED_CLIENT
    if _SHARED_CLIENT is not None:
        raise RuntimeError("shared_http_client is already active")
    async with httpx.AsyncClient(
        follow_redirects=True,
        # Every hop is validated, redirects included: checking only the URL a caller
        # hands us is defeated by a public URL that 302s into private space.
        event_hooks={"request": [egress.enforce_on_request]},
    ) as client:
        _SHARED_CLIENT = client
        try:
            yield
        finally:
            _SHARED_CLIENT = None


@contextlib.asynccontextmanager
async def _http_client() -> AsyncGenerator[httpx.AsyncClient]:
    """The client for one dispatch: the serve session's, left open for the next call,
    or — with no session (unit tests, the search CLI) — a fresh one that closes here."""
    if _SHARED_CLIENT is not None:
        yield _SHARED_CLIENT
        return
    async with httpx.AsyncClient(
        follow_redirects=True,
        # Every hop is validated, redirects included: checking only the URL a caller
        # hands us is defeated by a public URL that 302s into private space.
        event_hooks={"request": [egress.enforce_on_request]},
    ) as client:
        yield client


# mcp 2.x handlers: each takes the per-request context and the typed request
# params and returns the typed result; nothing is auto-wrapped any more.
_TOOLS_BY_NAME: dict[str, types.Tool] = {t.name: t for t in TOOLS}


async def _list_tools(
    ctx: ServerRequestContext, params: types.PaginatedRequestParams | None
) -> types.ListToolsResult:
    return types.ListToolsResult(tools=TOOLS)


_PROMPTS: list[types.Prompt] = tool_specs.PROMPTS


async def _list_prompts(
    ctx: ServerRequestContext, params: types.PaginatedRequestParams | None
) -> types.ListPromptsResult:
    return types.ListPromptsResult(prompts=_PROMPTS)


_prompt_text = tool_specs.prompt_text


async def _get_prompt(
    ctx: ServerRequestContext, params: types.GetPromptRequestParams
) -> types.GetPromptResult:
    name = params.name
    args = params.arguments or {}
    text = _prompt_text(name, args)  # raises on an unknown name, so the lookup below finds it
    return types.GetPromptResult(
        description=next(p.description for p in _PROMPTS if p.name == name),
        messages=[types.PromptMessage(role="user", content=types.TextContent(text=text))],
    )


# Usage guidance ships as Agent Skills (MCP skills extension; Claude Code lists them as
# data-aggregator:<name>). Loaded at import so a malformed skill fails at startup.
_SKILLS = skills_mod.SkillSet(skills_mod.load_skills())


async def _list_resources(
    ctx: ServerRequestContext, params: types.PaginatedRequestParams | None
) -> types.ListResourcesResult:
    return types.ListResourcesResult(
        resources=resources_mod.static_resources() + _SKILLS.resources()
    )


async def _list_resource_templates(
    ctx: ServerRequestContext, params: types.PaginatedRequestParams | None
) -> types.ListResourceTemplatesResult:
    return types.ListResourceTemplatesResult(resource_templates=resources_mod.templates())


def _catalog_payload() -> dict[str, Any]:
    """The static list_sources payload, built once for the tool and for
    dataresource://catalog, which is described as the same payload."""
    return {"sources": _SOURCES, "semantic_rank_available": embeddings_mod.is_configured()}


async def _read_resource(
    ctx: ServerRequestContext, params: types.ReadResourceRequestParams
) -> types.ReadResourceResult:
    uri = params.uri
    if _SKILLS.owns(str(uri)):
        return _SKILLS.read(str(uri))
    if resources_mod.is_catalog(uri):
        payload = json.dumps(_catalog_payload())
    else:
        # mcp 2.x blanks any exception that is not an MCPError to "Internal server error"
        # (mcp/server/runner.py::modern_error_data), so each refusal here is raised as one,
        # as prompts/get and skill:// reads already are, to keep its text on the wire.
        rid = resources_mod.parse_record_id(uri)
        if rid is None:
            raise MCPError(INVALID_PARAMS, f"not a readable data-aggregator resource: {uri}")
        try:
            async with _http_client() as client:
                resource = await router.resolve(client, rid)
        except DataAggregatorError as exc:
            raise MCPError(INTERNAL_ERROR, str(exc)) from exc
        payload = resource.model_dump_json()
    return types.ReadResourceResult(
        contents=[
            types.TextResourceContents(uri=str(uri), text=payload, mime_type="application/json")
        ]
    )


async def _with_trust(client: httpx.AsyncClient, resource: DataResource) -> DataResource:
    """``resource`` with its trust signals, and ``errors["trust"]`` naming each Crossref
    lookup that failed: an unknown verdict alone reads as "not a Crossref work"."""
    signals, why = await trust_mod.annotate(client, resource)
    if why is None:
        return resource.model_copy(update={"trust": signals})
    errors = {**resource.errors, "trust": why}
    return resource.model_copy(update={"trust": signals, "errors": errors})


async def _dispatch(
    name: str, args: dict[str, Any], ctx: ServerRequestContext | None = None
) -> Any:
    """Run one tool. ``ctx`` is the MCP request context (session, request id, meta)
    when called from the wire; None from unit tests and the search CLI."""
    if name == "list_sources":
        catalog = _catalog_payload()
        if not args.get("check_health"):
            return catalog
        async with _http_client() as client:
            probed = {h["name"]: h for h in await health_mod.probe_sources(client)}
        return {
            **catalog,
            "sources": [{**s, "health": probed.get(s["name"])} for s in _SOURCES],
        }
    async with _http_client() as client:
        match name:
            case "search":
                ontology_args = {
                    f: args.get(f) for f in ("organism", "disease", "tissue", "chemical", "assay")
                }
                # S1.6: give a capable client the chance to fix an ontology term that
                # matches nothing BEFORE the fan-out, rather than silently dropping the
                # filter. Skipped on a cursor continuation — those params are replayed
                # from the cursor, already prompted for on page 1. No-ops (returns {})
                # for every client that can't or won't answer; never raises.
                if not args.get("cursor") and any(ontology_args.values()):
                    corrections = await elicitation.correct_unresolved(
                        client,
                        getattr(ctx, "session", None),
                        ontology_args,
                        related_request_id=getattr(ctx, "request_id", None),
                    )
                    ontology_args.update(corrections)
                result = await router.search_page(
                    client,
                    query=args.get("query"),
                    size=args.get("size", zenodo.DEFAULT_SIZE),
                    sources=args.get("sources"),
                    organism=ontology_args["organism"],
                    disease=ontology_args["disease"],
                    tissue=ontology_args["tissue"],
                    chemical=ontology_args["chemical"],
                    assay=ontology_args["assay"],
                    published_after=args.get("published_after"),
                    published_before=args.get("published_before"),
                    kind=args.get("kind"),
                    cursor=args.get("cursor"),
                    rank=args.get("rank", "relevance"),
                    collapse_mirrors=args.get("collapse_mirrors", False),
                    understand=args.get("understand", False),
                    multi_query=args.get("multi_query", False),
                )
                if args.get("provenance"):
                    result = result.model_copy(
                        update={"provenance_crate": run_crate.render(result, now=_utc_now())}
                    )
                return result.model_dump()
            case "resolve":
                resource = await router.resolve(client, args["id"])
                cite = args.get("cite")
                if cite:
                    rendered, why = await citation.render(client, resource, cite)
                    update: dict[str, Any] = {"citation": rendered}
                    if why is not None:
                        update["errors"] = {**resource.errors, "citation": why}
                    resource = resource.model_copy(update=update)
                fmt = args.get("format")
                if fmt == "croissant":
                    resource = resource.model_copy(
                        update={"croissant": croissant_mod.render(resource)}
                    )
                elif fmt == "ro-crate":
                    resource = resource.model_copy(
                        update={"ro_crate": ro_crate_mod.render(resource, created=_utc_now())}
                    )
                if args.get("trust"):
                    resource = await _with_trust(client, resource)
                if args.get("fair"):
                    resource = resource.model_copy(update={"fair": fair_mod.assess(resource)})
                if use := args.get("use"):
                    default_lic, lic_policy = sources.default_license_for(resource.source)
                    resource = resource.model_copy(
                        update={
                            "license_compat": license_mod.check(
                                resource.license,
                                use,
                                source_default=default_lic,
                                source_policy=lic_policy,
                            )
                        }
                    )
                if fmt == "provenance":
                    if resource.fair is None:
                        resource = resource.model_copy(update={"fair": fair_mod.assess(resource)})
                    if resource.trust is None:
                        resource = await _with_trust(client, resource)
                    resource = resource.model_copy(
                        update={"provenance": dossier_mod.render(resource, now=_utc_now())}
                    )
                return resource.model_dump()
            case "fetch":
                fid = args["id"].strip()
                if not fetch_gate.id_has_backend(fid):
                    raise FetchNotSupportedError(fetch_gate.no_backend_message(fid))
                resource = await router.resolve(client, fid)
                fetch_gate.ensure_fetchable(fid, resource)
                # Wire MCP progress notifications when the caller supplied a
                # progressToken (in the request meta). The notification is
                # auxiliary telemetry: a send failure is logged and swallowed so
                # it can NEVER abort or mask the actual download. This is the one
                # sanctioned fail-soft spot — the core fetch still succeeds.
                # 2.x: ctx.meta is the request's `_meta` mapping (snake_case keys).
                meta = ctx.meta if ctx is not None else None
                token = meta.get("progress_token") if meta else None
                on_progress = None
                if token is not None and ctx is not None:
                    session = ctx.session

                    async def _on_progress(done: int, total: int, name: str) -> None:
                        try:
                            await session.send_progress_notification(
                                token, progress=done, total=total
                            )
                        except Exception as exc:  # noqa: BLE001 - auxiliary telemetry
                            logger.warning("progress notification failed: %r", exc)

                    on_progress = _on_progress
                out = await fetch_mod.fetch_files(
                    client,
                    resource,
                    dest=args.get("dest"),
                    files=args.get("files"),
                    max_bytes=args.get("max_bytes", fetch_mod.DEFAULT_MAX_BYTES),
                    force=args.get("force", False),
                    extract=args.get("extract", False),
                    on_progress=on_progress,
                )
                return out.model_dump()
            case "operate":
                return await operate.run(
                    client,
                    args["id"],
                    args["op"],
                    file=args.get("file"),
                    query=args.get("query"),
                    n=args.get("n", 20),
                    columns=args.get("columns"),
                )
            case "relate":
                rel = await router.relate(client, args["ids"])
                return rel.model_dump()
            case _:
                raise ValueError(f"unknown tool: {name}")


def _error_result(text: str) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(text=text)], is_error=True)


def _jsonable(result: dict[str, Any]) -> dict[str, Any]:
    """``result`` with every value one JSON has a type for, so the text block and
    ``structuredContent`` carry the same thing.

    ``operate`` returns DuckDB's cells as Python objects (``date``, ``datetime``,
    ``Decimal``, ``UUID``, ``bytes``), and ``json.dumps`` raised on the first, failing
    the whole call over one cell. These are encoded as pydantic encodes them, which is
    how the SDK puts ``structuredContent`` on the wire: ISO 8601 dates and times, a
    ``Decimal`` as its exact digits, binary as base64. A type pydantic has no encoding
    for becomes its ``str`` rather than failing the page. Floats pass as they are.
    """
    return to_jsonable_python(result, fallback=str, bytes_mode="base64")


async def _call_tool(
    ctx: ServerRequestContext, params: types.CallToolRequestParams
) -> types.CallToolResult:
    """The tool-layer contract, kept exactly as mcp 1.x's ``@call_tool`` gave it.

    1.x validated arguments against ``inputSchema``, wrapped a dict return into
    ``structuredContent`` plus its JSON as text, validated that against
    ``outputSchema``, and turned ANY handler exception into
    ``CallToolResult(isError=True, content=[str(exc)])``. 2.x does none of that:
    an exception leaving this function becomes a JSON-RPC *error*, and on a
    modern-era connection the SDK replaces its text with a generic "Internal
    server error" (``mcp/server/runner.py::modern_error_data``). Every refusal
    this server raises (``FetchNotSupportedError``, ``ValidationError``, ...) is
    written for the model to read, so it must travel as an error *result* with
    its text intact — which is what this wrapper guarantees on both transports.
    """
    name = params.name
    arguments = params.arguments or {}
    tool = _TOOLS_BY_NAME.get(name)
    try:
        if tool is None:
            raise ValueError(f"unknown tool: {name}")
        try:
            jsonschema.validate(instance=arguments, schema=tool.input_schema)
        except jsonschema.ValidationError as e:
            return _error_result(f"Input validation error: {e.message}")
        result = await _dispatch(name, arguments, ctx)
        if not isinstance(result, dict):
            return _error_result(f"Unexpected return type from tool: {type(result).__name__}")
        payload = _jsonable(result)
        if tool.output_schema is not None:
            try:
                jsonschema.validate(instance=payload, schema=tool.output_schema)
            except jsonschema.ValidationError as e:
                return _error_result(f"Output validation error: {e.message}")
        return types.CallToolResult(
            content=[types.TextContent(text=json.dumps(payload, indent=2))],
            structured_content=payload,
        )
    except Exception as exc:  # noqa: BLE001 - the wire contract: every failure reaches the model as text
        logger.warning("tool %s failed: %s: %s", name, type(exc).__name__, exc)
        return _error_result(str(exc))


# Pass version explicitly: the SDK falls back to reporting ITS OWN version in
# initialize().serverInfo when this is None, so clients were told the server was
# "1.28.1" (the mcp SDK) rather than the package version. Affects both transports.
server: Server = Server(
    "data-aggregator-mcp",
    version=__version__,
    on_list_tools=_list_tools,
    on_call_tool=_call_tool,
    on_list_prompts=_list_prompts,
    on_get_prompt=_get_prompt,
    on_list_resources=_list_resources,
    on_list_resource_templates=_list_resource_templates,
    on_read_resource=_read_resource,
)
_SKILLS.register(server)


async def _serve() -> None:
    async with shared_http_client(), stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


_SOURCE_NAMES = frozenset(s["name"] for s in _SOURCES)


def _is_source_failure(key: str) -> bool:
    """Whether a search page's ``errors[key]`` reports a source that failed.

    ``errors`` also holds notes on a search that ran (``unbalanced``, ``sources``,
    ``total``, ``next_page``, an ontology lookup's ``taxonomy``/``mesh``, ...). A failed
    source is keyed by its stream label: the source's name, then optionally a
    ``/<stream>`` and a multi-query ``#v<n>``.
    """
    return re.split(r"[/#]", key, maxsplit=1)[0] in _SOURCE_NAMES


_MIN_SEARCH_SIZE: int = _TOOLS_BY_NAME["search"].input_schema["properties"]["size"]["minimum"]


def _search_size(value: str) -> int:
    """``--size``: an int no smaller than the ``search`` tool's own minimum.

    The CLI calls ``_dispatch`` directly, past the schema check ``_call_tool`` makes, and
    the router takes the size as given: 0 searched nothing and printed ``[]`` with exit 0,
    and a negative size was sent upstream.
    """
    try:
        size = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid int value: {value!r}") from None
    if size < _MIN_SEARCH_SIZE:
        raise argparse.ArgumentTypeError(f"must be at least {_MIN_SEARCH_SIZE}, got {size}")
    return size


def _run_search_cli(argv: list[str]) -> None:
    parser = argparse.ArgumentParser(prog="data-aggregator-mcp search")
    parser.add_argument("query")
    parser.add_argument("--json", action="store_true", help="emit JSON (the only format)")
    parser.add_argument("--size", type=_search_size, default=zenodo.DEFAULT_SIZE)
    parser.add_argument("--sources", help="comma-separated sources; default: all")
    ns = parser.parse_args(argv)
    sources = [s.strip() for s in ns.sources.split(",") if s.strip()] if ns.sources else None
    try:
        page = asyncio.run(
            _dispatch("search", {"query": ns.query, "size": ns.size, "sources": sources})
        )
    except Exception as exc:  # fail loud on stderr, non-zero exit
        print(f"data-aggregator-mcp search: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    results = page["results"]
    errors = page["errors"]
    # The router tolerates a failing source so the OTHER sources can still
    # answer, and reports it in ``errors``. Dropping that dict here turned an
    # upstream outage into ``[]`` with exit 0 - indistinguishable from "no
    # hits", and a vacuous pass for anything asserting over the list.
    for name, msg in errors.items():
        print(f"data-aggregator-mcp search: {name}: {msg}", file=sys.stderr)
    if any(_is_source_failure(key) for key in errors) and not results:
        print("data-aggregator-mcp search: every source failed", file=sys.stderr)
        raise SystemExit(1)
    json.dump(results, sys.stdout)
    sys.stdout.write("\n")


def _run_serve_cli(argv: list[str]) -> None:
    """Parse transport flags and serve. Bare invocation keeps serving stdio."""
    from data_aggregator_mcp import http_transport

    parser = argparse.ArgumentParser(prog="data-aggregator-mcp")
    parser.add_argument(
        "--transport",
        choices=("stdio", "http"),
        default="stdio",
        help="stdio (default) or streamable HTTP",
    )
    parser.add_argument(
        "--host",
        default=http_transport.DEFAULT_HOST,
        help=(
            "http only; bind address (default %(default)s = this machine only). "
            "A non-loopback value requires --allow-host."
        ),
    )
    parser.add_argument("--port", type=int, default=http_transport.DEFAULT_PORT, help="http only")
    parser.add_argument(
        "--allow-host",
        action="append",
        metavar="HOST:PORT",
        help="http only; permitted Host header, repeatable. Required off loopback.",
    )
    parser.add_argument(
        "--allow-origin",
        action="append",
        metavar="ORIGIN",
        help="http only; permitted browser Origin header, repeatable.",
    )
    parser.add_argument(
        "--stateless",
        action="store_true",
        help="http only; fresh transport per request, no session affinity",
    )
    parser.add_argument(
        "--json-response",
        action="store_true",
        help="http only; plain JSON responses instead of SSE streams",
    )
    ns = parser.parse_args(argv)

    if ns.transport == "stdio":
        asyncio.run(_serve())
        return

    # fetch(dest=...) writes to THIS process's filesystem. Over stdio that is the
    # caller's own disk; over HTTP it may not be. Say so rather than surprise them.
    print(
        "data-aggregator-mcp: serving over HTTP — note that fetch() writes to this "
        "server's filesystem, not the client's.",
        file=sys.stderr,
    )
    try:
        http_transport.serve_http(
            host=ns.host,
            port=ns.port,
            allow_hosts=ns.allow_host,
            allow_origins=ns.allow_origin,
            stateless=ns.stateless,
            json_response=ns.json_response,
        )
    except ValidationError as exc:
        print(f"data-aggregator-mcp: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc


def main(argv: list[str] | None = None) -> None:
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == "search":
        _run_search_cli(args[1:])
        return
    _run_serve_cli(args)


if __name__ == "__main__":
    main()
