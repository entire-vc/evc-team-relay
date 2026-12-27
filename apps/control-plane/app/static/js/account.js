/* Cookie-authenticated account reads. Tokens never enter browser JavaScript. */
(() => {
  "use strict";
  const t = JSON.parse(document.getElementById("account-strings").textContent);
  const locale = document.documentElement.lang;
  const operate = locale === "ru";
  const renewalPrices = new Set((document.body.dataset.autoRenewPriceIds || "").split(" "));
  const periodControl = document.getElementById("period");
  const receiptEmail = document.getElementById("receipt-email");
  const receiptField = document.getElementById("receipt-field");
  const receiptError = document.getElementById("receipt-error");
  let billingPeriod = "month";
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
    const units = operate ? ["Б", "КиБ", "МиБ", "ГиБ", "ТиБ"] : ["B", "KiB", "MiB", "GiB", "TiB"];
    let unit = 0;
    while (value >= 1024 && unit < units.length - 1) { value /= 1024; unit++; }
    return `${new Intl.NumberFormat(locale, {maximumFractionDigits: 1}).format(value)} ${units[unit]}`;
  };
  let catalog = [];
  let currentBilling = null;
  const generateNonce = () => {
    if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
      return crypto.randomUUID();
    }
    const bytes = new Uint8Array(16);
    crypto.getRandomValues(bytes);
    return Array.from(bytes, b => b.toString(16).padStart(2, "0")).join("");
  };
  let attemptNonce = generateNonce();
  let lastSubscriptionState = null;
  let checkoutPending = false;
  function renderPlans() {
    const target = document.getElementById("plans");
    target.replaceChildren();
    if (receiptField) receiptField.hidden = true;
    if (!catalog.length) { target.append(node("p", t.empty, "section-error")); return; }
    const period = operate ? billingPeriod : periodControl.value;
    for (const plan of catalog) {
      const card = node("article", undefined, "panel plan-card");
      const heading = node("h3", plan.name);
      if (operate) {
        const cardHead = node("div", undefined, "wallet-top");
        cardHead.append(heading);
        if (currentBilling && (plan.name === currentBilling.plan || plan.id === currentBilling.plan)) {
          card.classList.add("is-current");
          cardHead.append(node("span", "Текущий", "status-tag"));
        }
        card.append(cardHead);
      } else {
        card.append(heading);
      }
      const prices = (plan.prices || []).filter(p => p.billing_period === period || p.amount === 0);
      for (const price of prices) {
        const currencyOptions = {style: "currency", currency: price.currency};
        if (operate && price.amount % 100 === 0) currencyOptions.minimumFractionDigits = 0;
        const amount = new Intl.NumberFormat(locale, currencyOptions).format(price.amount / 100);
        const priceNode = node("p", amount, "price");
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
      const subStatus = currentBilling?.subscription?.status;
      const hasActiveSubscription = subStatus === "active" || subStatus === "trialing";
      if (document.body.dataset.checkoutEnabled === "true" && !hasActiveSubscription) {
        for (const price of prices.filter(p => p.amount > 0)) {
          let consent;
          if (operate && plan.service_id === "relay-ru" && plan.status === "active" &&
              price.currency === "RUB" && renewalPrices.has(price.id)) {
            const label = node("label", undefined, "auto-renew-consent");
            consent = node("input", undefined, "auto-renew-checkbox");
            consent.type = "checkbox";
            consent.disabled = checkoutPending;
            label.append(consent, node("span", t.auto_renew_consent));
            card.append(label);
          }
          const button = node("button", t.checkout, "button checkout-button");
          button.type = "button";
          button.disabled = checkoutPending;
          button.addEventListener("click", () => checkout(plan.id, price.id, button, consent?.checked === true));
          card.append(button);
          if (receiptField) receiptField.hidden = false;
        }
      }
      target.append(card);
    }
  }
  function renderUsage(billing) {
    document.getElementById("current-plan").textContent = billing.plan || t.unknown;
    const status = billing.subscription?.status;
    const cancelAtPeriodEnd = Boolean(billing.subscription?.cancel_at_period_end);
    const nextState = `${status || "free"}:${cancelAtPeriodEnd}`;
    if (lastSubscriptionState !== null && lastSubscriptionState !== nextState) {
      attemptNonce = generateNonce();
    }
    lastSubscriptionState = nextState;
    document.getElementById("subscription-status").textContent = status ? (t[status === "expired" ? "expired_status" : status] || status) : t.free;
    const end = new Date(billing.subscription?.current_period_end);
    const periodLabel = operate && status !== "trialing" ? t.paid_until : t.period_end;
    document.getElementById("period-end").textContent = billing.subscription?.current_period_end && !Number.isNaN(end.getTime()) ? `${periodLabel}: ${new Intl.DateTimeFormat(locale, {dateStyle: "medium", timeZone: "UTC"}).format(end)} (UTC)` : "";
    const cancelStatus = document.getElementById("cancel-status");
    const cancelButton = document.getElementById("cancel-subscription");
    const active = status === "active" || status === "trialing";
    if (operate) {
      const autoRenew = billing.subscription?.auto_renew;
      const renewalOff = cancelAtPeriodEnd || autoRenew === false;
      cancelStatus.textContent = renewalOff ? t.auto_renew_off :
        autoRenew === true ? t.auto_renew_on : t.auto_renew_unknown;
      cancelStatus.hidden = !active;
      cancelButton.hidden = !active || renewalOff;
    } else {
      cancelStatus.textContent = cancelAtPeriodEnd ? t.cancels_at_period_end : "";
      cancelStatus.hidden = !cancelAtPeriodEnd;
      cancelButton.hidden = !(active && !cancelAtPeriodEnd);
    }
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
  function showReceiptError(text) {
    receiptError.textContent = text;
    receiptEmail.setAttribute("aria-invalid", String(Boolean(text)));
  }
  async function checkout(product, price, button, cardAutoRenew) {
    if (checkoutPending) return;
    const body = new URLSearchParams({
      csrf_token: document.querySelector("[name=csrf_token]").value, attempt_nonce: attemptNonce, product_id: product, price_id: price
    });
    if (cardAutoRenew) {
      body.set("auto_renew", "true");
      body.set("payment_mode", "card");
    }
    const message = document.getElementById("account-message");
    if (receiptEmail) {
      const email = receiptEmail.value.trim();
      if (!email || !receiptEmail.validity.valid) {
        message.textContent = "";
        showReceiptError(email ? t.receipt_email_invalid : t.receipt_email_required);
        receiptEmail.focus();
        return;
      }
      showReceiptError("");
      body.set("receipt_email", email);
      receiptEmail.readOnly = true;
    }
    checkoutPending = true;
    document.querySelectorAll(".checkout-button, .auto-renew-checkbox").forEach(el => {el.disabled = true;});
    message.textContent = t.loading;
    let focusTarget;
    try {
      const response = await fetch("/account/checkout", {method: "POST", credentials: "same-origin", body});
      if (response.status === 401) { await load(); return; }
      if (response.status === 409) {
        attemptNonce = generateNonce();
        await load();
        message.textContent = t.subscription_exists;
        return;
      }
      const data = await response.json();
      if (!response.ok) {
        const receiptMessage = response.status === 422 &&
          (data?.code === "receipt_email_required" || data?.code === "receipt_email_invalid")
          ? t[data.code] : "";
        if (receiptMessage && receiptEmail) {
          message.textContent = "";
          showReceiptError(receiptMessage);
          focusTarget = receiptEmail;
        } else {
          message.textContent = receiptMessage || t.unavailable;
          focusTarget = button;
        }
        return;
      }
      window.location.assign(data.checkout_url);
    } catch (_) {
      message.textContent = t.unavailable;
      focusTarget = button;
    } finally {
      checkoutPending = false;
      if (receiptEmail) receiptEmail.readOnly = false;
      document.querySelectorAll(".checkout-button, .auto-renew-checkbox").forEach(el => {el.disabled = false;});
      focusTarget?.focus();
    }
  }
  async function cancelSubscription() {
    const button = document.getElementById("cancel-subscription");
    const message = document.getElementById("account-message");
    button.disabled = true;
    message.textContent = t.loading;
    try {
      const response = await fetch("/account/cancel", {method: "POST", credentials: "same-origin", body: new URLSearchParams({
        csrf_token: document.querySelector("[name=csrf_token]").value
      })});
      if (response.status === 401) { await load(); return; }
      if (!response.ok) throw new Error("Cancellation unavailable");
      await load();
      message.textContent = t.cancel_scheduled;
    } catch (_) {
      message.textContent = t.unavailable;
      button.focus();
    } finally { button.disabled = false; }
  }
  function historyTime(event) {
    const at = new Date(event.at.endsWith("Z") || /[+-]\d\d:\d\d$/.test(event.at) ? event.at : `${event.at}Z`);
    const format = new Intl.DateTimeFormat(locale, {
      dateStyle: "medium", timeStyle: "short", timeZone: "UTC"
    });
    const text = Number.isNaN(at.getTime()) ? t.unknown : format.format(at) + (operate ? "" : " UTC");
    const time = node("time", text);
    time.dateTime = event.at;
    return time;
  }
  let historyEvents = [];
  function renderHistoryTable(target, events, query = "") {
    target.replaceChildren();
    for (const event of events) {
      const time = historyTime(event);
      const label = t[event.action] || t.unknown;
      if (query && !`${label} ${time.textContent}`.toLocaleLowerCase(locale).includes(query)) continue;
      const row = node("tr");
      const date = node("td");
      date.append(time);
      row.append(date, node("td", label));
      target.append(row);
    }
    if (!target.childElementCount) {
      const row = node("tr");
      const cell = node("td", query ? "События не найдены" : t.history_empty, "subtle");
      cell.colSpan = 2;
      row.append(cell);
      target.append(row);
    }
  }
  function renderFilteredHistory() {
    const search = document.getElementById("history-search");
    renderHistoryTable(document.getElementById("history"), historyEvents, search.value.trim().toLocaleLowerCase(locale));
  }
  function renderHistory(events) {
    const target = document.getElementById("history");
    if (operate) {
      historyEvents = events;
      const showSearch = events.length > 5;
      document.getElementById("history-filter").hidden = !showSearch;
      if (!showSearch) document.getElementById("history-search").value = "";
      renderHistoryTable(document.getElementById("history-recent"), events.slice(0, 4));
      renderFilteredHistory();
      return;
    }
    target.replaceChildren();
    for (const event of events) {
      const item = node("li");
      item.append(node("span", t[event.action] || t.unknown), historyTime(event));
      target.append(item);
    }
    if (!events.length) target.append(node("li", t.history_empty, "subtle"));
  }
  function clearHistory() {
    document.getElementById("history").replaceChildren();
    if (operate) {
      historyEvents = [];
      document.getElementById("history-recent").replaceChildren();
      document.getElementById("history-filter").hidden = true;
      document.getElementById("history-search").value = "";
    }
  }
  async function load() {
    const message = document.getElementById("account-message");
    const refresh = document.getElementById("refresh");
    refresh.disabled = true;
    if (receiptField) receiptField.hidden = true;
    message.textContent = t.loading;
    try {
      const response = await fetch("/account/data", {credentials: "same-origin", cache: "no-store"});
      if (response.status === 401) {
        catalog = [];
        currentBilling = null;
        document.querySelector(".email").textContent = "";
        if (operate) periodControl.querySelectorAll("button").forEach(button => { button.disabled = true; });
        else periodControl.disabled = true;
        document.getElementById("current-plan").textContent = "—";
        document.getElementById("subscription-status").textContent = "—";
        document.getElementById("period-end").textContent = "";
        document.getElementById("cancel-status").textContent = "";
        document.getElementById("cancel-status").hidden = true;
        document.getElementById("cancel-subscription").hidden = true;
        clearHistory();
        for (const id of ["usage", "plans"]) document.getElementById(id).replaceChildren();
        message.replaceChildren(node("span", `${t.expired} `));
        const link = node("a", t.signin); link.href = "/account/"; message.append(link);
        return;
      }
      if (!response.ok) throw new Error("Account request failed");
      const data = await response.json();
      if (operate) periodControl.querySelectorAll("button").forEach(button => { button.disabled = false; });
      renderHistory(data.history || []);
      if (data.billing) { currentBilling = data.billing; renderUsage(data.billing); }
      else {
        currentBilling = null;
        document.getElementById("current-plan").textContent = t.unknown;
        document.getElementById("subscription-status").textContent = t.unknown;
        document.getElementById("period-end").textContent = "";
        document.getElementById("cancel-status").textContent = "";
        document.getElementById("cancel-status").hidden = true;
        document.getElementById("cancel-subscription").hidden = true;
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
      document.getElementById("cancel-status").textContent = "";
      document.getElementById("cancel-status").hidden = true;
      document.getElementById("cancel-subscription").hidden = true;
      clearHistory();
      document.getElementById("usage").replaceChildren();
      document.getElementById("plans").replaceChildren();
      catalog = [];
      currentBilling = null;
    }
    finally { refresh.disabled = false; }
  }
  document.getElementById("refresh").addEventListener("click", load);
  receiptEmail?.addEventListener("input", () => showReceiptError(""));
  if (operate) {
    const periodButtons = periodControl.querySelectorAll("[data-period]");
    periodControl.addEventListener("click", event => {
      const button = event.target.closest("[data-period]");
      if (!button || button.dataset.period === billingPeriod) return;
      billingPeriod = button.dataset.period;
      periodButtons.forEach(option => {
        option.setAttribute("aria-pressed", String(option === button));
      });
      renderPlans();
    });
    document.getElementById("history-search").addEventListener("input", renderFilteredHistory);

    const panes = [...document.querySelectorAll("[data-account-pane]")];
    const navLinks = document.querySelectorAll("[data-account-nav]");
    const main = document.getElementById("account-main");
    const showPane = focus => {
      const requested = window.location.hash.slice(1);
      const next = panes.find(pane => pane.dataset.accountPane === requested) || panes[0];
      panes.forEach(pane => { pane.hidden = pane !== next; });
      navLinks.forEach(link => {
        if (link.dataset.accountNav === next.dataset.accountPane) link.setAttribute("aria-current", "page");
        else link.removeAttribute("aria-current");
      });
      main.scrollTop = 0;
      if (focus) {
        window.scrollTo(0, 0);
        next.querySelector("h1").focus({preventScroll: true});
      }
    };
    showPane(false);
    window.addEventListener("hashchange", () => showPane(true));
  } else {
    periodControl.addEventListener("change", renderPlans);
  }
  document.getElementById("cancel-subscription").addEventListener("click", cancelSubscription);
  window.addEventListener("pageshow", event => {
    if (event.persisted) attemptNonce = generateNonce();
  });
  load();
})();
