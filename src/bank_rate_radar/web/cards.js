"use strict";

let cardStates;
const colesSources = {
  "Reward terms": "https://www.coles.com.au/content/dam/coles/coles-financial-services/credit-cards/documents-and-forms/pdfs/coles-mastercard-rewards-terms-and-conditions.pdf",
  "Redemption": "https://help.flybuys.com.au/hc/en-gb/articles/11340820347663-Are-there-any-terms-and-conditions-that-apply-to-using-my-Flybuys-Dollars",
};
const products = [
  {
    image: "hsbc", name: "HSBC Everyday Global", type: "Debit", fee: 0, fx: 0, rule: "tap",
    terms: "2% on eligible linked Visa Debit AUD taps under $100, up to $50/month. Deposit $2,000 or more before the last business day each month to stay eligible. Australian merchant or processor required. Business, gambling and government payments excluded.",
    sources: {
      "Account fees": "https://www.hsbc.com.au/accounts/products/everyday-global/",
      "Cashback terms": "https://www.hsbc.com.au/content/dam/hsbc/au/docs/accounts/transaction-savings-terms-and-conditions.pdf",
    },
  },
  {
    image: "zero", name: "Bankwest Zero Platinum Mastercard", type: "Credit", fee: 0, fx: 0, rule: "zero",
    terms: "Platinum tier only. No rewards counted. Cash advances can incur fees and interest.",
    sources: {"Card fees": "https://www.bankwest.com.au/credit-cards/no-annual-fee"},
  },
  {
    image: "rewards", name: "Coles Rewards Mastercard", type: "Credit", fee: 99, fx: 3, rule: "rewards", cap: 8000,
    terms: "2 points per $1 at Coles Supermarkets, 1 elsewhere. First $8,000 per statement across both. No extra points for scanning counted.",
    sources: {"Card fees": "https://www.coles.com.au/credit-cards/rewards", ...colesSources},
  },
  {
    image: "basic", name: "Coles No Annual Fee Mastercard", type: "Credit", fee: 0, fx: 3, rule: "basic", cap: 5000,
    terms: "1 point per $2 on the first $5,000 per statement.",
    sources: {"Card fees": "https://www.coles.com.au/credit-cards/no-annual-fee", ...colesSources},
  },
];
const scenarios = {
  groceries: [80, 10, "Only eligible contactless payments under $100 earn HSBC cashback. Clear the taps box for chip or PIN purchases."],
  local: [150, 5, "Assumes domestic AUD processing. An overseas processor can trigger international fees even in AUD. Online checkout earns no tap cashback."],
  foreign: [120, 3, "Enter the AUD equivalent before fees. A foreign transaction fee can outweigh points even on a card with no annual fee."],
  travel: [200, 20, "One trip per year in one statement. Enter the AUD equivalent of local-currency purchases. ATM withdrawals and merchant currency conversion are outside this estimate."],
};

function currentReview(date, today) {
  const time = Date.parse(date);
  const age = Date.parse(today) - time;
  return Number.isFinite(time) && new Date(time).toISOString().slice(0, 10) === date &&
    age >= 0 && age < 30 * 86400000;
}

function cardValue(card, {mode, amount, count, coles, tap}) {
  const {fee, fx, rule, cap} = card;
  if (![fee, fx].every(n => Number.isFinite(n) && n >= 0) ||
      !Number.isInteger(amount) || amount < 1 || amount > 100000 ||
      !Number.isInteger(count) || count < 1 || count > 500 || !Object.hasOwn(scenarios, mode)) return null;
  const periods = mode === "travel" ? 1 : 12;
  const spend = amount * count;
  const foreign = mode === "travel" || mode === "foreign";
  const charges = foreign ? spend * periods * fx / 100 : 0;
  let reward = 0, points = 0;
  if (rule === "tap") {
    if (mode === "groceries" && tap && amount < 100) reward = Math.min(50, spend * .02) * periods;
  } else if (rule === "basic" || rule === "rewards") {
    if (!Number.isInteger(cap) || cap <= 0) return null;
    const rate = rule === "basic" ? .5 : coles && ["groceries", "local"].includes(mode) ? 2 : 1;
    const eligible = Math.min(spend, cap);
    // Round each transaction separately, including the one crossing the statement cap.
    points = (Math.floor(eligible / amount) * Math.floor(amount * rate) +
      Math.floor((eligible % amount) * rate)) * periods;
    reward = Math.floor(points / 2000) * 10;
  } else if (rule !== "zero") return null;
  return {points, reward, charges, net: reward - fee - charges};
}

