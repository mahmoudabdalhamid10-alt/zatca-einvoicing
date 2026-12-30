// Line editor for the new-invoice form: add/remove rows and show live totals
// that mirror the server's calculation (half-up rounding to two decimals).
(function () {
  const body = document.getElementById("lines-body");
  if (!body) return;
  const template = document.getElementById("line-template");
  const currencySelect = document.getElementById("currency");
  const docDiscount = document.getElementById("document_discount");
  const includeVat = document.getElementById("prices_include_vat");

  function round2(n) {
    return Math.round((n + Number.EPSILON) * 100) / 100;
  }

  function recalc() {
    let net = 0;
    let vat = 0;
    const includeTax = includeVat && includeVat.checked;
    body.querySelectorAll("tr").forEach((row) => {
      const qty = parseFloat(row.querySelector('[name="line_quantity"]').value) || 0;
      const price = parseFloat(row.querySelector('[name="line_price"]').value) || 0;
      const disc = parseFloat(row.querySelector('[name="line_discount"]').value) || 0;
      const rate = parseFloat(row.querySelector('[name="line_tax_rate"]').value) || 0;
      let lineNet = qty * price - disc;
      if (lineNet < 0) lineNet = 0;
      let lineVat;
      if (includeTax && rate > 0) {
        const base = lineNet / (1 + rate);
        lineVat = lineNet - base;
        lineNet = base;
      } else {
        lineVat = lineNet * rate;
      }
      net += lineNet;
      vat += lineVat;
      const cell = row.querySelector(".line-total");
      if (cell) cell.textContent = round2(lineNet + lineVat).toFixed(2);
    });
    const discount = parseFloat(docDiscount && docDiscount.value) || 0;
    const taxable = Math.max(net - discount, 0);
    const vatFinal = round2(taxable * 0.15);
    const set = (id, value) => {
      const el = document.getElementById(id);
      if (el) el.textContent = value.toFixed(2);
    };
    set("preview-net", round2(net));
    set("preview-vat", vatFinal);
    set("preview-total", round2(taxable + vatFinal));
    const cur = document.getElementById("preview-currency");
    if (cur && currencySelect) cur.textContent = currencySelect.value;
  }

  function addRow() {
    const node = template.content.firstElementChild.cloneNode(true);
    node.querySelectorAll("input, select").forEach((input) => {
      input.addEventListener("input", recalc);
      input.addEventListener("change", recalc);
    });
    node.querySelector(".remove-line").addEventListener("click", () => {
      node.remove();
      recalc();
    });
    body.appendChild(node);
    recalc();
  }

  document.getElementById("add-line")?.addEventListener("click", addRow);
  [currencySelect, docDiscount, includeVat].forEach((el) => {
    if (el) el.addEventListener("input", recalc);
    if (el) el.addEventListener("change", recalc);
  });
  body.querySelectorAll("tr").forEach((row) => {
    row.querySelectorAll("input, select").forEach((input) => {
      input.addEventListener("input", recalc);
      input.addEventListener("change", recalc);
    });
    row.querySelector(".remove-line")?.addEventListener("click", () => {
      row.remove();
      recalc();
    });
  });
  if (!body.querySelector("tr")) addRow();
  recalc();

  document.querySelectorAll("[data-copy]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(btn.getAttribute("data-copy"));
        const old = btn.textContent;
        btn.textContent = "✓";
        setTimeout(() => (btn.textContent = old), 1200);
      } catch (e) {}
    });
  });
})();
