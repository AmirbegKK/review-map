"use strict";

const armedRange = ".extend-range[aria-pressed=true]";

function setRangeMode(toggle, enabled) {
  toggle.setAttribute("aria-pressed", String(enabled));
  toggle.textContent = enabled ? "Нажми последнюю строку" : "Диапазон";
}

// The same immutable source range is one conversation, whichever view displayed it.
class LineNotes {
  constructor(state, changed, saveDrafts) {
    this.live = state.live;
    this.limit = state.limit;
    this.finished = state.finished;
    this.cursor = state.cursor;
    this.changed = changed;
    this.saveDrafts = saveDrafts;
    this.messages = new Map();
    this.drafts = new Map();
    this.active = new Map();
    this.collapsed = new Set();
    this.controller = new AbortController();
    for (const draft of state.reader?.drafts || []) {
      const key = this.key(draft.anchor);
      this.drafts.set(key, {...draft, key});
    }
    this.ingest(state.messages);
    document.addEventListener("click", (ev) => {
      const pin = ev.target.closest("button.line-pin");
      if (pin) this.pick(pin, ev.shiftKey);
    });
    document.addEventListener("selectionchange", () => this.offerSelection());
    window.addEventListener("pagehide", () => this.controller.abort());
    window.addEventListener("pageshow", () => {
      if (!this.finished && this.controller.signal.aborted) {
        this.controller = new AbortController();
        this.watch();
      }
    });
  }

  key(a) { return JSON.stringify([a.path, a.side, a.start_line, a.end_line, ...(a.columns || [])]); }
  side(s) { return s === "old" ? "Было" : "Стало"; }
  range(a) { return a.start_line === a.end_line ? `${a.start_line}` : `${a.start_line}–${a.end_line}`; }
  label(a) { return `${this.side(a.side)} · стр. ${this.range(a)}`; }
  get unsent() { return [...this.drafts.values()].filter((d) => d.text.trim()); }
  get sending() { return [...this.drafts.values()].some((d) => d.sending); }

  get full() {
    const sent = [...this.messages.values()].filter((m) => m.role === "user").length;
    return sent + this.unsent.length >= this.limit;
  }

  canWrite(draft) {
    if (draft?.text.trim() || !this.full) return true;
    notice(`Лимит ревью — ${this.limit} комментариев вместе с черновиками. Можно изменить или удалить черновик.`);
    return false;
  }

  // One margin entry per source anchor, even if the conversation has several replies.
  index() {
    const threads = new Map();
    const answered = new Set([...this.messages.values()].map((m) => m.reply_to));
    for (const m of [...this.messages.values()].sort((a, b) => a.seq - b.seq)) {
      if (m.role !== "user") continue;
      const key = this.key(m.anchor);
      if (!threads.has(key)) threads.set(key, {key, anchor: m.anchor, point_id: m.point_id, text: m.text, state: this.live ? "answered" : "saved"});
      if (this.live && !answered.has(m.id)) threads.get(key).state = "sent";
    }
    if (!this.finished) for (const d of this.unsent) {
      if (!threads.has(d.key)) threads.set(d.key, {key: d.key, anchor: d.anchor, point_id: d.point_id, text: d.text});
      threads.get(d.key).state = "draft";
    }
    return [...threads.values()];
  }

  reveal(root, item) {
    const a = item.anchor;
    if (root?.dataset.notePath !== a.path) return false;
    for (let n = a.start_line; n <= a.end_line; n++) if (!this.findPin(root, a.side, n)) return false;
    root.querySelector(`.side-picker button[data-side="${a.side}"]`)?.click();
    this.collapsed.delete(item.key);
    const draft = this.drafts.get(item.key);
    if (draft && !this.finished) this.select(root, a.side, a.start_line, a.end_line, {columns: a.columns, quote: draft.quote});
    else this.paint(root);
    const block = [...root.querySelectorAll(".thread")].find((el) => el.dataset.key === item.key);
    if (!block) return false;
    (block.querySelector("textarea") || block).focus({preventScroll: true});
    block.scrollIntoView({block: "center", inline: "nearest"});
    return true;
  }

  ingest(messages) {
    let changed = false;
    for (const message of messages) {
      const k = this.key(message.anchor);
      const draft = this.drafts.get(k);
      if (draft?.id === message.id) draft.attempt = {text: message.text, kind: message.kind};
      if (draft?.id === message.id && draft.text.trim() === message.text && draft.kind === message.kind) {
        this.drafts.delete(k);
        for (const [scope, a] of this.active) if (a.key === k) this.active.delete(scope);
        changed = true;
      }
      if (this.messages.has(message.id)) continue;
      this.messages.set(message.id, message);
      if (message.role === "agent") this.collapsed.delete(k);
      changed = true;
    }
    return changed;
  }

