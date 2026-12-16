"use strict";

const $ = (id) => document.getElementById(id);
const labels = {
  decision: "Решение", context: "Контекст", test: "Проверка",
  added: "Новый файл", modified: "Изменён", deleted: "Удалён", unchanged: "Без изменений",
  question: "Вопрос", change: "Правка",
};
const saved = new Map();
let map;
let current;
let notes;
let journal;
let finishCheck;
let archived = false;
let nextEntry = 1;
let busy = false;
let viewRequest = 0;
let fileDiff;
let diffRequest = 0;
const smallScreen = window.matchMedia("(max-width: 820px)");
const folio = (n) => String(n).padStart(2, "0");
const basename = (path) => path.split("/").at(-1);
const noteStates = {draft: "Черновик", sent: "Отправлено", answered: "Есть ответ", saved: "Заметка"};
const indexRows = new Map();
const fileLinks = new Map();

function element(tag, text, className) {
  const el = document.createElement(tag);
  if (text !== undefined) el.textContent = text;
  if (className) el.className = className;
  return el;
}

function prose(tag, text, className) {
  const el = element(tag, undefined, className);
  text.split(/(`[^`\n]+`)/g).forEach((part, i) => {
    el.append(i % 2 ? element("code", part.slice(1, -1), "inline-token") : part);
  });
  return el;
}

function button(text, onClick, className) {
  const el = element("button", text, className);
  el.type = "button";
  el.addEventListener("click", onClick);
  return el;
}

function notice(text) {
  $("notice").textContent = text;
}

async function request(path, options) {
  const response = await fetch(`api/${path}`, options);
  const data = await response.json();
  if (!response.ok) throw Object.assign(new Error(data.error || "Запрос не выполнен."), {status: response.status});
  return data;
}

function feedbackState() {
  if (notes?.finished) map.finished = true;
  const count = notes?.unsent.length || 0;
  const disabled = busy || map.finished || notes?.sending;
  $("send-drafts").hidden = !count || map.finished;
  $("send-drafts").disabled = disabled;
  $("send-drafts").textContent = `Отправить черновики · ${count}`;
  $("submit").textContent = archived ? "Закрыть просмотр" : map.finished ? "Ревью закрыто" : "Завершить ревью";
  if (!map.finished && ["running", "stalled"].includes(map.check?.status)) {
    $("submit").textContent = map.check.previous ? "Завершить без нового отчёта" : "Завершить без отчёта";
  }
  $("submit").disabled = archived ? busy : disabled || count > 0;
  $("submit").title = count ? "Сначала отправь или удали черновики" : "";
  $("cancel").disabled = disabled;
  $("actions").hidden = map.finished;
  $("pause").hidden = !map.saved;
  $("pause").disabled = disabled;
  $("save-state").hidden = !map.saved || map.finished;
  $("session-mode").hidden = false;
  $("session-mode").dataset.mode = map.finished ? "closed" : notes?.live ? "live" : "local";
  $("session-mode").textContent = map.finished ? "Закрыто" : notes?.live ? "С агентом" : "Локальные заметки";
  if (map.finished) document.querySelector(".note-hint")?.remove();
  updateIndex();
}

function updateIndex() {
  const entries = notes?.index() || [];
  const keep = new Set();
  for (const item of entries) {
    keep.add(item.key);
    if (!indexRows.has(item.key)) {
      const li = element("li");
      const jump = button("", () => openThread(li.item), "margin-link");
      const meta = element("span", undefined, "margin-meta");
      meta.append(element("span", undefined, "note-state"), element("code"));
      jump.append(meta, element("span", undefined, "margin-text"));
      li.append(jump); $("note-index").append(li); indexRows.set(item.key, li);
    }
    const li = indexRows.get(item.key);
    li.item = item;
    li.dataset.state = item.state;
    const a = item.anchor;
    li.querySelector(".note-state").textContent = noteStates[item.state];
    li.querySelector("code").textContent = `${basename(a.path)}:${notes.range(a)}`;
    li.querySelector(".margin-text").textContent = item.text;
    li.querySelector("button").title = `${a.path} · ${notes.label(a)}`;
  }
  for (const [key, li] of indexRows) if (!keep.has(key)) { li.remove(); indexRows.delete(key); }
  $("margin-notes").hidden = !entries.length;
  $("thread-count").textContent = String(entries.length);
  $("small-note-count").hidden = !entries.length;
  $("small-note-count").textContent = `На полях: ${entries.length}`;
}

function source(lines, start, markFocus, point, id = "source") {
  const code = element("div", undefined, "source");
  code.id = id;
  code.dataset.notePath = point.focus.path;
  code.dataset.point = point.id;
  code.setAttribute("aria-label", "Код с номерами строк");
  const content = document.createDocumentFragment();
  lines.forEach((text, index) => {
    const n = start + index;
    const line = element("div", undefined, "line");
    if (markFocus && n >= point.focus.start_line && n <= point.focus.end_line) {
      line.classList.add("focus-line");
      if (n === point.focus.start_line) line.dataset.focusStart = "true";
    }
    const number = notes?.pin(n, point.focus.side) || element("span", String(n), "number");
    const textEl = element("code", text);
    line.append(number, textEl);
    content.append(line);
  });
  code.append(content);
  return code;
}

function diffLine(r, side, indent) {
  if (r.omitted) return element("p", `Строки ${r.start}–${r.end}: см. блок целиком в изменениях файла`, "omitted");
  const node = element("div", undefined, `line diff-line${r.changed ? ` ${side}-edit` : ""}`);
  const sign = r.changed ? (side === "old" ? "−" : "+") : "";
  const gutter = notes?.pin(r.n, side, sign) || element("span", `${r.n} ${sign}`, "gutter");
  const code = element("code");
  if (indent) code.dataset.indent = String(Math.min(indent, r.text.length));
  const marks = r.marks || (r.mark ? [r.mark] : []);
  if (marks.length) {
    const chars = Array.from(r.text);
    let offset = indent;
    for (const [start, end] of marks) {
      if (end <= offset) continue;
      const a = Math.max(offset, start);
      code.append(chars.slice(offset, a).join(""), element("mark", chars.slice(a, end).join("")));
      offset = end;
    }
    code.append(chars.slice(offset).join(""));
  } else {
    code.textContent = r.text.slice(indent);
  }
  if (r.no_eol) code.append(element("small", " · нет перевода строки", "end-note"));
  node.append(gutter, code);
  return node;
}

function comparison(point) {
  const loc = point.focus;
  const data = point.comparison || {mode: "snapshot", [loc.side]: point.excerpt.map((text, i) => (
    {n: loc.start_line + i, text, changed: false}
  ))};
  const root = element("div", undefined, "comparison");
  root.id = "source";
  root.dataset.notePath = loc.path;
  root.dataset.point = point.id;
  const body = element("div", undefined, "compare-body");
  const grid = element("div", undefined, "versions");
  const sides = ["old", "new"].filter((s) => data[s]?.some((r) => r.n));
  // Remove only whitespace shared by every visible line on BOTH sides, preserving relative indentation.
  let prefix;
  for (const side of sides) {
    for (const r of data[side]) {
      if (!r.text?.trim()) continue;
      if (prefix === undefined) prefix = /^[ \t]*/.exec(r.text)[0];
      if (prefix && !r.text.startsWith(prefix)) {
        let n = 0;
        while (n < prefix.length && prefix[n] === r.text[n]) n++;
        prefix = prefix.slice(0, n);
      }
    }
  }
  if (sides.length === 2) {
    grid.classList.add("paired");
    // Give short changes two columns, long changes two full-width rows.
    // Reserve room for the gutter; a single huge literal needn't dictate the layout.
    const longest = Math.max(...sides.flatMap((s) => data[s].map((r) => (r.text || "").length))) - (prefix?.length || 0);
    grid.style.setProperty("--pane-width", `${Math.max(52, Math.min(88, longest + 8))}ch`);
    const picker = element("div", undefined, "side-picker");
    picker.setAttribute("role", "group");
    picker.setAttribute("aria-label", "Версия фрагмента");
    const range = element("span", "", "picked-range");
    const choose = (s) => {
      current.side = s;
      body.dataset.side = s;
      const rows = data[s].filter((r) => r.n);
      range.textContent = `стр. ${rows[0].n}–${rows.at(-1).n}`;
      for (const choice of picker.querySelectorAll("button")) choice.setAttribute("aria-pressed", String(choice.dataset.side === s));
      if (root.isConnected) journal?.change();
    };
    for (const s of sides) {
      const choice = button(s === "old" ? "Было" : "Стало", () => choose(s));
      choice.dataset.side = s;
      picker.append(choice);
    }
    choose(current.side || loc.side);
    picker.append(range);
    body.append(picker);
  }
  const titles = {
    addition: "Добавлено", deletion: "Удалено", context: "Контекст · эти строки не менялись",
    snapshot: "Код точки", unavailable: "Код точки · другая сторона недоступна",
  };
  for (const side of sides) {
    const panel = element("section", undefined, `version ${side}`);
    const title = titles[data.mode] || (side === "old" ? "Было" : "Стало");
    panel.setAttribute("aria-label", title);
    panel.dataset.side = side;
    const header = element("div", undefined, "version-head");
    const nums = data[side].filter((r) => r.n);
    header.append(element("strong", title), element("span", `стр. ${nums[0].n}–${nums.at(-1).n}`));
    panel.append(header, ...data[side].map((r) => diffLine(r, side, prefix?.length || 0)));
    grid.append(panel);
  }
  body.append(grid);
  for (const side of ["old", "new"]) {
    if (!sides.includes(side) && data[side]?.length) {
      body.append(element("p", "Точной пары строк в пределах точки нет. Блок целиком доступен в изменениях файла.", "omitted"));
    }
  }
  root.append(body);
  return root;
}

// Keep hunk boundaries and both line numbers in either view of a file.
function paginatePatch(patchLines, pageSize = 50) {
  const pages = [];
  let lines, oldN, newN, previous;
  for (const line of patchLines) {
    const hunk = /^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/.exec(line);
    if (hunk) {
      oldN = Number(hunk[1]);
      newN = Number(hunk[2]);
      lines = [];
      previous = null;
    } else if (lines && /^[ +\-]/.test(line)) {
      if (lines.length === pageSize) lines = [];
      if (!lines.length) pages.push(lines);
      const kind = line[0];
      previous = {
        old: kind === "+" ? null : oldN++, new: kind === "-" ? null : newN++,
        kind, text: line.slice(1),
      };
      lines.push(previous);
    } else if (previous && line.startsWith("\\ No newline")) {
      previous.no_eol = true;
    }
  }
  return pages;
}

function drawFilePage() {
  const {pages, page, full, fullRows, fullText} = fileDiff;
  const rows = full ? fullRows : pages[page];
  const codeBox = $("dialog-code");
  $("patch-hunks").setAttribute("aria-pressed", String(!full));
  $("patch-full").setAttribute("aria-pressed", String(full));
  $("file-paging").hidden = full || !rows;
  $("raw-patch").hidden = full && !rows;
  if (!rows) {
    codeBox.replaceChildren(full ? element("pre", fullText, "whole-patch")
      : element("p", "Для файла нет текстового сравнения.", "omitted"));
    return;
  }
  $("page-caption").textContent = `Участок ${page + 1} из ${pages.length}`;
  $("prev-page").disabled = page === 0;
  $("next-page").disabled = page + 1 === pages.length;
  const header = element("div", undefined, "patch-row patch-header");
  header.append(element("span", "До"), element("span", "После"), element("span", ""), element("span", "Код"));
  const content = document.createDocumentFragment();
  content.append(header);
  for (const r of rows) {
    const line = element("div", undefined, `patch-row ${r.kind === "+" ? "new-edit" : r.kind === "-" ? "old-edit" : ""}`);
    const code = element("code", r.text);
    if (r.no_eol) code.append(element("small", " · нет перевода строки", "end-note"));
    const cell = (s) => r[s] && notes ? notes.pin(r[s], s) : element("span", r[s] ?? "");
    line.append(cell("old"), cell("new"), element("span", r.kind), code);
    content.append(line);
  }
  codeBox.replaceChildren(content);
  notes?.paint(codeBox);
  codeBox.scrollTop = 0;
}

async function setPatchMode(full) {
  const file = fileDiff;
  const entry = current.key;
  const ticket = ++diffRequest;
  try {
    if (full && file.fullText === undefined) {
      const data = await request(`diff?${new URLSearchParams({path: file.path, full: "1"})}`);
      if (ticket !== diffRequest || entry !== current.key || file !== fileDiff || !$("diff-dialog").open) return;
      file.fullText = data.diff;
      const lines = data.diff.split("\n");
      // Thousands of short lines are inexpensive as one selectable patch, not as gutter buttons.
      file.fullRows = lines.length <= 4000 ? paginatePatch(lines, Infinity)[0] : null;
    }
    if (file.full === full) return file;
    const box = $("dialog-code");
    file.scroll[file.full ? "full" : "hunks"] = box.scrollTop;
    file.full = full;
    $("raw-code").textContent = full ? file.fullText : file.text;
    drawFilePage();
    box.scrollTop = file.scroll[full ? "full" : "hunks"];
    journal?.change();
    return file;
  } catch (error) {
    if (ticket === diffRequest) notice(error.message);
  }
}

async function showDiff(path, focus) {
  const entry = current.key;
  const ticket = ++diffRequest;
  try {
    const data = await request(`diff?${new URLSearchParams({path})}`);
    if (entry !== current.key || ticket !== diffRequest) return;
    const pages = paginatePatch(data.diff.split("\n"));
    fileDiff = {path, text: data.diff, pages, page: 0, full: false, scroll: {hunks: 0, full: 0}};
    if (focus) {
      let nearest = Infinity;
      pages.forEach((page, i) => {
        for (const row of page) {
          if (row[focus.side] === null) continue;
          const distance = Math.abs(row[focus.side] - focus.start_line);
          if (distance < nearest) { nearest = distance; fileDiff.page = i; }
        }
      });
    }
    $("dialog-title").textContent = path;
    const change = map.snapshot.changes.find((item) => item.path === path);
    const mode = $("dialog-mode");
    mode.hidden = true;
    if (change?.old_mode && change.new_mode && change.old_mode !== change.new_mode) {
      const regular = [change.old_mode, change.new_mode].every((m) => m === "100644" || m === "100755");
      const label = !regular ? "Изменился тип файла"
        : change.new_mode === "100755" ? "Добавлено право на запуск" : "Снято право на запуск";
      mode.textContent = `${label} · ${change.old_mode} → ${change.new_mode}`;
      mode.hidden = false;
    } else if (change?.status !== "modified" && [change?.old_mode, change?.new_mode].includes("100755")) {
      mode.textContent = "Исполняемый файл · 100755";
      mode.hidden = false;
    }
    $("dialog-code").dataset.notePath = path;
    $("dialog-code").dataset.point = map.points[current.pid].focus.path === path ? current.pid : "";
    $("raw-patch").open = false;
    $("raw-code").textContent = data.diff;
    drawFilePage();
    if (!$("diff-dialog").open) $("diff-dialog").showModal();
    journal?.change();
    return fileDiff;
  } catch (error) {
    if (ticket === diffRequest) notice(error.message);
  }
}

function codeView(point, view) {
  const fragment = !view || view.name === "compare";
  const root = fragment ? comparison(point)
    : source(view.data.lines, view.data.start, true, point);
  if (point.symbol_notes?.length) {
    const selector = fragment ? `.version.${point.focus.side} .line > code` : ".focus-line > code";
    linkSymbolUses(root.querySelectorAll(selector), point);
  }
  return root;
}

async function setView(pid, view) {
  const entry = current.key;
  const ticket = ++viewRequest;
  try {
    const point = map.points[pid];
    const data = view === "compare" ? null : await request(`detail?${new URLSearchParams({point: pid, view})}`);
    if (current.key !== entry || ticket !== viewRequest) return;
    current.view = {name: view, data};
    const code = codeView(point, current.view);
    $("source").replaceWith(code);
    notes?.paint(code);
    const focusLine = code.querySelector("[data-focus-start]");
    if (focusLine) code.scrollTop += focusLine.getBoundingClientRect().top - code.getBoundingClientRect().top - 5;
    for (const tab of $("view-tabs").children) tab.setAttribute("aria-pressed", String(tab.dataset.view === view));
    journal?.change();
  } catch (error) {
    notice(error.message);
  }
}

function inFragment(point, a) {
  const rows = point.comparison?.[a.side] || [];
  for (let n = a.start_line; n <= a.end_line; n++) if (!rows.some((r) => r.n === n)) return false;
  return true;
}

async function openThread(item) {
  if (smallScreen.matches) $("route-menu").open = false;
  const a = item.anchor;
  const preview = item.point_id && $(`case-${item.point_id}`);
  if (preview) {
    const loc = map.points[item.point_id].focus;
    if (a.path === loc.path && a.side === loc.side && loc.start_line <= a.start_line && a.end_line <= loc.end_line) {
      preview.open = true;
      if (notes.reveal(mountTest(preview), item)) return;
    }
  }
  const candidates = Object.values(map.points).filter((p) => p.focus.path === a.path);
  const point = map.points[item.point_id] || candidates.find((p) => inFragment(p, a)) || candidates.find((p) => p.focus.side === a.side);
  if (point) {
    if (current.pid === point.id && notes.reveal($("source"), item)) return;
    go(point.id, true);
    const entry = current.key;
    if (!inFragment(point, a) && a.side === point.focus.side) {
      const c = point.context_lines;
      await setView(point.id, c && c[0] <= a.start_line && a.end_line <= c[1] ? "context" : "file");
    }
    if (entry !== current.key || notes.reveal($("source"), item)) return;
  }
  // A note may belong to the old side outside the excerpt, or to an unmapped file.
  const entry = current.key;
  const file = await showDiff(a.path, {...a, start_line: a.end_line});
  if (!file || file !== fileDiff || entry !== current.key || !$("diff-dialog").open) return;
  const code = $("dialog-code");
  if (notes.reveal(code, item)) return;
  if (await setPatchMode(true) === file && entry === current.key && !notes.reveal(code, item)) {
    notice("Для этих строк нет видимого фрагмента патча.");
  }
}

function setSummary(open) {
  const expanded = Boolean(open && map.summary);
  // On a phone the cover opens with the outcome; the problem is one disclosure away.
  const compact = !expanded && map.summary && smallScreen.matches && current?.depth === 0;
  $("brief").hidden = !(expanded || compact);
  $("brief").dataset.compact = String(Boolean(compact));
  $("toggle-summary").setAttribute("aria-expanded", String(expanded));
  $("toggle-summary").setAttribute("aria-label", expanded ? "Свернуть резюме" : "Показать резюме");
  $("toggle-summary").textContent = expanded ? "Свернуть" : "Подробнее";
}

function buildFileTree(changes) {
  const folder = () => ({dirs: new Map(), files: [], count: 0});
  const root = folder();
  for (const item of changes) {
    let node = root;
    node.count++;
    for (const part of item.path.split("/").slice(0, -1)) {
      if (!node.dirs.has(part)) node.dirs.set(part, folder());
      node = node.dirs.get(part);
      node.count++;
    }
    node.files.push(item);
  }

  const compare = new Intl.Collator("ru", {numeric: true}).compare;
  function append(list, node, prefix) {
    for (const first of [...node.dirs.keys()].sort(compare)) {
      let name = first, child = node.dirs.get(first);
      // A chain with no files or forks only needs one disclosure.
      while (!child.files.length && child.dirs.size === 1) {
        const [part, next] = child.dirs.entries().next().value;
        name += `/${part}`; child = next;
      }
      const path = `${prefix}${name}/`;
      const details = element("details", undefined, "file-folder");
      const summary = element("summary");
      summary.title = path;
      summary.setAttribute("aria-label", `Папка ${path} · файлов: ${child.count}`);
      summary.append(element("span", `${name}/`), element("span", String(child.count), "folder-count"));
      const children = element("ul");
      append(children, child, path);
      details.append(summary, children);
      details.open = node === root && root.dirs.size === 1 && !root.files.length;
      const li = element("li");
      li.append(details); list.append(li);
    }
    for (const item of node.files.sort((a, b) => compare(basename(a.path), basename(b.path)))) {
      const link = button("", () => showDiff(item.path), "tree-file");
      const status = labels[item.status];
      link.title = `${item.path} · ${status} · ${item.has_points ? "есть фрагмент в карте" : "вне карты"}`;
      link.setAttribute("aria-label", link.title);
      link.dataset.mapped = String(item.has_points);
      link.dataset.status = item.status;
      link.append(element("span", basename(item.path)), element("span", status, "file-status"));
      fileLinks.set(item.path, link);
      const li = element("li");
      li.append(link); list.append(li);
    }
  }
  append($("files"), root, "");
  if (!changes.length) $("files").append(element("li", "Нет файлов для отображения."));
  $("file-count").textContent = String(changes.length);
  $("tree-key").hidden = !changes.some((item) => item.has_points);
}

function markCurrentFile(path) {
  const tree = $("files");
  const previous = tree.querySelector("[aria-current]");
  const link = fileLinks.get(path);
  if (previous === link) return;
  previous?.removeAttribute("aria-current");
  if (!link) return;
  link.setAttribute("aria-current", "location");
  for (let dir = link.closest(".file-folder"); dir; dir = dir.parentElement.closest(".file-folder")) {
    dir.open = true;
  }
}

function mountTest(details) {
  const test = map.points[details.dataset.test];
  const existing = $(`test-code-${test.id}`);
  if (existing) return existing;
  const loc = test.focus;
  const body = element("div", undefined, "case-body");
  const head = element("div", undefined, "case-source-head");
  const range = loc.start_line === loc.end_line ? loc.start_line : `${loc.start_line}–${loc.end_line}`;
  head.append(element("code", `${loc.path}:${range} · ${loc.side === "old" ? "Было" : "Стало"}`),
    button("Открыть тест отдельно", () => go(test.id), "quiet"));
  const code = source(test.excerpt, loc.start_line, false, test, `test-code-${test.id}`);
  code.setAttribute("aria-label", `Код теста ${test.symbol}`);
  body.append(head, code);
  if (test.symbol_notes?.length) {
    linkSymbolUses(code.querySelectorAll(".line > code"), test);
    body.append(symbolNotes(test));
  }
  details.append(body);
  notes?.paint(code);
  return code;
}

function readerPanel(className, headingId, title, iconPath) {
  const section = element("section", undefined, `reader-panel ${className}`);
  const heading = element("h3", undefined, "panel-heading");
  heading.id = headingId;
  section.setAttribute("aria-labelledby", headingId);
  const icon = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  icon.setAttribute("viewBox", "0 0 24 24");
  icon.setAttribute("aria-hidden", "true");
  const path = document.createElementNS(icon.namespaceURI, "path");
  path.setAttribute("d", iconPath);
  icon.append(path);
  heading.append(icon, title);
  section.append(heading);
  return section;
}

function linkSymbolUses(lines, {id: pointId, symbol_notes: items}) {
  const byName = new Map(items.map((note, i) => [note.symbol, i]));
  const names = [...byName.keys()].sort((a, b) => b.length - a.length)
    .map((name) => name.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"));
  const identifier = "[\\p{L}\\p{M}\\p{N}_$]";
  const pattern = new RegExp(`(?<!${identifier})(?:${names.join("|")})(?!${identifier})`, "gu");
  for (const code of lines) {
    // Keep inline diff marks and the exact text offsets used for reviewer selections.
    const walker = document.createTreeWalker(code, NodeFilter.SHOW_TEXT);
    const parts = [];
    let text = "";
    while (walker.nextNode()) {
      const node = walker.currentNode;
      if (node.parentElement.closest(".end-note")) continue;
      parts.push({node, start: text.length, end: text.length + node.length});
      text += node.data;
    }
    for (const match of [...text.matchAll(pattern)].reverse()) {
      const end = match.index + match[0].length;
      const first = parts.find((p) => p.end > match.index);
      const last = parts.find((p) => p.end >= end);
      const range = document.createRange();
      range.setStart(first.node, match.index - first.start);
      range.setEnd(last.node, end - last.start);
      const id = `symbol-note-${pointId}-${byName.get(match[0])}`;
      const link = button("", () => {
        if (!window.getSelection().isCollapsed) return;
        const row = $(id);
        if (row.tagName === "DETAILS") row.open = true;
        (row.querySelector("summary") || row).focus({preventScroll: true});
        row.scrollIntoView({block: "nearest"});
      }, "symbol-use");
      link.setAttribute("aria-label", `Значение ${match[0]}`);
      link.setAttribute("aria-controls", id);
      link.title = items[byName.get(match[0])].meaning;
      link.append(range.extractContents());
      range.insertNode(link);
    }
  }
}

function symbolNotes({id, symbol_notes: items}) {
  const section = readerPanel("symbol-notes", `symbols-title-${id}`, "Символы фрагмента",
    "M3 5h6a4 4 0 0 1 3 2 4 4 0 0 1 3-2h6v14h-6a4 4 0 0 0-3 2 4 4 0 0 0-3-2H3zM12 7v14");
  for (const [i, note] of items.entries()) {
    const loc = note.declaration;
    const row = element(loc ? "details" : "div", undefined, "symbol-note");
    row.id = `symbol-note-${id}-${i}`;
    if (!loc) row.tabIndex = -1;
    const label = element(loc ? "summary" : "div", undefined, "symbol-label");
    label.append(element("code", note.symbol, "inline-token"), prose("span", note.meaning));
    if (loc) label.append(element("span", "Объявление", "case-toggle"));
    row.append(label);
    if (loc) {
      const citation = element("div", undefined, "declaration");
      const range = loc.start_line === loc.end_line ? loc.start_line : `${loc.start_line}–${loc.end_line}`;
      citation.append(element("p", `${loc.path}:${range} · ${loc.side === "old" ? "Было" : "Стало"}`),
        element("pre", note.excerpt.join("\n")));
      row.append(citation);
    }
    section.append(row);
  }
  return section;
}

function testScenarios(links) {
  const section = readerPanel("test-cases", "scenarios-title", "Сценарии тестов",
    "M9 3h6m-5 0v6L4.6 18.3A1.8 1.8 0 0 0 6.2 21h11.6a1.8 1.8 0 0 0 1.6-2.7L14 9V3M7 15h10");
  for (const link of links) {
    const test = map.points[link.target];
    const details = element("details", undefined, "test-case");
    details.id = `case-${test.id}`;
    details.dataset.test = test.id;
    const summary = element("summary");
    const expected = element("span", undefined, "case-expected");
    const arrow = element("span", "→", "case-arrow");
    arrow.setAttribute("aria-hidden", "true");
    expected.append(arrow, prose("span", test.what));
    const given = prose("strong", link.label, "case-given");
    if (test.focus.side === "old") given.append(element("small", "До изменения", "case-old"));
    summary.append(given, expected, element("span", "Код", "case-toggle"));
    details.append(summary);
    details.addEventListener("toggle", () => {
      if (!details.isConnected) return;
      if (details.open) mountTest(details);
      else if (details.querySelector(".case-body")) {
        details.querySelector(".case-body").remove();
        if (history.state?.test === test.id) {
          history.replaceState({...history.state, test: null}, "", `#${current.pid}`);
        }
        notes?.refresh();
      }
    });
    section.append(details);
  }
  return section;
}

