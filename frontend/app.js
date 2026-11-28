"use strict";
const $ = (s) => document.querySelector(s);
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const P = (v, d = 0) => v == null ? "–" : "P " + Number(v).toLocaleString("en-GB", { minimumFractionDigits: d, maximumFractionDigits: d });
const N = (v, d = 0) => v == null ? "–" : Number(v).toLocaleString("en-GB", { minimumFractionDigits: d, maximumFractionDigits: d });
const PCT = (v) => v == null ? "–" : (v * 100).toFixed(1) + "%";
const charts = {};
let META = null;

async function api(path, opts) {
  const r = await fetch(path, opts);
  if (!r.ok) { let m = r.statusText; try { m = (await r.json()).detail || m; } catch (e) {} throw new Error(m); }
  return r.json();
}
function toast(msg, ms = 6000) { const t = $("#toast"); t.textContent = msg; t.style.display = "block"; clearTimeout(t._h); t._h = setTimeout(() => (t.style.display = "none"), ms); }
function filters() {
  const p = new URLSearchParams();
  for (const k of ["customer", "route", "vehicle", "start", "end"]) { const v = $("#f-" + k).value; if (v) p.set(k, v); }
  return p.toString();
}
function chart(id, cfg) { if (typeof Chart === "undefined") return; if (charts[id]) charts[id].destroy(); charts[id] = new Chart(document.getElementById(id), cfg); }
const COLORS = { revenue: "#0f2540", fuel_cost: "#14a3a3", driver_cost: "#4f7cac", toll_cost: "#9bb7d4", handling_cost: "#c9a227", vehicle_fixed_cost: "#7d8a99", margin: "#15803d" };
const COST_LABELS = { fuel_cost: "Fuel", driver_cost: "Driver", toll_cost: "Tolls and border", handling_cost: "Handling", vehicle_fixed_cost: "Vehicle fixed" };

// ------------------------------------------------------------------ navigation
let current = "overview";
document.querySelectorAll("#nav button").forEach((b) => b.addEventListener("click", () => show(b.dataset.s)));
function show(s) {
  current = s;
  document.querySelectorAll("#nav button").forEach((b) => b.classList.toggle("on", b.dataset.s === s));
  document.querySelectorAll(".section").forEach((x) => x.classList.toggle("on", x.id === "s-" + s));
  $("#filters").style.display = ["overview", "profit", "ships"].includes(s) ? "flex" : "none";
  refresh();
}
function refresh() {
  const f = { overview: loadOverview, profit: loadProfit, ships: loadShips, pipeline: loadRuns, quality: loadQuality, defs: loadDefs }[current];
  f().catch((e) => toast("Could not load: " + e.message));
}

// ------------------------------------------------------------------ meta
async function loadMeta() {
  META = await api("/api/meta");
  const pr = META.published_run;
  $("#asof").textContent = pr ? `Showing run #${pr.id} · data ${META.data_from} to ${META.data_to}` : "No published data";
  $("#next-info").textContent = `Next night: ${META.next_batch_date} · ${META.extra_nights_left} demo nights left`;
  for (const [k, list] of [["customer", META.customers], ["route", META.routes], ["vehicle", META.vehicles]]) {
    const sel = $("#f-" + k);
    if (sel.options.length > 1) continue;
    for (const x of list) sel.insertAdjacentHTML("beforeend", `<option value="${esc(x.code)}">${esc(x.code)} · ${esc(x.name)}</option>`);
  }
}
["customer", "route", "vehicle", "start", "end"].forEach((k) => $("#f-" + k).addEventListener("change", refresh));
$("#f-clear").addEventListener("click", () => { ["customer", "route", "vehicle", "start", "end"].forEach((k) => ($("#f-" + k).value = "")); refresh(); });

