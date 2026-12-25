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
function termLabel(term) {
  if (term === "P365D") return "1 yr";
  if (term === "P3M" || term === "P6M") return `${term[1]} mths`;
  const match = /^P([1-9][0-9]{0,13})([YM])$/.exec(term);
  if (!match) return term;
  const years = Number(match[1]) / (match[2] === "M" ? 12 : 1);
  if (!Number.isInteger(years)) return term;
  return years === 1 ? "1 yr" : `${years} yrs`;
}

const label = (s) => (s ? s.toLowerCase().replaceAll("_", " ") : "");

const money = value => value.toLocaleString("en-AU", {
  style: "currency", currency: "AUD", maximumFractionDigits: 0,
});

function vsFirstYear(diff) {
  const dollars = Math.round(diff);
  if (!dollars) return `${money(0)} vs #1`;
  if (dollars > 0) return `+${money(dollars)} vs #1`;
  return `${money(dollars)} vs #1`;
}

let budget = null;

function setBudget(next, message = "") {
  budget = next;
  const lvr = $("#loan-filters").elements.lvr;
  lvr.disabled = Boolean(next);
  lvr.parentElement.hidden = Boolean(next);
  $("#estimate").textContent = message;
  loadLoans();
}

function setupBudget() {
  const form = $("#budget");
  const { price, deposit, years } = form.elements;
  form.addEventListener("input", () => {
    deposit.setCustomValidity("");
    if (budget) setBudget(null, "Press Calculate to apply your new budget. Showing preset LVR.");
  });
  form.addEventListener("reset", () => {
    deposit.setCustomValidity("");
    setBudget(null);
  });
  form.addEventListener("submit", event => {
    event.preventDefault();
    const amount = price.valueAsNumber - deposit.valueAsNumber;
    if (amount <= 0) {
      deposit.setCustomValidity("Deposit must be less than the property price.");
      deposit.reportValidity();
      return;
    }
    setBudget({ amount, lvr: amount / price.valueAsNumber, years: years.valueAsNumber });
  });
}

// Interest is charged on the outstanding balance before each monthly payment.
function estimate(rate, scenario) {
  const monthly = rate.rate_percent / 1200;
  const only = rate.repayment_type === "INTEREST_ONLY";
  let balance = scenario.amount;
  if (only) return { payment: balance * monthly, interest: balance * monthly * 12 };
  const months = scenario.years * 12;
  const payment = monthly ? balance * monthly / -Math.expm1(-months * Math.log1p(monthly)) : balance / months;
  let interest = 0;
  for (let i = 0; i < 12; i++) {
    interest += balance * monthly;
    balance += balance * monthly - payment;
  }
  return { payment, interest };
}

function loanHistory(key) {
  const period = el("select", { "aria-label": "History interval" },
    new Option("Weekly", "week"), new Option("Monthly", "month"));
  const output = el("div", { "aria-live": "polite" });
  const panel = el("details", { class: "history" }, el("summary", {}, "Rate history for this offer"), period, output);
  let ticket = 0;
  async function load() {
    const id = ++ticket;
    output.replaceChildren("Loading…");
    try {
      const data = await api(`/rates/${encodeURIComponent(key)}/history`, { interval: period.value });
      if (id === ticket) output.replaceChildren(trendChart(data.points));
    } catch {
      if (id === ticket) output.replaceChildren("History unavailable. Reopen to retry.");
    }
  }
  panel.addEventListener("toggle", () => { if (panel.open) load(); });
  period.addEventListener("change", load);
  return panel;
}

function brisbaneDate(iso) {
  const at = new Date(iso);
  if (Number.isNaN(at.getTime())) return null;
  return at.toLocaleDateString("en-AU", { timeZone: "Australia/Brisbane" });
}