  async watch() {
    const signal = this.controller.signal;
    let delay = 600;
    while (!this.finished && !signal.aborted) {
      try {
        const update = await request(`discussion?after=${this.cursor}&wait=1`, {signal});
        if (signal.aborted || this.finished) return;
        this.cursor = update.cursor;
        this.finished = update.finished;
        if (this.ingest(update.messages) || this.finished) this.refresh(update);
        delay = 600;
      } catch (error) {
        if (signal.aborted || this.finished) return;
        // A pause revokes the old URL. A tab between polls can miss the final update.
        if (error.status === 404) {
          this.finished = true;
          this.refresh({finished: true});
          return;
        }
        await new Promise((resolve) => setTimeout(resolve, delay));
        delay = Math.min(delay * 2, 8000);
      }
    }
  }

  pin(n, side, sign = "") {
    const el = element("button", undefined, "line-pin");
    el.type = "button";
    el.dataset.n = String(n);
    el.dataset.side = side;
    el.setAttribute("aria-label", `Обсудить строку ${n}, ${this.side(side)}`);
    el.title = `Обсудить строку ${n}. Shift-клик — выбрать диапазон.`;
    el.textContent = String(n);
    el.dataset.sign = sign;
    return el;
  }

  findPin(root, side, n) {
    return root.querySelector(`.line-pin[data-side="${side}"][data-n="${n}"]`);
  }

  highlight(root, anchor) {
    if (!anchor.columns || !window.CSS?.highlights) return;
    const offset = (code, column) => {
      let left = Math.max(0, column - Number(code.dataset.indent || 0));
      const walker = document.createTreeWalker(code, NodeFilter.SHOW_TEXT);
      let last;
      while (walker.nextNode()) {
        const node = walker.currentNode;
        if (node.parentElement.closest(".end-note")) continue;
        last = node;
        const chars = Array.from(node.data);
        if (left <= chars.length) return [node, chars.slice(0, left).join("").length];
        left -= chars.length;
      }
      return last && [last, last.length];
    };
    for (let n = anchor.start_line; n <= anchor.end_line; n++) {
      const code = this.findPin(root, anchor.side, n)?.closest(".line, .patch-row").querySelector("code");
      if (!code) continue;
      const start = offset(code, n === anchor.start_line ? anchor.columns[0] : 0);
      const end = offset(code, n === anchor.end_line ? anchor.columns[1] : Infinity);
      if (!start || !end) continue;
      const range = document.createRange();
      range.setStart(...start); range.setEnd(...end);
      root._noteRanges.push(range);
    }
  }

  select(root, side, first, last, {columns, quote, extend = false} = {}) {
    if (this.finishing || this.finished) return;
    const lo = Math.min(first, last), hi = Math.max(first, last);
    if (hi - lo >= 50) { notice("Для одного комментария выбери до 50 строк."); return; }
    const anchor = {path: root.dataset.notePath, side, start_line: lo, end_line: hi};
    if (columns) anchor.columns = columns;
    const key = this.key(anchor);
    if (![...this.messages.values()].some((m) => this.key(m.anchor) === key)) {
      for (let i = lo; i <= hi; i++) {
        if (!this.findPin(root, side, i)) { notice("Выбери непрерывный фрагмент одной версии файла."); return; }
      }
    }
    const toggle = root.querySelector(armedRange);
    if (toggle) setRangeMode(toggle, false);
    const previous = this.active.get(root.id);
    const previousDraft = this.drafts.get(previous?.key);
    const carry = extend && previousDraft && !previousDraft.sending && !this.drafts.has(key);
    if (!this.canWrite(carry ? previousDraft : this.drafts.get(key))) return;
    if (!this.drafts.has(key)) {
      this.drafts.set(key, {
        anchor, key, quote, id: crypto.randomUUID().replaceAll("-", ""), point_id: root.dataset.point || null,
        text: carry ? previousDraft.text : "", kind: carry ? previousDraft.kind : "question",
      });
      if (carry) this.drafts.delete(previous.key);
    }
    // The same source can be visible in a decision and a test. A draft has one editor.
    for (const [scope, active] of this.active) if (active.key === key && scope !== root.id) this.active.delete(scope);
    this.active.set(root.id, {key, anchor, pivot: first});
    this.collapsed.delete(key);
    this.refresh();
    const form = [...root.querySelectorAll(".thread")].find((el) => el.dataset.key === key);
    form?.querySelector("textarea")?.focus();
  }

