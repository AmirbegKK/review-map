"use strict";

function watchReviewCheck(initial, live) {
  if (!initial) return;
  const panel = $("review-check"), summary = $("check-status"), body = $("check-body");
  const labels = {
    not_started: "Не запускалась", running: "В работе", complete: "Завершена",
    partial: "Проверено частично", failed: "Не завершена", interrupted: "Прервана", stalled: "Нет результата более 30 минут",
  };
  let state;
  function display(report) {
    const findings = report.findings;
    summary.textContent = labels[report.status] + (findings.length ? ` · ${findings.length}` : "");
    if (report.status === state?.status) return;
    state = report;
    body.replaceChildren();
    if (report.note) body.append(prose("p", report.note));
    if (report.status === "not_started") {
      body.append(element("p", live ? "Независимый ревьюер ещё не подключился." : "В локальном просмотре агент не подключён."));
    }
    if (report.status !== "partial" && report.status !== "complete") return;
    for (const [area, label] of [["architecture", "Архитектура кода"], ["map", "Достоверность карты"]]) {
      body.append(element("h3", label));
      const items = findings.filter((item) => item.area === area);
      if (!items.length) body.append(element("p", "В отчёте нет замечаний по этому разделу."));
      for (const {text, anchor: a, excerpt, point_id} of items) {
        const evidence = element("details", undefined, "check-evidence");
        const where = `${a.path}:${a.start_line}–${a.end_line} · ${a.side === "old" ? "Было" : "Стало"}`;
        evidence.append(element("summary", where), element("pre", excerpt.map((line, i) => `${a.start_line + i}  ${line}`).join("\n")));
        if (point_id) evidence.append(button("К точке карты", () => go(point_id), "quiet"));
        body.append(prose("p", text), evidence);
      }
    }
  }
  panel.hidden = false;
  display(initial);
  if (!live || ["complete", "partial", "failed"].includes(initial.status)) return;
  let timer, active = true;
  async function poll() {
    try {
      const report = await request("check");
      display(report);
      if (["complete", "partial", "failed"].includes(report.status)) return;
    } catch {
      summary.textContent = "Нет связи с сервером";
    }
    if (active) timer = setTimeout(poll, 2000);
  }
  timer = setTimeout(poll, 2000);
  window.addEventListener("pagehide", () => { active = false; clearTimeout(timer); });
  window.addEventListener("pageshow", (event) => {
    if (event.persisted) { active = true; poll(); }
  });
}
