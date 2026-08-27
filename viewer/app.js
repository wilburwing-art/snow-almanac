// Columns are declared here and gated at render time: a column appears only
// when at least one loaded row carries a non-null value for its key. Before
// gating anything, diff these keys against the keys the API actually returns.
// A fill-rate gate cannot tell "no data" from "wrong key", so a typo here
// would hide a column permanently while looking correct.
const COLUMNS = [
  { key: "triplet",           label: "triplet" },
  { key: "name",              label: "name" },
  { key: "network",           label: "net" },
  { key: "state",             label: "st" },
  { key: "country",           label: "ctry" },
  { key: "county",            label: "county" },
  { key: "elevation_ft",      label: "elev ft",   num: true },
  { key: "wteq_in",           label: "SWE in",    num: true },
  { key: "wteq_median_in",    label: "median in", num: true },
  { key: "pct_of_median",     label: "% median",  num: true, pct: true },
  { key: "snow_depth_in",     label: "depth in",  num: true },
  { key: "air_temp_f",        label: "temp F",    num: true },
  { key: "peak_wteq_in",      label: "peak in",   num: true },
  { key: "peak_date",         label: "peak date" },
  { key: "as_of",             label: "as of" },
  { key: "days_since_report", label: "days ago",  num: true },
  { key: "n_observations",    label: "obs",       num: true },
];

let rows = [], cols = [], sortKey = "state", sortDir = 1;
const state = { search: "", network: null, st: null, reporting: false };

const $ = (s) => document.querySelector(s);

async function load() {
  const qs = new URLSearchParams();
  if (state.reporting) qs.set("reporting_only", "true");
  rows = await (await fetch("/api/stations?" + qs)).json();

  const apiKeys = new Set(rows.length ? Object.keys(rows[0]) : []);
  const missing = COLUMNS.filter((c) => rows.length && !apiKeys.has(c.key)).map((c) => c.key);
  if (missing.length) console.warn("declared column keys absent from API rows:", missing);

  cols = COLUMNS.filter((c) => rows.some((r) => r[c.key] !== null && r[c.key] !== undefined && r[c.key] !== ""));
  renderFilters();
  render();
}

function renderFilters() {
  const nets = [...new Set(rows.map((r) => r.network))].sort();
  const sts = [...new Set(rows.map((r) => r.state).filter(Boolean))].sort();
  const chips = (vals, field) =>
    vals.map((v) => `<button class="chip${state[field] === v ? " on" : ""}" data-f="${field}" data-v="${v}">${v}</button>`).join("");
  // States can run to 20+; networks to 4. Both stay inside chip-friendly
  // cardinality at this scope, so no top-N cap is needed here.
  $("#filters").innerHTML = chips(nets, "network") + " " + chips(sts, "st");
  $("#filters").querySelectorAll("button").forEach((b) =>
    b.onclick = () => {
      const f = b.dataset.f;
      state[f] = state[f] === b.dataset.v ? null : b.dataset.v;
      renderFilters(); render();
    });
}

function visible() {
  const q = state.search.toLowerCase();
  return rows.filter((r) => {
    if (state.network && r.network !== state.network) return false;
    if (state.st && r.state !== state.st) return false;
    if (!q) return true;
    return ["name", "state", "county", "triplet"].some(
      (k) => (r[k] || "").toString().toLowerCase().includes(q));
  }).sort((a, b) => {
    const x = a[sortKey], y = b[sortKey];
    if (x === y) return 0;
    if (x === null || x === undefined) return 1;
    if (y === null || y === undefined) return -1;
    return (x > y ? 1 : -1) * sortDir;
  });
}

function cell(r, c) {
  const v = r[c.key];
  if (v === null || v === undefined || v === "") return '<td class="dim">unknown</td>';
  const cls = [c.num ? "num" : ""];
  if (c.pct) cls.push(v < 70 ? "low" : v >= 100 ? "high" : "");
  return `<td class="${cls.join(" ").trim()}">${v}</td>`;
}

function render() {
  const v = visible();
  $("#grid").querySelector("thead").innerHTML =
    "<tr>" + cols.map((c) =>
      `<th data-k="${c.key}">${c.label}${sortKey === c.key ? (sortDir > 0 ? " ↑" : " ↓") : ""}</th>`).join("") + "</tr>";
  $("#grid").querySelector("tbody").innerHTML =
    v.slice(0, 2000).map((r) => "<tr>" + cols.map((c) => cell(r, c)).join("") + "</tr>").join("");
  $("#tablefoot").textContent =
    `${v.length} of ${rows.length} stations` + (v.length > 2000 ? ", showing first 2000" : "");
  $("#grid").querySelectorAll("th").forEach((th) =>
    th.onclick = () => {
      const k = th.dataset.k;
      sortDir = sortKey === k ? -sortDir : 1;
      sortKey = k;
      render();
    });
}

$("#search").oninput = (e) => { state.search = e.target.value; render(); };
$("#reporting").onchange = (e) => { state.reporting = e.target.checked; load(); };

fetch("/api/stats").then((r) => r.json()).then((s) => {
  $("#summary").textContent =
    `${s.stations} stations (${s.stations_active} active) across ${Object.keys(s.by_network).length} networks, ` +
    `${s.observations.toLocaleString()} observations from ${s.stations_reporting} reporting stations, ` +
    `${s.date_range[0]} to ${s.date_range[1]}`;
});
load();
