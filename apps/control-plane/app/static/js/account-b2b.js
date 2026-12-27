(() => {
  "use strict";
  const get = id => document.getElementById(id);
  const account = get("account-b2b");
  if (!account) return;

  const api = "/v1/b2b";
  const form = get("b2b-form");
  const fields = form.elements;
  const submit = form.querySelector('button[type="submit"]');
  const status = get("b2b-status");
  const lookupStatus = get("b2b-lookup-status");
  const formStatus = get("b2b-form-status");
  const historyStatus = get("b2b-history-status");
  const created = get("b2b-created");
  const previous = get("b2b-prev");
  const next = get("b2b-next");
  const limit = 25;
  let offset = 0;
  let loading = false;
  let lookupController;
  const plans = [];
  const attempts = new Map();
  const autofilled = new Map();

  const money = new Intl.NumberFormat("ru-RU", {style: "currency", currency: "RUB"});
  const date = new Intl.DateTimeFormat("ru-RU", {dateStyle: "medium", timeZone: "Europe/Moscow"});
  const invoiceStatus = {
    creating: "Формируется", issued: "Ожидает оплаты", paid: "Оплачен",
    expired: "Истёк", cancelled: "Отменён", create_review: "Проверяется",
    cancel_review: "Отмена проверяется",
  };
  const closingStatus = {
    none: "—", creating: "Готовится", draft_created: "Черновик",
    edo_sent: "Отправлен по ЭДО", edo_signed: "Подписан", review: "Проверяется",
  };

  function element(tag, label, className) {
    const node = document.createElement(tag);
    node.textContent = label;
    if (className) node.className = className;
    return node;
  }

  async function request(path, {body, method = "GET", signal, key} = {}) {
    const headers = {};
    if (method === "POST") headers["X-CSRF-Token"] = account.dataset.csrfToken;
    if (body) headers["Content-Type"] = "application/json";
    if (key) headers["Idempotency-Key"] = key;
    const response = await fetch(api + path, {method, headers, body, signal, cache: "no-store"});
    if (!response.ok) {
      const error = {
        401: "Сессия истекла. Войдите в личный кабинет снова.",
        409: "Состояние счёта изменилось. Обновите список счетов.",
        422: "Проверьте реквизиты и выбранный тариф.",
        429: "Слишком много запросов. Попробуйте позже.",
      };
      throw new Error(error[response.status] || "Не удалось выполнить запрос. Попробуйте позже.");
    }
    const result = response.status === 204 ? {} : await response.json();
    if (result.available === false) {
      get("b2b-content").hidden = true;
      status.textContent = "";
      get("b2b-unavailable").hidden = false;
      return null;
    }
    return result;
  }

  function invoicePath(invoice) {
    return "/invoices/" + encodeURIComponent(invoice.invoice_id);
  }

  function pdfLink(path, label) {
    const link = element("a", label);
    link.href = api + path;
    return link;
  }

  function action(label, actionPath, confirmText) {
    const button = element("button", label, "button");
    button.type = "button";
    button.addEventListener("click", async () => {
      if (confirmText && !window.confirm(confirmText)) return;
      button.disabled = true;
      historyStatus.textContent = "";
      try {
        const updated = await request(actionPath, {method: "POST"});
        if (updated && confirmText) {
          if (created.dataset.invoiceId === updated.invoice_id) showCreated(updated);
          await loadHistory(offset);
        } else if (updated) {
          historyStatus.textContent = "Счёт отправлен на email из реквизитов.";
        }
      } catch (error) {
        historyStatus.textContent = error.message;
      } finally {
        button.disabled = false;
      }
    });
    return button;
  }

  function historyRow(invoice) {
    const row = element("tr", "");
    const path = invoicePath(invoice);
    const plan = plans.find(option =>
      option.product_slug === invoice.product_slug && option.plan_code === invoice.plan_code,
    );
    const closing = element("td", closingStatus[invoice.closing_doc_status] || "—");
    if (["draft_created", "edo_sent", "edo_signed"].includes(invoice.closing_doc_status)) {
      closing.append(document.createElement("br"), pdfLink(path + "/closing-doc/pdf", "Скачать копию"));
    }
    const actions = element("td", "");
    const group = element("div", "", "invoice-actions");
    if (["issued", "paid", "expired", "cancelled", "cancel_review"].includes(invoice.status)) {
      group.append(pdfLink(path + "/pdf", "Скачать PDF"));
    }
    if (["issued", "paid"].includes(invoice.status) && invoice.buyer.email) {
      group.append(action("Отправить повторно", path + "/resend-email"));
    }
    if (invoice.status === "issued") {
      group.append(action("Отменить счёт", path + "/cancel", "Отменить неоплаченный счёт?"));
    }
    actions.append(group);
    row.append(
      element("th", invoice.invoice_number),
      element("td", date.format(new Date(invoice.created_at))),
      element("td", plan?.label || invoice.plan_code || invoice.product_slug),
      element("td", money.format(invoice.amount_gross / 100)),
      element("td", invoiceStatus[invoice.status] || "—"),
      closing,
      actions,
    );
    row.firstElementChild.scope = "row";
    return row;
  }

  function renderHistory(data) {
    offset = data.offset;
    get("b2b-history").replaceChildren(...data.items.map(historyRow));
    get("b2b-history-scroll").hidden = !data.items.length;
    historyStatus.textContent = data.items.length ? "" : "Счетов пока нет.";
    previous.disabled = offset === 0;
    next.disabled = data.items.length < limit || offset >= 10000;
    get("b2b-pager").hidden = previous.disabled && next.disabled;
  }

  async function loadHistory(pageOffset) {
    if (loading) return;
    loading = true;
    previous.disabled = true;
    next.disabled = true;
    try {
      const data = await request(`/invoices?limit=${limit}&offset=${pageOffset}`);
      if (data) renderHistory(data);
    } catch (error) {
      historyStatus.textContent = error.message;
      previous.disabled = offset === 0;
      next.disabled = get("b2b-history").childElementCount < limit || offset >= 10000;
    } finally {
      loading = false;
    }
  }

  function planSelected() {
    return fields.plan.value ? plans[Number(fields.plan.value)] : null;
  }

  function updateTotal() {
    const plan = planSelected();
    get("b2b-total").textContent = plan ? `${money.format(plan.amount / 100)} · Без НДС` : "";
  }

  function updateBuyerType() {
    const company = fields.inn.value.length === 10;
    get("b2b-kpp").hidden = !company;
    fields.kpp.required = company;
    if (!company) fields.kpp.value = "";
  }

  function lookupCounterparty() {
    lookupController?.abort();
    for (const [name, value] of autofilled) {
      if (fields[name].value === value) fields[name].value = "";
    }
    autofilled.clear();
    lookupStatus.textContent = "";
    updateBuyerType();
    const inn = fields.inn.value;
    if (!/^(?:[0-9]{10}|[0-9]{12})$/.test(inn)) return;
    const controller = new AbortController();
    lookupController = controller;
    const editable = ["name", "kpp", "legal_address"];
    const previousValues = editable.map(name => fields[name].value);
    lookupStatus.textContent = "Проверяем ИНН…";
    request(`/counterparty?inn=${inn}`, {signal: controller.signal}).then(result => {
      if (!result || controller.signal.aborted) return;
      if (!result.lookup_available) {
        lookupStatus.textContent = "Автозаполнение недоступно. Укажите реквизиты вручную.";
        return;
      }
      editable.forEach((name, index) => {
        if (result[name] && (name !== "kpp" || inn.length === 10) && fields[name].value === previousValues[index]) {
          fields[name].value = result[name];
          autofilled.set(name, result[name]);
        }
      });
      lookupStatus.textContent = "Проверьте подставленные реквизиты.";
    }).catch(error => {
      if (!controller.signal.aborted) lookupStatus.textContent = error.message;
    });
  }

  function showCreated(invoice) {
    const description = invoice.status === "issued"
      ? `Счёт № ${invoice.invoice_number} готов.`
      : `Счёт № ${invoice.invoice_number} · ${invoiceStatus[invoice.status] || "Обрабатывается"}`;
    created.replaceChildren(
      element("p", description),
      element("p", `${money.format(invoice.amount_gross / 100)} · Без НДС`),
    );
    if (invoice.status === "issued") {
      created.append(pdfLink(invoicePath(invoice) + "/pdf", "Скачать PDF"));
    }
    created.dataset.invoiceId = invoice.invoice_id;
    created.hidden = false;
  }

  async function submitInvoice(event) {
    event.preventDefault();
    const plan = planSelected();
    if (!plan || submit.disabled) return;
    const buyer = {
      type: fields.inn.value.length === 10 ? "company" : "ip",
      inn: fields.inn.value,
      kpp: fields.kpp.value || null,
      name: fields.name.value.trim(),
      legal_address: fields.legal_address.value.trim(),
      email: fields.email.value.trim(),
      edo_operator: fields.edo_operator.value || null,
    };
    const body = JSON.stringify({product_slug: plan.product_slug, plan_code: plan.plan_code, buyer});
    if (!attempts.has(body)) attempts.set(body, crypto.randomUUID());
    submit.disabled = true;
    formStatus.textContent = "Формируем счёт…";
    try {
      const invoice = await request("/invoices", {method: "POST", body, key: attempts.get(body)});
      formStatus.textContent = "";
      if (invoice) {
        showCreated(invoice);
        if (invoice.status === "issued") {
          attempts.delete(body);
          form.reset();
          updateBuyerType();
          lookupController?.abort();
          autofilled.clear();
          lookupStatus.textContent = "";
          updateTotal();
        }
        await loadHistory(0);
      }
    } catch (error) {
      formStatus.textContent = error.message;
    } finally {
      submit.disabled = false;
    }
  }

  async function init() {
    try {
      const invoices = await request(`/invoices?limit=${limit}`);
      if (!invoices) return;
      get("b2b-content").hidden = false;
      try {
        const catalog = await request("/catalog");
        if (!catalog) return;
        plans.push(...catalog.plans);
        plans.forEach((plan, index) => fields.plan.add(new Option(plan.label, index)));
        submit.disabled = plans.length === 0;
        if (!plans.length) formStatus.textContent = "Тарифы для оплаты по счёту недоступны.";
      } catch (error) {
        formStatus.textContent = error.message;
      }
      renderHistory(invoices);
      status.textContent = "";
    } catch (error) {
      status.textContent = error.message;
    }
  }

  fields.inn.addEventListener("input", lookupCounterparty);
  fields.plan.addEventListener("change", updateTotal);
  form.addEventListener("submit", submitInvoice);
  get("b2b-refresh").addEventListener("click", () => loadHistory(offset));
  previous.addEventListener("click", () => loadHistory(offset - limit));
  next.addEventListener("click", () => loadHistory(offset + limit));
  init();
})();
