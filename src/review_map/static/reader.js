"use strict";

// Keep one write in flight. A newer keystroke replaces only the queued copy.
// The tab buffer bridges a reload before SQLite has confirmed the last edit.
class ReaderJournal {
  constructor(id, reader) {
    this.key = `review-map:${id}`;
    this.revision = reader.revision;
    this.label = $("save-state");
    this.label.onclick = () => this.flush().catch(() => {});
    try {
      const buffer = JSON.parse(sessionStorage.getItem(this.key));
      if (buffer && (buffer.base === this.revision || (buffer.sent && buffer.sent.change_id === reader.change_id))) {
        // The previous page may still deliver this exact request after the reload.
        if (buffer.base === this.revision) this.sent = buffer.sent;
        Object.assign(reader, buffer.latest);
        this.recovered = true;
      }
    } catch { /* Storage is optional; the server remains authoritative. */ }
    this.status("Открываю…");
  }

  status(text, error = "") {
    this.label.textContent = text;
    this.label.disabled = !error;
    this.label.title = error || "Код, заметки и место чтения сохраняются на этом устройстве";
  }

  buffer() {
    try {
      if (this.latest) sessionStorage.setItem(this.key, JSON.stringify({
        base: this.revision, sent: this.sent, latest: this.latest,
      }));
      else sessionStorage.removeItem(this.key);
    } catch { /* Private browsing may disable storage. */ }
  }

  change(delay = 0) {
    clearTimeout(this.timer);
    if (!this.ready || notes.finished || notes.finishing) return;
    if (delay) this.timer = setTimeout(() => this.change(), delay);
    else this.flush().catch(() => {});
  }

  state() {
    return {
      position: readingPosition(),
      drafts: notes.unsent.map(({id, anchor, point_id, text, kind, quote, attempt}) =>
        ({id, anchor, point_id, text, kind, quote, attempt})),
    };
  }

  start(position) {
    this.ready = true;
    if (this.recovered || current.pid !== position?.pid) this.change();
    else {
      this.content = JSON.stringify(this.state());
      this.status("Сохранено");
    }
  }

  async flush() {
    clearTimeout(this.timer);
    const state = this.state();
    const content = JSON.stringify(state);
    if (content !== this.content) {
      this.content = content;
      this.latest = {...state, change_id: crypto.randomUUID().replaceAll("-", "")};
      this.buffer();
    }
    if (!this.writing && this.latest) {
      this.writing = this.drain().finally(() => { this.writing = null; });
    }
    return this.writing;
  }

  async drain() {
    this.status("Сохраняю…");
    try {
      while (this.latest) {
        if (!this.sent) {
          this.sent = {...this.latest, revision: this.revision + 1};
          this.buffer();
        }
        const body = JSON.stringify(this.sent);
        const answer = await request("reader", {
          method: "POST", headers: {"Content-Type": "application/json"}, body,
          keepalive: new Blob([body]).size < 60000,
        });
        this.revision = answer.revision;
        if (this.sent.change_id === this.latest.change_id) this.latest = null;
        this.sent = null;
        this.buffer();
      }
      this.status("Сохранено");
    } catch (error) {
      // Rejected input can be corrected; an uncertain delivery must retry the exact request.
      if (error.status === 400 || error.status === 413) this.sent = null;
      this.buffer();
      this.status("Не сохранено · повторить", error.message);
      throw error;
    }
  }
}

function readingPosition() {
  const {scroll, codeScroll, codeLeft, paneScroll, summaryOpen, cases, declarations} = captureView();
  const editors = {};
  for (const [scope, active] of notes.active) {
    const draft = notes.drafts.get(active.key);
    if (draft?.text.trim()) editors[scope] = draft.id;
  }
  const patch = $("diff-dialog").open && fileDiff ? {
    path: fileDiff.path, full: fileDiff.full, page: fileDiff.page, scroll: $("dialog-code").scrollTop,
    left: $("dialog-code").scrollLeft,
  } : null;
  return {
    pid: current.pid, decision: current.decision, side: current.side, view: current.view?.name || "compare",
    scroll, codeScroll, codeLeft, paneScroll, summaryOpen, editors, declarations,
    cases: cases.filter((c) => c.open).map(({id, scroll, left}) => ({id, scroll, left})), patch,
  };
}

async function restoreReading(pos) {
  const [requested, test] = location.hash.slice(1).split("/");
  if (!pos || (requested && requested !== pos.pid) || (test && !pos.cases.some((c) => c.id === test))) {
    followFragment(true);
    return;
  }
  const selection = (scope) => {
    const d = notes.unsent.find((draft) => draft.id === pos.editors[scope]);
    return d && {key: d.key, anchor: d.anchor, pivot: d.anchor.start_line};
  };
  const view = {name: pos.view};
  if (view.name !== "compare") {
    view.data = await request(`detail?${new URLSearchParams({point: pos.pid, view: view.name})}`);
  }
  const state = {pid: pos.pid, key: 0, depth: 0, decision: decisionFor(pos.pid, pos.decision), test};
  saved.set(0, {
    ...pos, view, selection: selection("source"),
    cases: pos.cases.map((c) => ({...c, open: true, selection: selection(`test-code-${c.id}`)})),
  });
  history.replaceState(state, "", pointHash(state));
  restore(state, true);
  if (pos.patch) {
    const active = selection("dialog-code");
    if (active) notes.active.set("dialog-code", active);
    const file = await showDiff(pos.patch.path);
    if (file && current.key === state.key) {
      file.page = Math.max(0, Math.min(file.pages.length - 1, pos.patch.page));
      if (pos.patch.full) await setPatchMode(true);
      else drawFilePage();
      $("dialog-code").scrollTo(pos.patch.left, pos.patch.scroll);
    }
  }
}