function render(focusPoint) {
  const pid = current.pid;
  const point = map.points[pid];
  const loc = point.focus;
  const card = element("article", undefined, "card");
  const step = map.route.indexOf(pid);
  const kind = element("p", undefined, "point-meta");
  if (step >= 0) kind.append(element("span", `${folio(step + 1)} / ${folio(map.route.length)}`, "step"));
  kind.append(element("span", `${labels[point.kind]} · ${labels[point.status]}`, "pill"));
  const heading = element("h2", point.title, "title");
  heading.tabIndex = -1;
  const locator = element("div", undefined, "locator");
  const address = element("p", undefined, "file-address");
  const file = basename(loc.path);
  address.append(element("span", loc.path.slice(0, -file.length), "directory"), element("strong", file),
    element("span", `:${loc.start_line}–${loc.end_line}${loc.side === "old" ? " · было" : ""}`, "coordinates"));
  locator.append(address, element("code", point.symbol, "symbol"));
  const what = prose("p", point.what, "point-lead");
  const reasoning = element("div", undefined, "reasoning");
  reasoning.append(what);
  if (point.why) {
    const why = element("p", undefined, "rationale");
    why.append(element("strong", "Почему "), document.createTextNode(point.why));
    reasoning.append(why);
  }
  const codeArea = element("section", undefined, "evidence");
  codeArea.setAttribute("aria-label", `Код: ${point.symbol}`);
  const tools = element("div", undefined, "viewbar");
  const tabs = element("div", undefined, "tabs");
  tabs.id = "view-tabs";
  tabs.setAttribute("role", "group");
  tabs.setAttribute("aria-label", "Масштаб кода");
  for (const [name, title] of [["compare", "Фрагмент"], ["context", "Метод"], ["file", "Файл"]]) {
    if (name === "context" && !point.context_lines) continue;
    const tab = button(title, () => setView(pid, name));
    tab.dataset.view = name;
    tab.setAttribute("aria-pressed", String((current.view?.name || "compare") === name));
    tabs.append(tab);
  }
  tools.append(tabs);
  if (point.status !== "unchanged") {
    tools.append(button("Изменения файла", () => showDiff(loc.path, loc), "file-jump"));
  }
  codeArea.append(locator, tools, codeView(point, current.view));
  if (notes && !map.finished) {
    const hint = element("p", undefined, "note-hint");
    hint.append(element("kbd", "+"), document.createTextNode(" у строки или выделение текста — обсудить этот код"));
    codeArea.append(hint);
  }
  card.append(kind, heading, reasoning, codeArea);
  if (point.symbol_notes?.length) card.append(symbolNotes(point));
  const tests = [], related = [];
  for (const link of point.links) {
    (point.kind === "decision" && map.points[link.target].kind === "test" ? tests : related).push(link);
  }
  if (tests.length) card.append(testScenarios(tests));
  if (related.length) {
    const section = readerPanel("related-code", "related-title", "Связи в коде",
      "m9 15 6-6m-7 3-2 2a3.5 3.5 0 0 0 5 5l2-2m3-5 2-2a3.5 3.5 0 0 0-5-5l-2 2");
    const links = element("ul", undefined, "links");
    for (const link of related) {
      const li = element("li");
      const target = map.points[link.target];
      const jump = button("", () => go(link.target));
      jump.dataset.kind = target.kind;
      const meta = element("span", undefined, "link-meta");
      meta.append(element("span", labels[target.kind], "link-kind"), element("code", target.symbol));
      jump.append(element("strong", link.label), meta);
      li.append(jump);
      links.append(li);
    }
    section.append(links);
    card.append(section);
  }
  if (step >= 0 && step + 1 < map.route.length) {
    const next = map.route[step + 1];
    const forward = button("", () => go(next), "next-step");
    forward.append(element("span", `Далее · ${folio(step + 2)}`, "next-label"), element("strong", map.points[next].title));
    card.append(forward);
  }
  $("point").replaceChildren(card);
  markCurrentFile(loc.path);
  notes?.paint($("source"));
  $("back").hidden = current.depth === 0;
  if (!$("back").hidden) $("back").textContent = `← Назад: ${map.points[current.from]?.title || "предыдущая точка"}`;
  const position = map.route.indexOf(current.decision);
  $("route-count").textContent = position < 0 ? `${map.route.length}` : `${folio(position + 1)} / ${folio(map.route.length)}`;
  $("route").querySelector(".route-branch")?.remove();
  for (const item of $("route").querySelectorAll("button")) {
    if (item.dataset.point !== current.decision) { item.removeAttribute("aria-current"); continue; }
    item.setAttribute("aria-current", "step");
    if (step < 0) {
      const branch = element("p", undefined, "route-branch");
      branch.setAttribute("aria-current", "location");
      branch.append(element("small", labels[point.kind]), element("span", point.title));
      item.after(branch);
    }
  }
  feedbackState();
  if (focusPoint) heading.focus({preventScroll: true});
}