// ------------------------------------------------------------------ overview
async function loadOverview() {
  const q = filters();
  const [ov, lanes] = await Promise.all([api("/api/overview?" + q), api("/api/profit/lane?" + q)]);
  const t = ov.totals;
  const kpi = (l, v, n = "", cls = "") => `<div class="card kpi"><div class="l">${l}</div><div class="v ${cls}">${v}</div><div class="n">${n}</div></div>`;
  $("#kpis").innerHTML =
    kpi("Revenue", P(t.revenue), `${N(t.shipments)} delivered shipments`) +
    kpi("Total cost", P(t.total_cost), `${N(t.km)} km`) +
    kpi("Margin", P(t.margin), PCT(t.margin_pct) + " of revenue", t.margin < 0 ? "neg" : "") +
    kpi("Cost per km", P(t.cost_per_km, 2), "Revenue per km " + P(t.revenue_per_km, 2)) +
    kpi("Unallocated fuel", t.unallocated_fuel == null ? "n/a" : P(t.unallocated_fuel),
      t.unallocated_fuel == null ? "Not attributable to a customer or route" : `${N(t.unallocated_fuel_days)} vehicle-days with fuel but no delivery`);
  chart("c-daily", {
    type: "line",
    data: { labels: ov.daily.map((d) => d.day), datasets: [
      { label: "Revenue", data: ov.daily.map((d) => d.revenue), borderColor: COLORS.revenue, pointRadius: 0, tension: .25 },
      { label: "Total cost", data: ov.daily.map((d) => d.total_cost), borderColor: COLORS.fuel_cost, pointRadius: 0, tension: .25 },
      { label: "Margin", data: ov.daily.map((d) => d.margin), borderColor: COLORS.margin, backgroundColor: "rgba(21,128,61,.08)", fill: true, pointRadius: 0, tension: .25 }] },
    options: { interaction: { mode: "index", intersect: false }, plugins: { tooltip: { callbacks: { label: (c) => `${c.dataset.label}: ${P(c.raw)}` } } }, scales: { y: { ticks: { callback: (v) => "P " + (v / 1000).toFixed(0) + "k" } } } },
  });
  const ck = Object.keys(COST_LABELS);
  chart("c-cost", {
    type: "doughnut",
    data: { labels: ck.map((k) => COST_LABELS[k]), datasets: [{ data: ck.map((k) => t[k]), backgroundColor: ck.map((k) => COLORS[k]) }] },
    options: { plugins: { legend: { position: "bottom" }, tooltip: { callbacks: { label: (c) => `${c.label}: ${P(c.raw)} (${PCT(c.raw / t.total_cost)})` } } } },
  });
  $("#worst-lanes").innerHTML = profitTable(lanes.slice(0, 5), "Lane");
}
function profitTable(list, label) {
  return `<table><thead><tr><th>${label}</th><th class="num">Shipments</th><th class="num">km</th><th class="num">Revenue</th><th class="num">Total cost</th><th class="num">Margin</th><th class="num">Margin %</th><th class="num">Cost/km</th><th class="num">Revenue/km</th></tr></thead><tbody>` +
    list.map((r) => `<tr><td><b>${esc(r.key)}</b><div class="small muted">${esc(r.label)}</div></td><td class="num">${N(r.shipments)}</td><td class="num">${N(r.km)}</td><td class="num">${P(r.revenue)}</td><td class="num">${P(r.total_cost)}</td><td class="num ${r.margin < 0 ? "neg" : ""}">${P(r.margin)}</td><td class="num ${r.margin < 0 ? "neg" : ""}">${PCT(r.margin_pct)}</td><td class="num">${P(r.cost_per_km, 2)}</td><td class="num">${P(r.revenue_per_km, 2)}</td></tr>`).join("") +
    "</tbody></table>";
}

// ------------------------------------------------------------------ profitability
$("#p-dim").addEventListener("change", refresh);
async function loadProfit() {
  const dim = $("#p-dim").value;
  const list = await api(`/api/profit/${dim}?` + filters());
  const ck = Object.keys(COST_LABELS);
  chart("c-profit", {
    type: "bar",
    data: { labels: list.map((r) => r.key), datasets: [
      ...ck.map((k) => ({ label: COST_LABELS[k], data: list.map((r) => r[k]), backgroundColor: COLORS[k], stack: "cost" })),
      { label: "Revenue", data: list.map((r) => r.revenue), backgroundColor: COLORS.revenue, stack: "rev" }] },
    options: { plugins: { tooltip: { callbacks: { label: (c) => `${c.dataset.label}: ${P(c.raw)}` } } }, scales: { x: { stacked: true }, y: { stacked: true, ticks: { callback: (v) => "P " + (v / 1000).toFixed(0) + "k" } } } },
  });
  $("#profit-table").innerHTML = profitTable(list, $("#p-dim").selectedOptions[0].text);
}