  pick(pin, shift) {
    const root = pin.closest("[data-note-path]");
    if (!root) return;
    const side = pin.dataset.side, n = Number(pin.dataset.n);
    const a = this.active.get(root.id);
    if (this.finished) {
      for (const m of this.messages.values()) {
        if (m.anchor.path === root.dataset.notePath && m.anchor.side === side && m.anchor.end_line === n) {
          this.collapsed.delete(this.key(m.anchor));
        }
      }
      this.refresh();
      return;
    }
    const extend = (shift || root.querySelector(armedRange)) && a?.anchor.path === root.dataset.notePath && a.anchor.side === side;
    if (!extend) {
      const anchored = [...this.unsent, ...this.messages.values()].filter(({anchor}) =>
        anchor.path === root.dataset.notePath && anchor.side === side && anchor.end_line === n);
      for (const item of anchored) this.collapsed.delete(this.key(item.anchor));
      if (anchored.length) {
        const first = anchored[0];
        if (first.role && this.full) {
          this.paint(root);
          return;
        }
        this.select(root, side, first.anchor.start_line, n, {columns: first.anchor.columns, quote: first.selection || first.quote});
        return;
      }
    }
    this.select(root, side, extend ? a.pivot : n, n, {extend});
  }

  offerSelection() {
    const selection = window.getSelection();
    const endpoint = (node, offset) => {
      const code = (node?.nodeType === Node.TEXT_NODE ? node.parentElement : node)?.closest("code");
      const line = code?.closest(".line, .patch-row");
      if (!line) return null;
      const pins = [...line.querySelectorAll(".line-pin")];
      const before = document.createRange();
      before.selectNodeContents(code); before.setEnd(node, offset);
      const fragment = before.cloneContents();
      fragment.querySelectorAll(".end-note").forEach((el) => el.remove());
      const indent = Number(code.dataset.indent || 0);
      const column = indent + Array.from(fragment.textContent).length;
      return pins.length ? {line, pins, code, indent, column, root: line.closest("[data-note-path]")} : null;
    };
    const r = selection?.rangeCount && !selection.isCollapsed ? selection.getRangeAt(0) : null;
    const start = r && endpoint(r.startContainer, r.startOffset);
    const end = r && endpoint(r.endContainer, r.endOffset);
    let offer = null;
    if (!this.finishing && !this.finished && !selection.isCollapsed && start?.root && start.root === end?.root) {
      const side = ["new", "old"].find((s) => start.pins.some((p) => p.dataset.side === s) && end.pins.some((p) => p.dataset.side === s));
      if (side) {
        const first = Number(start.pins.find((p) => p.dataset.side === side).dataset.n);
        const last = Number(end.pins.find((p) => p.dataset.side === side).dataset.n);
        const lo = Math.min(first, last), hi = Math.max(first, last);
        if (hi - lo < 50 && (lo !== hi || start.column < end.column)) {
          const parts = [];
          for (let i = lo; i <= hi; i++) {
            const code = this.findPin(start.root, side, i)?.closest(".line, .patch-row").querySelector("code");
            if (!code) break;
            const clone = code.cloneNode(true);
            clone.querySelector(".end-note")?.remove();
            const chars = Array.from(clone.textContent);
            const indent = Number(code.dataset.indent || 0);
            parts.push(chars.slice(i === lo ? start.column - indent : 0, i === hi ? end.column - indent : undefined).join(""));
          }
          if (parts.length === hi - lo + 1) offer = {
            root: start.root, side, lo, hi, line: end.line, columns: [start.column, end.column],
            quote: parts.join("\n").slice(0, 2400),
          };
        }
      }
    }
    const old = document.querySelector(".selection-action");
    if (offer && old?._line === offer.line && old._lo === offer.lo && old._side === offer.side && old._cols === String(offer.columns)) return;
    old?.remove();
    if (!offer) return;
    const action = button(`Обсудить ${offer.lo === offer.hi ? `строку ${offer.lo}` : `строки ${offer.lo}–${offer.hi}`}`, () => {
      window.getSelection().removeAllRanges();
      action.remove();
      this.select(offer.root, offer.side, offer.lo, offer.hi, offer);
    }, "selection-action");
    action._line = offer.line; action._lo = offer.lo; action._side = offer.side; action._cols = String(offer.columns);
    action.addEventListener("mousedown", (e) => e.preventDefault());
    offer.line.after(action);
  }

  refresh(update) {
    for (const root of document.querySelectorAll("[data-note-path]")) this.paint(root);
    this.changed(update);
  }