function captureView() {
  const cases = [...$("point").querySelectorAll(".test-case")].map((el) => {
    const scope = `test-code-${el.dataset.test}`;
    return {id: el.dataset.test, open: el.open, selection: notes?.active.get(scope),
      scroll: $(scope)?.scrollTop || 0, left: $(scope)?.scrollLeft || 0};
  });
  return {
    view: current.view, side: current.side, scroll: window.scrollY, summaryOpen: $("toggle-summary").getAttribute("aria-expanded") === "true",
    selection: notes?.active.get("source"), cases,
    declarations: [...$("point").querySelectorAll(".symbol-note[open]")].map((el) => el.id),
    codeScroll: $("source")?.scrollTop || 0, codeLeft: $("source")?.scrollLeft || 0,
    paneScroll: [...$("source").querySelectorAll(".version")].map((pane) => pane.scrollLeft),
  };
}

function freeze() {
  if (current) saved.set(current.key, captureView());
}

function restore(state, initial = false) {
  const past = saved.get(state.key);
  current = {...state, view: past?.view, side: past?.side};
  for (const scope of notes?.active.keys() || []) {
    if (scope === "source" || scope.startsWith("test-code-")) notes.active.delete(scope);
  }
  if (past?.selection && notes?.drafts.has(past.selection.key)) notes.active.set("source", past.selection);
  if (initial || !map.finished) notice(map.finished ? "Ревью завершено." : "");
  setSummary(past?.summaryOpen ?? (state.depth === 0 && !smallScreen.matches));
  render(!initial);
  for (const c of past?.cases || []) {
    const el = $(`case-${c.id}`);
    if (!el) continue;
    if (c.selection && notes?.drafts.has(c.selection.key)) notes.active.set(`test-code-${c.id}`, c.selection);
    if (c.open) {
      el.open = true;
      mountTest(el).scrollTo(c.left, c.scroll);
    }
  }
  for (const id of past?.declarations || []) {
    const row = $(id);
    if (row) row.open = true;
  }
  window.scrollTo(0, past?.scroll || 0);
  $("source").scrollTop = past?.codeScroll || 0;
  $("source").scrollLeft = past?.codeLeft || 0;
  $("source").querySelectorAll(".version").forEach((pane, i) => { pane.scrollLeft = past?.paneScroll[i] || 0; });
  if (!past && state.test) {
    const el = $(`case-${state.test}`);
    if (el) { el.open = true; mountTest(el); el.scrollIntoView({block: "nearest"}); }
  }
  journal?.change();
}

