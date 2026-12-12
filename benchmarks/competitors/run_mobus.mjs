// Adapter: Mobus (https://github.com/mobus-ai/Mobus), built from source at the commit
// bench.py pins.
//
//   node benchmarks/competitors/run_mobus.mjs '<json spec>'      (MOBUS_DIST=<repo>/dist)
//
// Mobus's server entry (dist/index.js) does not load from the public repository: it
// imports src/enrichment/*.js, which the repository does not contain. Its tool modules do
// load, so this calls them directly with an adapter map built the way buildAdapterMap()
// in src/index.ts builds it (the Kaggle adapter only with KAGGLE_USERNAME and KAGGLE_KEY
// set). Prints one JSON result (see tasks.py); only the tool call is timed.
import { performance } from "node:perf_hooks";
import { pathToFileURL } from "node:url";
import path from "node:path";

if (!globalThis.BENCH_GUARD) {
  console.error("run_mobus: the network guard is not loaded (NODE_OPTIONS must --require guard.cjs)");
  process.exit(2);
}

const dist = process.env.MOBUS_DIST;
const load = (rel) => import(pathToFileURL(path.join(dist, rel)).href);

const NO_TOOL = {
  "fetch-verified": "get_dataset_details returns a download URL; no download or checksum check",
  "fetch-tampered": "get_dataset_details returns a download URL; no download or checksum check",
};

async function adapters() {
  const map = new Map();
  map.set("zenodo", (await load("adapters/zenodo.js")).zenodoAdapter);
  map.set("kaggle", (await load("adapters/kaggle.js")).kaggleAdapter);
  if (!process.env.KAGGLE_USERNAME || !process.env.KAGGLE_KEY) map.delete("kaggle");
  return map;
}

function records(results) {
  return results.map((r) => ({
    id: r.id,
    title: r.name,
    url: r.url,
    license: r.license ?? null,
    doi: null,
    alternate_ids: r.alternate_ids ?? null,
  }));
}

const UNITS = { B: 1 };
function parseFileList(entry) {
  // "name (60.3 KB)": a byte count survives only below 1 KiB ("478 B").
  const m = /^(.*) \(([\d.]+) (B|KB|MB|GB)\)$/.exec(entry);
  if (!m) return { name: entry, size: null, size_text: null, md5: null };
  const size = m[3] in UNITS && Number.isInteger(Number(m[2])) ? Number(m[2]) : null;
  return { name: m[1], size, size_text: `${m[2]} ${m[3]}`, md5: null };
}

function verdict(analyzeLicense, licence) {
  const a = analyzeLicense(licence, "commercial");
  // permitted=false covers both "does not permit" and "cannot tell"; the details say which.
  const unknown = /^(Unknown license|No license specified)/.test(a.details);
  return { verdict: a.permitted ? "allow" : unknown ? "unknown" : "deny", raw: a.details };
}

async function run(task, inp) {
  const map = await adapters();
  if (task === "zenodo-manifest") {
    const { getDatasetDetails } = await load("tools/get-dataset-details.js");
    const d = await getDatasetDetails(map, "zenodo", inp.record_id);
    return { files: (d.fileList ?? []).map(parseFileList), download_url: d.downloadUrl ?? null };
  }
  if (task === "csv-preview") {
    const { previewDataset } = await load("tools/preview-dataset.js");
    const p = await previewDataset(map, "zenodo", inp.record_id, inp.rows);
    const names = p.columns.map((c) => c.name);
    return { columns: names, rows: p.rows.map((row) => names.map((n) => row[n])) };
  }
  if (task.startsWith("kaggle-search") || task === "zenodo-dataset-search") {
    const { searchDatasets } = await load("tools/search-datasets.js");
    const source = task === "zenodo-dataset-search" ? "zenodo" : "kaggle";
    const r = await searchDatasets(map, inp.query, [source], inp.limit);
    if (Object.keys(r.errors).length && !r.results.length) {
      throw new Error(`search errors: ${JSON.stringify(r.errors)}`);
    }
    return { records: records(r.results), errors: r.errors };
  }
  if (task === "license-kaggle-records") {
    // What check_license does with a dataset (src/tools/check-license.ts): the licence
    // field its adapter returns, through analyzeLicense. getDetails would ask Kaggle's
    // datasets/view for each; the search record carries the same licenseName.
    const { searchDatasets } = await load("tools/search-datasets.js");
    const { analyzeLicense } = await load("utils/license-analyzer.js");
    const r = await searchDatasets(map, inp.query, ["kaggle"], inp.limit);
    if (Object.keys(r.errors).length && !r.results.length) {
      throw new Error(`search errors: ${JSON.stringify(r.errors)}`);
    }
    return { verdicts: r.results.map((rec) => ({ id: rec.id, license: rec.license ?? null, ...verdict(analyzeLicense, rec.license) })) };
  }
  if (task === "license-text") {
    const { analyzeLicense } = await load("utils/license-analyzer.js");
    return { verdicts: inp.licenses.map((s) => ({ license: s, ...verdict(analyzeLicense, s) })) };
  }
  throw new Error(`unknown task ${task}`);
}

const spec = JSON.parse(process.argv[2]);
if (NO_TOOL[spec.task]) {
  console.log(JSON.stringify({ status: "no-tool", why: NO_TOOL[spec.task] }));
} else {
  // Module loading happens before the clock starts, as in the Python adapters.
  await Promise.all(
    [
      "adapters/zenodo.js",
      "adapters/kaggle.js",
      "tools/get-dataset-details.js",
      "tools/preview-dataset.js",
      "tools/search-datasets.js",
      "utils/license-analyzer.js",
    ].map(load),
  );
  const t0 = performance.now();
  let res;
  try {
    res = { status: "ran", ok: true, output: await run(spec.task, spec.inputs), error: null };
  } catch (e) {
    res = { status: "ran", ok: false, output: {}, error: `${e.name}: ${e.message}` };
  }
  res.elapsed_s = (performance.now() - t0) / 1000;
  console.log(JSON.stringify(res));
}