// ------------------------------------------------------------------ shipments + lineage
let qTimer;
$("#s-q").addEventListener("input", () => { clearTimeout(qTimer); qTimer = setTimeout(refresh, 250); });
$("#s-sort").addEventListener("change", refresh);
async function loadShips() {
  const p = new URLSearchParams(filters());
  if ($("#s-q").value.trim()) p.set("q", $("#s-q").value.trim());
  p.set("sort", $("#s-sort").value); p.set("limit", "200");
  const list = await api("/api/shipments?" + p);
  $("#ships-table").innerHTML = `<table><thead><tr><th>Shipment</th><th>Date</th><th>Customer</th><th>Route</th><th>Vehicle</th><th class="num">km</th><th class="num">Revenue</th><th class="num">Cost</th><th class="num">Margin</th><th class="num">Margin %</th></tr></thead><tbody>` +
    list.map((r) => `<tr class="click" data-ref="${esc(r.shipment_ref)}"><td><b>${esc(r.shipment_ref)}</b></td><td>${esc(r.booking_date)}</td><td>${esc(r.customer_code)}</td><td>${esc(r.route_code)}</td><td>${esc(r.vehicle_id)}</td><td class="num">${N(r.distance_km, 1)}</td><td class="num">${P(r.revenue)}</td><td class="num">${P(r.total_cost)}</td><td class="num ${r.margin < 0 ? "neg" : ""}">${P(r.margin)}</td><td class="num ${r.margin < 0 ? "neg" : ""}">${PCT(r.margin_pct)}</td></tr>`).join("") +
    (list.length ? "" : `<tr><td colspan="10" class="muted">No shipments match.</td></tr>`) + "</tbody></table>";
  document.querySelectorAll("#ships-table tr.click").forEach((tr) => tr.addEventListener("click", () => openLineage(tr.dataset.ref)));
}
const src = (file, row) => `<span class="pill nothing_new">${esc(file)} · row ${esc(row)}</span>`;
async function openLineage(ref) {
  const L = await api("/api/lineage/" + encodeURIComponent(ref));
  const g = L.gold;
  let h = "";
  if (g) {
    h += `<p class="muted">Gold row: ${esc(g.customer_code)} on ${esc(g.route_code)}, ${esc(g.vehicle_id)}, ${esc(g.booking_date)}, ${N(g.distance_km, 1)} km.</p>
      <table><thead><tr><th>Line</th><th class="num">Amount</th><th>How it was calculated</th><th>Source</th></tr></thead><tbody>
      <tr><td><b>Revenue</b></td><td class="num">${P(g.revenue, 2)}</td><td>max(${P(g.min_charge)}, ${N(g.rate_per_km, 2)}/km x ${N(g.distance_km, 1)} km) x (1 + ${N(g.fuel_surcharge_pct)}% fuel surcharge). Rate card valid from ${esc(g.rate_valid_from)}.</td><td>${L.rate ? src(L.rate.file_name, L.rate.source_row) : "–"}</td></tr>
      <tr><td><b>Fuel</b></td><td class="num">${P(g.fuel_cost, 2)}</td><td>${esc(g.vehicle_id)}'s fuel that day ${P(L.fuel.reduce((a, f) => a + f.amount_bwp, 0), 2)} x this shipment's share of the vehicle's km that day (${N(g.distance_km, 1)} of ${N(L.fuel_share.vehicle_day_km, 1)} km = ${PCT(L.fuel_share.share)})</td><td>${L.fuel.map((f) => src(f.file_name, f.source_row)).join(" ") || "no fuel recorded"}</td></tr>
      <tr><td><b>Driver</b></td><td class="num">${P(g.driver_cost, 2)}</td><td>${N(g.distance_km, 1)} km x ${P(META.assumptions.driver_cost_per_km, 2)}/km</td><td class="muted">assumption</td></tr>
      <tr><td><b>Tolls and border</b></td><td class="num">${P(g.toll_cost, 2)}</td><td>Fixed fee for ${esc(g.route_code)}</td><td class="muted">route reference data</td></tr>
      <tr><td><b>Handling</b></td><td class="num">${P(g.handling_cost, 2)}</td><td>${L.handling ? `${N(L.handling.handling_minutes)} min at ${esc(L.handling.warehouse)} x ${P(META.assumptions.handling_cost_per_minute, 2)}/min` : "No handling record"}</td><td>${L.handling ? src(L.handling.file_name, L.handling.source_row) : "–"}</td></tr>
      <tr><td><b>Vehicle fixed</b></td><td class="num">${P(g.vehicle_fixed_cost, 2)}</td><td>${N(g.distance_km, 1)} km x ${esc(g.vehicle_id)}'s fixed cost per km</td><td class="muted">vehicle reference data</td></tr>
      <tr><td><b>Margin</b></td><td class="num ${g.margin < 0 ? "neg" : ""}"><b>${P(g.margin, 2)}</b></td><td>Revenue minus the five cost lines (${PCT(g.margin / g.revenue)})</td><td></td></tr>
      </tbody></table>`;
    if (L.fuel.length) h += `<h3 style="margin-top:14px">Fuel-card transactions shared across ${esc(g.vehicle_id)}'s trips that day</h3><table><thead><tr><th>Txn</th><th class="num">Litres</th><th class="num">Amount</th><th class="num">In BWP</th><th>Source</th></tr></thead><tbody>` +
      L.fuel.map((f) => `<tr><td>${esc(f.txn_id)}</td><td class="num">${N(f.litres, 1)}</td><td class="num">${esc(f.currency)} ${N(f.amount_local, 2)}</td><td class="num">${P(f.amount_bwp, 2)}</td><td>${src(f.file_name, f.source_row)}</td></tr>`).join("") + "</tbody></table>";
  } else {
    h += `<p class="pill fail">This shipment is not in the published gold layer.</p>`;
  }
  h += `<h3 style="margin-top:14px">Every version of this booking received (bronze, unchanged)</h3>` + L.booking_versions.map((v) => `<div class="lin">${src(v.file_name, v.source_row)}
      ${v.used ? '<span class="pill pass">used in silver (latest export)</span>' : ""}
      ${v.quarantined ? `<span class="pill fail">quarantined: ${esc(v.quarantined.rule)}</span> <span class="small">${esc(v.quarantined.detail)}</span>` : ""}
      ${!v.used && !v.quarantined && v.file_status === "accepted" ? '<span class="pill nothing_new">superseded by a later export</span>' : ""}
      ${v.file_status === "rejected" ? '<span class="pill rejected">file rejected by checks</span>' : ""}
      <pre>${esc(JSON.stringify(v.payload, null, 1))}</pre></div>`).join("");
  $("#m-title").textContent = "Lineage · " + ref;
  $("#m-body").innerHTML = h;
  $("#modal").classList.add("on");
}
$("#m-close").addEventListener("click", () => $("#modal").classList.remove("on"));
$("#modal").addEventListener("click", (e) => { if (e.target.id === "modal") $("#modal").classList.remove("on"); });