function decisionFor(pid, preferred) {
  if (map.route.includes(pid)) return pid;
  // Shared helpers can be reached from multiple decisions. Keep the reader's branch if possible.
  for (const root of new Set([preferred, ...map.route])) {
    if (!root) continue;
    const queue = [root], seen = new Set(queue);
    for (const key of queue) for (const {target} of map.points[key].links) {
      if (target === pid) return root;
      if (!seen.has(target) && !map.route.includes(target)) { seen.add(target); queue.push(target); }
    }
  }
  return null;
}

const pointHash = (state) => state.test ? `#${state.pid}/${state.test}` : `#${state.pid}`;

function followFragment(initial = false) {
  if (!initial) freeze();
  const [requested, test] = location.hash.slice(1).split("/");
  const pid = Object.hasOwn(map.points, requested) ? requested : map.route[0];
  const point = map.points[pid];
  const state = {pid, key: initial ? 0 : nextEntry++, depth: initial ? 0 : current.depth + 1,
    from: current?.pid, decision: decisionFor(pid, current?.decision)};
  if (pid === requested && point.kind === "decision" &&
      point.links.some(({target}) => target === test && map.points[target].kind === "test")) {
    state.test = test;
  }
  history.replaceState(state, "", pointHash(state));
  restore(state, initial);
}