function freshnessNotice(rate) {
  const checked = rate.last_seen_at ? brisbaneDate(rate.last_seen_at) : null;
  if (rate.last_seen_status === "stale" && checked) {
    return el("span", { class: "tag warning stale" }, `Stale · last seen ${checked} Brisbane`);
  }
  if (rate.last_seen_status === "unknown" || rate.last_seen_status === "stale" || !checked) {
    return el("span", { class: "tag warning stale" }, "Last seen unknown");
  }
  return el("span", { class: "fit" }, "Checked ", checked, " Brisbane");
}

function rateRow(rate, rank, scenario, first) {
  const tags = el("span", { class: "tags" });
  if (rate.restricted) tags.append(el("span", { class: "tag warning" }, "Restricted"));
  if (rate.purpose_note) tags.append(el("span", { class: "tag" }, rate.purpose_note));
  if (rate.unusual) tags.append(el("span", { class: "tag warning" }, "Unusually high: confirm with the bank"));
  if (rate.rate_type) tags.append(el("span", { class: "tag" }, label(rate.rate_type)));
  if (rate.term) tags.append(el("span", { class: "tag" }, termLabel(rate.term)));
  if (rate.tier) tags.append(el("span", { class: "tag tier" }, rate.tier));

  if (rate.more_rates > 0) {
    tags.append(el("span", { class: "tag" }, `+${rate.more_rates} other rate${rate.more_rates === 1 ? "" : "s"}`));
  }

  const summary = el(
    "summary",
    {},
    el("span", { class: "rank" }, rank),
    el("span", { class: "who" }, bankName(rate.brand), el("span", { class: "product" }, rate.product), tags),
    el(
      "span",
      { class: "nums" },
      el("span", { class: "rate" }, pct(rate.rate_percent)),
      rate.comparison_rate_percent != null ? el("span", { class: "cmp" }, `comparison ${pct(rate.comparison_rate_percent)}`) : null,
    ),
  );
  const loan = rate.category === "RESIDENTIAL_MORTGAGES";
  const who = summary.querySelector(".who");
  if (loan) {
    const unknown = !rate.lvr_rule;
    const inferred = Boolean(rate.lvr_rule && rate.lvr_rule.includes("inferred from name"));
    const rule = unknown
      ? "LVR limit unknown · eligibility not confirmed"
      : inferred
        ? `${rate.lvr_rule} · confirm with the bank`
        : `${rate.lvr_rule} · confirm eligibility with the bank`;
    who.append(el("span", { class: unknown || inferred ? "fit warning-text" : "fit" }, rule));
  }
  who.append(freshnessNotice(rate));
  if (loan) {
    if (scenario) {
      const { payment, interest } = estimate(rate, scenario);
      const diff = interest - estimate(first, scenario).interest;
      const comparison = rank === 1 ? "Baseline" : vsFirstYear(diff);
      summary.querySelector(".nums").append(el("span", { class: "payment" }, `${money(payment)}/month`),
        el("span", { class: "cmp" }, `Year 1 interest ${money(interest)}`),
        el("span", { class: "cmp" }, comparison));
    }
  }
  const conditions = rate.conditions.length
    ? el("ul", {}, ...rate.conditions.map((c) => el("li", {}, c)))
    : el("p", {}, "No conditions listed here. Check with the bank.");
  return el("details", { class: "row" }, summary, el("div", { class: "more" }, el("h3", {}, "Eligibility and rate conditions"), conditions, loan ? loanHistory(rate.key) : null));
}

