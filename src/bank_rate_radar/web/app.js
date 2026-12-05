// Bank Rate Radar front end. No framework, no build step.
// Every value from the API came from a bank, so it is untrusted: it is only ever
// set as text (textContent), never parsed as HTML.
"use strict";

const $ = (sel) => document.querySelector(sel);

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") node.className = v;
    else node.setAttribute(k, v);
  }
  for (const c of children) {
    if (c == null) continue;
    node.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return node;
}

async function api(path, params = {}) {
  const url = new URL(path, window.location.origin);
  for (const [k, v] of Object.entries(params)) if (v !== "" && v != null) url.searchParams.set(k, v);
  const res = await fetch(url);
  if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
  return res.json();
}

const pct = (v) => (v == null ? "—" : `${v.toFixed(2)}%`);
const TERMS = { P1Y: "1 yr", P2Y: "2 yrs", P3Y: "3 yrs", P5Y: "5 yrs", P3M: "3 mths", P6M: "6 mths", P12M: "12 mths", P24M: "2 yrs" };
const label = (s) => (s ? s.toLowerCase().replaceAll("_", " ") : "");

function rateRow(rate, rank) {
  const tags = el("span", { class: "tags" });
  if (rate.rate_type && rate.rate_type !== "VARIABLE") tags.append(el("span", { class: "tag" }, label(rate.rate_type)));
  if (rate.term) tags.append(el("span", { class: "tag" }, TERMS[rate.term] || rate.term));
  if (rate.tier) tags.append(el("span", { class: "tag tier" }, rate.tier));

  const summary = el(
    "summary",
    {},
    el("span", { class: "rank" }, rank),
    el("span", { class: "who" }, el("strong", {}, rate.brand), el("span", { class: "product" }, rate.product), tags),
    el(
      "span",
      { class: "nums" },
      el("span", { class: "rate" }, pct(rate.rate_percent)),
      rate.comparison_rate_percent != null ? el("span", { class: "cmp" }, `comparison ${pct(rate.comparison_rate_percent)}`) : null,
    ),
  );
  const conditions = rate.conditions.length
    ? el("ul", {}, ...rate.conditions.map((c) => el("li", {}, c)))
    : el("p", {}, "No eligibility conditions published.");
  return el("details", { class: "row" }, summary, el("div", { class: "more" }, el("h3", {}, "Who it's for"), conditions));
}

function changeRow(ch) {
  // A change row with 0 bps means only the comparison rate moved: say so, and show that move.
  const onlyComparison = ch.change_bps === 0;
  const arrow = ch.change_bps > 0 ? "▲" : "▼";
  const what = onlyComparison ? "Comparison rate changed" : `${arrow} ${Math.abs(ch.change_bps)} bps`;
  const move = onlyComparison
    ? `comparison ${pct(ch.old_comparison_rate_percent)} → ${pct(ch.new_comparison_rate_percent)}`
    : `${pct(ch.old_rate_percent)} → ${pct(ch.new_rate_percent)}`;
  return el(
    "div",
    { class: "row change" },
    el("span", { class: "bps" }, what),
    el("span", { class: "who" }, el("strong", {}, ch.brand), el("span", { class: "product" }, ch.product),
      el("span", { class: "tags" }, el("span", { class: "tag" }, label(ch.rate_type)))),
    el("span", { class: "nums" }, el("span", { class: "rate" }, move),
      el("span", { class: "cmp" }, new Date(ch.observed_at).toLocaleDateString("en-AU"))),
  );
}

// Latest request per results box: an older, slower answer must not replace a newer one.
const latest = new Map();

async function show(target, load, render, empty) {
  const box = $(target);
  const ticket = (latest.get(target) ?? 0) + 1;
  latest.set(target, ticket);
  box.setAttribute("aria-busy", "true");
  try {
    const items = await load();
    if (latest.get(target) !== ticket) return;
    box.replaceChildren(...(items.length ? items.map(render) : [el("p", { class: "empty" }, empty)]));
  } catch (err) {
    if (latest.get(target) !== ticket) return;
    box.replaceChildren(el("p", { class: "error" }, `Could not load rates (${err.message}). Switch tabs or change a filter to try again.`));
  } finally {
    if (latest.get(target) === ticket) box.removeAttribute("aria-busy");
  }
}

const formValues = (form) => Object.fromEntries(new FormData(form).entries());

function loadLoans() {
  const form = $("#loan-filters");
  const values = formValues(form);
  const fixed = values.rate_type === "FIXED";
  form.querySelector(".term").hidden = !fixed;
  if (!fixed) delete values.term;
  return show("#loans", () => api("/rates", { ...values, limit: 20 }), (r, i) => rateRow(r, i + 1), "No matching home loans.");
}

const loaders = {
  loans: loadLoans,
  savings: () => show("#savings", () => api("/rates", { category: "TRANS_AND_SAVINGS_ACCOUNTS", limit: 20 }), (r, i) => rateRow(r, i + 1), "No savings rates."),
  deposits: () => show("#deposits", () => api("/rates", { category: "TERM_DEPOSITS", rate_type: "FIXED", ...formValues($("#deposit-filters")), limit: 20 }), (r, i) => rateRow(r, i + 1), "No term deposits for this term."),
  changes: () => show("#changes", () => api("/changes", { ...formValues($("#change-filters")), limit: 100 }), changeRow, "No rate changes in this period."),
};
const loaded = new Set();

function selectTab(tab) {
  for (const t of document.querySelectorAll('[role="tab"]')) {
    const on = t === tab;
    t.setAttribute("aria-selected", String(on));
    t.tabIndex = on ? 0 : -1;
    $(`#${t.getAttribute("aria-controls")}`).hidden = !on;
  }
  const name = tab.id.replace("tab-", "");
  // Load on first visit, and again whenever the last load (first or after a filter change) failed.
  if (!loaded.has(name) || $(`#${name} .error`)) {
    loaded.add(name);
    loaders[name]();
  }
}

async function loadStatus() {
  try {
    const brands = await api("/brands");
    const times = brands.map((b) => b.last_ingested_at).filter(Boolean).sort();
    const ok = brands.filter((b) => b.last_ingested_at && !b.last_error).length;
    const when = times.length ? new Date(times[times.length - 1]).toLocaleString("en-AU", { dateStyle: "medium", timeStyle: "short" }) : "never";
    $("#status").textContent = `${ok} of ${brands.length} banks read · last updated ${when}`;
  } catch {
    $("#status").textContent = "Status unavailable";
  }
}

document.addEventListener("DOMContentLoaded", () => {
  const tabs = [...document.querySelectorAll('[role="tab"]')];
  tabs.forEach((tab, i) => {
    tab.addEventListener("click", () => selectTab(tab));
    tab.addEventListener("keydown", (e) => {
      const step = e.key === "ArrowRight" ? 1 : e.key === "ArrowLeft" ? -1 : 0;
      if (!step) return;
      const next = tabs[(i + step + tabs.length) % tabs.length];
      next.focus();
      selectTab(next);
    });
  });
  $("#loan-filters").addEventListener("change", loadLoans);
  $("#deposit-filters").addEventListener("change", loaders.deposits);
  $("#change-filters").addEventListener("change", loaders.changes);
  loadStatus();
  selectTab(tabs[0]);
});