function go(pid, force = false) {
  if (smallScreen.matches) $("route-menu").open = false;
  if (current.pid === pid && !force) return;
  freeze();
  const state = {pid, key: nextEntry++, depth: current.depth + 1, from: current.pid,
    decision: decisionFor(pid, current.decision)};
  history.pushState(state, "", `#${pid}`);
  restore(state);
}

async function submitOutcome(outcome) {
  const body = JSON.stringify({outcome, comments: [], revision: journal?.revision});
  for (let attempt = 0; attempt < 2; attempt++) {
    try {
      return await request("submit", {method: "POST", headers: {"Content-Type": "application/json"}, body});
    } catch (error) {
      // The viewer may already have exited after accepting the outcome. Retry the
      // same receipt once, then keep the saved page read-only if still uncertain.
      if (error.status && error.status < 500 && error.status !== 404) throw error;
    }
  }
  return false;
}

async function submit(outcome) {
  if (busy) return;
  if (outcome === "cancelled" && notes?.unsent.length && !window.confirm("Отменить ревью и удалить неотправленные черновики?")) return;
  busy = true;
  feedbackState();
  try {
    if (archived) {
      await request("close", {method: "POST", headers: {"Content-Type": "application/json"}, body: "{}"});
      notice("Просмотр закрыт. Вкладку можно закрыть.");
      archived = false;
      return;
    }
    if (outcome === "drafts") {
      await notes.sendBatch();
      notice("Групповая отправка завершена. Ревью остаётся открытым.");
      return;
    }
    if (notes) {
      notes.finishing = "saving";
      notes.refresh();
      await journal.flush();
      // Until our POST starts, any closure came from another tab.
      if (notes.finished) return;
      notes.finishing = "submitting";
    }
    const confirmed = await submitOutcome(outcome);
    map.finished = true;
    finishCheck?.(confirmed?.check);
    if (notes) { notes.finished = true; notes.drafts.clear(); notes.refresh(); }
    notice(!confirmed ? `Результат не подтверждён. Обновите страницу или проверьте ревью по ID ${map.id}.`
      : outcome === "paused" ? `Ревью сохранено. Попросите агента: «Продолжи ревью ${map.id}».`
      : outcome === "cancelled" ? "Ревью отменено."
      : confirmed.check?.status === "interrupted" ? "Ревью завершено. Независимая проверка была прервана."
      : "Ревью завершено.");
  } catch (error) {
    if (map.saved && notes?.finishing && notes.finished) showClosedTab();
    else notice(error.message);
  } finally {
    busy = false;
    if (notes?.finishing) { notes.finishing = null; notes.refresh(); }
    feedbackState();
  }
}