  paint(root) {
    root._noteRanges = [];
    const path = root.dataset.notePath;
    const active = this.active.get(root.id);
    const entries = new Map();
    const entry = (anchor) => {
      const k = this.key(anchor);
      if (!entries.has(k)) entries.set(k, {key: k, anchor, messages: []});
      return entries.get(k);
    };
    for (const m of [...this.messages.values()].sort((a, b) => a.seq - b.seq)) {
      if (m.anchor.path === path) entry(m.anchor).messages.push(m);
    }
    for (const d of this.unsent) if (d.anchor.path === path) entry(d.anchor);
    if (active?.anchor.path === path && !this.finished) entry(active.anchor);
    const blocks = new Map([...root.querySelectorAll(".thread")].map((el) => [el.dataset.key, el]));
    for (const pin of root.querySelectorAll(".has-note, .selected-pin")) pin.classList.remove("has-note", "selected-pin");
    for (const row of root.querySelectorAll(".marked-range")) row.classList.remove("marked-range");
    for (const t of entries.values()) {
      const a = t.anchor, pin = this.findPin(root, a.side, a.end_line);
      if (!pin) continue;
      const draft = this.drafts.get(t.key);
      if (t.messages.length || draft?.text) pin.classList.add("has-note");
      const editing = active?.key === t.key && draft && !this.finished;
      if (editing) {
        pin.classList.add("selected-pin");
        for (let i = a.start_line; i <= a.end_line; i++) {
          this.findPin(root, a.side, i)?.closest(".line, .patch-row").classList.add("marked-range");
        }
      }
      if (!editing && (this.collapsed.has(t.key) || !t.messages.length)) continue;
      this.highlight(root, a);
      let block = blocks.get(t.key);
      if (!block) {
        block = element("section", undefined, "thread");
        block.tabIndex = -1;
        block.dataset.key = t.key;
        block.setAttribute("aria-label", `Обсуждение: ${this.label(a)}`);
        const head = element("div", undefined, "thread-head");
        head.append(element("strong", this.label(a)), button("Свернуть", () => {
          if (this.active.get(root.id)?.key === t.key) this.active.delete(root.id);
          this.collapsed.add(t.key);
          this.refresh();
          pin.focus({preventScroll: true});
        }, "quiet"));
        const log = element("div", undefined, "thread-log");
        log.setAttribute("role", "log");
        log.setAttribute("aria-live", "polite");
        block.append(head);
        const quote = t.messages[0]?.selection || this.drafts.get(t.key)?.quote;
        if (quote) block.append(element("code", quote.length > 160 ? quote.slice(0, 159) + "…" : quote, "thread-quote"));
        block.append(log, element("div", undefined, "thread-foot"));
        pin.closest(".line, .patch-row").after(block);
      }
      blocks.delete(t.key);
      const log = block.querySelector(".thread-log");
      const order = t.messages.map((m) => m.id).join(":");
      if (log.dataset.order !== order) {
        log.dataset.order = order;
        log.replaceChildren(...t.messages.map((m) => {
          const bubble = element("div", undefined, `message ${m.role}`);
          bubble.append(element("strong", m.role === "agent" ? "Агент" : m.kind === "change" ? "Вы · правка" : "Вы"), prose("p", m.text));
          return bubble;
        }));
      }
      const foot = block.querySelector(".thread-foot");
      let mode = this.finished ? "finished" : "read";
      if (editing) mode = draft.sending || this.finishing ? "sending" : "edit";
      if (foot.dataset.mode !== mode) {
        foot.dataset.mode = mode;
        foot.replaceChildren();
        if (editing) this.form(foot, root, t);
        if (mode === "read") {
          const status = element("span", "", "thread-status");
          foot.append(status, button(this.drafts.get(t.key)?.text ? "Продолжить черновик" : "Уточнить", () => {
            this.select(root, a.side, a.start_line, a.end_line, {columns: a.columns, quote: t.messages[0]?.selection});
          }, "quiet"));
        }
      }
      const status = foot.querySelector(".thread-status");
      if (status) {
        const waiting = t.messages.some((m) => m.role === "user" && !t.messages.some((r) => r.reply_to === m.id));
        status.textContent = this.live ? (waiting ? "Отправлено агенту" : "") : "Сохранено в локальном ревью";
      }
    }
    for (const block of blocks.values()) block.remove();
    if (window.CSS?.highlights) {
      const ranges = [...document.querySelectorAll("[data-note-path]")].flatMap((el) => el._noteRanges || []);
      CSS.highlights.set("review-note", new Highlight(...ranges));
    }
  }