function checkedCard(product, state, today) {
  const paused = message => ({...product, paused: true, message});
  if (!state) return paused("Check unavailable");
  const {verified, attempted, status, fee, fx} = state;
  const dates = `Verified ${verified}` + (attempted ? ` · Last attempt ${attempted}` : "");
  if (status === "conflict") return paused(`Terms changed or could not be matched · ${dates}`);
  if (!currentReview(verified, today)) return paused(`Review expired or invalid · ${dates}`);
  if (fee !== product.fee || !Number.isFinite(fx) || fx < 0 || fx > 10 ||
      (product.rule !== "zero" && fx !== product.fx) ||
      !["manual", "verified", "unavailable"].includes(status) ||
      (status === "manual" ? attempted !== null : !currentReview(attempted, today) || attempted < verified) ||
      (status === "verified" && attempted !== verified)) return paused("Invalid check");
  const warning = status === "unavailable" ? "Incomplete check" :
    status === "manual" ? "Manual review" : Date.parse(today) - Date.parse(verified) > 86400000 ? "Check overdue" : "";
  return {...product, fee, fx, message: warning ? warning + " · " + dates : dates, warning};
}

let fetchingCards = false;
async function loadCards() {
  if (fetchingCards) return;
  fetchingCards = true;
  try {
    const response = await fetch("/card-terms", {cache: "no-store", signal: AbortSignal.timeout(8000)});
    if (!response.ok) throw new Error();
    cardStates = await response.json() || {};
  } catch {
    cardStates = {};
  } finally {
    fetchingCards = false;
    renderCards();
  }
}

function renderCards() {
  const mode = $("#purchase").value;
  const today = new Date().toLocaleDateString("sv-SE", {timeZone: "Australia/Brisbane"});
  const output = $("#card-results");
  $("#review-date").textContent = `Individual issuer checks · Estimates pause after 30 days without verification · Budgets stay on this device`;
  $("#frequency").textContent = mode === "travel" ? "Purchases per trip" : "Purchases per month";
  $("#tap").parentElement.hidden = mode !== "groceries";
  $("#coles").parentElement.hidden = !["groceries", "local"].includes(mode);
  $("#scenario-note").textContent = scenarios[mode][2];
  if (!cardStates) {
    output.textContent = "Loading issuer checks…";
    loadCards();
    return;
  }
  const input = {mode, amount: $("#amount").valueAsNumber, count: $("#count").valueAsNumber,
    coles: $("#coles").checked, tap: $("#tap").checked};
  const rows = products.map(product => {
    const card = checkedCard(product, cardStates[product.image], today);
    return {card, value: card.paused ? null : cardValue(card, input)};
  });
  if (rows.some(row => !row.card.paused && !row.value)) {
    output.textContent = "Estimate unavailable. Use whole dollars ($1–100,000) and 1–500 purchases.";
    return;
  }
  const money = n => n.toLocaleString("en-AU", {style: "currency", currency: "AUD"});
  const total = input.amount * input.count * (mode === "travel" ? 1 : 12);
  const active = rows.filter(row => row.value);
  output.replaceChildren(el("h3", {}, active.length ? `Annual net value on ${money(total)} of spending` : "Estimates paused"),
    active.length ? el("p", {class: "hint"}, "Highest estimate first. Equal values tie. One month equals one statement.") : null);
  for (const {card, value} of rows.sort((a, b) => (b.value?.net ?? -Infinity) - (a.value?.net ?? -Infinity))) {
    const kind = card.cap && value ? `from ${value.points.toLocaleString("en-AU")} points` : "cashback";
    output.append(el("article", {class: "row"},
      el("img", {src: `/card-${card.image}.png`, alt: "", width: 156, height: 100}),
      el("h4", {}, card.name, el("strong", {class: !value || value.net < 0 ? "negative" : ""}, value ? money(value.net) : "Paused")),
      el("p", {class: !value ? "negative" : card.warning ? "warning-text" : "hint"}, card.message),
      value ? el("p", {}, `${card.type} · ${money(value.reward)} ${kind} − $${card.fee} annual fee − ${money(value.charges)} FX (${card.fx}%)`) : null,
      value ? el("p", {class: "hint"}, card.terms + (card.cap ?
        " Excludes BPAY, business and government payments. 2,000 points = $10 Flybuys Dollars at participating retailers. Leftover points count as $0." : "")) : null,
      el("div", {}, ...Object.entries(card.sources).map(([label, href]) => el("a", {href, target: "_blank", rel: "noopener noreferrer"}, label)))));
  }
}

if (typeof document !== "undefined") {
  $("#card-input").addEventListener("input", event => {
    if (event.target.id === "purchase") {
      const [amount, count] = scenarios[event.target.value];
      $("#amount").value = amount;
      $("#count").value = count;
      $("#coles").checked = event.target.value === "groceries";
    }
    renderCards();
  });
  function refreshVisible() {
    if (!document.hidden && !$("#panel-cards").hidden) loadCards();
    else cardStates = undefined;
  }
  document.addEventListener("visibilitychange", refreshVisible);
  window.addEventListener("pageshow", refreshVisible);
  setInterval(refreshVisible, 5 * 60 * 1000);
}