async function init() {
  try {
    // A modal escapes its parent's inert state. Protect both surfaces until
    // restored views have loaded and the journal can accept the first edit.
    document.body.inert = diffDialog.inert = true;
    map = await request("map");
    const verified = map.binding_status === "verified";
    $("unverified-map").hidden = verified;
    archived = map.resumed && map.finished && !map.discussion?.live;
    $("resumed").hidden = !map.resumed;
    if (map.saved) {
      $("review-id").hidden = false;
      $("review-id").textContent = `ID: ${map.id}`;
    }
    if (map.discussion && typeof LineNotes !== "undefined") {
      if (!map.finished) journal = new ReaderJournal(map.id, map.discussion.reader);
      notes = new LineNotes(map.discussion, (update) => {
        feedbackState();
        if (update?.finished) {
          finishCheck?.(update.check);
          if (map.saved && notes.finishing !== "submitting") showClosedTab();
        }
        journal?.change();
      }, () => journal.flush());
    }
    $("map-title").textContent = map.title;
    document.title = `${map.title} · Review Map`;
    if (map.summary) {
      $("problem").textContent = map.summary.problem;
      $("outcome").textContent = map.summary.outcome;
      $("toggle-summary").hidden = false;
    } else {
      $("overview-label").textContent = "Карта ревью";
    }
    $("route-menu").open = !smallScreen.matches;
    smallScreen.addEventListener("change", (e) => {
      $("route-menu").open = !e.matches;
      setSummary($("toggle-summary").getAttribute("aria-expanded") === "true");
    });
    const target = map.snapshot.target === "worktree" ? "worktree" : map.snapshot.target.slice(0, 8);
    const binding = verified ? "Привязки сверены со снимком" : "Привязки не проверены";
    $("snapshot-caption").textContent = `${map.snapshot.base.slice(0, 8)} → ${target} · ${binding}`;
    for (const [i, pid] of map.route.entries()) {
      const p = map.points[pid], link = button("", () => go(pid));
      const number = element("span", folio(i + 1), "stop-number");
      number.setAttribute("aria-hidden", "true");
      const label = element("span", undefined, "stop-copy");
      label.append(element("strong", p.title), element("code", `${basename(p.focus.path)}:${p.focus.start_line}`));
      link.append(number, label);
      link.dataset.point = pid;
      $("route").append(link);
    }
    buildFileTree(map.snapshot.changes);
    if (map.snapshot.omitted_paths) {
      $("omitted-files").textContent = `Неподдерживаемые пути: ${map.snapshot.omitted_paths}`;
      $("omitted-files").hidden = false;
    }
    $("layout").hidden = false;
    $("atlas-toggle").hidden = false;
    history.scrollRestoration = "manual";
    await restoreReading(map.discussion?.reader?.position);
    if (journal) {
      journal.start(map.discussion.reader.position);
      document.addEventListener("scroll", () => journal.change(180), true);
      window.addEventListener("scroll", () => journal.change(180));
      document.addEventListener("toggle", () => journal.change(80), true);
      window.addEventListener("pagehide", () => journal.change());
    }
    document.body.inert = diffDialog.inert = false;
    finishCheck = watchReviewCheck(map.check, map.discussion?.live);
    if (notes) notes.watch();
    else notice("Карта открыта старым сервером. Открой новое ревью, чтобы комментировать строки.");
  } catch (error) {
    document.body.inert = false;
    $("layout").hidden = true;
    $("submit").disabled = $("cancel").disabled = $("pause").disabled = $("send-drafts").disabled = true;
    notice(`Не удалось открыть ревью: ${error.message}`);
  }
}