function changeRow(ch) {
  const onlyComparison = ch.change_bps === 0;
  const from = onlyComparison ? ch.old_comparison_rate_percent : ch.old_rate_percent;
  const to = onlyComparison ? ch.new_comparison_rate_percent : ch.new_rate_percent;
  const delta = onlyComparison ? (from == null || to == null ? 0 : to - from) : ch.change_bps / 100;
  const points = Math.abs(delta).toFixed(2);
  const what = el("span", { class: "points" });
  if (onlyComparison) what.append("Comparison rate ");
  if (delta) {
    what.append(
      el("span", { "aria-hidden": "true" }, arrow(delta), ` ${points} points`),
      el("span", { class: "sr-only" }, `${delta > 0 ? "increased" : "decreased"} by ${points} percentage points`),
    );
  } else {
    what.append("changed");
  }
  const move = `${pct(from)} → ${pct(to)}`;
  return el(
    "div",
    { class: "row change" },
    what,
    el("span", { class: "who" }, bankName(ch.brand), el("span", { class: "product" }, ch.product),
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

function ranking(target, form, params, empty, scenario) {
  const filters = {
    ...params,
    include_restricted: form.elements.include_restricted.checked,
    one_per_product: true,
    limit: 20,
  };
  return show(target, () => api("/rates", filters), (r, i, rows) => rateRow(r, i + 1, scenario, rows[0]), empty);
}

function loadLoans() {
  const form = $("#loan-filters");
  const values = formValues(form);
  values.include_special = form.elements.include_restricted.checked;
  const fixed = values.rate_type === "FIXED";
  form.querySelector(".term").hidden = !fixed;
  if (!fixed) delete values.term;
  const only = values.repayment_type === "INTEREST_ONLY";
  const termInput = $("#budget").elements.years;
  if (only && !termInput.checkValidity()) termInput.value = "30";
  termInput.disabled = only;
  if (budget) {
    values.lvr = budget.lvr;
    const ratio = budget.lvr.toLocaleString("en-AU", { style: "percent", maximumFractionDigits: 4 });
    const basis = only ? "Interest only for year 1" : `${budget.years} years · Principal and interest`;
    $("#estimate").textContent = `${money(budget.amount)} loan · ${ratio} LVR · ${basis}. ` +
      "Monthly estimates assume an unchanged rate for year 1 and exclude fees. Compare first-year interest with #1. Check eligibility.";
  }
  return ranking("#loans", form, values, "No matching home loans.", budget);
}

const loaders = {
  loans: loadLoans,
  savings: () => ranking("#savings", $("#savings-filters"), { category: "TRANS_AND_SAVINGS_ACCOUNTS" }, "No savings rates."),
  deposits: () => {
    const form = $("#deposit-filters");
    return ranking("#deposits", form, { category: "TERM_DEPOSITS", rate_type: "FIXED", term: form.elements.term.value },
      "No term deposits for this term.");
  },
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
  if (name === "cards") return renderCards();
  if (name === "changes") initTrends();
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
  setupBudget();
  $("#loan-filters").addEventListener("change", loadLoans);
  $("#savings-filters").addEventListener("change", loaders.savings);
  $("#deposit-filters").addEventListener("change", loaders.deposits);
  $("#change-filters").addEventListener("change", loaders.changes);
  loadStatus();
  selectTab(tabs[0]);
});

function arrow(delta) {
  return el("span", { class: delta > 0 ? "rise" : "fall", "aria-hidden": "true" }, delta > 0 ? "▲" : "▼");
}

function trendChart(points) {
  const last = points.at(-1);
  const values = points.map(p => p.rate_percent);
  const low = Math.min(...values), high = Math.max(...values);
  const date = p => new Date(p.date).toLocaleDateString("en-AU", {
    day: "numeric", month: "short", year: "numeric", timeZone: "UTC",
  });
  const headline = el("div", { class: "trend-value" }, el("strong", {}, pct(last.rate_percent)));
  if (points.length === 1) {
    return el("div", {}, headline, el("p", { class: "hint" },
      `One period recorded as of ${date(last)}. The line will appear after the next period.`));
  }
  const delta = Math.round((last.rate_percent - values.at(-2)) * 100);
  if (delta) headline.append(arrow(delta));
  headline.append(delta
    ? `${delta > 0 ? "+" : "−"}${(Math.abs(delta) / 100).toFixed(2)} points` : "Unchanged",
    el("span", { class: "cmp" }, "vs previous period"));

  const chart = svg("svg", { viewBox: "0 0 480 140", "aria-hidden": "true" });
  const y = v => high === low ? 70 : 118 - (v - low) * 96 / (high - low);
  for (const v of new Set([high, low])) {
    chart.append(svg("text", { x: 0, y: y(v) + 5, fill: "var(--muted)" }, pct(v)),
      svg("line", { x1: 68, x2: 470, y1: y(v), y2: y(v), stroke: "var(--line)" }));
  }
  const coords = values.map((v, i) => [70 + 398 * i / (values.length - 1), y(v)]);
  chart.append(svg("polyline", { points: coords.join(" "), fill: "none", stroke: "currentColor",
    "stroke-width": 3, "stroke-linejoin": "round" }));
  const table = el("table");
  coords.forEach(([cx, cy], i) => {
    const dot = svg("circle", { cx, cy, r: 4, fill: "currentColor" });
    dot.append(svg("title", {}, `${date(points[i])} · ${pct(values[i])}`));
    chart.append(dot);
    const diff = values[i] - values[i - 1];
    table.append(el("tr", {}, el("th", { scope: "row" }, date(points[i])),
      el("td", {}, diff ? arrow(diff) : null, " ", pct(values[i]))));
  });
  return el("div", {}, headline, chart,
    el("div", { class: "trend-dates" }, date(points[0]), el("span", {}, date(last))),
    el("details", {}, el("summary", {}, "View rate history"), table));
}

function svg(tag, attrs, text) {
  const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, v);
  if (text) node.textContent = text;
  return node;
}

function bankIcon(name) {
  const initials = name.split(/\s+/).slice(0, 2).map(word => word[0]).join("").toUpperCase();
  return el("span", { class: "bank-icon", "data-bank": name, "aria-hidden": "true" }, initials);
}

function bankName(name) {
  return el("strong", { class: "bank-name" }, bankIcon(name), name);
}

// An in-progress week can have a different last observation date at each bank.
function periodStart(date, interval) {
  if (interval === "month") return date.slice(0, 7) + "-01";
  const d = new Date(date);
  d.setUTCDate(d.getUTCDate() - (d.getUTCDay() + 6) % 7);
  return d.toISOString().slice(0, 10);
}

function compareChart(series, interval) {
  const weekly = interval === "week";
  const dates = series.flatMap(s => s.points.map(p => periodStart(p.date, interval))).sort();
  const cursor = new Date(dates.at(-1));
  const axis = [];
  while (axis.length < 12 && cursor.toISOString().slice(0, 10) >= dates[0]) {
    axis.unshift(cursor.toISOString().slice(0, 10));
    if (weekly) cursor.setUTCDate(cursor.getUTCDate() - 7);
    else cursor.setUTCMonth(cursor.getUTCMonth() - 1);
  }
  const format = date => new Date(date).toLocaleDateString("en-AU", {
    timeZone: "UTC", day: weekly ? "numeric" : undefined, month: "short", year: "numeric",
  });
  const rows = series.map(s => {
    const byDate = new Map(s.points.map(p => [periodStart(p.date, interval), p]));
    return axis.map(date => byDate.get(date));
  });
  const values = rows.flat().filter(Boolean).map(p => p.rate_percent);
  const low = Math.min(...values), high = Math.max(...values);
  const y = v => high === low ? 90 : 156 - (v - low) * 132 / (high - low);
  const x = i => axis.length === 1 ? 270 : 72 + i * 394 / (axis.length - 1);
  const chart = svg("svg", { viewBox: "0 0 480 180", "aria-hidden": "true" });
  for (const v of new Set([high, low])) {
    chart.append(svg("text", { x: 0, y: y(v) + 5, fill: "var(--muted)" }, pct(v)),
      svg("line", { x1: 68, x2: 474, y1: y(v), y2: y(v), stroke: "var(--line)" }));
  }
  const legend = el("div", { class: "legend" });
  series.forEach(({ name, points, color }, index) => {
    const latest = points.at(-1);
    const delta = latest.rate_percent - points.at(-2)?.rate_percent;
    legend.append(el("div", { class: color }, bankName(name),
      el("span", {}, delta ? arrow(delta) : null, " ", pct(latest.rate_percent)),
      el("small", {}, latest.date, rows[index].some(Boolean) ? "" : " · outside chart")));
    const group = svg("g", { class: color });
    rows[index].forEach((p, i, row) => {
      if (!p) return;
      const cy = y(p.rate_percent);
      if (row[i - 1]) group.append(svg("line", {
        x1: x(i - 1), y1: y(row[i - 1].rate_percent), x2: x(i), y2: cy,
        stroke: "currentColor", "stroke-width": 3, "stroke-dasharray": ["none", "9 3", "4 3", "12 3 2 3"][index],
      }));
      const dot = svg("circle", { cx: x(i), cy, r: 4, fill: "currentColor" });
      dot.append(svg("title", {}, name + " · " + p.date + " · " + pct(p.rate_percent)));
      group.append(dot);
    });
    chart.append(group);
  });
  const table = el("table", {}, el("tr", {}, el("th", {}, weekly ? "Week of" : "Month"),
    ...series.map(s => el("th", { scope: "col" }, s.name))));
  axis.forEach((date, i) => table.append(el("tr", {}, el("th", { scope: "row" }, format(date)),
    ...rows.map(row => el("td", {}, pct(row[i]?.rate_percent))))));
  return el("div", {}, legend, chart,
    el("div", { class: "trend-dates" }, format(axis[0]), axis.length > 1 ? el("span", {}, format(axis.at(-1))) : null),
    el("p", { class: "hint" }, "Each dot is one recorded period. Gaps mean no history. Check that rate types and terms match."),
    el("details", {}, el("summary", {}, "Compare by date"), el("div", { class: "scroll" }, table)));
}

function initTrends() {
  if ($("#trends")) return;
  const controls = el("div", { class: "filters" });
  const category = el("select", {}, new Option("Home loans", "RESIDENTIAL_MORTGAGES"),
    new Option("Savings", "TRANS_AND_SAVINGS_ACCOUNTS"), new Option("Term deposits", "TERM_DEPOSITS"));
  const period = el("select", { "aria-label": "Interval" }, new Option("Weekly", "week"), new Option("Monthly", "month"));
  const add = el("button", { type: "button" }, "+ Add bank");
  add.disabled = true;
  const result = el("div", { "aria-live": "polite" });
  const extra = el("div");
  const section = el("section", { id: "trends", class: "row" },
    el("div", { class: "trend-head" }, el("h2", {}, "Rate trends"), add), controls, extra, result,
    el("p", { class: "hint" }, "Up to 4 banks · 12 periods · Weeks end on Sunday (Brisbane). Rates carry forward until the latest bank reading."));
  $("#change-filters").before(section, el("h2", {}, "Recent changes"));
  let brands = [];
  const picks = [];
  let request = 0;

  function syncBanks() {
    const selected = new Set(picks.map(p => p.bank.value));
    add.disabled = picks.length >= Math.min(4, brands.length);
    picks.forEach((p, i) => {
      for (const option of p.bank.options) option.disabled = selected.has(option.value) && p.bank.value !== option.value;
      p.icon.replaceChildren(bankIcon(p.bank.selectedOptions[0].text));
      p.box.className = "filters series-" + i;
    });
  }

  function addBank() {
    const bank = el("select", {}, ...brands.map(b => new Option(b.name, b.id)));
    bank.value = brands.find(b => !picks.some(p => p.bank.value === b.id)).id;
    const offer = el("select");
    const box = picks.length ? el("div") : controls;
    const icon = el("span");
    const pick = { box, bank, offer, icon };
    box.append(el("label", {}, "Bank", el("span", { class: "bank-picker" }, icon, bank)));
    if (!picks.length) {
      box.append(el("label", {}, "Category", category), el("label", {}, "Interval", period));
    } else {
      const remove = el("button", { type: "button" }, "Remove");
      remove.onclick = () => {
        picks.splice(picks.indexOf(pick), 1);
        box.remove();
        refresh();
      };
      box.append(remove);
      extra.append(box);
    }
    box.append(el("label", {}, "Product and rate tier", offer));
    picks.push(pick);
    bank.onchange = offer.onchange = refresh;
    refresh();
  }

  async function seriesFor(p, index, ticket) {
    const id = p.bank.value;
    const name = p.bank.selectedOptions[0].text;
    const key = category.value + "/" + id;
    if (key !== p.loaded) {
      p.loaded = null;
      p.offer.replaceChildren(new Option("Loading…", ""));
      p.offer.disabled = true;
      const rows = await api("/trend-products", { brand_id: id, category: category.value });
      if (ticket !== request) return;
      // Start on comparable offers where available, keeping every tier selectable.
      const regular = rows.filter(r => !r.restricted && !r.special && !/veterans?|bridg(?:e|ing)|construction/i.test(r.product));
      const preferred = regular.find(r => {
        if (category.value === "RESIDENTIAL_MORTGAGES") {
          return r.rate_type === "VARIABLE" && r.purpose === "OWNER_OCCUPIED" &&
            r.repayment === "PRINCIPAL_AND_INTEREST";
        }
        if (category.value === "TERM_DEPOSITS") return r.rate_type === "FIXED" && termLabel(r.term) === "1 yr";
        return r.rate_type === "VARIABLE";
      }) || regular[0];
      p.offers = new Map(rows.map(r => [r.key, r]));
      const names = rows.map(r => [r.restricted ? "Restricted" : r.special, r.product, label(r.rate_type), label(r.purpose), label(r.repayment),
        termLabel(r.term), r.tier, pct(r.rate_percent)].filter(Boolean).join(" · "));
      const unique = new Set(names);
      p.offer.replaceChildren(...rows.map((r, i) => new Option(
        unique.size === rows.length ? names[i] : names[i] + " · " + r.key.slice(0, 6), r.key)));
      if (preferred) p.offer.value = preferred.key;
      if (!rows.length) p.offer.append(new Option("None available", ""));
      p.offer.disabled = !rows.length;
      p.loaded = key;
    }
    if (!p.offer.value) return { name, empty: true };
    const selected = p.offers.get(p.offer.value);
    const terms = [selected.restricted, selected.special, selected.rate_type, selected.purpose, selected.repayment, termLabel(selected.term)].join("|");
    const data = await api("/rates/" + encodeURIComponent(p.offer.value) + "/history", { interval: period.value });
    if (!data.points.length) throw new Error("No history");
    return { name, terms, color: "series-" + index, points: data.points };
  }

  async function refresh() {
    const ticket = ++request;
    result.replaceChildren("Loading…");
    try {
      if (!picks.length) {
        brands = await api("/brands");
        if (!brands.length) return result.replaceChildren("No banks available yet.");
        return addBank();
      }
      syncBanks();
      const responses = await Promise.allSettled(picks.map((p, i) => seriesFor(p, i, ticket)));
      if (ticket !== request) return;
      const series = [];
      result.replaceChildren();
      responses.forEach((r, i) => {
        if (r.status === "rejected") {
          const retry = el("button", { type: "button" }, "Retry");
          retry.onclick = refresh;
          result.append(el("p", {}, picks[i].bank.selectedOptions[0].text + " unavailable. ", retry));
        } else if (r.value.empty) {
          result.append(el("p", { class: "hint" }, r.value.name + " · No active offers. Try another category or bank."));
        } else series.push(r.value);
      });
      if (new Set(series.map(s => s.terms)).size > 1) {
        result.append(el("p", { class: "tag warning" },
          "Different rate types, purposes, repayments, restrictions or terms selected. Check each offer before comparing."));
      }
      if (series.length) result.append(picks.length === 1 ? trendChart(series[0].points) : compareChart(series, period.value));
    } catch {
      const retry = el("button", { type: "button" }, "Retry");
      retry.onclick = refresh;
      result.replaceChildren("Could not load trends. ", retry);
    }
  }
  category.onchange = period.onchange = refresh;
  add.onclick = addBank;
  refresh();
}
