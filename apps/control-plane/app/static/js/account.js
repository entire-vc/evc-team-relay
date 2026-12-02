/* Cookie-authenticated account reads. Tokens never enter browser JavaScript. */
(() => {
  "use strict";
  const t = JSON.parse(document.getElementById("account-strings").textContent);
  const locale = document.documentElement.lang;
  const node = (tag, text, className) => {
    const el = document.createElement(tag);
    if (text !== undefined) el.textContent = text;
    if (className) el.className = className;
    return el;
  };
  const number = value => new Intl.NumberFormat(locale).format(value);
  const limit = value => value == null ? t.unlimited : number(value);
  const bytes = value => {
    if (value == null) return t.unknown;
    const units = ["B", "KiB", "MiB", "GiB", "TiB"];
    let unit = 0;
    while (value >= 1024 && unit < units.length - 1) { value /= 1024; unit++; }
    return `${new Intl.NumberFormat(locale, {maximumFractionDigits: 1}).format(value)} ${units[unit]}`;
  };
  let catalog = [];
  function renderPlans() {
    const target = document.getElementById("plans");
    target.replaceChildren();
    if (!catalog.length) { target.append(node("p", t.empty, "section-error")); return; }
    const period = document.getElementById("period").value;
    for (const plan of catalog) {
      const card = node("article", undefined, "panel plan-card");
      card.append(node("h3", plan.name));
      const prices = (plan.prices || []).filter(p => p.billing_period === period || p.amount === 0);
      for (const price of prices) {
        const priceNode = node("p", new Intl.NumberFormat(locale, {style: "currency", currency: price.currency}).format(price.amount / 100), "price");
        priceNode.append(node("small", ` / ${t[price.billing_period] || price.billing_period}`));
        card.append(priceNode);
      }
      if (!prices.length) card.append(node("p", t.unknown, "price"));
      const list = node("dl");
      for (const key of ["max_shares", "max_members_per_share", "max_web_published", "max_storage_bytes"]) {
        const entitlement = plan.entitlements?.[key];
        if (entitlement === undefined) continue;
        const value = typeof entitlement === "object" ? entitlement?.limit : entitlement;
        const row = node("div");
        row.append(node("dt", t[key]), node("dd", key.endsWith("bytes") && value != null ? bytes(value) : limit(value)));
        list.append(row);
      }
      card.append(list);
      if (document.body.dataset.checkoutEnabled === "true") {
        for (const price of prices.filter(p => p.amount > 0)) {
          const button = node("button", t.checkout, "button checkout-button");
          button.type = "button";
          button.addEventListener("click", () => checkout(plan.id, price.id, button));
          card.append(button);
        }
      }
      target.append(card);
    }
  }
  function renderUsage(billing) {
    document.getElementById("current-plan").textContent = billing.plan || t.unknown;
    const status = billing.subscription?.status;
    document.getElementById("subscription-status").textContent = status ? (t[status === "expired" ? "expired_status" : status] || status) : t.free;
    const end = new Date(billing.subscription?.current_period_end);
    document.getElementById("period-end").textContent = billing.subscription?.current_period_end && !Number.isNaN(end.getTime()) ? `${t.period_end}: ${new Intl.DateTimeFormat(locale, {dateStyle: "medium", timeZone: "UTC"}).format(end)} (UTC)` : "";
    const target = document.getElementById("usage");
    target.replaceChildren();
    for (const key of ["shares", "web_published", "storage"]) {
      const usage = billing.usage?.[key];
      const card = node("div", undefined, "metric");
      card.append(node("h3", t[key]));
      const format = key === "storage" ? bytes : number;
      card.append(node("p", usage ? `${usage.current == null ? t.unknown : format(usage.current)} / ${usage.max == null ? t.unlimited : format(usage.max)}` : t.unknown));
      if (usage?.current != null && usage.max > 0) {
        const progress = node("progress");
        progress.max = usage.max;
        progress.value = Math.min(usage.current, usage.max);
        progress.setAttribute("aria-label", t[key]);
        card.append(progress);
      }
      target.append(card);
    }
  }
  async function checkout(product, price, button) {
    document.querySelectorAll(".checkout-button").forEach(el => {el.disabled = true;});
    const message = document.getElementById("account-message");
    message.textContent = t.loading;
    try {
      const response = await fetch("/account/checkout", {method: "POST", credentials: "same-origin", body: new URLSearchParams({
        csrf_token: document.querySelector("[name=csrf_token]").value, product_id: product, price_id: price
      })});
      if (response.status === 401) { await load(); return; }
      if (!response.ok) throw new Error("Checkout unavailable");
      const data = await response.json();
      window.location.assign(data.checkout_url);
    } catch (_) {
      message.textContent = t.unavailable;
      button.focus();
    } finally { document.querySelectorAll(".checkout-button").forEach(el => {el.disabled = false;}); }
  }
  function renderHistory(events) {
    const target = document.getElementById("history");
    target.replaceChildren();
    for (const event of events) {
      const item = node("li");
      const at = new Date(event.at.endsWith("Z") || /[+-]\d\d:\d\d$/.test(event.at) ? event.at : `${event.at}Z`);
      const time = node("time", Number.isNaN(at.getTime()) ? t.unknown : new Intl.DateTimeFormat(locale, {dateStyle: "medium", timeStyle: "short", timeZone: "UTC"}).format(at) + " UTC");
      time.dateTime = event.at;
      item.append(node("span", t[event.action] || t.unknown), time);
      target.append(item);
    }
    if (!events.length) target.append(node("li", t.history_empty, "subtle"));
  }
  async function load() {
    const message = document.getElementById("account-message");
    const refresh = document.getElementById("refresh");
    refresh.disabled = true;
    message.textContent = t.loading;
    try {
      const response = await fetch("/account/data", {credentials: "same-origin", cache: "no-store"});
      if (response.status === 401) {
        catalog = [];
        document.querySelector(".email").textContent = "";
        document.getElementById("period").disabled = true;
        document.getElementById("current-plan").textContent = "—";
        document.getElementById("subscription-status").textContent = "—";
        document.getElementById("period-end").textContent = "";
        for (const id of ["usage", "plans", "history"]) document.getElementById(id).replaceChildren();
        message.replaceChildren(node("span", `${t.expired} `));
        const link = node("a", t.signin); link.href = "/account/"; message.append(link);
        return;
      }
      if (!response.ok) throw new Error("Account request failed");
      const data = await response.json();
      renderHistory(data.history || []);
      if (data.billing) renderUsage(data.billing);
      else {
        document.getElementById("current-plan").textContent = t.unknown;
        document.getElementById("subscription-status").textContent = t.unknown;
        document.getElementById("period-end").textContent = "";
        document.getElementById("usage").replaceChildren(node("p", t.unavailable, "section-error"));
      }
      if (data.catalog) { catalog = data.catalog.plans || []; renderPlans(); }
      else { catalog = []; document.getElementById("plans").replaceChildren(node("p", t.unavailable, "section-error")); }
      message.textContent = Object.keys(data.errors || {}).length ? t.unavailable : "";
    } catch (_) {
      message.textContent = t.unavailable;
      document.getElementById("current-plan").textContent = t.unknown;
      document.getElementById("subscription-status").textContent = t.unknown;
      document.getElementById("period-end").textContent = "";
      document.getElementById("history").replaceChildren();
      document.getElementById("usage").replaceChildren();
      document.getElementById("plans").replaceChildren();
      catalog = [];
    }
    finally { refresh.disabled = false; }
  }
  document.getElementById("refresh").addEventListener("click", load);
  document.getElementById("period").addEventListener("change", renderPlans);
  load();
})();
