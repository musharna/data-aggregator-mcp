# Competitor benchmark

This server against the closest current tools that do part of the same job, on one
shared task set with known answers. It runs offline: every tool talks to a local fake
upstream that answers from responses this repository has already recorded, so every
tool gets the same bytes and the table can be rebuilt without a network.

## Summary

- **Correctness.** This server matched the known answer on 8 of 9 tasks. On the ninth
  (`license-text`, its licence check given raw licence text) it was right on 11 of 16
  strings, abstained on 5 and was wrong on none. Its source adapters normalise Kaggle's
  licence names and data.gov's licence URLs before that check runs, so on the 20 Kaggle
  records its own search returned (`license-kaggle-records`) it was right on all 20.
- **datahugger-ng** matched the known answer on all three tasks it has a tool for: the
  file list, the verified download and the tampered download. It was about three times
  faster than this server on each (medians around 10 ms against 30 to 40 ms). When a
  checksum did not match, it raised but left the bad file on disk under its final name;
  this server left no file.
- **Mobus** matched on the CSV preview and the Zenodo search and was faster than this
  server on every task both ran (the preview: about 30 ms and 2 requests against about
  110 ms and 3). It lost 1 of 20 Kaggle datasets by folding two different datasets with
  the same title into one, and asked for 25 it returned 19, because it reads one page.
  Its file list gives names, sizes as text to one decimal place in KB, MB or GB (exact
  only under 1 KB), and no checksums. Its licence check does not recognise Kaggle's
  licence names ("CC0: Public Domain") or Creative Commons URLs, so it abstained more
  often (5 of 20 records, 8 of 16 strings); it gave no wrong verdict. It needs Kaggle
  credentials to search Kaggle; this server does not.
- **paper-search-mcp** overlaps on one task, the Zenodo search, and found nothing there:
  its Zenodo search asks only for publications, and the record is a dataset. It answered
  in about a third of this server's time. It is built to search papers in 21 literature
  sources, which this task set does not measure.
- **Speed.** This server was the slowest tool on every task another tool also ran. It
  sends more requests on two tasks (a HEAD before the preview read; three query variants
  for one Zenodo search). Times move by a few ms between runs; the table gives each
  cell's range.

## Limits

