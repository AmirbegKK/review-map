"use strict";

const checkLabels = {
  not_started: "Не запускалась", running: "В работе", complete: "Завершена",
  partial: "Проверено частично", failed: "Не завершена", interrupted: "Прервана", stalled: "Нет результата более 30 минут",
};

function showCoverage(body, coverage) {
  if (!coverage) {
    body.append(element("p", "В этой версии отчёта охват не фиксировался."));
    return;
  }
  const c = coverage;
  body.append(element("p", `Получено текстовых патчей: ${c.files} из ${c.total_files}. По отчёту сверено точек: ${c.points} из ${c.total_points}.`));
  const gaps = element("details", undefined, "check-gaps");
  if (!c.map_received) gaps.append(element("p", "Получение карты не подтверждено."));
  if (c.omitted_paths) gaps.append(element("p", `Пропущено при создании снимка: ${c.omitted_paths}`));
  for (const [label, items] of [["Нет подтверждения", c.missing_files], ["Недоступен текст", c.unreadable_files],
    ["В архиве нет данных о правах на запуск", c.missing_modes || []],
    ["Точки без проверки", c.unchecked_points.map((id) => map.points[id].title)]]) {
    if (items.length) gaps.append(element("p", `${label}: ${items.join(", ")}`));
  }
  if (gaps.childElementCount) {
    gaps.prepend(element("summary", "Что осталось за рамками"));
    body.append(gaps);
  }
}

function showReport(body, report) {
  const areas = {correctness: "Корректность", architecture: "Архитектура кода", map: "Достоверность карты"};
  const priorities = {P1: "Блокирует слияние", P2: "Важно", P3: "Небольшая правка"};
  if (report.note) body.append(prose("p", report.note));
  if (["complete", "partial"].includes(report.status)) {
    showCoverage(body, report.coverage);
    if (!report.findings.length) body.append(element("p", "В отчёте нет замечаний."));
  }
  for (const {priority, area, text, anchor: a, excerpt, point_id} of report.findings) {
    const heading = element("h3", areas[area]);
    if (priority) {
      heading.dataset.priority = priority;
      heading.prepend(element("span", `${priority} · ${priorities[priority]}`));
    }
    const evidence = element("details", undefined, "check-evidence");
    const range = a.start_line === a.end_line ? a.start_line : `${a.start_line}–${a.end_line}`;
    const where = `${a.path}:${range} · ${a.side === "old" ? "Было" : "Стало"}`;
    evidence.append(element("summary", where), element("pre", excerpt.map((line, i) => `${a.start_line + i}  ${line}`).join("\n")));
    if (point_id) evidence.append(button("К точке карты", () => go(point_id), "quiet"));
    if (map.snapshot.changes.some((item) => item.path === a.path)) {
      evidence.append(button("К патчу", () => showDiff(a.path, a), "quiet"));
    }
    body.append(heading, prose("p", text, "check-finding"), evidence);
  }
  if (report.previous) {
    const previous = element("details", undefined, "check-previous");
    const top = report.previous.findings[0]?.priority;
    previous.append(element("summary", `Предыдущий отчёт · ${report.previous.findings.length}` + (top ? ` · ${top}` : "")));
    showReport(previous, report.previous);
    body.append(previous);
  }
}

function watchReviewCheck(initial, live) {
  if (!initial) return;
  const panel = $("review-check"), summary = $("check-status"), body = $("check-body");
  let state, timer, generation = 0;
  function updateSummary(requested, label = checkLabels[state.status]) {
    const {findings, total_files, previous} = state;
    const top = findings[0]?.priority;
    const priorBlocker = previous?.findings[0]?.priority === "P1";
    summary.dataset.priority = priorBlocker ? "P1" : top || "";
    let text = label;
    if (findings.length) text += ` · ${findings.length}` + (top ? ` · ${top}` : "");
    if (requested != null) text += ` · ${requested}/${total_files}`;
    if (priorBlocker) text += " · ранее P1";
    if (summary.textContent !== text) summary.textContent = text;
  }
  function display(report) {
    state = map.check = report;
    updateSummary(report.requested_files);
    feedbackState();
    body.replaceChildren();
    if (report.attempt > 1) body.append(element("p", `Попытка ${report.attempt} · тот же снимок`));
    if (report.status === "not_started") {
      body.append(element("p", map.finished ? "Независимой проверки не было." :
        live ? "Независимый ревьюер ещё не подключился." : "В локальном просмотре агент не подключён."));
    }
    if (report.status === "running") {
      body.append(element("p", "Счётчик показывает запросы патчей. Если завершить ревью сейчас, проверка прервётся."));
    }
    showReport(body, report);
    if (live && !map.finished && report.status !== "running") {
      body.append(element("p", "В чате можно попросить агента: «Повтори независимую проверку этого ревью»."));
    }
  }
  panel.hidden = false;
  display(initial);
  if (!live || map.finished) return;
  function stop() {
    // A request sent before pagehide can resolve after the page is restored.
    generation++;
    clearTimeout(timer);
  }
  async function poll() {
    const started = generation;
    try {
      // A retry can finish between two polls, even with exactly the same status.
      const report = await request(`check?known=${state.attempt || 1}:${state.status}`);
      if (started !== generation) return;
      if (report.unchanged) updateSummary(report.requested);
      else display(report);
    } catch {
      if (started !== generation) return;
      updateSummary(null, "Нет связи с сервером");
    }
    if (!map.finished) timer = setTimeout(poll, 2000);
  }
  timer = setTimeout(poll, 2000);
  window.addEventListener("pagehide", stop);
  window.addEventListener("pageshow", (event) => {
    if (event.persisted && !map.finished) poll();
  });
  // The discussion can deliver the final report before both submit receipts are lost.
  let receivedFinal = false;
  return (final) => {
    if (receivedFinal) return;
    stop();
    if (final) {
      receivedFinal = true;
      display(final);
    } else {
      updateSummary(null, "Итог не подтверждён");
      body.replaceChildren(element("p", `Показаны последние полученные данные. Попросите агента: «Продолжи ревью ${map.id}».`));
      showReport(body, state);
    }
  };
}
