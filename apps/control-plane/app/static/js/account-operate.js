/* Copy connection details and populate examples from the one-time agent key. */
(() => {
  "use strict";
  const feedback = document.getElementById("copy-feedback");
  let feedbackTimeout;
  document.addEventListener("click", async event => {
    const button = event.target.closest("[data-copy]");
    if (!button) return;
    const source = document.getElementById(button.dataset.copy);
    if (!source) return;
    clearTimeout(feedbackTimeout);
    try {
      await navigator.clipboard.writeText(source.textContent.trim());
      feedback.textContent = "Скопировано";
    } catch (_) {
      feedback.textContent = "Не удалось скопировать. Выделите текст вручную.";
    }
    feedbackTimeout = setTimeout(() => { feedback.textContent = ""; }, 2200);
  });

  const tabs = document.querySelectorAll("[data-snippet]");
  const copySnippet = document.getElementById("copy-snippet");
  const secret = document.getElementById("created-agent-key");
  const snippets = [...tabs].map(tab => {
    const pane = document.getElementById(tab.dataset.snippet);
    const code = pane.querySelector("code");
    return {tab, pane, code, template: code.textContent};
  });
  for (const {tab, code, template} of snippets) {
    if (secret) code.textContent = template.replace("ВАШ_КЛЮЧ", secret.textContent.trim());
    tab.addEventListener("click", () => {
      for (const option of snippets) {
        const active = option.tab === tab;
        option.tab.setAttribute("aria-pressed", String(active));
        option.pane.hidden = !active;
      }
      copySnippet.dataset.copy = tab.dataset.snippet;
    });
  }
  if (secret) {
    // Don't show the raw key again if the browser restores this POST from history.
    window.addEventListener("pagehide", event => {
      if (!event.persisted) return;
      secret.closest(".secret-reveal").remove();
      for (const {code, template} of snippets) code.textContent = template;
    });
  }
})();