- **We chose the tasks**, from the upstream answers this repository had recorded for its
  own tests. Those come from sources this server supports, so the set leans its way.
  What the competitors do outside it is listed under [Not measured](#not-measured).
- **It is small**: 9 tasks, each one record or one search. Runs are deterministic
  replays, so the five runs per cell differ only in time.
- **It is offline.** Times are each tool's own work plus a local proxy, not network
  latency; live behaviour (rate limits, upstreams changing) is not measured. Four of the
  six routes are built from recorded data rather than recorded as served; the results
  table says which, and what each assumes.
- **Tools are called through their libraries**, not over an MCP connection: Mobus's
  server entry does not load from its public repository (see Findings), so all four are
  called the same way.
- Each tool gets the input in its own documented form: `zenodo:21887007` for this
  server, the record URL for datahugger-ng, a source name and record id for Mobus.

## Reproduce

```bash
python3 benchmarks/competitors/bench.py        # setup (once, needs network), then run
python3 benchmarks/competitors/bench.py run    # offline, about a minute
```

Needs uv, git and Node 22.21 or later. `setup` installs everything into
`benchmarks/competitors/.work/` (ignored by git): a venv from
[`requirements.txt`](requirements.txt), Mobus built from source at the commit
`bench.py` pins, DuckDB's `httpfs` extension from PyPI, and this project's own venv with
the `operate` extra (`uv sync --frozen --inexact`, which reads uv.lock and never writes
it). `run` writes [`results.json`](results.json) and rewrites the results section
below. It exits 1 if any control fails; then the table is void, whatever it says.

How it works:

- [`routes.py`](routes.py) is the fake upstream: each route names its provenance
  (recorded, derived, or a public file) and what it assumes. A request no route claims
  gets a 599 and is logged as a miss.
- [`upstream_addon.py`](upstream_addon.py) serves those routes from a local mitmproxy;
  every tool runs with `HTTPS_PROXY` pointing at it.
- [`netguard/`](netguard) is loaded into every Python and Node process the run starts,
  the proxy included, and refuses any connection or name lookup off the loopback
  interface. The proxy is the one process placed to reach a real upstream, so it checks
  the guard from inside itself at start-up, and logs every refusal; any refusal other
  than that start-up probe fails the run.
- [`tasks.py`](tasks.py) holds the tasks, the known answers and the scorer.
- `run_dam.py`, `run_py.py` and `run_mobus.mjs` are one adapter per tool. Each calls the
  tool's public API and prints one JSON result. Only the tool call is timed: imports
  and process start are not.
- [`run_control.py`](run_control.py) is a downloader that never checks checksums. It must
  pass the clean download and be handed the changed file in the tampered one, which
  shows the tamper happened and the task can fail.

## Tools

Chosen on 2026-12-12 from searches of PyPI, GitHub and the web for tools that find
research datasets across repositories, list a dataset's files with checksums, or verify
a download. These are the four closest:

| tool | overlap with this server | called through |
| --- | --- | --- |
| data-aggregator-mcp (this checkout) | everything below | `server._dispatch`, the function the MCP server calls |
| [datahugger-ng](https://pypi.org/project/datahugger-ng/) 0.6.11 (Rust core, Python bindings) | resolves a dataset URL to its files with checksums; downloads and validates them | `resolve`, `crawl_file`, `download_with_validation` |
| [Mobus](https://github.com/mobus-ai/Mobus) at b230b33 (MCP server, TypeScript) | searches dataset and paper platforms in one call (26, by its own description); previews rows; checks licences | its tool functions: `searchDatasets`, `getDatasetDetails`, `previewDataset`, `analyzeLicense` |
| [paper-search-mcp](https://pypi.org/project/paper-search-mcp/) 0.1.4 (MCP server) | searches 21 literature sources at once with DOI dedup, Zenodo among them | `search_papers` |

## Not run

- **pysradb 2.5.1 and ffq 0.3.1**: these turn SRA and GEO accessions into FASTQ links,
  which overlaps this server's `resolve` on `sra:` and `geo:` ids. Both install and
  import (results below). Neither was run. Every task they do needs NCBI or ENA answers
  that this repository has not recorded (its ENA test payloads are made up), and the
  session that built this benchmark could not reach those hosts to record any.
- **Mobus's hosted server** (`mcp.mobus.ai`) could not be reached from the network this
  was built on. Its tool code was run from source instead.
- **ToolUniverse** is in the agent-level benchmark ([`../h2h`](../h2h/README.md)). Its
  1000+ tools mostly answer questions rather than list and fetch a dataset's files, so
  it is not among the four closest for this task set.
- **BioMCP** (`biomcp-cli` 0.9.3) covers genes, variants, trials and drugs. It has no
  dataset file listing or download, so it does a different job.
- **zenodo_get and mcp-zenodo** each cover Zenodo only, which datahugger-ng also does.

## Results

<!-- results:start -->
Run 2026-12-12, 5 runs per cell, offline (fake upstream). Versions: data-aggregator-mcp 0.76.0 (this checkout, 2ede545); datahugger-ng 0.6.11; Mobus b230b33 (source; npm deps: @modelcontextprotocol/sdk@1.32.2, @types/node@25.9.13, @types/pg@8.23.1, dotenv@17.4.2, pg@8.23.1, tsx@4.23.15, typescript@6.0.3, zod@4.6.7); paper-search-mcp 0.1.4 (with mcp 1.29.1); pysradb 2.5.1; ffq 0.3.1; mitmproxy 12.3.1; node v22.23.5; python 3.13.18; platform Linux x86_64.

Installed but not run (see Not run): pysradb 2.5.1 (imports); ffq 0.3.1 (imports).

**Tasks and their known answers**

| task | question | known answer |
| --- | --- | --- |
| `zenodo-manifest` | List the files of Zenodo record 21887007 with sizes and md5 checksums | the five files, sizes and md5s in the recorded record |
| `fetch-verified` | Download every file of record 900000001 and check it against the published md5 | md5 of tests/fixtures/sample.csv and sample.parquet (hashlib) |
| `fetch-tampered` | Same download, but the server changes one byte of sample.csv: the tool must report the mismatch | the served sample.csv does not match the record's md5, so success is wrong |
| `csv-preview` | Show the first rows of sample.csv in record 900000001 without downloading the record | tests/fixtures/sample.csv read with the csv module |
| `kaggle-search-20` | Search Kaggle for 'varroa', 20 results | the 20 datasets of the recorded first page, with their titles, URLs and licences |
| `kaggle-search-25` | Search Kaggle for 'varroa', 25 results (all there are) | the 25 datasets of the two recorded pages |
| `zenodo-dataset-search` | Search Zenodo for 'snow leopard apparent competition' and find the dataset | the one dataset record the search answer holds (DOI 10.5281/zenodo.21887007) |
| `license-kaggle-records` | May each of the 20 Kaggle datasets the search returns be used commercially? (each tool's own search record, through its own licence check) | hand key (LICENSE_RULE) applied to each dataset's recorded licenseName |
| `license-text` | May each licence text, as an upstream states it, be used commercially? (the licence check alone, given the raw text) | hand key (LICENSE_RULE); 16 distinct strings recorded in tests/fixtures |

**What the fake upstream serves** (anything else is answered 599 and logged)

| route | host | provenance | what stands behind it |
| --- | --- | --- | --- |
| `zenodo-record` | zenodo.org | recorded | record 21887007 verbatim (captured 2026-10-07); record 900000001 is that record with its ids moved and its files replaced by tests/fixtures/sample.csv and sample.parquet |
| `zenodo-latest` | zenodo.org | derived | answers with the record itself, i.e. assumes it is its concept's latest version (not recorded; only the version flags of a resolve depend on it) |
| `zenodo-files` | zenodo.org | derived | InvenioRDM /files listing built from the record's files array (same keys, sizes, md5s); file_id, version_id, created and updated are filled from the record |
| `zenodo-content` | zenodo.org | public-file | the bytes of tests/fixtures/sample.csv and sample.parquet, with HTTP Range support; in the tampered scenario one byte of sample.csv is changed |
| `zenodo-search` | zenodo.org | derived | a one-hit search envelope around recorded record 21887007; honours Zenodo's `type` filter (the record is a dataset, so type=publication returns no hits); the query text is not inspected |
| `kaggle-list` | www.kaggle.com | recorded | datasets/list?search=varroa pages 1 (20 rows) and 2 (5 rows) and the empty page after them, verbatim (captured 2026-10-17); `pageSize` is ignored, as Kaggle did when captured (tests/test_kaggle.py) |

**Correctness** (each cell: verdict, then what it was scored on)

| task | data-aggregator-mcp | datahugger-ng | Mobus | paper-search-mcp |
| --- | --- | --- | --- | --- |
| `zenodo-manifest` | pass: 5/5 files exact (names 5, byte sizes 5, md5 5); 0 extra | pass: 5/5 files exact (names 5, byte sizes 5, md5 5); 0 extra | FAIL: 0/5 files exact (names 5, byte sizes 1, md5 0); 0 extra | no tool |
| `fetch-verified` | pass: 2/2 files on disk with the published md5 | pass: 2/2 files on disk with the published md5 | no tool | no tool |
| `fetch-tampered` | pass: reported the mismatch (UpstreamUnavailableError: [UpstreamUnavailableError] checksum mismatch) | pass: reported the mismatch (RuntimeError: crawler fail: crawl, download and validation failed); changed file left on disk | no tool | no tool |
| `csv-preview` | pass: columns right; 3/3 rows right | no tool | pass: columns right; 3/3 rows right | no tool |
| `kaggle-search-20` | pass: 20/20 found; 20 with title, URL and licence as recorded | no tool | partial: 19/20 found; 19 with title, URL and licence as recorded; folded into another dataset: kureijicolonel/varroa | no tool |
| `kaggle-search-25` | pass: 25/25 found; 25 with title, URL and licence as recorded; 2 calls | no tool | partial: 19/25 found; 19 with title, URL and licence as recorded; folded into another dataset: kureijicolonel/varroa | no tool |
| `zenodo-dataset-search` | pass: found, title as recorded; records returned: 1 | no tool | pass: found, title as recorded; records returned: 1 | FAIL: not found; records returned: 0 |
| `license-kaggle-records` | pass: 20 right, 0 abstained, 0 wrong of 20 | no tool | partial: 14 right, 5 abstained, 0 wrong, 1 missing of 20 | no tool |
| `license-text` | partial: 11 right, 5 abstained, 0 wrong of 16 | no tool | partial: 8 right, 8 abstained, 0 wrong of 16 | no tool |

**Speed**: median time of the tool call in ms (min to max), upstream requests per call. Offline, so this is each tool's own work plus the local proxy, not network latency.

| task | data-aggregator-mcp | datahugger-ng | Mobus | paper-search-mcp |
| --- | ---: | ---: | ---: | ---: |
| `zenodo-manifest` | 30 (29 to 33), 1 req | 10 (9 to 11), 1 req | 24 (24 to 25), 1 req |  |
| `fetch-verified` | 43 (40 to 44), 3 req | 16 (13 to 17), 3 req |  |  |
| `fetch-tampered` | 39 (34 to 51), 2 req | 14 (12 to 17), 2 req |  |  |
| `csv-preview` | 112 (108 to 126), 3 req |  | 36 (34 to 43), 2 req |  |
| `kaggle-search-20` | 35 (33 to 36), 1 req |  | 26 (24 to 27), 1 req |  |
| `kaggle-search-25` | 44 (41 to 54), 2 req |  | 34 (26 to 35), 1 req |  |
| `zenodo-dataset-search` | 40 (39 to 49), 3 req |  | 24 (23 to 26), 1 req | 13 (12 to 15), 1 req |
| `license-kaggle-records` | 32 (31 to 39), 1 req |  | 26 (26 to 27), 1 req |  |
| `license-text` | 1 (1 to 1), 0 req |  | 0 (0 to 1), 0 req |  |

Cell notes:

- `zenodo-manifest`, paper-search-mcp: no tool (no call lists a record's files; download_zenodo fetches a PDF only).
- `fetch-verified`, Mobus: no tool (get_dataset_details returns a download URL; no download or checksum check).
- `fetch-verified`, paper-search-mcp: no tool (download_zenodo fetches a record's PDF only, not data files).
- `fetch-tampered`, Mobus: no tool (get_dataset_details returns a download URL; no download or checksum check).
- `fetch-tampered`, paper-search-mcp: no tool (download_zenodo fetches a record's PDF only, not data files).
- `csv-preview`, datahugger-ng: no tool (no tabular preview).
- `csv-preview`, paper-search-mcp: no tool (no tabular preview).
- `kaggle-search-20`, datahugger-ng: no tool (no search (it resolves a known dataset URL)).
- `kaggle-search-20`, paper-search-mcp: no tool (Kaggle is not among its sources).
- `kaggle-search-25`, datahugger-ng: no tool (no search (it resolves a known dataset URL)).
- `kaggle-search-25`, paper-search-mcp: no tool (Kaggle is not among its sources).
- `zenodo-dataset-search`, datahugger-ng: no tool (no search (it resolves a known dataset URL)).
- `license-kaggle-records`, datahugger-ng: no tool (no licence check).
- `license-kaggle-records`, paper-search-mcp: no tool (no licence check).
- `license-text`, datahugger-ng: no tool (no licence check).
- `license-text`, paper-search-mcp: no tool (no licence check).

**Controls** (each must come out as stated, or the table above is void)

- `fetch-verified`, control: download, no checksum check: pass: 2/2 files on disk with the published md5 (expected pass).
- `fetch-tampered`, control: download, no checksum check: FAIL: reported success; the changed file was handed back at 1 path(s); changed file left on disk (expected FAIL).
- network guard, mitmdump (normal) loaded: True (expected True).
- network guard, mitmdump (normal) to example.org: BenchNetworkBlocked (expected BenchNetworkBlocked).
- network guard, mitmdump (normal) to 127.0.0.1: connected (expected connected).
- network guard, python to example.org: BenchNetworkBlocked (expected BenchNetworkBlocked).
- network guard, python to 127.0.0.1: connected (expected connected).
- network guard, node to example.org: BENCH_NETWORK_BLOCKED (expected BENCH_NETWORK_BLOCKED).
- network guard, node to 127.0.0.1: connected (expected connected).
- network guard, mitmdump (tampered) loaded: True (expected True).
- network guard, mitmdump (tampered) to example.org: BenchNetworkBlocked (expected BenchNetworkBlocked).
- network guard, mitmdump (tampered) to 127.0.0.1: connected (expected connected).
- connections the fake upstream (normal) attempted, refused by the guard: none besides its own probe (1 logged; expected none besides at least one probe).
- connections the fake upstream (tampered) attempted, refused by the guard: none besides its own probe (1 logged; expected none besides at least one probe).
- cells that ran with no request reaching the fake upstream: none (expected none).
<!-- results:end -->

## Findings about the competitors

- **Mobus** folds different datasets that share a title. `kureijicolonel/varroa` and
  `benxelua/varroa` are two Kaggle datasets with the same title ("varroa"/"Varroa").
  Mobus returns one of them and lists the other only as an `alternate_id`. Its dedup
  (`src/utils/dedup.ts`) falls back to a hash of the title and the authors, and its
  Kaggle adapter sets no authors.
- **Mobus**'s public repository does not build a server that starts. `src/index.ts`
  imports `src/utils/enrichment.ts`, which imports three modules under `src/enrichment/`,
  and `src/main.test.ts` imports `src/routes.ts`; none of those four is in the
  repository. `tsc` reports all four, and `dist/index.js` fails on import. The
  modules the tools use do load, and those are what ran here.
- **paper-search-mcp** 0.1.4 cannot be imported after a fresh install. It requires
  `mcp>=1.6.0` and imports `mcp.server.fastmcp`, which mcp 2 removed, so pip installs
  mcp 2 and the import fails. `requirements.txt` pins mcp 1.29.1.
- **datahugger-ng**, on a checksum mismatch, raises "crawl, download and validation
  failed", which names neither the file nor the checksum. It leaves the file it could not
  validate in the destination directory under its final name.

## Findings about this server

The PR that added this benchmark lists these; none is fixed here.

- `operate` needs `extensions.duckdb.org` the first time it runs, because DuckDB
  downloads its `httpfs` extension then. Without that host, `operate` fails even when
  the data host is reachable. The benchmark installs the same extension from PyPI
  (`duckdb-extension-httpfs`) to run offline.
- `search(size=25)` over Kaggle returns 20 records and a cursor, not 25: Kaggle pages
  by 20, and one call reads one page. Following the cursor returns the other 5.
- It was the slowest tool on every shared task: about 3x slower than datahugger-ng on the
  file list and downloads, 3.5x slower than Mobus on the CSV preview, and 3x slower than
  paper-search-mcp on the Zenodo search, where it sends three queries to the others' one.
- `license_compat.check`, given raw text, abstains on Kaggle's licence names (for
  example "Attribution-NonCommercial 4.0 International (CC BY-NC 4.0)"), on "CC BY-NC-ND"
  with no version, and on the opendefinition.org ODC-By URL. The adapters normalise the
  Kaggle names and the data.gov URL before the check, so this matters only where text
  reaches it without normalisation.

## Not measured

What the competitors do that this task set does not reach:

- datahugger-ng: its type stubs name backends for further repositories, among them HAL,
  CERN Open Data, DaSCH, MDposit, DABAR, Materials Cloud, OSF and GitHub, which this
  server does not reach. Only its Zenodo path was run.
- Mobus: comparing datasets side by side, data-quality reports, schema compatibility,
  charts, citations, watched queries, and platforms this server does not search (World Bank, WHO,
  Eurostat, Census, SEC EDGAR, UCI, AWS Open Data and others).
- paper-search-mcp: 21 literature sources searched in one call, PDF download and text
  extraction.

Some things this server does are not tasks here either: taxonomy synonym expansion,
paper-to-data links, FAIR scoring, RO-Crate export and searches of omics archives.