  form(foot, root, thread) {
    const d = this.drafts.get(thread.key);
    if (!d) return;
    const form = element("form", undefined, "inline-form");
    const input = element("textarea");
    input.rows = 2; input.maxLength = 2000; input.value = d.text;
    input.enterKeyHint = this.live ? "send" : "done";
    input.setAttribute("aria-label", `Комментарий: ${this.label(d.anchor)}`);
    input.placeholder = this.live ? "Вопрос или замечание к этому коду…" : "Комментарий к этому коду…";
    const hint = element("small", `Enter — ${this.live ? "отправить" : "сохранить"} · Shift+Enter — новая строка`, "muted");
    hint.id = `comment-keys-${d.id}`;
    input.setAttribute("aria-describedby", hint.id);
    const controls = element("div", undefined, "inline-controls");
    const kind = element("select");
    kind.setAttribute("aria-label", "Тип комментария");
    kind.add(new Option("Вопрос", "question")); kind.add(new Option("Правка", "change"));
    kind.value = d.kind;
    // Choosing an end line is a gesture in this editor, not part of a saved draft.
    const extend = button("", () => setRangeMode(extend, true), "quiet extend-range");
    setRangeMode(extend, false);
    const discard = button("Отменить", () => {
      this.drafts.delete(thread.key); this.active.delete(root.id); this.refresh();
    }, "quiet");
    const send = element("button", this.live ? "Отправить" : "Сохранить", "primary");
    send.type = "submit";
    const error = element("p", d.error || "", "inline-error");
    error.setAttribute("role", "alert");
    const explain = button("Объяснить код", () => {
      if (!this.canWrite(d)) return;
      d.text = "Что делает выделенный код и почему здесь выбрано это решение?";
      d.kind = "question"; kind.value = d.kind; input.value = d.text;
      form.requestSubmit();
    }, "quiet");
    const state = () => {
      const locked = Boolean(d.sending || this.finishing);
      input.disabled = kind.disabled = extend.disabled = discard.disabled = locked;
      send.disabled = !d.text.trim() || locked;
      explain.hidden = !this.live || Boolean(d.text.trim()) || locked;
    };
    kind.onchange = () => { d.kind = kind.value; this.changed(); };
    // Another visible editor may have taken the last slot since this one was opened.
    input.onbeforeinput = (ev) => { if (!this.canWrite(d)) ev.preventDefault(); };
    input.oninput = () => { d.text = input.value; d.error = ""; error.textContent = ""; state(); this.changed(); };
    input.onkeydown = (ev) => {
      if (ev.key !== "Enter" || ev.shiftKey || ev.altKey || ev.isComposing || ev.keyCode === 229) return;
      ev.preventDefault();
      if (!ev.repeat && !send.disabled) form.requestSubmit(send);
    };
    form.onsubmit = (ev) => {
      ev.preventDefault();
      this.send(d);
    };
    state();
    controls.append(kind, explain, extend, discard, send);
    form.append(input, controls, hint, error); foot.append(form);
  }

  async sendBatch() {
    // Keep an edit made while an earlier request is in flight for the next submission.
    const queue = this.unsent.map((draft) => ({draft, text: draft.text, kind: draft.kind}));
    for (const {draft, text, kind} of queue) {
      if (this.drafts.get(draft.key) !== draft || draft.text !== text || draft.kind !== kind || draft.sending) continue;
      if (!await this.send(draft)) throw new Error(draft.error || "Черновик не отправлен.");
    }
  }

  async send(d) {
    if (d.sending || !d.text.trim() || this.finished || this.finishing) return false;
    const text = d.text.trim();
    // A missing receipt is not proof of failure. Only an identical retry may reuse its ID.
    if (d.attempt && (d.attempt.text !== text || d.attempt.kind !== d.kind)) {
      d.id = crypto.randomUUID().replaceAll("-", "");
    }
    d.attempt = {text, kind: d.kind};
    d.sending = true;
    this.refresh();
    try {
      // Persist the attempt ID before delivery, so a lost response can be retried after restart.
      await this.saveDrafts();
      const data = await request("messages", {
        method: "POST", headers: {"Content-Type": "application/json"},
        body: JSON.stringify({id: d.id, point_id: d.point_id, anchor: d.anchor, ...d.attempt}),
      });
      this.ingest([data.message]);
      this.collapsed.delete(d.key);
      return true;
    } catch (err) {
      d.error = err.message;
      return false;
    } finally {
      d.sending = false;
      this.refresh();
    }
  }
}