function showClosedTab() {
  const panel = $("closed-tab");
  if (!panel.hidden) return;
  panel.hidden = false;
  panel.textContent = `В этой вкладке ревью закрыто. Попросите агента: «Продолжи ревью ${map.id}».`;
  // The server may not have received this tab's latest text. Keep it copyable
  // even when the expired link can no longer load the associated patch.
  const drafts = notes.unsent;
  if (drafts.length) {
    const copy = element("details");
    copy.append(element("summary", `Скопируйте черновики этой вкладки перед закрытием · ${drafts.length}`));
    for (const draft of drafts) {
      copy.append(element("strong", `${draft.anchor.path} · ${notes.label(draft.anchor)}`), element("pre", draft.text));
    }
    panel.append(copy);
    if (diffDialog.open) diffDialog.close();
    panel.scrollIntoView({block: "center"});
  }
}

window.addEventListener("popstate", (event) => {
  if (!map || !event.state || !Object.hasOwn(map.points, event.state.pid)) return;
  freeze();
  restore(event.state);
});
window.addEventListener("hashchange", () => {
  if (!current || (history.state?.key === current.key && location.hash === pointHash(history.state))) return;
  followFragment();
});
$("back").addEventListener("click", () => history.back());
$("atlas-toggle").addEventListener("click", () => {
  const toggle = $("atlas-toggle");
  const open = toggle.getAttribute("aria-expanded") !== "true";
  toggle.setAttribute("aria-expanded", String(open));
  toggle.title = open ? "Скрыть путеводитель" : "Показать путеводитель";
  $("layout").classList.toggle("code-only", !open);
});
$("inventory").addEventListener("toggle", () => {
  if ($("inventory").open) $("inventory").scrollIntoView({block: "nearest", inline: "nearest"});
});
$("toggle-summary").addEventListener("click", () => {
  setSummary($("toggle-summary").getAttribute("aria-expanded") !== "true");
  journal?.change();
});
$("submit").addEventListener("click", () => submit("done"));
$("send-drafts").addEventListener("click", () => submit("drafts"));
$("pause").addEventListener("click", () => { $("actions").open = false; submit("paused"); });
$("cancel").addEventListener("click", () => { $("actions").open = false; submit("cancelled"); });
document.addEventListener("click", (event) => { if (!$("actions").contains(event.target)) $("actions").open = false; });
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && $("actions").open) { $("actions").open = false; $("actions").querySelector("summary").focus(); }
});
const diffDialog = $("diff-dialog");
$("close-diff").addEventListener("click", () => diffDialog.close());
diffDialog.addEventListener("close", () => { diffRequest++; journal?.change(); });
if (!("closedBy" in diffDialog)) {
  // Browsers without closedby="any" deliver backdrop clicks to the dialog itself.
  const onBackdrop = (event) => {
    if (event.target !== diffDialog) return false;
    const {left, right, top, bottom} = diffDialog.getBoundingClientRect();
    return event.clientX < left || event.clientX >= right || event.clientY < top || event.clientY >= bottom;
  };
  let pressedOnBackdrop = false;
  diffDialog.addEventListener("pointerdown", (event) => { pressedOnBackdrop = onBackdrop(event); });
  diffDialog.addEventListener("click", (event) => {
    if (pressedOnBackdrop && onBackdrop(event)) diffDialog.close();
    pressedOnBackdrop = false;
  });
}
$("patch-hunks").addEventListener("click", () => setPatchMode(false));
$("patch-full").addEventListener("click", () => setPatchMode(true));
$("prev-page").addEventListener("click", () => { fileDiff.page--; drawFilePage(); journal?.change(); });
$("next-page").addEventListener("click", () => { fileDiff.page++; drawFilePage(); journal?.change(); });
init();