// ------------------------------------------------------------------ pipeline
async function loadRuns(selectId) {
  const list = await api("/api/runs");
  const pub = META && META.published_run ? META.published_run.id : null;
  $("#runs-table").innerHTML = `<table><thead><tr><th>#</th><th>Trigger</th><th>Batch</th><th>Status</th><th class="num">New rows</th><th class="num">Quarantined (new)</th></tr></thead><tbody>` +
    list.map((r) => `<tr class="click" data-id="${r.id}"><td>${r.id}${r.id === pub ? ' <span class="pill pass">live</span>' : ""}</td><td>${esc(r.trigger)}</td><td class="small">${esc(r.batch_dates || "")}</td><td><span class="pill ${esc(r.status)}">${esc(r.status)}</span></td><td class="num">${N(r.rows_bronze_new)}</td><td class="num">${N(r.rows_quarantined_new)}</td></tr>`).join("") + "</tbody></table>";
  document.querySelectorAll("#runs-table tr.click").forEach((tr) => tr.addEventListener("click", () => loadRun(+tr.dataset.id)));
  if (list.length) loadRun(selectId || list[0].id);
}
async function loadRun(id) {
  const r = await api("/api/runs/" + id);
  $("#run-title").textContent = `Run #${r.id} · ${r.trigger}`;
  const ms = Object.entries(r.stage_ms).map(([k, v]) => `${k} ${v} ms`).join(" · ");
  $("#run-detail").innerHTML = `<p><span class="pill ${esc(r.status)}">${esc(r.status)}</span> ${esc(r.message || "")}</p>
    <p class="small muted">Batch ${esc(r.batch_dates || "–")} · ${N(r.files_in)} files · ${N(r.rows_bronze_new)} new bronze rows · ${N(r.rows_silver)} silver shipments · ${r.rows_gold ? N(r.rows_gold) + " gold rows" : "gold not published"} · ${ms}</p>
    <table><thead><tr><th>Check</th><th>Layer</th><th>Blocks publish?</th><th>Result</th><th>Observed</th><th>Expected</th></tr></thead><tbody>` +
    r.checks.map((c) => `<tr><td>${esc(c.name)}${c.detail ? `<div class="small muted">${esc(c.detail)}</div>` : ""}</td><td>${esc(c.layer)}</td><td>${c.severity === "error" ? "yes" : "no"}</td><td><span class="pill ${esc(c.status)}">${esc(c.status)}</span></td><td class="small">${esc(c.observed)}</td><td class="small">${esc(c.expected)}</td></tr>`).join("") + "</tbody></table>" +
    (r.quarantine_by_rule.length ? `<h3 style="margin-top:12px">Rows quarantined from this run's files</h3><table><tbody>${r.quarantine_by_rule.map((q) => `<tr><td>${esc(q.source)}</td><td>${esc(q.rule)}</td><td class="num">${q.n}</td></tr>`).join("")}</tbody></table>` : "");
}
async function runNight(mode) {
  const btns = ["#run-clean", "#run-bad", "#run-reset"].map((s) => $(s));
  btns.forEach((b) => (b.disabled = true));
  try {
    const r = await api("/api/pipeline/next-night", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ mode }) });
    toast(`Run #${r.id} ${r.status}. ${r.message}`);
    await loadMeta(); await loadRuns(r.id);
  } catch (e) { toast("Run failed: " + e.message); } finally { btns.forEach((b) => (b.disabled = false)); }
}
$("#run-clean").addEventListener("click", () => runNight("clean"));
$("#run-bad").addEventListener("click", () => runNight("bad"));
$("#run-reset").addEventListener("click", async () => {
  $("#run-reset").disabled = true;
  try { await api("/api/demo/reset", { method: "POST" }); toast("Demo reset to the seeded history."); await loadMeta(); await loadRuns(); }
  catch (e) { toast("Reset failed: " + e.message); } finally { $("#run-reset").disabled = false; }
});

