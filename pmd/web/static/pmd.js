/* PM Dash page behaviour. No framework, no build step (Detailed Design Part 1 §3).
 *
 * Forms: every POST form is sent with fetch and PMD's own header, which the guard
 * requires (Design §9-2). A page on another site cannot add that header.
 */
(function () {
  "use strict";
  var $$ = function (sel, root) { return Array.prototype.slice.call((root || document).querySelectorAll(sel)); };
  const scopeStorage = "pmd-project";
  const scope = document.body.dataset.projectScope;
  const page = new URL(location.href);
  const projectChoices = () => $$("[data-project-choice]");

  function rememberScope(key) {
    try {
      if (key) localStorage.setItem(scopeStorage, key);
      else localStorage.removeItem(scopeStorage);
    } catch {}
  }

  if (page.searchParams.has("p") || scope) {
    rememberScope(scope);
  } else {
    let remembered;
    try { remembered = localStorage.getItem(scopeStorage); } catch {}
    if (remembered && projectChoices().some(link => link.dataset.projectChoice === remembered)) {
      page.searchParams.set("p", remembered);
      location.replace(page.href);
      return;
    }
    if (remembered) rememberScope("");
  }

  function applyScope() {
    const key = document.body.dataset.projectScope;
    if (!key) return;
    for (const el of $$('a[href]:not([data-project-choice]), form')) {
      const attr = el instanceof HTMLFormElement ? "action" : "href";
      const target = el.getAttribute(attr);
      if (target?.startsWith("#")) continue;
      const url = new URL(target || location.href, location.href);
      if (url.origin !== location.origin || !["http:", "https:"].includes(url.protocol)) continue;
      if (!url.searchParams.has("p")) url.searchParams.set("p", key);
      el.setAttribute(attr, url.pathname + url.search + url.hash);
      if (el instanceof HTMLFormElement && el.method === "get" && !el.elements.namedItem("p")) {
        const field = document.createElement("input");
        field.type = "hidden";
        field.name = "p";
        field.value = url.searchParams.get("p");
        el.append(field);
      }
    }
  }
  applyScope();

  const mobile = matchMedia("(max-width: 760px)");
  const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)");
  let graphSubmit;

  function revealCurrentTab() {
    for (const tab of $$('.seg a[aria-current="page"]')) {
      const bar = tab.parentElement;
      const left = tab.offsetLeft;
      const right = left + tab.offsetWidth;
      if (left < bar.scrollLeft) bar.scrollLeft = left - 5;
      if (right > bar.scrollLeft + bar.clientWidth) bar.scrollLeft = right - bar.clientWidth + 5;
    }
  }

  function moveLens(bar, active) {
    if (!active?.offsetWidth) return;
    if (!bar.querySelector(".selection-lens")) {
      const lens = document.createElement("span");
      lens.className = "selection-lens";
      lens.setAttribute("aria-hidden", "true");
      bar.append(lens);
    }
    bar.style.setProperty("--lens-x", active.offsetLeft + "px");
    bar.style.setProperty("--lens-width", active.offsetWidth + "px");
    bar.classList.add("has-lens");
  }

  function syncScroll() {
    const toolbar = document.getElementById("page-toolbar");
    toolbar.classList.toggle("is-scrolled", window.scrollY > 4);
    const title = document.querySelector("main h1");
    toolbar.classList.toggle("title-scrolled", Boolean(title &&
      title.getBoundingClientRect().bottom <= toolbar.getBoundingClientRect().bottom));
  }

  function syncTableEdge(wrapper) {
    wrapper.toggleAttribute("data-scroll-end", wrapper.scrollLeft + wrapper.clientWidth + 1 < wrapper.scrollWidth);
  }

  let nextNote = 0;
  function updateNote(note) {
    const paragraph = note.querySelector("p");
    if (!paragraph.offsetWidth) return;
    const lineHeight = parseFloat(getComputedStyle(paragraph).lineHeight);
    const clamped = paragraph.scrollHeight > Math.ceil(4 * lineHeight) + 1;
    note.classList.toggle("is-clamped", clamped);
    let button = note.querySelector("button");
    if (clamped && !button) {
      button = document.createElement("button");
      button.type = "button";
      button.className = "btn plain";
      button.textContent = "More";
      paragraph.id = "digest-paragraph-" + (++nextNote);
      button.setAttribute("aria-controls", paragraph.id);
      button.setAttribute("aria-expanded", "false");
      note.append(button);
      button.addEventListener("click", () => {
        const expanded = note.classList.toggle("is-expanded");
        button.textContent = expanded ? "Less" : "More";
        button.setAttribute("aria-expanded", String(expanded));
        updateNoteLinks(note, paragraph);
      });
    }
    if (button) button.hidden = !clamped;
    updateNoteLinks(note, paragraph);
  }

  function updateNoteLinks(note, paragraph) {
    const clipped = note.classList.contains("is-clamped") && !note.classList.contains("is-expanded");
    const bottom = paragraph.getBoundingClientRect().bottom;
    for (const link of $$("a", paragraph)) {
      if (clipped && link.getBoundingClientRect().top >= bottom) link.tabIndex = -1;
      else link.removeAttribute("tabindex");
    }
  }

  function revealAnchor() {
    if (!location.hash) return;
    const target = document.getElementById(location.hash.slice(1));
    const parent = target?.closest("[data-anchor-disclosure]");
    if (parent && !parent.open) {
      parent.open = true;
      target.scrollIntoView();
    }
    if (target?.matches(".change-group")) target.open = true;
  }

  function responsiveMenus(force = false) {
    for (const menu of $$("[data-responsive-menu]")) {
      if (!force && menu.hasAttribute("data-menu-ready")) continue;
      menu.open = !mobile.matches;
      menu.toggleAttribute("data-menu-ready", true);
    }
  }

  function syncLayout() {
    revealCurrentTab();
    syncScroll();
    for (const bar of $$(".seg,.phone-tabs"))
      moveLens(bar, bar.querySelector(":scope > [aria-current], :scope > label:has(input:checked)"));
    $$("[data-expand-note]").forEach(updateNote);
    $$(".table-scroll").forEach(syncTableEdge);
  }

  responsiveMenus();
  revealAnchor();
  syncLayout();
  let pendingLayout;
  function requestLayout() {
    if (pendingLayout) return;
    pendingLayout = requestAnimationFrame(() => {
      pendingLayout = null;
      syncLayout();
    });
  }
  window.addEventListener("resize", requestLayout);
  window.addEventListener("scroll", syncScroll, {passive: true});
  window.addEventListener("hashchange", revealAnchor);
  mobile.addEventListener("change", () => responsiveMenus(true));
  document.addEventListener("scroll", event => {
    if (event.target instanceof Element && event.target.matches(".table-scroll")) syncTableEdge(event.target);
  }, true);
  document.addEventListener("pointerdown", event => {
    const link = event.target.closest(".seg > a,.phone-tabs > a");
    if (link && event.button === 0) moveLens(link.parentElement, link);
  });

  function toggleProjectMenu(open, focusButton = false) {
    const picker = document.getElementById("project-picker");
    const menu = document.getElementById("project-menu");
    menu.hidden = !open;
    picker.setAttribute("aria-expanded", String(open));
    if (focusButton) picker.focus();
  }

  document.addEventListener("click", event => {
    const choice = event.target.closest("[data-project-choice]");
    if (choice) rememberScope(choice.dataset.projectChoice);
    if (event.target.closest("#project-picker")) {
      toggleProjectMenu(document.getElementById("project-menu").hidden);
    } else if (!event.target.closest("#project-menu")) {
      toggleProjectMenu(false);
    }
  });
  document.addEventListener("keydown", event => {
    if (event.key === "Escape" && !event.defaultPrevented && !document.getElementById("project-menu").hidden) {
      event.preventDefault();
      toggleProjectMenu(false, true);
    }
  });

  function showError(text) {
    var box = document.getElementById("net-error");
    if (!box) { window.alert(text); return; }
    box.querySelector(".wrap").textContent = "✕ " + text;
    box.hidden = false;
    window.scrollTo(0, 0);
  }

  const picks = (set, root) => $$('[data-pick="' + CSS.escape(set) + '"]', root);
  let saving = false;
  let statusTimer;

  function notice(message, error) {
    const box = document.querySelector("dialog[open] :is(.story-feedback,.dialog-feedback)") || document.getElementById("save-status");
    clearTimeout(statusTimer);
    box.classList.toggle("error", error);
    box.textContent = message;
    if (!error) statusTimer = setTimeout(() => { box.textContent = ""; }, 4500);
  }

  function updateSelections() {
    for (const toggle of $$("[data-all]")) {
      const group = picks(toggle.dataset.all, document.getElementById(toggle.dataset.group));
      const checked = group.filter(box => box.checked).length;
      toggle.checked = group.length > 0 && checked === group.length;
      toggle.indeterminate = checked > 0 && checked < group.length;
    }
    for (const form of $$("[data-batch]")) {
      const count = picks(form.dataset.batch).filter(box => box.checked).length;
      form.hidden = count === 0;
      form.querySelector("[data-selected-count]").textContent = count + " selected";
      for (const button of $$("button", form)) button.disabled = saving || !count;
    }
    for (const group of $$("[data-batch-group]")) {
      group.hidden = !group.querySelector("[data-batch]:not([hidden])");
    }
  }

  document.addEventListener("change", event => {
    const field = event.target;
    if (field.matches("[data-suggest-model]") && field.checked) {
      field.form.elements.agent_model.value = field.dataset.suggestModel;
      moveLens(field.closest(".seg"), field.closest("label"));
    }
    if (field.form?.hasAttribute("data-auto-submit")) {
      clearTimeout(graphSubmit);
      if (field.type === "radio") moveLens(field.closest(".seg"), field.closest("label"));
      const form = field.form;
      if (reducedMotion.matches || field.type !== "radio") form.requestSubmit();
      else graphSubmit = setTimeout(() => form.requestSubmit(), 250);
    }
    if (field.matches("[data-all]")) {
      picks(field.dataset.all, document.getElementById(field.dataset.group)).forEach(box => { box.checked = field.checked; });
    }
    if (field.matches("[data-pick],[data-all]")) updateSelections();
  });

  document.addEventListener("input", event => {
    const field = event.target;
    if (field.matches('[name="person"],[name^="edit_"]')) {
      const box = field.form?.querySelector("[data-pick]");
      if (box) {
        box.checked = true;
        updateSelections();
      }
    }
  });

  function edits(form) {
    return Object.fromEntries($$('[name^="edit_"]', form)
      .filter(field => field.value !== field.defaultValue)
      .map(field => [field.name, field.value]));
  }

  function batchRows(form) {
    const boxes = picks(form.dataset.batch).filter(box => box.checked);
    if (!boxes.length) throw new Error("Select at least one row.");
    return boxes.map(box => {
      const fields = new FormData(box.form);
      switch (form.dataset.mode) {
        case "proposals":
          return {id: box.value, ...edits(box.form)};
        case "names": {
          const person = fields.get("person").trim() || form.elements.default_person.value.trim();
          if (!person) {
            box.form.elements.person.focus();
            throw new Error("Enter a person for " + fields.get("value") + " or set a default person.");
          }
          return {kind: fields.get("kind"), value: fields.get("value"), person};
        }
        case "health":
          return {id: box.value, project: box.dataset.project, proposal_id: fields.get("proposal_id")};
        case "evidence":
          return {id: box.value, note: fields.get("note"), evidence_url: fields.get("evidence_url")};
        default:
          throw new Error("Unknown selection.");
      }
    });
  }

  function updatePage(fresh, form, success, originalFocus) {
    const story = form.closest("[data-story-card]");
    const current = story || document.querySelector("main");
    const next = story ? fresh.getElementById(story.id) : fresh.querySelector("main");
    if (!next || !fresh.querySelector(".brand")) throw new Error("Could not update this view. Check the saved state before retrying.");

    // Keep drafts in surviving rows, including edits made while the save was in flight.
    const drafts = [];
    for (const field of $$("input[id],textarea[id],select[id]", current)) {
      if (success && field.form === form && !field.matches("[data-pick]")) continue;
      if (field.matches("[data-pick]")) {
        if (field.checked) drafts.push([field.id, "checked", true]);
      } else if (field.tagName === "SELECT") {
        const initial = Array.from(field.options).findLast(option => option.defaultSelected) || field.options[0];
        if (initial && field.value !== initial.value)
          drafts.push([field.id, "value", field.value]);
      } else if (field.value !== field.defaultValue) {
        drafts.push([field.id, "value", field.value]);
      }
    }
    const active = document.activeElement === document.body ? originalFocus : document.activeElement;
    const row = form.closest("li[id],section[id],article[id]");
    const candidates = [row, row?.nextElementSibling, ...$$("li[id],section[id],article[id]", current)];
    const top = document.querySelector(".top").getBoundingClientRect().bottom;
    const anchor = !story && candidates.find(el => {
      if (!el?.id || !fresh.getElementById(el.id)) return false;
      const rect = el.getBoundingClientRect();
      return rect.top < innerHeight && rect.bottom > top && rect.height;
    });
    const oldTop = anchor && anchor.getBoundingClientRect().top;
    const pop = success && form.closest("details.pop");
    if (success) form.closest("dialog:not([data-story])")?.close();
    window.morphdom(current, next, {
      onBeforeElUpdated(from, to) {
        if (from.id === "activity-refresh" && !from.hidden) return false;
        if (from.tagName === "DETAILS") to.open = from.open && from !== pop;
        if (from.tagName === "DIALOG") to.open = from.open;
        if (story && from === story) to.hidden = from.hidden;
      }
    });
    const regions = ["page-sidebar", "page-toolbar", "phone-tabs"];
    if (story) regions.push("stale-banner");
    for (const id of regions) {
      window.morphdom(document.getElementById(id), fresh.getElementById(id));
    }
    document.body.dataset.projectScope = fresh.body.dataset.projectScope;
    document.body.className = fresh.body.className;
    applyScope();
    responsiveMenus();
    syncLayout();
    for (const [id, prop, value] of drafts) {
      const field = document.getElementById(id);
      if (field) field[prop] = value;
    }
    if (anchor?.isConnected) window.scrollBy(0, anchor.getBoundingClientRect().top - oldTop);
    if (active && active !== document.body && !active.isConnected) {
      const fallback = (row?.isConnected && row) || (anchor?.isConnected && anchor) || document.querySelector(".vhead h1,main h1");
      if (fallback) { fallback.tabIndex = -1; fallback.focus({preventScroll: true}); }
    }
    document.title = fresh.title;
  }

  const initialActivity = document.getElementById("page-activity");
  let lastRunId = Number(initialActivity.dataset.lastRunId);
  let latestFinished = initialActivity.dataset.latestFinished;
  let activityTimer, activityRequest, completionTimer;
  let activityRuns = [];
  let refreshRunId = Number(document.querySelector("[data-pm-refresh]")?.dataset.refreshRun || 0);
  let pmFormEdited = false;
  const startingReads = new Map();
  const readErrors = new Map();
  const getActivity = () => document.getElementById("page-activity");
  const workRead = run => ["PULLS", "ISSUES"].includes(run.feed) || (run.feed === "TICK" && run.trigger === "HAND");
  const readKey = run => run ? `${run.kind}:${run.id}` : "";
  const startKey = form => `${form.dataset.readStart}:${form.dataset.readScope}`;
  const pmRefresh = () => document.querySelector("[data-pm-refresh]");
  const refreshForPage = (run, form) => form && run?.kind === "run" && run.feed === "TICK" && run.trigger === "HAND" &&
    (!form.dataset.readScope || !run.scope || run.scope === form.dataset.readScope);

  for (const eventType of ["input", "change"]) {
    document.addEventListener(eventType, event => {
      if (event.target.form && pmRefresh()) pmFormEdited = true;
    });
  }

  function setText(parent, selector, value) {
    const el = parent.querySelector(selector);
    if (el && el.textContent !== value) el.textContent = value;
  }

  function setReadBar(parent, percent) {
    const bar = parent.querySelector("[data-read-bar]");
    bar.toggleAttribute("data-indeterminate", percent == null);
    if (percent == null) {
      bar.removeAttribute("aria-valuenow");
      bar.style.removeProperty("--read-percent");
    } else {
      bar.setAttribute("aria-valuenow", percent);
      bar.style.setProperty("--read-percent", percent + "%");
    }
  }

  function updateReadProgress(el, run) {
    el.hidden = !run;
    el.dataset.runProgress = run?.id ?? "";
    el.dataset.runKind = run?.kind ?? "";
    if (!run) return;
    const step = el.querySelector("[data-read-step]");
    if (step?.matches("a")) step.href = run.href;
    setText(el, "[data-read-step]", run.step);
    setText(el, "[data-read-count]", run.count);
    setText(el, "[data-read-elapsed]", run.elapsed);
    setText(el, "[data-read-estimate]", run.estimate);
    setReadBar(el, run.percent);
  }

  function updateActivityControls() {
    const checking = activityRuns.some(workRead);
    document.querySelector("[data-freshness-reading]").hidden = !checking;
    document.querySelector("[data-freshness-idle]").hidden = checking;
    for (const control of $$("[data-read-control]")) {
      const feed = control.dataset.readControl;
      const form = control.querySelector("[data-read-start]");
      const key = startKey(form);
      const pending = startingReads.has(key);
      const run = activityRuns.find(r => feed === "WORK" ? workRead(r) :
        r.feed === feed && (!control.dataset.readScope || !r.scope || r.scope === control.dataset.readScope));
      const button = form.querySelector("[data-read-button]");
      button.disabled = pending || startingReads.size > 0 || activityRuns.some(run => run.kind !== "agent");
      const busy = form.hasAttribute("data-pm-refresh") ? button.disabled : Boolean(run);
      const label = pending && !form.hasAttribute("data-pm-refresh") ? "Starting…" : busy ? button.dataset.readingLabel : button.dataset.readButton;
      setText(form, "[data-read-button]", label);
      const history = control.querySelector("[data-read-history]");
      if (history) history.hidden = Boolean(run);
      const progress = control.querySelector("[data-run-progress]");
      if (progress) updateReadProgress(progress, run);
      const error = control.querySelector("[data-read-error]");
      if (error) {
        if (run) readErrors.delete(key);
        error.hidden = !readErrors.has(key);
        setText(error, "[data-read-error-text]", readErrors.get(key) || "The read did not start.");
      }
    }
  }

  function updateActivityToolbar(runs) {
    const root = getActivity();
    const single = root.querySelector("[data-read-single]");
    const multiple = root.querySelector("[data-read-multiple]");
    single.hidden = runs.length !== 1;
    multiple.hidden = runs.length < 2;
    if (runs.length === 1) {
      const run = runs[0];
      const link = single.querySelector("[data-read-link]");
      link.href = run.href;
      link.dataset.runProgress = run.id;
      link.dataset.runKind = run.kind;
      const label = run.short_step + (run.count ? " · " + run.count : "");
      link.title = label;
      setText(link, "[data-read-label]", label);
      setReadBar(link, run.percent);
    }
    if (runs.length < 2) multiple.open = false;
    const kind = runs.some(run => run.kind === "agent") ? "activities" : "reads";
    setText(multiple, "[data-read-number]", runs.length + " " + kind + " running");
    const list = multiple.querySelector("[data-read-list]");
    const items = new Map(Array.from(list.children, el => [el.dataset.runKey, el]));
    (runs.length < 2 ? [] : runs).forEach((run, index) => {
      const key = readKey(run);
      const item = items.get(key) || root.querySelector("#activity-item-template").content.firstElementChild.cloneNode(true);
      items.delete(key);
      item.dataset.runKey = key;
      updateReadProgress(item.querySelector("[data-run-progress]"), run);
      setText(item, "[data-read-scope]", run.scope || "All projects");
      if (list.children[index] !== item) list.insertBefore(item, list.children[index] || null);
    });
    for (const item of items.values()) item.remove();
    if (runs.length) {
      root.querySelector("[data-read-complete]").hidden = true;
      clearTimeout(completionTimer);
    }
  }

  function updateActivitySteps(detail) {
    const section = document.querySelector("[data-detail-steps]");
    const list = section.querySelector("[data-step-list]");
    const template = section.querySelector("#activity-step-template");
    const existing = new Map(Array.from(list.children, el => [Number(el.dataset.stepOrder), el]));
    const icons = {DONE: "✓", RUNNING: "◌", PENDING: "·", SKIPPED: "–", FAILED: "✕"};
    section.hidden = detail.steps.length === 0;
    detail.steps.forEach((step, index) => {
      const row = existing.get(step.ord) || template.content.firstElementChild.cloneNode(true);
      const active = step.state === "RUNNING";
      row.dataset.stepOrder = step.ord;
      row.dataset.state = step.state;
      setText(row, "[data-step-icon]", icons[step.state]);
      setText(row, "[data-step-label]", step.label);
      const link = row.querySelector("[data-step-link]");
      link.hidden = !step.href;
      if (step.href) {
        link.href = step.href;
        setText(row, "[data-step-link]", step.label);
      }
      row.querySelector("[data-step-label]").hidden = Boolean(step.href);
      setText(row, "[data-step-state]", step.state.toLowerCase());
      setText(row, "[data-step-duration]", step.duration);
      setText(row, "[data-step-count]", step.count);
      row.querySelector("[data-step-count]").hidden = !active;
      row.querySelector("[data-step-bar]").hidden = !active;
      if (active) setReadBar(row, step.percent);
      if (list.children[index] !== row) list.insertBefore(row, list.children[index] || null);
    });
  }

  function showRefresh(message) {
    const banner = document.getElementById("activity-refresh");
    if (banner.hasAttribute("data-run-finished")) return;
    banner.toggleAttribute("data-run-finished", message === "Finished");
    setText(banner, "[data-refresh-message]", message);
    banner.hidden = false;
  }

  function showReadCompletion(result, stillRunning) {
    const results = {OK: ["good", "✓ Updated"], PARTIAL: ["warn", "▲ Partial"], FAILED: ["crit", "✕ Failed"]};
    if (!results[result]) return;
    showRefresh(result === "FAILED" ? "Read failed" : "New data is ready");
    if (stillRunning) return;
    const capsule = getActivity().querySelector("[data-read-complete]");
    const [colour, label] = results[result];
    capsule.classList.remove("good", "warn", "crit");
    capsule.classList.add(colour);
    capsule.textContent = label;
    capsule.hidden = false;
    clearTimeout(completionTimer);
    completionTimer = setTimeout(() => { capsule.hidden = true; }, 6000);
  }

  function scheduleActivity(delay) {
    clearTimeout(activityTimer);
    if (!document.hidden) activityTimer = setTimeout(pollActivity, delay);
  }

  function updateAgentFragment(element, html, options) {
    if (!element?.isConnected || typeof html !== "string") return;
    const template = document.createElement("template");
    template.innerHTML = html.trim();
    if (template.content.firstElementChild) window.morphdom(element, template.content.firstElementChild, options);
  }

  function ageSeconds(stamp) {
    return Math.max(0, Math.floor((Date.now() - Date.parse(stamp)) / 1000));
  }

  function relativeTime(stamp) {
    const seconds = ageSeconds(stamp);
    if (seconds < 60) return "just now";
    if (seconds < 3600) return Math.floor(seconds / 60) + " min ago";
    if (seconds < 86400) return Math.floor(seconds / 3600) + " h ago";
    return Math.floor(seconds / 86400) + " d ago";
  }

  function updateAgentTimes() {
    for (const time of $$("[data-time]")) time.textContent = relativeTime(time.dataset.time);
    for (const time of $$("[data-running-since]")) {
      const seconds = ageSeconds(time.dataset.runningSince);
      const minutes = Math.floor(seconds / 60);
      time.textContent = seconds < 60 ? seconds + " s" : seconds < 3600 ?
        minutes + " min " + seconds % 60 + " s" : Math.floor(minutes / 60) + " h " + minutes % 60 + " min";
    }
  }

  const actionFeedState = new WeakMap();

  function feedText(tag, className, text) {
    const node = document.createElement(tag);
    node.className = className;
    node.textContent = text;
    return node;
  }

  function appendFeedEvent(scroller, state, event) {
    const time = feedText("time", "soft", event.relative);
    time.dateTime = time.dataset.time = event.at;
    time.title = event.title;
    if (event.kind === "ATTEMPT") {
      const section = document.createElement("section");
      const heading = feedText("h3", "agent-attempt-heading", event.text + " ");
      heading.append(time);
      section.append(heading);
      scroller.append(section);
      state.section = section;
      return;
    }
    const row = document.createElement("div");
    row.className = "agent-feed-row";
    row.append(time);
    if (event.kind === "FILE") {
      const list = document.createElement("ul");
      list.className = "agent-feed-files";
      for (const path of event.text.split("\n")) list.append(feedText("li", "", path));
      row.append(list);
    } else {
      const content = feedText(event.kind === "COMMAND" ? "pre" : "div", "agent-feed-text", event.text);
      if (event.kind === "ERROR") content.classList.add("agent-feed-error");
      if (event.kind === "REASONING") {
        content.classList.add("agent-reasoning-clamped");
        const wrapper = document.createElement("div");
        const toggle = feedText("button", "btn plain", "Show more");
        toggle.type = "button";
        toggle.hidden = true;
        toggle.setAttribute("aria-expanded", "false");
        toggle.addEventListener("click", () => {
          const collapsed = content.classList.toggle("agent-reasoning-clamped");
          toggle.textContent = collapsed ? "Show more" : "Show less";
          toggle.setAttribute("aria-expanded", String(!collapsed));
        });
        wrapper.append(content, toggle);
        row.append(wrapper);
        requestAnimationFrame(() => { toggle.hidden = content.scrollHeight <= content.clientHeight; });
      } else {
        row.append(content);
      }
    }
    (state.section || scroller).append(row);
  }

  async function refreshActionFeed(feed) {
    const state = actionFeedState.get(feed) || {cursor: 0};
    actionFeedState.set(feed, state);
    if (state.loading || state.done || document.hidden) return;
    state.loading = true;
    const scroller = feed.querySelector("[data-feed-scroll]");
    const empty = feed.querySelector("[data-feed-empty]");
    try {
      const response = await fetch("/work/actions/" + feed.dataset.actionFeed + "/activity.json?after=" + state.cursor,
        {cache: "no-store", signal: AbortSignal.timeout(8000)});
      if (response.status === 404) {
        state.done = true;
        if (empty) empty.textContent = "Action activity is no longer available.";
      }
      if (!response.ok) return;
      const data = await response.json();
      const atBottom = scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight <= 12;
      if (data.rows.length) empty?.remove();
      for (const event of data.rows) {
        appendFeedEvent(scroller, state, event);
        state.cursor = event.id;
      }
      const panel = feed.closest("[data-agent-live-panel]");
      if (panel) {
        setText(panel, "[data-feed-heading]", data.running ? "What the agent is doing" : "What the agent did");
        const status = data.running ? data.step : data.result.replaceAll("_", " ").toLowerCase();
        setText(panel, "[data-feed-step]", status ? status[0].toUpperCase() + status.slice(1) : "");
      }
      if (!data.running && !state.cursor && empty) empty.textContent = "No activity recorded.";
      state.done = !data.running;
      if (atBottom && data.rows.length) {
        requestAnimationFrame(() => { scroller.scrollTop = scroller.scrollHeight; });
      }
    } catch {
      if (empty) empty.textContent = "Waiting for activity…";
    } finally {
      state.loading = false;
    }
  }

  function refreshActionFeeds() {
    for (const feed of $$("[data-action-live], [data-agent-history-feed][open] [data-action-feed]")) {
      refreshActionFeed(feed);
    }
  }

  function openLinkedActionFeed() {
    const target = document.getElementById(location.hash.slice(1));
    if (target?.hasAttribute("data-agent-history-feed")) target.open = true;
  }

  function syncActionFeeds(container, data) {
    if (!data.agent_actions) return;
    for (const panel of container.querySelectorAll("[data-agent-live-panel]")) {
      if (!data.agent_actions.some(action => String(action.id) === panel.dataset.agentLivePanel)) {
        panel.removeAttribute("id");
      }
    }
    updateAgentFragment(document.getElementById("work-timeline"), data.work_history_html, {
      onBeforeElUpdated: from => !from.hasAttribute("data-agent-history-feed")
    });
    if (data.action_version) container.dataset.actionVersion = data.action_version;
    for (const action of data.agent_actions) {
      let panel = container.querySelector(`[data-agent-live-panel="${action.id}"]`);
      if (!panel) {
        panel = document.getElementById("agent-live-feed-template").content.firstElementChild.cloneNode(true);
        panel.dataset.agentLivePanel = action.id;
        panel.querySelector("[data-action-feed]").dataset.actionFeed = action.id;
        setText(panel, "[data-feed-kind]", action.kind_label);
        setText(panel, "[data-feed-step]", action.step);
        container.prepend(panel);
      }
      panel.id = "agent-activity-" + action.id;
      const feed = panel.querySelector("[data-action-feed]");
      const state = actionFeedState.get(feed);
      if (state?.done) state.done = false;
      container.hidden = false;
      if (!state || data.action_version) refreshActionFeed(feed);
    }
    if (data.action_version) openLinkedActionFeed();
  }

  let chatTimer;
  let chatPolling = false;

  function scheduleChat() {
    clearTimeout(chatTimer);
    if (!document.hidden && !chatPolling && document.querySelector("[data-chat-pending]"))
      chatTimer = setTimeout(pollChat, 3000);
  }

  async function pollChat() {
    const card = document.getElementById("work-chat");
    if (!card || document.hidden) return;
    chatPolling = true;
    try {
      const response = await fetch(card.dataset.chatUrl, {cache: "no-store", signal: AbortSignal.timeout(8000)});
      const messages = card.querySelector("#work-chat-messages");
      if (response.status === 404) messages.removeAttribute("data-chat-pending");
      if (!response.ok) return;
      const data = await response.json();
      if (!data.can_send) card.querySelector("form")?.remove();
      updateAgentFragment(messages, data.html);
      updateAgentFragment(document.getElementById("work-escalations"), data.escalations_html, {
        onBeforeElUpdated: (from, to) => !from.isEqualNode(to)
      });
    } catch {
      // Keep the last visible conversation while the connection recovers.
    } finally {
      chatPolling = false;
      scheduleChat();
    }
  }

  async function pollActivity() {
    if (document.hidden || activityRequest) return;
    const controller = new AbortController();
    activityRequest = controller;
    const deadline = setTimeout(() => controller.abort(), 8000);
    const params = new URLSearchParams();
    const detail = document.querySelector("[data-activity-detail]");
    const agentPage = document.querySelector("[data-agent-queue]");
    const agentItem = document.querySelector("[data-agent-item]");
    const actionFeeds = document.querySelector("[data-agent-live-feeds]");
    if (document.body.dataset.projectScope) params.set("p", document.body.dataset.projectScope);
    if (agentPage) params.set("agent_page", "1");
    if (agentItem) params.set("item_id", agentItem.dataset.agentItem);
    if (actionFeeds) {
      params.set("item_id", actionFeeds.dataset.itemId);
      params.set("action_version", actionFeeds.dataset.actionVersion);
    }
    if (detail) params.set("run_id", detail.dataset.activityDetail);
    const afterIds = Array.from(startingReads.values(), read => read.after);
    if (refreshRunId) afterIds.push(refreshRunId - 1);
    if (afterIds.length) params.set("after_id", Math.min(...afterIds));
    try {
      const query = params.toString();
      const response = await fetch("/activity.json" + (query ? "?" + query : ""), {cache: "no-store", signal: controller.signal});
      if (!response.ok) return;
      const data = await response.json();
      if (document.hidden) return;
      activityRuns = data.running;
      lastRunId = data.last_run_id;
      const recent = data.finished_since || [];
      for (const [key, read] of startingReads) {
        const observed = activityRuns.concat(recent).find(run => run.kind === "run" &&
          run.id > read.after && run.feed === read.feed && run.scope === read.scope && run.trigger === "HAND");
        if (observed) {
          if (read.refresh) refreshRunId = observed.id;
          clearTimeout(read.timer);
          startingReads.delete(key);
          readErrors.delete(key);
        } else if (Date.now() >= read.expiresAt) {
          read.fail("The read did not start.");
        }
      }
      const roots = activityRuns.filter(run => run.parent_run_id == null);
      updateActivityToolbar(roots);
      updateActivityControls();
      updateAgentFragment(agentPage, data.agent_html);
      updateAgentFragment(agentItem, data.agent_item_html);
      if (actionFeeds) syncActionFeeds(actionFeeds, data);
      for (const badge of $$("[data-agent-count]")) {
        badge.textContent = data.agent_count;
        badge.setAttribute("aria-label", data.agent_count + (data.agent_count === 1 ? " agent action" : " agent actions"));
      }
      const finished = data.visible_finished || data.latest_finished;
      const finishedKey = readKey(finished);
      const refreshForm = pmRefresh();
      const activeRefresh = roots.find(run => refreshForPage(run, refreshForm));
      if (activeRefresh && !refreshRunId) refreshRunId = activeRefresh.id;
      const newFinish = finishedKey && finishedKey !== latestFinished;
      const completedRefresh = recent.find(run => run.id === refreshRunId) ||
        (newFinish && refreshForPage(finished, refreshForm) ? finished : null);
      if (completedRefresh) {
        refreshRunId = activeRefresh?.id || 0;
        if (!pmFormEdited && !saving) {
          location.reload();
          return;
        }
        showReadCompletion(completedRefresh.result, roots.length);
      } else if (newFinish && (!activeRefresh || finished.parent_run_id !== activeRefresh.id)) {
        showReadCompletion(finished.result, roots.length);
      }
      latestFinished = finishedKey;
      if (detail && data.detail) {
        const run = activityRuns.find(r => r.kind === "run" && r.id === Number(detail.dataset.activityDetail));
        updateReadProgress(detail.querySelector("[data-run-progress]"), run);
        updateActivitySteps(data.detail);
        if (data.detail.result !== "RUNNING") {
          detail.hidden = true;
          delete detail.dataset.activityDetail;
          showRefresh("Finished");
        }
      }
    } catch {
      // Keep the last visible progress while the connection recovers.
    } finally {
      clearTimeout(deadline);
      if (activityRequest === controller) {
        activityRequest = null;
        scheduleActivity(activityRuns.length || startingReads.size || actionFeeds ? 2000 : 20000);
      }
    }
  }

  async function startRead(form, body) {
    const key = startKey(form);
    const refresh = form.hasAttribute("data-pm-refresh");
    const read = {after: lastRunId, feed: form.dataset.readStart, scope: form.dataset.readScope, refresh, expiresAt: Date.now() + 20000};
    const fail = message => {
      if (startingReads.get(key) !== read) return;
      clearTimeout(read.timer);
      startingReads.delete(key);
      readErrors.set(key, message);
      updateActivityControls();
      if (refresh) showError(message);
    };
    read.fail = fail;
    read.timer = setTimeout(() => { if (!document.hidden) fail("The read did not start."); }, 20000);
    startingReads.set(key, read);
    readErrors.delete(key);
    for (const button of $$("[data-read-button]")) button.disabled = true;
    setText(form, "[data-read-button]", refresh ? "Refreshing…" : "Starting…");
    for (const error of $$("[data-read-error]", form.closest("[data-read-control]"))) error.hidden = true;
    scheduleActivity(0);
    try {
      const response = await fetch(form.getAttribute("action"), {
        method: "POST", body, headers: {"X-PMD-Request": "1"}, credentials: "same-origin"
      });
      const error = new URL(response.url).searchParams.get("err");
      if (!response.ok || !response.redirected || error) fail(error || "The read did not start.");
      scheduleActivity(0);
    } catch {
      fail("The read did not start.");
    }
  }

  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      activityRequest?.abort();
      activityRequest = null;
    }
    scheduleActivity(0);
    scheduleChat();
    refreshActionFeeds();
    if (!document.hidden) updateAgentTimes();
  });
  document.addEventListener("toggle", event => {
    if (event.target.matches("details[data-agent-history-feed][open]")) {
      refreshActionFeed(event.target.querySelector("[data-action-feed]"));
    }
  }, true);
  window.addEventListener("hashchange", openLinkedActionFeed);
  window.addEventListener("focus", () => scheduleActivity(0));
  document.addEventListener("click", event => {
    if (event.target.closest("[data-read-refresh]")) {
      event.preventDefault();
      location.reload();
    }
  });
  scheduleActivity(0);
  scheduleChat();
  if (document.querySelector("[data-agent-live-feeds]")) {
    openLinkedActionFeed();
    refreshActionFeeds();
    setInterval(refreshActionFeeds, 2000);
  }
  setInterval(updateAgentTimes, 30000);

  document.addEventListener("submit", async function (event) {
    const form = event.target;
    if (!(form instanceof HTMLFormElement) || form.method.toLowerCase() !== "post") return;
    event.preventDefault();
    const inline = form.hasAttribute("data-inline");
    if (inline && saving) return;
    const confirmation = event.submitter?.dataset.confirm || form.dataset.confirm;
    if (confirmation && !window.confirm(confirmation)) return;
    const data = new FormData(form, event.submitter || undefined);
    if (form.hasAttribute("data-read-start")) { await startRead(form, data); return; }
    if (form.hasAttribute("data-agent-source") && ["ASK", "AUTO"].includes(data.get("mode"))) {
      const mode = data.get("mode");
      const merge = data.get("merge_approved") === "1" ? " It may also merge approved PRs." : "";
      const remove = merge && data.get("delete_branch") === "1" ? " It may delete the branch after merging." : "";
      if (!window.confirm(`Save ${mode}? The agent may push commits to your PR branches, update them on GitHub, post replies, request reviews, and open draft PRs.${merge}${remove}`)) return;
      data.set("confirm", "1");
    }
    try {
      if (form.dataset.batch) data.set("items", JSON.stringify(batchRows(form)));
      if (form.matches(".propform") && data.get("action") === "accept" && Object.keys(edits(form)).length)
        data.set("action", "edit");
    } catch (error) { notice(error.message, true); return; }

    const originalFocus = document.activeElement;
    const teamErrors = form.querySelector("[data-team-errors]");
    if (teamErrors) teamErrors.hidden = true;
    const buttons = inline ? $$("form[data-inline] button[type=submit]:enabled") : $$("button:enabled", form);
    if (inline) saving = true;
    form.setAttribute("aria-busy", "true");
    buttons.forEach(button => { button.disabled = true; });
    let success = false;
    try {
      // A button named "action" hides form.action.
      const response = await fetch(form.getAttribute("action") || location.href, {
        method: "POST", body: data, headers: {"X-PMD-Request": "1"}, credentials: "same-origin"
      });
      if (response.status === 422 && teamErrors) {
        const { team_errors: errors } = await response.json();
        if (Array.isArray(errors)) {
          teamErrors.replaceChildren(...errors.map(message => {
            const item = document.createElement("li");
            item.textContent = message;
            return item;
          }));
          teamErrors.hidden = false;
          return;
        }
      }
      if (!response.ok || !response.redirected) throw new Error("Save request failed (" + response.status + "). Check the current state before retrying.");
      if (!inline) { window.location.assign(response.url); return; }
      const params = new URL(response.url).searchParams;
      if (!params.has("msg") && !params.has("err")) throw new Error("No save result received. Check the current state before retrying.");
      const fresh = new DOMParser().parseFromString(await response.text(), "text/html");
      success = !params.has("err");
      updatePage(fresh, form, success, originalFocus);
      notice(params.get(success ? "msg" : "err"), !success);
    } catch (error) {
      success = false;
      const message = error instanceof TypeError && error.message === "Failed to fetch" ? "Connection interrupted. Check the current state before retrying." : error.message;
      if (inline) notice(message, true); else showError(message);
    } finally {
      buttons.forEach(button => { button.disabled = false; });
      form.removeAttribute("aria-busy");
      if (inline) {
        saving = false;
        updateSelections();
        document.dispatchEvent(new CustomEvent("pmd:saved", {detail: {success, form}}));
      }
    }
  });
  updateSelections();
  /* dialogs */
  document.addEventListener("click", function (e) {
    var open = e.target.closest("[data-open]");
    if (open) { var d = document.getElementById(open.getAttribute("data-open")); if (d && d.showModal) d.showModal(); return; }
    var close = e.target.closest("[data-close]");
    if (close) { var dlg = close.closest("dialog"); if (dlg) dlg.close(); return; }
    var toggle = e.target.closest("[data-theme-toggle]");
    if (toggle) {
      var root = document.documentElement;
      var cur = root.getAttribute("data-theme") || (window.matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark");
      var next = cur === "dark" ? "light" : "dark";
      root.setAttribute("data-theme", next);
      try { localStorage.setItem("pmd-theme", next); } catch (err) { /* ignore */ }
    }
  });

  /* close an open popover when another opens */
  document.addEventListener("toggle", function (e) {
    var el = e.target;
    if (!(el instanceof HTMLDetailsElement)) return;
    if (el.hasAttribute("data-show-all")) {
      const summary = el.querySelector("summary");
      summary.dataset.closedLabel ||= summary.textContent;
      summary.textContent = el.open ? "Show first 20" : summary.dataset.closedLabel;
    }
    if (el.open) requestLayout();
    if (!el.classList.contains("pop") || !el.open) return;
    $$("details.pop[open]").forEach(function (d) {
      if (d !== el && !d.contains(el) && !el.contains(d)) d.open = false;
    });
  }, true);

  /* drop ?msg= / ?err= from the address bar once shown */
  if (window.history.replaceState && /[?&](msg|err)=/.test(window.location.search)) {
    var params = new URLSearchParams(window.location.search);
    params.delete("msg"); params.delete("err");
    var q = params.toString();
    window.history.replaceState(null, "", window.location.pathname + (q ? "?" + q : "") + window.location.hash);
  }
})();
