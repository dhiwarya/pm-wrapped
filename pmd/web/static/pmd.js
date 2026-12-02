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
    if (field.matches('[name="owner_person_id"]') && field.form?.hasAttribute("data-my-work-settings")) {
      const {person, login} = field.selectedOptions[0].dataset;
      const username = field.form.elements.github_login;
      field.form.elements.person_id.value = person;
      username.value = login;
      username.disabled = !person;
    }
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

  document.addEventListener("submit", async function (event) {
    const form = event.target;
    if (!(form instanceof HTMLFormElement) || form.method.toLowerCase() !== "post") return;
    event.preventDefault();
    const inline = form.hasAttribute("data-inline");
    if (inline && saving) return;
    const confirmation = event.submitter?.dataset.confirm || form.dataset.confirm;
    if (confirmation && !window.confirm(confirmation)) return;
    const data = new FormData(form, event.submitter || undefined);
    if (form.hasAttribute("data-my-work-settings")) {
      const initialLogin = form.elements.owner_person_id.selectedOptions[0]?.dataset.login;
      if (data.get("github_login") === initialLogin) data.delete("github_login");
    }
    if (form.hasAttribute("data-agent-source") && ["ASK", "AUTO"].includes(data.get("mode"))) {
      const mode = data.get("mode");
      if (!window.confirm(`Save ${mode}? The agent may then push commits to your PR branches, post marked replies, and open draft PRs. It never merges.`)) return;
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