// ------------------------------------------------------------------ quality
$("#q-source").addEventListener("change", refresh);
async function loadQuality() {
  const s = $("#q-source").value;
  const d = await api("/api/quarantine?limit=300" + (s ? "&source=" + s : ""));
  $("#q-summary").innerHTML = `<table><thead><tr><th>Source</th><th>Rule</th><th class="num">Rows</th></tr></thead><tbody>` +
    d.summary.map((x) => `<tr><td>${esc(x.source)}</td><td>${esc(x.rule)}</td><td class="num">${x.n}</td></tr>`).join("") + "</tbody></table>";
  $("#q-table").innerHTML = `<table><thead><tr><th>Source file</th><th>Key</th><th>Rule</th><th>Detail</th><th>Raw row</th></tr></thead><tbody>` +
    d.rows.map((x) => `<tr><td class="small">${esc(x.file_name)}<br>row ${x.source_row}</td><td>${esc(x.record_key || "")}</td><td><span class="pill fail">${esc(x.rule)}</span></td><td class="small">${esc(x.detail)}</td><td><pre>${esc(JSON.stringify(x.payload))}</pre></td></tr>`).join("") + "</tbody></table>";
}

// ------------------------------------------------------------------ definitions
async function loadDefs() {
  $("#defs").innerHTML = META.definitions.map((d) => `<div class="lin"><b>${esc(d.name)}</b><div>${esc(d.definition)}</div></div>`).join("");
  const a = META.assumptions;
  $("#assump").innerHTML = `<table><tbody>
    <tr><td>Exchange rates to BWP</td><td>${Object.entries(a.fx_to_bwp).map(([k, v]) => `1 ${k} = ${v}`).join(", ")}</td></tr>
    <tr><td>Pump price per litre</td><td>${Object.entries(a.fuel_price_local).map(([k, v]) => `${k} ${v}`).join(", ")}</td></tr>
    <tr><td>Driver cost</td><td>${P(a.driver_cost_per_km, 2)} per km</td></tr>
    <tr><td>Handling cost</td><td>${P(a.handling_cost_per_minute, 2)} per minute</td></tr></tbody></table>
    <h3 style="margin-top:12px">Routes</h3><table><thead><tr><th>Route</th><th class="num">Standard km</th><th class="num">Tolls and border</th></tr></thead><tbody>${META.routes.map((r) => `<tr><td>${esc(r.code)} · ${esc(r.name)}</td><td class="num">${N(r.default_km)}</td><td class="num">${P(r.toll_bwp)}</td></tr>`).join("")}</tbody></table>
    <h3 style="margin-top:12px">Vehicles</h3><table><thead><tr><th>Vehicle</th><th class="num">L/km</th><th class="num">Fixed cost/km</th><th class="num">Tank L</th></tr></thead><tbody>${META.vehicles.map((v) => `<tr><td>${esc(v.code)} · ${esc(v.name)}</td><td class="num">${N(v.litres_per_km, 2)}</td><td class="num">${P(v.fixed_cost_per_km, 2)}</td><td class="num">${N(v.tank_litres)}</td></tr>`).join("")}</tbody></table>`;
}

loadMeta().then(refresh).catch((e) => toast("Could not reach the API: " + e.message));
