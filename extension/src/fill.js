/**
 * Fills -> DOM.
 *
 * Two things make this harder than `el.value = x`:
 *
 *   1. React (Greenhouse, Lever, Ashby, Workday, Glassdoor's smartapply) tracks
 *      input values on the node itself. Assigning `.value` bypasses the tracker
 *      and the framework reverts the field on the next render, so every write
 *      goes through the native prototype setter and then fires input+change.
 *   2. Workday has no <select>. Picking an option means: click the button, wait
 *      for the listbox to render, type into its searchBox if there is one, then
 *      click the matching [data-automation-id="promptOption"]. That is inherently
 *      async, so the whole filler is sequential and awaited.
 */
(function () {
  const TA = (window.__TA = window.__TA || {});

  const OPTION_SELECTOR = [
    '[data-automation-id="promptOption"]',
    '[data-automation-id="promptLeafNode"]',
    '[data-automation-id="selectWidget-option"]',
    '[role="option"]',
    ".select__option",
    '[class*="select__option"]',
    ".dropdown-location",
    "li[data-value]",
  ].join(", ");

  const SEARCH_BOX_SELECTOR =
    '[data-automation-id="searchBox"], input[placeholder*="Search" i], input[role="combobox"], .select__input input, input[id*="react-select"]';

  let cancelRequested = false;
  const sleepWaiters = new Set();

  const sleep = (ms) => {
    if (cancelRequested) return Promise.resolve();
    return new Promise((resolve) => {
      const done = () => {
        clearTimeout(id);
        sleepWaiters.delete(done);
        resolve();
      };
      const id = setTimeout(done, ms);
      sleepWaiters.add(done);
    });
  };

  TA.resetCancel = () => {
    cancelRequested = false;
  };
  TA.cancelFill = () => {
    cancelRequested = true;
    for (const wake of Array.from(sleepWaiters)) wake();
    sleepWaiters.clear();
  };
  TA.isCancelled = () => cancelRequested;

  const norm = (s) => (s || "").replace(/\s+/g, " ").trim().toLowerCase();

  // ── Option matching ────────────────────────────────────────────────────────
  //
  // Substring matching both ways is how a sponsorship "No" clicked "Yes, I
  // will now or in the future require sponsorship" — "now" contains "no" —
  // and how a skill "C" committed "C#" or "CSS". An option is taken only when
  // it IS the answer, or one begins with the other as a whole word, or the
  // answer sits inside it as a whole word. A bare Yes/No only ever matches an
  // option that begins with that same word, and an option whose polarity
  // differs from the answer's (one negated, the other not) never matches.

  // Characters that end a word. `#`, `+`, `.` and `-` are deliberately not
  // among them: "C#", "C++", "Node.js" and "Objective-C" are different answers
  // from "C" or "Node".
  const WORD_DELIM = /[\s()[\],/|:;!?]/;

  function boundaryAfter(text, i) {
    if (i >= text.length) return true;
    const ch = text[i];
    if (WORD_DELIM.test(ch)) return true;
    // "No." / "No -" at the end of a phrase still ends the word.
    return (ch === "." || ch === "-") && (i + 1 >= text.length || /\s/.test(text[i + 1]));
  }

  function startsWithWord(text, word) {
    return !!word && text.startsWith(word) && boundaryAfter(text, word.length);
  }

  function containsWord(text, word) {
    if (!word) return false;
    let from = 0;
    for (;;) {
      const i = text.indexOf(word, from);
      if (i < 0) return false;
      if ((i === 0 || WORD_DELIM.test(text[i - 1])) && boundaryAfter(text, i + word.length)) return true;
      from = i + 1;
    }
  }

  function leadingYesNo(text) {
    if (startsWithWord(text, "yes")) return "yes";
    if (startsWithWord(text, "no")) return "no";
    return "";
  }

  const NEGATION = /(?:^|[^a-z])(?:no|not|never|none|cannot)(?![a-z])|n['’]t(?![a-z])/;
  const isNegated = (text) => NEGATION.test(text);

  /**
   * How well an option's text answers `target` (both normalised): 0 exact,
   * 1 the same leading Yes/No, 2 option starts with the answer, 3 answer
   * starts with the option, 4 answer is a whole word inside the option;
   * -1 is no match at all.
   */
  function matchRank(text, target) {
    if (!text || !target) return -1;
    if (text === target) return 0;
    if (TRANSIENT_OPTION.test(text)) return -1;
    const lead = leadingYesNo(target);
    if (lead) {
      if (leadingYesNo(text) !== lead) return -1;
      if (target === lead) return 1;
    }
    if (isNegated(text) !== isNegated(target)) return -1;
    if (startsWithWord(text, target)) return 2;
    if (startsWithWord(target, text)) return 3;
    if (containsWord(text, target)) return 4;
    return -1;
  }

  /**
   * The index of the option that answers `want`, or -1. `exactOnly` is for a
   * menu that cannot be tied to the widget being filled: there, only a row
   * that reads exactly as the answer may be clicked.
   *
   * There is no "first row" or "only row" fallback, on purpose. A row whose
   * text does not match is not an answer, however alone it is on screen.
   */
  function bestOptionIndex(texts, want, exactOnly) {
    const target = norm(want);
    if (!target) return -1;
    let best = -1;
    let bestRank = Infinity;
    texts.forEach((raw, i) => {
      const text = norm(raw);
      const rank = matchRank(text, target);
      if (rank < 0 || (exactOnly && rank !== 0)) return;
      // Among equals the most specific (shortest) option wins.
      if (rank < bestRank || (rank === bestRank && text.length < norm(texts[best]).length)) {
        best = i;
        bestRank = rank;
      }
    });
    return best;
  }

  TA.bestOptionIndex = bestOptionIndex;
  // Exposed for the test suite, like bestOptionIndex; hoisted from below.
  TA.chipCount = (el) => chipCount(el);

  function isVisible(el) {
    if (!el || !el.isConnected) return false;
    const rect = el.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return false;
    const style = window.getComputedStyle(el);
    return style.display !== "none" && style.visibility !== "hidden";
  }

  /** Write DOM .value via native setter without firing input/change events. */
  function setDomValueOnly(el, value) {
    const proto =
      el instanceof HTMLTextAreaElement
        ? HTMLTextAreaElement.prototype
        : el instanceof HTMLSelectElement
        ? HTMLSelectElement.prototype
        : HTMLInputElement.prototype;
    const descriptor = Object.getOwnPropertyDescriptor(proto, "value");
    if (descriptor && descriptor.set) {
      descriptor.set.call(el, value);
    } else {
      el.value = value;
    }
  }

  /** Write a value the way a user would, so React's value tracker stays in sync. */
  function setNativeValue(el, value) {
    setDomValueOnly(el, value);
    el.dispatchEvent(new Event("input", { bubbles: true }));
    el.dispatchEvent(new Event("change", { bubbles: true }));
  }

  /**
   * Type into a field.
   *
   * `keepFocus` matters more than it looks. A plain text input wants the blur:
   * that is what makes a portal run its validation. A dropdown's search box
   * does not — Workday closes the listbox on blur, so blurring straight after
   * typing tore the menu down before the option could be clicked, and every
   * skill silently went nowhere.
   */
  function fillText(el, value, keepFocus) {
    if (!isVisible(el) || el.disabled || el.readOnly) return false;
    try {
      el.focus({ preventScroll: true });
    } catch (e) {
      /* some widgets refuse focus */
    }
    if (el.isContentEditable) {
      el.textContent = value;
      el.dispatchEvent(new InputEvent("input", { bubbles: true }));
      if (!keepFocus) el.blur();
      return true;
    }
    setNativeValue(el, "");
    setNativeValue(el, value);
    if (!keepFocus) el.dispatchEvent(new Event("blur", { bubbles: true }));
    return norm(el.value) === norm(value) || el.value.length > 0;
  }

  /**
   * Press Enter on a field, the way a person commits a typed value.
   *
   * `keyCode`/`which` are legacy and read-only, so they cannot be passed
   * through the constructor — but plenty of widgets still read them, so they
   * are defined onto the event by hand.
   */
  function pressEnter(el) {
    // Guard against Enter accidentally submitting an enclosing form.
    const form = el && el.form;
    const blockSubmit = (e) => {
      e.preventDefault();
      e.stopImmediatePropagation();
    };
    if (form) form.addEventListener("submit", blockSubmit, true);
    try {
      for (const type of ["keydown", "keypress", "keyup"]) {
        const ev = new KeyboardEvent(type, {
          key: "Enter",
          code: "Enter",
          bubbles: true,
          cancelable: true,
        });
        try {
          Object.defineProperty(ev, "keyCode", { get: () => 13 });
          Object.defineProperty(ev, "which", { get: () => 13 });
        } catch (e) {
          /* non-configurable in some engines; key/code still carry it */
        }
        el.dispatchEvent(ev);
      }
    } finally {
      if (form) form.removeEventListener("submit", blockSubmit, true);
    }
  }

  // A committed entry in a multi-value picker, however the portal renders it.
  //
  // `selectedItemList` is the *container* Workday puts its chips in, and a
  // loose `*="selectedItem"` matched it. The count was therefore 1 before a
  // skill was added and 1 after, so `chipCount(el) > before` was never true
  // and every committed value was reported as a failure — and then wiped,
  // because the caller clears the box when it believes nothing landed.
  const CHIP_SELECTOR = [
    '[data-automation-id="selectedItem"]',
    '[data-automation-id^="selectedItem"]:not([data-automation-id$="List"])',
    '[data-automation-id="selectedItemList"] > li',
    '[data-automation-id="pill"]',
    '[class*="multi-value"]',
    '[class*="chip"]',
    '[class*="pill"]',
    '[class*="token"]',
  ].join(", ");

  /** How many values this picker currently holds. */
  function chipCount(el) {
    try {
      const nodes = Array.from(widgetScope(el).querySelectorAll(CHIP_SELECTOR));
      // A node that holds other chips is the list, not an entry in it. And a
      // chip shows its value: an empty `class="chips-container"` matched
      // [class*="chip"] and counted as one, the selectedItemList bug again.
      return nodes.filter(
        (n) => !nodes.some((other) => other !== n && n.contains(other)) && (n.textContent || "").trim()
      ).length;
    } catch (e) {
      return 0;
    }
  }

  // ── Workday prompt widgets ─────────────────────────────────────────────────
  //
  // Workday's searchable pickers (Skills, Degree, Field of Study, Source) are
  // not "type into a box and click a row". Two facts make them work, both
  // taken from job_app_filler by Berel Levy (BSD-3-Clause,
  // github.com/berellevy/job_app_filler), which drives these widgets reliably:
  //
  //   1. The value is committed through React's own `onKeyDown` prop with a
  //      Tab key and the answer as `target.value`. The widget is React
  //      controlled, so a typed DOM value is state React never adopts.
  //   2. The menu is not inside the field. It is a popup at body level, tied
  //      back to its widget by `data-associated-widget`. Scanning the page for
  //      options finds some other control's menu as readily as this one's.
  //
  // Which is why typing and waiting never worked here no matter how long it
  // waited: nothing was listening to what was typed.

  const WD_CONTAINER =
    '[data-automation-id="multiSelectContainer"], [data-automation-id="multiselectInputContainer"]';
  const WD_CHIP =
    '[data-automation-id="selectedItemList"] > li, [data-automation-id="selectedItem"]';
  const WD_OPTION =
    '[data-automation-id="promptOption"], [data-automation-id="promptLeafNode"], [role="option"]';
  const WD_POPUP =
    '[data-automation-widget="wd-popup"], [data-automation-id="activeListContainer"]';

  /**
   * Call React's handler on `el` through react-bridge.js, which runs in the
   * page's world. Reading `__reactProps$…` from here found nothing: a content
   * script is in an isolated world and never sees the page's JS properties,
   * so on a live tenant every prompt looked prop-less and Skills fell back to
   * typing. Returns "ok", "noprops", or "nobridge" when nothing answered.
   */
  let reactSeq = 0;
  function viaBridgeMeta(el, msg) {
    const token = `ta${Date.now().toString(36)}${(reactSeq += 1)}`;
    el.setAttribute("data-quill-react", token);
    el.removeAttribute("data-quill-react-result");
    el.removeAttribute("data-quill-react-fiber");
    try {
      document.dispatchEvent(
        new CustomEvent("Quill:react", { detail: JSON.stringify({ token, ...msg }) })
      );
      return {
        result: el.getAttribute("data-quill-react-result") || "nobridge",
        hasFiber: el.getAttribute("data-quill-react-fiber") === "1",
      };
    } finally {
      el.removeAttribute("data-quill-react");
      el.removeAttribute("data-quill-react-result");
      el.removeAttribute("data-quill-react-fiber");
    }
  }

  function viaBridge(el, msg) {
    return viaBridgeMeta(el, msg).result;
  }

  async function waitFor(test, timeoutMs) {
    const deadline = Date.now() + (timeoutMs || 800);
    while (Date.now() < deadline && !cancelRequested) {
      try {
        if (test()) return true;
      } catch (e) {
        /* keep waiting */
      }
      await sleep(25);
    }
    return false;
  }

  /** The multi-select container that owns `el`, if this is a Workday prompt. */
  function workdayContainer(el) {
    if (!el || !el.closest) return null;
    return el.closest(WD_CONTAINER) || el.querySelector?.(WD_CONTAINER) || null;
  }

  /** The formField wrapper if present, so sibling selectedItemLists count too. */
  function workdayScope(container) {
    if (!container || !container.closest) return container;
    return (
      container.closest(
        '[data-automation-id*="formField"], [data-automation-id*="FormField"]'
      ) || container
    );
  }

  function optionText(row) {
    return (
      (row.getAttribute && row.getAttribute("data-automation-label")) ||
      row.innerText ||
      row.textContent ||
      ""
    );
  }

  function collectWidgetIds(container) {
    const raw = [];
    const addIds = (node) => {
      if (!node || !node.getAttribute) return;
      for (const attr of [
        "id",
        "data-uxi-widget-id",
        "data-uxi-element-id",
        "data-uxi-multiselect-id",
        "aria-controls",
        "aria-owns",
      ]) {
        const v = node.getAttribute(attr);
        if (v) raw.push(v);
      }
    };
    const formField = workdayScope(container);
    let node = container;
    for (let i = 0; i < 6 && node && node !== document.body; i += 1) {
      addIds(node);
      if (node === formField) break;
      node = node.parentElement;
    }
    if (container && container.querySelectorAll) {
      for (const child of container.querySelectorAll(
        "input, [data-uxi-widget-id], [data-uxi-element-id], [data-uxi-multiselect-id], [aria-controls], [aria-owns]"
      )) {
        addIds(child);
      }
    }
    return Array.from(new Set(raw));
  }

  function isSelectedItemList(node) {
    if (!node || !node.getAttribute) return false;
    return (
      node.getAttribute("data-automation-id") === "selectedItemList" ||
      !!(node.closest && node.closest('[data-automation-id="selectedItemList"]'))
    );
  }

  /**
   * The popup holding this widget's options.
   *
   * Tied by `data-associated-widget`, `data-uxi-multiselect-id`, or
   * `aria-controls`/`aria-owns`, so a second picker open elsewhere on the page
   * cannot supply the rows this one gets clicked from. Never treats the
   * widget's own `selectedItemList` (which also carries role="listbox" and
   * child promptOption nodes on live Workday tenants) as a search popup.
   */
  function workdayPopup(container) {
    const ids = collectWidgetIds(container);
    const popups = Array.from(document.querySelectorAll(WD_POPUP)).filter(
      (p) => isVisible(p) && !isSelectedItemList(p)
    );

    for (const id of ids) {
      const escId = CSS.escape(id);
      let own = null;
      try {
        own = popups.find(
          (p) =>
            p.getAttribute("data-associated-widget") === id ||
            p.getAttribute("data-uxi-multiselect-id") === id ||
            p.id === id ||
            p.querySelector(
              `[data-associated-widget="${escId}"], [data-uxi-multiselect-id="${escId}"]`
            )
        );
      } catch (e) {
        own = null;
      }
      if (own) return { popup: own, owned: true };

      // Direct aria-controls / aria-owns / data-associated-widget lookup when
      // a tenant renders the listbox without `data-automation-widget="wd-popup"`.
      // Never adopt the widget container itself (or its selectedItemList).
      const byId = document.getElementById(id);
      if (
        byId &&
        byId !== container &&
        !byId.contains(container) &&
        !container.contains(byId) &&
        !isSelectedItemList(byId) &&
        isVisible(byId) &&
        workdayOptionNodes(byId).length
      ) {
        return { popup: byId, owned: true };
      }
      try {
        const assoc = document.querySelector(`[data-associated-widget="${escId}"]`);
        if (assoc && !isSelectedItemList(assoc) && isVisible(assoc) && workdayOptionNodes(assoc).length) {
          return { popup: assoc, owned: true };
        }
      } catch (e) {
        /* malformed id */
      }
    }

    // In-scope listbox rendered inside the widget's own formField wrapper
    // (explicitly skipping selectedItemList, which holds already-picked chips).
    const scope = workdayScope(container);
    if (scope) {
      const local = Array.from(
        scope.querySelectorAll('[role="listbox"], [data-automation-id="activeListContainer"]')
      ).find((n) => !isSelectedItemList(n) && isVisible(n) && workdayOptionNodes(n).length);
      if (local) return { popup: local, owned: true };
    }

    if (!popups.length) return { popup: null, owned: false };

    // Workday appends the newest popup last. Taking it is a guess, so the
    // caller is told it is one — an unowned menu only gets clicked on a row
    // whose text actually matches, never on "it was the only row".
    return { popup: popups[popups.length - 1], owned: false };
  }

  function workdayOptionNodes(scope) {
    const raw = Array.from(scope.querySelectorAll(WD_OPTION)).filter(
      (r) =>
        isVisible(r) &&
        !r.closest(".iti__country-list") &&
        !r.closest('[data-automation-id="selectedItemList"]')
    );
    // Prefer leaf promptOption nodes over an outer role="option" wrapper so we
    // never duplicate the same row twice in the scan.
    return raw.filter((n) => !raw.some((other) => other !== n && n.contains(other)));
  }

  function popupSignature(container) {
    const { popup } = workdayPopup(container);
    if (!popup) return "";
    return workdayOptionNodes(popup)
      .map((r) => norm(optionText(r)))
      .join("|");
  }

  function snapshotPopups() {
    const snap = new Map();
    for (const p of Array.from(document.querySelectorAll(WD_POPUP)).filter(
      (n) => isVisible(n) && !isSelectedItemList(n)
    )) {
      const sig = workdayOptionNodes(p)
        .map((r) => norm(optionText(r)))
        .join("|");
      snap.set(p, sig);
    }
    return snap;
  }

  const NO_RESULTS_OPTION =
    /^(no (matching )?(results|items|options)|no results found|no matches( found)?)\b/;

  /**
   * The rows this prompt is offering, waiting for fresh results to arrive.
   *
   * Two traps:
   *   1. The server round-trip takes 300–1800ms while the previous skill's rows
   *      (or a "Loading" row) sit on screen. Returning on the first non-empty
   *      render reads stale rows and misses every skill after the first.
   *   2. Another widget's decoy popup may already be open before our own popup
   *      arrives. Never adopt a pre-existing unowned popup whose rows never
   *      changed, and wait out a grace window for an owned popup.
   */
  async function workdayRows(container, want, staleKey, existingPopups, timeoutMs, checkLanded) {
    const started = Date.now();
    const deadline = started + (timeoutMs || 2500);
    const unownedGrace = Math.min(timeoutMs || 2500, 450);
    const scope = workdayScope(container);
    let last = { rows: [], owned: false, fresh: false, landed: false };
    let previous = null;
    let emptySteady = 0;

    while (Date.now() < deadline && !cancelRequested) {
      if (checkLanded && checkLanded()) {
        return { rows: [], owned: true, fresh: true, landed: true };
      }
      const { popup, owned } = workdayPopup(container);
      const rows = popup ? workdayOptionNodes(popup) : [];
      const texts = rows.map((r) => norm(optionText(r)));
      const key = texts.join("|");
      const hasReal = texts.some((t) => t && !TRANSIENT_OPTION.test(t));

      // Fast exit when an owned popup explicitly transitioned to "No Items",
      // or stayed on "No Items" past a short server round-trip window so
      // consecutive missing skills do not burn the full deadline each.
      if (owned && rows.length && !hasReal && texts.every((t) => NO_RESULTS_OPTION.test(t))) {
        if (!staleKey || key !== staleKey || Date.now() - started >= 400) {
          emptySteady += 1;
          if (emptySteady >= 2) return { rows: [], owned: true, fresh: true, landed: false };
        }
      } else {
        emptySteady = 0;
      }

      if (rows.length && hasReal) {
        if (owned) {
          // Take a match immediately; for a miss wait until the menu updates
          // off staleKey and holds still. Never return unchanged stale rows as
          // a fresh answer — doing so would trick the caller into thinking Tab
          // handled the search and suppress the Enter fallback.
          if (bestOptionIndex(texts, want, false) >= 0) {
            return { rows, owned: true, fresh: true, landed: false };
          }
          const changed = !staleKey || key !== staleKey;
          if (changed && key === previous) return { rows, owned: true, fresh: true, landed: false };
          if (changed) last = { rows, owned: true, fresh: true, landed: false };
        } else {
          // An unowned popup that already existed untouched before this query,
          // or whose data-associated-widget points to another element in the
          // DOM, belongs to another control (decoy), not to our search.
          const isUntouchedDecoy =
            existingPopups && existingPopups.has(popup) && existingPopups.get(popup) === key;
          const assocId = popup.getAttribute("data-associated-widget") || "";
          const foreignOwner = assocId ? document.getElementById(assocId) : null;
          const pointsElsewhere = !!(foreignOwner && (!scope || !scope.contains(foreignOwner)));
          if (!isUntouchedDecoy && !pointsElsewhere) {
            const changed = !staleKey || key !== staleKey;
            if (Date.now() - started >= unownedGrace) {
              return { rows, owned: false, fresh: changed, landed: false };
            }
            last = { rows, owned: false, fresh: changed, landed: false };
          }
        }
      }
      previous = key;
      await sleep(40);
    }
    return last;
  }

  function pickWorkdayOptionIndex(texts, want, owned, fresh) {
    if (owned) return bestOptionIndex(texts, want, false);
    if (!fresh) return bestOptionIndex(texts, want, true);
    const i = bestOptionIndex(texts, want, false);
    if (i < 0) return -1;
    // On a freshly opened/updated popup whose id did not match our widget ids,
    // allow exact (0) or starts-with-word (2, e.g. "Java (Programming Language)")
    // while refusing loose contains matches.
    return matchRank(norm(texts[i]), norm(want)) <= 2 ? i : -1;
  }

  function workdayChipTexts(container) {
    try {
      const scope = workdayScope(container);
      const nodes = Array.from(scope.querySelectorAll(WD_CHIP));
      const leaves = nodes.filter(
        (n) => !nodes.some((other) => other !== n && n.contains(other))
      );
      return leaves.map((n) => norm(n.innerText || n.textContent || "")).filter(Boolean);
    } catch (e) {
      return [];
    }
  }

  function workdayChips(container) {
    return workdayChipTexts(container).length;
  }

  function chipMatchesValue(chipText, target) {
    if (!chipText || !target) return false;
    if (chipText === target) return true;
    // Workday taxonomy chips append a parenthetical qualifier
    // ("Java (Programming Language)"), put an acronym in parens
    // ("Structured Query Language (SQL)"), or include a remove glyph ("×").
    // Do NOT use startsWithWord — "React Native" must not suppress "React".
    if (chipText.startsWith(`${target} (`)) return true;
    if (chipText.includes(`(${target})`)) return true;
    if (chipText === `${target} ×` || chipText === `${target} x`) return true;
    return false;
  }

  function alreadySelectedChip(el, value) {
    const target = norm(value);
    if (!target) return false;
    const container = workdayContainer(el);
    if (container) {
      if (workdayChipTexts(container).some((t) => chipMatchesValue(t, target))) {
        return true;
      }
    }
    try {
      const nodes = Array.from(widgetScope(el).querySelectorAll(CHIP_SELECTOR));
      return nodes
        .filter((n) => !nodes.some((other) => other !== n && n.contains(other)))
        .some((n) => chipMatchesValue(norm(n.textContent || ""), target));
    } catch (e) {
      return false;
    }
  }

  /** What this widget itself displays, normalised. */
  function shownIn(container) {
    try {
      return norm(workdayScope(container).innerText || container.textContent || "");
    } catch (e) {
      return "";
    }
  }

  function rowSelectionState(row) {
    const menuItem = row.closest('[data-automation-id="menuItem"], [role="option"]');
    const leaf =
      row.closest('[data-automation-id="promptLeafNode"]') ||
      (menuItem && menuItem.querySelector('[data-automation-id="promptLeafNode"]'));
    // Query input[type="checkbox"]/input[type="radio"] separately from wrapper
    // nodes: in Workday's DOM checkboxPanel / radioBtn can either wrap the
    // <input> or be the <input> itself.
    const inputBox =
      (menuItem && menuItem.querySelector('input[type="checkbox"], input[type="radio"]')) ||
      row.querySelector('input[type="checkbox"], input[type="radio"]');
    const checkboxWrap =
      (menuItem &&
        menuItem.querySelector('[data-automation-id="checkbox"], [data-automation-id="radioBtn"]')) ||
      row.querySelector('[data-automation-id="checkbox"], [data-automation-id="radioBtn"]');
    const panelBox =
      (menuItem && menuItem.querySelector('[data-automation-id="checkboxPanel"]')) ||
      row.querySelector('[data-automation-id="checkboxPanel"]');
    const box = inputBox || panelBox || checkboxWrap;
    const isCheckedValue = (v) => /^(true|checked)$/i.test((v || "").trim());
    // Live Workday multiselect & single-select prompt rows set
    // aria-selected="true" on the FIRST (keyboard-highlighted) option even
    // while its checkbox/radio is unchecked (aria-label="... not checked",
    // data-automationcheckboxchecked="false",
    // data-uxi-multiselectlistitem-isselected="false"). When any checkbox/radio
    // or explicit checked-state attribute exists, trust ONLY that — never
    // menuItem[aria-selected="true"], or row #1 is skipped without clicking.
    const hasCheckboxMeta = !!(
      inputBox ||
      checkboxWrap ||
      panelBox ||
      (leaf &&
        (leaf.hasAttribute("data-automation-checked") ||
          leaf.hasAttribute("data-uxi-multiselectlistitem-isselected")))
    );
    const selected = () => {
      if (hasCheckboxMeta) {
        return !!(
          (inputBox &&
            (inputBox.checked || inputBox.getAttribute("aria-checked") === "true")) ||
          (checkboxWrap &&
            (isCheckedValue(checkboxWrap.getAttribute("data-automationcheckboxchecked")) ||
              isCheckedValue(checkboxWrap.getAttribute("data-automationradiochecked")) ||
              checkboxWrap.getAttribute("aria-checked") === "true")) ||
          (leaf &&
            (leaf.getAttribute("data-uxi-multiselectlistitem-isselected") === "true" ||
              isCheckedValue(leaf.getAttribute("data-automation-checked")))) ||
          (panelBox &&
            panelBox !== inputBox &&
            (panelBox.getAttribute("aria-checked") === "true" ||
              isCheckedValue(panelBox.getAttribute("data-automation-checked"))))
        );
      }
      const ariaLabel = (menuItem && menuItem.getAttribute("aria-label")) || "";
      if (/\bnot (checked|selected)\b/i.test(ariaLabel)) return false;
      return !!(
        (menuItem && menuItem.getAttribute("aria-selected") === "true") ||
        row.getAttribute("aria-selected") === "true"
      );
    };
    return { menuItem, box, selected };
  }

  /** Click a Workday prompt row, falling back to its menuItem/checkbox without unticking it. */
  async function clickWorkdayRow(row, checkLanded) {
    const { menuItem, box, selected } = rowSelectionState(row);
    // Already selected in the popup — clicking again would deselect it.
    if (selected()) return true;

    row.scrollIntoView({ block: "nearest" });
    row.click();
    if (await waitFor(checkLanded, 900)) return true;

    // If row.click() already ticked the checkbox/option or closed the popup,
    // wait for the async chip rather than clicking again and toggling it off.
    if (selected() || !row.isConnected) {
      return (await waitFor(checkLanded, 1200)) || selected();
    }

    if (box && box !== row && box.isConnected) {
      box.click();
      if (await waitFor(checkLanded, 900)) return true;
      if (selected() || !box.isConnected) {
        return (await waitFor(checkLanded, 1200)) || selected();
      }
    }
    if (menuItem && menuItem !== row && menuItem.isConnected) {
      menuItem.click();
      if (await waitFor(checkLanded, 900)) return true;
    }
    return checkLanded();
  }

  /**
   * Feed values into a Workday prompt. Returns the number committed, or null
   * when this is not a Workday prompt and the generic path should run.
   */
  async function fillWorkdayPrompt(el, values) {
    const container = workdayContainer(el);
    if (!container) return null;
    const input = container.querySelector("input");
    if (!input) return null;
    const probe = viaBridgeMeta(input, { op: "probe" });
    if (probe.result !== "ok") return null;

    // One line per value, so a live tenant that commits one skill of ten says
    // which step failed for the other nine. Recording only; nothing here
    // changes what gets clicked. Read it with TA.skillTrace in the console.
    const trace = [];
    TA.skillTrace = trace;

    // Tenants split between two Workday prompt mechanisms:
    //   "tab"   — React onKeyDown(Tab) searches and commits or opens wd-popup
    //   "enter" — Workday Skills searchBox: typing updates React state, Enter
    //             submits the search to the server and opens wd-popup.
    // "auto" tries Tab first and falls back to type+Enter if Tab opens nothing,
    // then locks onto whichever mechanism works so skills 2..N run fast.
    let mode = "auto";
    let added = 0;
    let already = 0;

    for (const value of values) {
      if (cancelRequested) break;
      if (alreadySelectedChip(container, value)) {
        already += 1;
        trace.push({ value, skipped: "already selected", landed: true });
        continue;
      }

      const step = {
        value, mode, chipsBefore: 0, tab: "", committedByTab: false,
        usedEnter: false, popup: "", rows: [], picked: -1, clicked: "",
        landed: false, chipsAfter: 0,
      };
      trace.push(step);
      const before = workdayChips(container);
      step.chipsBefore = before;
      const shownBefore = shownIn(container);
      const existingPopups = snapshotPopups();
      // Evidence that THIS widget took `text`: a new chip in its own list, or
      // its own display newly reading the value. Never "some popup closed" —
      // the value goes in through React's handler, so the input is always
      // empty, and any menu closing anywhere made that check pass.
      const landed = (text) =>
        workdayChips(container) > before ||
        (!containsWord(shownBefore, norm(text)) && containsWord(shownIn(container), norm(text)));

      let ok = false;
      let sawOwnedPopup = false;

      if (mode !== "enter") {
        input.focus({ preventScroll: true });
        const staleKey = popupSignature(container);
        step.tab = viaBridge(input, { op: "keydown", key: "Tab", value });
        if (step.tab === "ok") {
          const tabWait = mode === "tab" ? 2500 : 900;
          const res = await workdayRows(
            container, value, staleKey, existingPopups, tabWait, () => landed(value)
          );
          if (res.landed) {
            ok = true;
            step.committedByTab = true;
          } else {
            const { rows, owned, fresh } = res;
            if (owned && fresh && rows.length) sawOwnedPopup = true;
            const texts = rows.map((r) => optionText(r));
            step.popup = rows.length ? (owned ? "owned" : "unowned") : "none";
            step.rows = texts.slice(0, 8).map((t) => norm(t).slice(0, 60));
            const i = pickWorkdayOptionIndex(texts, value, owned, fresh);
            step.picked = i;
            const row = i >= 0 ? rows[i] : null;
            if (row && !cancelRequested) {
              const rowText = optionText(row) || value;
              step.clicked = norm(rowText).slice(0, 60);
              ok = await clickWorkdayRow(row, () => landed(rowText) || landed(value));
            }
          }
          if (ok && mode === "auto") mode = "tab";
        }
      }

      if (cancelRequested) break;

      // Workday Skills searchBox fallback: type via native setter (triggers
      // React onChange) + press Enter once (real DOM Enter when React fiber
      // delegation is mounted so we never double-fire onKeyDown, else bridge),
      // then wait for fresh server-returned rows in wd-popup and click.
      if (!ok && mode !== "tab" && !sawOwnedPopup) {
        step.usedEnter = true;
        const enterStaleKey = popupSignature(container);
        const enterExisting = snapshotPopups();
        try {
          if (document.activeElement !== input) {
            container.click();
            input.focus({ preventScroll: true });
          }
        } catch (e) { /* ignore focus errors */ }
        // Avoid mid-loop empty-string input events, which race with async
        // searchBox listeners; only clear first if the box already holds value.
        if (input.value === value) setNativeValue(input, "");
        setNativeValue(input, value);
        await sleep(25);
        if (probe.hasFiber && input.value === value) {
          pressEnter(input);
        } else {
          const enterRes = viaBridge(input, { op: "keydown", key: "Enter", value });
          if (enterRes !== "ok") pressEnter(input);
        }

        const res = await workdayRows(
          container, value, enterStaleKey, enterExisting, 2500, () => landed(value)
        );
        if (res.landed) {
          ok = true;
        } else {
          const { rows, owned, fresh } = res;
          const texts = rows.map((r) => optionText(r));
          step.popup = rows.length ? (owned ? "owned" : "unowned") : "none";
          step.rows = texts.slice(0, 8).map((t) => norm(t).slice(0, 60));
          const i = pickWorkdayOptionIndex(texts, value, owned, fresh);
          step.picked = i;
          const row = i >= 0 ? rows[i] : null;
          if (row && !cancelRequested) {
            const rowText = optionText(row) || value;
            step.clicked = norm(rowText).slice(0, 60);
            ok = await clickWorkdayRow(row, () => landed(rowText) || landed(value));
          }
        }
        if (ok && mode === "auto") mode = "enter";
      }

      step.landed = ok;
      step.chipsAfter = workdayChips(container);
      if (ok) added += 1;
      await sleep(30);
    }

    // Clear the search input once after the loop and dismiss the popup.
    if (input.value) setNativeValue(input, "");
    document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    try {
      console.info(
        `[Quill] skills: +${added} added (${already} already selected) / ${values.length} (mode=${mode})`
      );
      console.table(trace.map((s) => ({ ...s, rows: (s.rows || []).join(" | ") })));
    } catch (e) { /* the trace must never cost the fill */ }
    const needed = values.length - already;
    return needed === 0 ? already : added;
  }

  function fillSelect(el, label) {
    if (!isVisible(el) || el.disabled) return false;
    const options = Array.from(el.options);
    const want = norm(label);
    let match =
      options.find((o) => norm(o.text) === want) ||
      options.find((o) => norm(o.value) === want && want) ||
      options[bestOptionIndex(options.map((o) => o.text), label)];
    if (!match) return false;
    el.focus({ preventScroll: true });
    setNativeValue(el, match.value);
    return true;
  }

  const isChecked = (el) => !!el.checked || el.getAttribute("aria-checked") === "true";

  /**
   * Tick a checkbox.
   *
   * The state is read back after a wait, not on the line after the click.
   * Workday's checkbox is React controlled and reports through `aria-checked`
   * a tick later, so reading `el.checked` immediately said false, and the old
   * fallback then forced `el.checked = true` by hand — which React owns and
   * reverts, leaving the box visibly unticked while the run reported success.
   */
  async function fillCheckbox(el) {
    if (el.disabled) return false;
    if (isChecked(el)) return true;
    const label = (el.labels && el.labels[0]) || el.closest("label");
    const panel =
      el.closest('[data-automation-id="checkboxPanel"], [data-automation-id="checkbox"]');
    if (isVisible(el)) {
      el.scrollIntoView({ block: "center" });
      el.click();
      if (await waitFor(() => isChecked(el), 600)) return true;
    } else if (!(label && isVisible(label)) && !(panel && isVisible(panel))) {
      return false;
    }

    // Some tenants only bind the handler to the visible label (or hide the
    // native box with opacity:0 behind a custom styled label/checkboxPanel).
    if (label && isVisible(label)) {
      label.scrollIntoView({ block: "center" });
      label.click();
      if (await waitFor(() => isChecked(el), 600)) return true;
    }
    if (panel && panel !== el && isVisible(panel)) {
      panel.scrollIntoView({ block: "center" });
      panel.click();
      if (await waitFor(() => isChecked(el), 600)) return true;
    }
    return isChecked(el);
  }

  // Workday writes a date as two spinbuttons, aria-label "Month" and "Year"
  // (plus "Day" where the day is asked for). The empty pair is what renders as
  // "MM/YYYY".
  const DATE_PART_LABEL = /^(month|day|year)$/i;
  const DATE_PART_ID_RE = /dateSection(Month|Day|Year)/i;

  function isDatePart(el) {
    if (!el || el.tagName !== "INPUT") return false;
    const aria = (el.getAttribute("aria-label") || "").trim();
    if (DATE_PART_LABEL.test(aria)) return true;
    const auto = el.getAttribute("data-automation-id") || "";
    if (DATE_PART_ID_RE.test(auto) || DATE_PART_ID_RE.test(el.id || "")) return true;
    if (el.getAttribute("role") === "spinbutton") return true;
    const ph = (el.getAttribute("placeholder") || "").trim().toLowerCase();
    return (
      (ph === "mm" || ph === "dd" || ph === "yyyy") &&
      !!el.closest('[data-automation-id="dateInputWrapper"], [data-automation-id="dateWidget"]')
    );
  }

  function datePartKind(el) {
    const blob = `${el.getAttribute("data-automation-id") || ""} ${el.id || ""} ${el.getAttribute("aria-label") || ""} ${el.getAttribute("placeholder") || ""}`;
    if (/year|yyyy/i.test(blob)) return "year";
    if (/day|\bdd\b/i.test(blob)) return "day";
    return "month";
  }

  function formatDatePart(el, n) {
    return datePartKind(el) === "year" ? String(n).padStart(4, "0") : String(n).padStart(2, "0");
  }

  function dateDisplayNode(el) {
    const auto = el.getAttribute("data-automation-id") || "";
    const m = auto.match(/(dateSection(?:Month|Day|Year))-input/i);
    if (!m || !el.parentElement) return null;
    return el.parentElement.querySelector(`[data-automation-id="${m[1]}-display"]`);
  }

  /**
   * Read back the numeric value actually held by a Workday date spinbutton.
   * Checks `el.value`, `aria-valuenow`, and any sibling `dateSection*-display`
   * so a box whose visible display still says "MM" (or wrong digits like "02")
   * is never misreported as filled.
   */
  function readDatePartNum(el) {
    const rawVal = (el.value || "").trim();
    const valNum = /^\d+$/.test(rawVal) ? parseInt(rawVal, 10) : NaN;
    const ariaNow = (el.getAttribute("aria-valuenow") || "").trim();
    const ariaNum = /^\d+$/.test(ariaNow) ? parseInt(ariaNow, 10) : NaN;
    const disp = dateDisplayNode(el);
    if (disp) {
      const dispText = (disp.innerText || disp.textContent || "").trim();
      if (!/^\d+$/.test(dispText)) return NaN;
      const dispNum = parseInt(dispText, 10);
      if (Number.isFinite(valNum) && valNum !== dispNum) return NaN;
      return dispNum;
    }
    if (Number.isFinite(valNum)) {
      if (Number.isFinite(ariaNum) && ariaNum > 0 && ariaNum !== valNum) return NaN;
      return valNum;
    }
    return Number.isFinite(ariaNum) && ariaNum > 0 ? ariaNum : NaN;
  }

  // How long a written value must survive before it counts. React reverts a
  // value it does not own on its next render, so reading it back on the line
  // after the write always agrees with what was just written.
  const HOLD_MS = 250;

  async function valueHolds(el, test) {
    if (!test(el.value)) return false;
    await sleep(HOLD_MS);
    return el.isConnected && test(el.value);
  }

  async function datePartHolds(el, n) {
    if (readDatePartNum(el) !== n) return false;
    await sleep(HOLD_MS);
    return el.isConnected && readDatePartNum(el) === n;
  }

  function dispatchSpinKey(el, key) {
    const code = key === "ArrowUp" ? 38 : key === "ArrowDown" ? 40 : 0;
    for (const type of ["keydown", "keyup"]) {
      const ev = new KeyboardEvent(type, {
        key,
        code: key,
        bubbles: true,
        cancelable: true,
      });
      try {
        Object.defineProperty(ev, "keyCode", { get: () => code });
        Object.defineProperty(ev, "which", { get: () => code });
      } catch (e) {
        /* non-configurable in some engines */
      }
      el.dispatchEvent(ev);
    }
  }

  async function typeDateDigits(el, formatted, n) {
    el.focus({ preventScroll: true });
    setNativeValue(el, "");
    let acc = "";
    for (const ch of formatted) {
      if (readDatePartNum(el) === n) break;
      if (document.activeElement !== el) el.focus({ preventScroll: true });
      const keyCode = ch.charCodeAt(0);
      const down = new KeyboardEvent("keydown", {
        key: ch,
        code: `Digit${ch}`,
        bubbles: true,
        cancelable: true,
      });
      try {
        Object.defineProperty(down, "keyCode", { get: () => keyCode });
        Object.defineProperty(down, "which", { get: () => keyCode });
      } catch (e) { /* ignore */ }
      el.dispatchEvent(down);
      acc += ch;
      setDomValueOnly(el, acc);
      el.dispatchEvent(
        new InputEvent("input", {
          bubbles: true,
          cancelable: false,
          inputType: "insertText",
          data: ch,
        })
      );
      const up = new KeyboardEvent("keyup", {
        key: ch,
        code: `Digit${ch}`,
        bubbles: true,
        cancelable: true,
      });
      el.dispatchEvent(up);
      await sleep(30);
    }
    el.dispatchEvent(new Event("change", { bubbles: true }));
    el.blur();
  }

  /**
   * Write one part of a Workday date, trying each mechanism Workday tenants
   * accept and verifying that the value survives React re-render (`datePartHolds`).
   *
   * 1. Spinbutton ArrowUp from `n - 1` without a prior `input` event (so React
   *    neither rejects `"0"` nor auto-advances focus on `"11"` before ArrowUp),
   *    followed by `click()` — the exact trick from job_app_filler (BSD-3-Clause).
   * 2. Spinbutton ArrowDown from `n + 1` (covers Month/Day = 01 when a tenant
   *    clamps `0` instead of incrementing `0 -> 1`).
   * 3. MAIN-world React `onKeyDown` via react-bridge.js (`op: "date-spin"`).
   * 4. Controlled native value write with zero-padded digits (`"01"` / `"2025"`).
   * 5. Digit-by-digit keyboard entry for masked date inputs.
   */
  async function fillDatePart(el, value) {
    const n = parseInt(String(value).trim(), 10);
    if (!Number.isFinite(n)) return false;
    if (readDatePartNum(el) === n) return true;
    const formatted = formatDatePart(el, n);

    try {
      el.scrollIntoView({ block: "center" });

      // Strategy 1: DOM value = n - 1 (no input event) + ArrowUp + click.
      el.focus({ preventScroll: true });
      setDomValueOnly(el, String(n - 1));
      dispatchSpinKey(el, "ArrowUp");
      el.click();
      if (await datePartHolds(el, n)) return true;

      // Strategy 1b: ArrowDown from n + 1 (handles min=1 clamping on Month/Day=01).
      el.focus({ preventScroll: true });
      setDomValueOnly(el, String(n + 1));
      dispatchSpinKey(el, "ArrowDown");
      el.click();
      if (await datePartHolds(el, n)) return true;

      // Strategy 2: MAIN-world React onKeyDown (job_app_filler React-props path).
      el.focus({ preventScroll: true });
      if (viaBridge(el, { op: "date-spin", key: "ArrowUp", value: String(n - 1) }) === "ok") {
        el.click();
        if (await datePartHolds(el, n)) return true;
      }

      // Strategy 3: Controlled native write with padded digits + blur.
      el.focus({ preventScroll: true });
      setNativeValue(el, "");
      setNativeValue(el, formatted);
      el.click();
      el.blur();
      if (await datePartHolds(el, n)) return true;

      // Strategy 4: Digit-by-digit keystrokes.
      await typeDateDigits(el, formatted, n);
      if (await datePartHolds(el, n)) return true;
    } catch (e) {
      return false;
    }
    return false;
  }

  /**
   * Choose a radio option.
   *
   * Same rule as the checkbox: click, then wait for the state. Forcing
   * `el.checked = true` when the click did not register is the pattern React
   * reverts on its next render — the option shows green and nothing is
   * recorded.
   */
  async function fillRadio(el) {
    if (el.disabled) return false;
    if (isChecked(el)) return true;
    const label = (el.labels && el.labels[0]) || el.closest("label");
    if (isVisible(el)) {
      el.scrollIntoView({ block: "center" });
      el.click();
      if (await waitFor(() => isChecked(el), 600)) return true;
    } else if (!label || !isVisible(label)) {
      return false;
    }

    if (label && isVisible(label)) {
      label.scrollIntoView({ block: "center" });
      label.click();
      if (await waitFor(() => isChecked(el), 600)) return true;
    }
    return isChecked(el);
  }

  /**
   * The options on screen right now.
   *
   * The `.iti__country-list` exclusion is load-bearing: roughly 240 hidden
   * phone-country rows sort first and consume the scan window, which makes
   * every dropdown look like it never opened.
   */
  function visibleOptions() {
    return Array.from(document.querySelectorAll(OPTION_SELECTOR)).filter(
      (o) =>
        isVisible(o) &&
        !o.closest(".iti__country-list") &&
        !o.closest('[data-automation-id="selectedItemList"]')
    );
  }

  // Rows a listbox shows while it is still working. They are not answers, and
  // clicking one picks nothing.
  const TRANSIENT_OPTION =
    /^(loading|searching|please wait|no (matching )?(results|items|options)|no results found|no matches( found)?|start typing|type to search|press enter|search)\b/;

  // How long to keep waiting for a menu that has not reacted to the typing at
  // all. Past this it is a static list that simply does not hold the answer,
  // and waiting out the full deadline on every value is what once cost 15
  // seconds across ten skills.
  const STALE_GRACE_MS = 1200;

  function optionKey(texts) {
    return texts.join("|");
  }

  /**
   * Click the option whose text best matches `want`, from an open listbox.
   *
   * A match is taken the moment it appears. A *miss*, though, is only believed
   * once the menu has actually responded to what was typed — it must differ
   * from what was on screen when this started, and then hold still for one
   * more sample.
   *
   * Workday's prompts search server-side. The menu is already open holding the
   * previous value's rows, or a "Loading" row, and the real results land a beat
   * later. Deciding on the first non-empty render therefore answered from the
   * stale list and returned false for every skill — while a person typing the
   * same text watched the match appear and clicked it. That is the whole
   * "manual search works, the extension does not" report.
   */
  async function pickOpenOption(want, deadlineMs) {
    const target = norm(want);
    const deadline = Date.now() + (deadlineMs || 2500);
    const started = Date.now();
    let entryKey = null;
    let previous = null;

    while (Date.now() < deadline && !cancelRequested) {
      const options = visibleOptions();
      const texts = options.map((o) => norm(optionText(o)));
      const key = optionKey(texts);
      if (entryKey === null) entryKey = key;

      if (options.length) {
        // Whole-word matching only: "No" must never land on "Yes, I will now
        // or in the future require sponsorship" because "now" contains "no".
        const i = bestOptionIndex(texts, target);
        if (i >= 0) {
          options[i].scrollIntoView({ block: "nearest" });
          options[i].click();
          return true;
        }
        // Believe a miss only once these rows are this query's own answer.
        const answered = key !== entryKey || Date.now() - started > STALE_GRACE_MS;
        if (answered && key === previous) break;
      }
      previous = key;
      await sleep(40);
    }

    // A settled list without a matching row is a miss. The lone row it shows
    // is a different answer however alone it is ("Other", a neighbour in the
    // taxonomy), and the field is left for the human rather than committed.
    return false;
  }

  /** Is any listbox rendered right now? Distinguishes "no match" from "no menu". */
  function anyOptionsVisible() {
    return visibleOptions().length > 0;
  }

  function closeListbox() {
    document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    document.body.click();
  }

  /** The container this widget owns, so a search box can be scoped to it. */
  function widgetScope(el) {
    return (
      el.closest(
        '[data-automation-id="multiSelectContainer"], [data-automation-id*="formField"],' +
          ' [class*="select__control"], [class*="select__value-container"], fieldset,' +
          " .field, .form-field"
      ) || el
    );
  }

  /**
   * The box to type into for THIS widget.
   *
   * Scoped to the widget first, and that is the whole point: a page-wide
   * `querySelectorAll(SEARCH_BOX_SELECTOR).pop()` happily returns a search box
   * belonging to some other control — Workday usually has one on screen — and
   * then every value is typed into the wrong field and matches nothing.
   */
  function searchBoxFor(el) {
    const scope = widgetScope(el);
    const inner = Array.from(scope.querySelectorAll(SEARCH_BOX_SELECTOR)).filter(isVisible);
    if (inner.length) return inner[inner.length - 1];
    try {
      if (el.matches(SEARCH_BOX_SELECTOR) && isVisible(el)) return el;
    } catch (e) {
      /* el may not support matches */
    }
    // Only now consider a portal-rendered box, which Workday uses for prompts.
    const outer = Array.from(document.querySelectorAll(SEARCH_BOX_SELECTOR)).filter(isVisible);
    return outer.length ? outer[outer.length - 1] : null;
  }

  async function openWidget(el) {
    try {
      el.scrollIntoView({ block: "center" });
      el.focus({ preventScroll: true });
      el.click();
    } catch (e) {
      return false;
    }
    await waitFor(() => anyOptionsVisible() || !!searchBoxFor(el), 220);
    return true;
  }

  /**
   * Pick the first real option from a dropdown/prompt (used explicitly for
   * "How Did You Hear About Us?", where employer taxonomies vary wildly and
   * Workday often nests a category folder above an async sub-list of choices,
   * or requires typing into a searchBox before showing results).
   */
  async function fillComboboxFirst(el, candidates) {
    if (!isVisible(el)) return false;
    const container = workdayContainer(el);
    const chipsBefore = container ? workdayChips(container) : 0;
    const shownBefore = container ? shownIn(container) : norm(el.innerText || el.value || "");
    const existingPopups = snapshotPopups();
    const isPlaceholderLabel = (t) =>
      !t ||
      TRANSIENT_OPTION.test(t) ||
      /^select( one| an option|\.\.\.)?$|^please select$|^-$|^--$|^search$|^back$/i.test(t);

    const isBackOrHeader = (r) => {
      if (!r || !r.getAttribute) return false;
      const auto = (r.getAttribute("data-automation-id") || "").toLowerCase();
      if (auto === "backbutton" || auto === "prompttitle") return true;
      if (r.closest('[data-automation-id="backButton"], [data-automation-id="promptTitle"]')) return true;
      return false;
    };

    const realOptions = () => {
      if (container) {
        const { popup, owned } = workdayPopup(container);
        if (popup) {
          const rows = workdayOptionNodes(popup).filter(
            (r) => !isBackOrHeader(r) && !isPlaceholderLabel(norm(optionText(r)))
          );
          const key = rows.map((r) => norm(optionText(r))).join("|");
          const untouchedDecoy =
            !owned && existingPopups.has(popup) && existingPopups.get(popup) === key;
          if (!untouchedDecoy && rows.length) return rows;
        }
      }
      return visibleOptions().filter(
        (o) => !isBackOrHeader(o) && !isPlaceholderLabel(norm(optionText(o)))
      );
    };

    const hasChipContainer = Boolean(
      container && container.querySelector('[data-automation-id="selectedItemList"], input')
    );
    const committed = () => {
      if (container) {
        if (workdayChips(container) > chipsBefore) return true;
        if (hasChipContainer) return false;
        const now = shownIn(container);
        return !!now && !isPlaceholderLabel(now) && now !== shownBefore;
      }
      const now = norm(el.innerText || el.value || "");
      return !!now && !isPlaceholderLabel(now) && now !== shownBefore;
    };

    const sigOf = (rows) => rows.map((r) => norm(optionText(r))).join("|");

    // Step 1: Open the browse list (prefer promptIcon, then button/input/container).
    // Wait for async XHR rows before trying a second click so we never toggle-close
    // a slow popup that was already opening.
    const promptIcon = container && container.querySelector('[data-automation-id="promptIcon"]');
    const trigger =
      promptIcon ||
      (container && (container.querySelector("button, input") || container)) ||
      el;
    if (!(await openWidget(trigger))) return false;
    let opened = await waitFor(() => realOptions().length > 0, 1200);
    if (!opened && container && trigger !== container && !cancelRequested) {
      container.click();
      opened = await waitFor(() => realOptions().length > 0, 900);
    }
    const input = (container && container.querySelector("input")) || (el.tagName === "INPUT" ? el : null);
    if (!opened && input && !cancelRequested) {
      input.focus({ preventScroll: true });
      pressEnter(input);
      opened = await waitFor(() => realOptions().length > 0, 1000);
    }

    // Step 2: Drill through up to 4 levels (e.g. Category -> Subcategory -> Leaf).
    // On each click, wait for EITHER commit OR an async sub-list with new rows —
    // never abort early while Workday shows "Loading...".
    const drillAndSelect = async () => {
      let prevSig = "";
      for (let depth = 0; depth < 4 && !cancelRequested; depth += 1) {
        const ready = await waitFor(() => {
          if (committed()) return true;
          const cur = realOptions();
          if (!cur.length) return false;
          return depth === 0 || sigOf(cur) !== prevSig;
        }, 2200);
        if (committed()) return true;
        if (!ready) break;

        const rows = realOptions();
        if (!rows.length) break;
        const first = rows[0];
        const sigBefore = sigOf(rows);
        const advanced = () => {
          if (committed()) return true;
          const cur = realOptions();
          return cur.length > 0 && sigOf(cur) !== sigBefore;
        };

        first.scrollIntoView({ block: "nearest" });
        first.click();
        // Wait briefly for commit or sub-list replacement; if the row itself is
        // still on screen unchanged, fall back to clickWorkdayRow (radio/checkbox/menuItem).
        const moved = await waitFor(advanced, 600);
        if (committed()) return true;
        if (!moved) {
          if (first.isConnected) {
            await clickWorkdayRow(first, advanced);
            if (committed()) return true;
          }
          // Still wait up to 1.6s more in case Workday is fetching an async sub-list
          // (popup temporarily shows Loading... with 0 realOptions).
          const asyncMoved = await waitFor(advanced, 1600);
          if (committed()) return true;
          if (!asyncMoved) break;
        }
        prevSig = sigBefore;
      }
      return committed();
    };

    if (opened && (await drillAndSelect())) {
      await sleep(50);
      return true;
    }

    // Step 3: Search-only prompt fallback — some Workday tenants do not render
    // options on bare click and require a search query + Enter/Tab.
    if (input && !cancelRequested) {
      const terms = [];
      const seenTerms = new Set();
      for (const t of [
        ...(Array.isArray(candidates) ? candidates : candidates ? [candidates] : []),
        "LinkedIn",
        "Website",
        "Job Board",
        "Internet",
        "Career",
      ]) {
        const k = norm(t);
        if (k && !seenTerms.has(k)) {
          seenTerms.add(k);
          terms.push(String(t));
        }
      }
      const probe = viaBridgeMeta(input, { op: "probe" });
      for (const term of terms) {
        if (cancelRequested || committed()) break;
        const staleKey = container ? popupSignature(container) : "";
        const snap = snapshotPopups();
        try {
          input.focus({ preventScroll: true });
        } catch (e) { /* ignore */ }
        if (input.value === term) setNativeValue(input, "");
        setNativeValue(input, term);
        await sleep(30);
        if (probe.result === "ok" && !probe.hasFiber) {
          const er = viaBridge(input, { op: "keydown", key: "Enter", value: term });
          if (er !== "ok") pressEnter(input);
        } else {
          pressEnter(input);
        }
        let rows = [];
        if (container) {
          const res = await workdayRows(container, term, staleKey, snap, 1800, committed);
          if (res.landed || committed()) {
            if (input.value) setNativeValue(input, "");
            return true;
          }
          rows = res.rows.filter((r) => !isBackOrHeader(r) && !isPlaceholderLabel(norm(optionText(r))));
        } else {
          await waitFor(() => realOptions().length > 0, 1400);
          rows = realOptions();
        }
        if (rows.length) {
          if (await drillAndSelect()) {
            if (input.value) setNativeValue(input, "");
            await sleep(50);
            return true;
          }
        }
      }
      if (input.value) setNativeValue(input, "");
    }

    closeListbox();
    await sleep(40);
    return committed();
  }

  /**
   * Drive a non-native dropdown: Workday's listbox button, react-select, or any
   * [role="combobox"]. Returns true only if an option was actually chosen.
   *
   * `value` may be a single string or a list of acceptable answers, best
   * first. The list matters because these options do not exist in the DOM
   * until the listbox opens, so the backend cannot know that this tenant
   * offers "Phone" and "Main" but no "Mobile".
   */
  async function fillCombobox(el, value, pickFirst) {
    if (!isVisible(el)) return false;
    const candidates = (Array.isArray(value) ? value : [value]).filter(Boolean);
    if (pickFirst) return fillComboboxFirst(el, candidates);
    if (!candidates.length) return false;

    // A single-value Workday prompt — Degree, Field of Study, Source, phone
    // country code — commits the same React way as the Skills picker.
    for (const candidate of candidates) {
      if (cancelRequested) break;
      const viaReact = await fillWorkdayPrompt(el, [candidate]);
      if (viaReact === null) break;         // not a Workday prompt
      if (viaReact > 0) return true;
    }
    if (cancelRequested) return false;

    if (!(await openWidget(el))) return false;

    for (const candidate of candidates) {
      if (cancelRequested) break;
      const search = searchBoxFor(el);
      if (search) {
        fillText(search, candidate, true);
        await sleep(60);
      } else if (el.tagName === "INPUT") {
        fillText(el, candidate, true);
        await sleep(60);
      }
      if (await pickOpenOption(candidate, 2000)) {
        await sleep(30);
        return true;
      }
      // Re-open if rejecting the last attempt collapsed the listbox.
      if (!searchBoxFor(el)) await openWidget(el);
    }

    const leftoverSearch = searchBoxFor(el);
    if (leftoverSearch && leftoverSearch.value) fillText(leftoverSearch, "", true);
    closeListbox();
    await sleep(30);
    return false;
  }

  /**
   * Feed several values into one picker (Workday's Skills field).
   * Each value is typed, matched and committed before the next one starts.
   */
  async function fillMultiselect(el, values) {
    // Workday first: its prompts ignore typed text or need Enter-to-search.
    const viaReact = await fillWorkdayPrompt(el, values);
    if (viaReact !== null) return viaReact > 0;

    let added = 0;
    let already = 0;
    // Some pickers have no listbox at all — they are tag inputs that commit on
    // Enter. Waiting 1.5s for a menu that will never render costs 15 seconds
    // across ten skills, so once we have established there is no menu we stop
    // waiting for one.
    let hasListbox = true;
    for (const value of values) {
      if (cancelRequested) break;
      if (alreadySelectedChip(el, value)) {
        already += 1;
        continue;
      }

      // The box is resolved against this widget every round. Taking the last
      // search box on the page — computed before the picker was even opened —
      // meant that whenever another control had one visible, every skill was
      // typed into the wrong input.
      let box = searchBoxFor(el);
      if (!box) {
        await openWidget(el);
        box = searchBoxFor(el);
      }
      if (!box && el.tagName === "INPUT") box = el;
      if (!box) continue;

      const before = chipCount(el);
      fillText(box, value, true);          // never blur: that closes the menu
      await sleep(60);

      // Prefer the portal's own taxonomy entry when it offers one...
      let ok = false;
      if (hasListbox) {
        // A generous deadline costs nothing now: a miss is settled by the menu
        // going quiet, not by running the clock out. What the deadline buys is
        // room for a slow taxonomy search on the far side of a server.
        ok = await pickOpenOption(value, 2200);
        if (!ok && !anyOptionsVisible()) hasListbox = false;
      }

      // ...otherwise press Enter. On a tag input Enter commits directly as a
      // chip; on a search-on-Enter picker (Workday Skills without React props
      // on the input) Enter fetches and opens the listbox, so if no chip
      // appeared we check whether options arrived and pick from them.
      // Only where no menu is showing before Enter: with rows already on
      // screen Enter commits whichever row is highlighted ("Other").
      if (!ok && !anyOptionsVisible()) {
        pressEnter(box);
        ok = await waitFor(() => chipCount(el) > before || anyOptionsVisible(), 600);
        if (chipCount(el) > before) {
          ok = true;
        } else if (ok || (await waitFor(() => anyOptionsVisible(), 800))) {
          hasListbox = true;
          ok = await pickOpenOption(value, 2200);
        }
      }

      if (ok) {
        added += 1;
      } else {
        // Leave nothing half-typed — a stray value commits itself on blur.
        fillText(box, "", true);
      }
      await sleep(35);
    }

    const box = searchBoxFor(el);
    if (box) fillText(box, "", true);
    closeListbox();
    const needed = values.length - already;
    return needed === 0 ? already > 0 : added > 0;
  }

  const NON_RESUME_UPLOAD_RE =
    /cover[\s_-]*letter|transcript|portfolio|photo|headshot|avatar|writing[\s_-]*sample|work[\s_-]*sample/i;
  const RESUME_CONTAINER_SELECTOR = [
    '[data-automation-id="resumeSection"]',
    '[data-automation-id*="resume" i]',
    '[data-automation-id="attachments"]',
    '[data-automation-id="formField-attachments"]',
    '[data-automation-id*="file-upload" i]',
    '[data-automation-id*="fileUpload" i]',
    '[class*="dropzone" i]',
    '[class*="drop-zone" i]',
    '[class*="resume" i]',
    '[id*="resume" i]',
    '[data-field="resume"]',
  ].join(", ");

  function isNonResumeZone(node) {
    if (!node || !node.getAttribute) return false;
    const heading = node.querySelector("label, legend, h2, h3, h4, [data-automation-id$='label']");
    const blob = [
      node.id || "",
      node.getAttribute("data-automation-id") || "",
      node.getAttribute("aria-label") || "",
      heading ? heading.innerText || heading.textContent || "" : "",
    ].join(" ");
    return NON_RESUME_UPLOAD_RE.test(blob) && !/\b(resume|cv)\b/i.test(blob);
  }

  function isResumeFileInput(inp) {
    if (!inp || inp.disabled) return false;
    const blob = [
      inp.name || "",
      inp.id || "",
      inp.getAttribute("aria-label") || "",
      inp.getAttribute("data-automation-id") || "",
    ].join(" ");
    if (NON_RESUME_UPLOAD_RE.test(blob) && !/\b(resume|cv)\b/i.test(blob)) return false;
    const wrap = inp.closest(RESUME_CONTAINER_SELECTOR) || inp.closest('.field, .form-field, fieldset, [data-automation-id*="formField"]');
    if (wrap && isNonResumeZone(wrap)) return false;
    return true;
  }

  function isResumeDeleteButton(btn, insideUploadItem) {
    if (!btn || !isVisible(btn) || btn.disabled) return false;
    const auto = (btn.getAttribute("data-automation-id") || "").toLowerCase();
    if (auto === "panel-set-delete-button") return false;
    if (
      !insideUploadItem &&
      btn.closest(
        '[data-automation-id^="workExperience-"], [data-automation-id^="education-"],' +
          ' [data-automation-id^="language-"], [data-automation-id^="website"]'
      )
    ) {
      return false;
    }
    if (auto === "delete-file") return true;
    const text = norm(btn.innerText || btn.textContent || "");
    const aria = norm(btn.getAttribute("aria-label") || "");
    const title = norm(btn.getAttribute("title") || "");
    const combined = `${text} ${aria} ${title}`.trim();
    if (/\b(experience|education|language|website|account|application|cover\s*letter)\b/i.test(combined)) {
      return false;
    }
    if (insideUploadItem) {
      return (
        /\b(delete|remove|clear)\b/i.test(combined) ||
        /^[×✕x]$/i.test((btn.innerText || btn.textContent || "").trim()) ||
        /delete|remove/i.test(`${btn.className || ""} ${btn.getAttribute("data-testid") || ""}`)
      );
    }
    return (
      /^(delete|remove|clear)$/i.test(text) ||
      /^(delete|remove|clear)$/i.test(aria) ||
      /\b(delete|remove|clear)\s+(file|resume|cv|attachment|document)\b/i.test(combined) ||
      (/^(delete|remove)\b/i.test(aria) && /\.(pdf|docx?|rtf|txt)\b/i.test(aria))
    );
  }

  function resumeContainerFor(el) {
    if (!el || !el.closest) return null;
    return (
      el.closest('[data-automation-id="resumeSection"], [data-automation-id*="resume" i], [data-automation-id="attachments"], [data-automation-id="formField-attachments"]') ||
      el.closest(RESUME_CONTAINER_SELECTOR) ||
      el.closest('.field, .form-field, fieldset, [data-automation-id*="formField"]')
    );
  }

  function findResumeDeleteButtons(scope) {
    const root = scope && scope.querySelectorAll ? scope : document;
    const out = [];
    const seen = new Set();
    const pushIfNew = (btn) => {
      if (!btn || seen.has(btn)) return;
      seen.add(btn);
      out.push(btn);
    };

    // 1. Workday's explicit uploaded-file cards (`file-upload-item`).
    const items = Array.from(root.querySelectorAll('[data-automation-id="file-upload-item"]'));
    for (const item of items) {
      if (!isVisible(item)) continue;
      const zone = item.closest(RESUME_CONTAINER_SELECTOR) || item.closest('[data-automation-id*="formField"], fieldset, .field, .form-field');
      if (zone && isNonResumeZone(zone)) continue;
      const explicit = item.querySelector('[data-automation-id="delete-file"]');
      if (explicit && isResumeDeleteButton(explicit, true)) {
        pushIfNew(explicit);
        continue;
      }
      for (const btn of item.querySelectorAll('button, [role="button"], a')) {
        if (isResumeDeleteButton(btn, true)) {
          pushIfNew(btn);
          break;
        }
      }
    }
    if (out.length) return out;

    // 2. Generic ATS remove/delete buttons inside resume upload containers.
    const containers =
      root !== document && root.matches && root.matches(RESUME_CONTAINER_SELECTOR)
        ? [root]
        : Array.from(root.querySelectorAll(RESUME_CONTAINER_SELECTOR));
    const searchRoots = containers.length ? containers : root !== document ? [root] : [];
    for (const box of searchRoots) {
      if (isNonResumeZone(box)) continue;
      for (const btn of box.querySelectorAll('button, [role="button"], a')) {
        if (isResumeDeleteButton(btn, false)) pushIfNew(btn);
      }
    }
    return out;
  }

  async function clearExistingResumes(scope) {
    let deleted = 0;
    for (let round = 0; round < 10; round += 1) {
      if (cancelRequested) break;
      const buttons = findResumeDeleteButtons(scope);
      if (!buttons.length) break;
      const btn = buttons[0];
      const item = btn.closest('[data-automation-id="file-upload-item"]');
      try {
        btn.scrollIntoView({ block: "center" });
      } catch (e) { /* ignore */ }
      btn.click();
      deleted += 1;
      await waitFor(
        () => !btn.isConnected || !isVisible(btn) || (item && (!item.isConnected || !isVisible(item))),
        2000
      );
      await sleep(80);
    }
    return deleted;
  }

  function findResumeFileInput(scope) {
    const roots = scope && scope !== document && scope.isConnected ? [scope, document] : [document];
    for (const root of roots) {
      const inputs = Array.from(root.querySelectorAll('input[type="file"]'));
      const hit = inputs.find(isResumeFileInput);
      if (hit) return hit;
    }
    return null;
  }

  TA.hasUploadedResume = function hasUploadedResume(root) {
    return findResumeDeleteButtons(root || document).length > 0;
  };

  TA.replaceUploadedResume = async function replaceUploadedResume(root, file) {
    if (!file) return false;
    const scope = root && root.querySelectorAll ? root : document;
    const deleted = await clearExistingResumes(scope);
    if (!deleted || cancelRequested) return false;
    await waitFor(() => !!findResumeFileInput(scope), 2500);
    const input = findResumeFileInput(scope);
    if (!input) return false;
    return fillFile(input, file, true);
  };

  /**
   * Put the resume bytes into a file input the way a file picker would.
   * When an old resume is already uploaded alongside this input, delete it
   * first so the new resume replaces it instead of duplicating or getting rejected.
   */
  async function fillFile(el, file, skipClear) {
    if (!file) return false;
    try {
      const container = resumeContainerFor(el);
      if (!skipClear) {
        const scope = container || document;
        const deleted = await clearExistingResumes(scope);
        if (cancelRequested) return false;
        if (deleted && !el.isConnected) {
          await waitFor(() => !!findResumeFileInput(container || document), 2500);
        }
      }
      const target = el.isConnected ? el : findResumeFileInput(container || document);
      if (!target) return false;

      // Clear first so uploading a replacement with the same filename still fires `change`.
      try {
        target.value = "";
      } catch (e) { /* some browsers forbid programmatic clear on file inputs */ }

      const dt = new DataTransfer();
      dt.items.add(file);
      target.files = dt.files;
      target.dispatchEvent(new Event("input", { bubbles: true }));
      target.dispatchEvent(new Event("change", { bubbles: true }));
      // Some boards listen for a drop on the dropzone rather than on the input.
      const zone = target.closest('[class*="dropzone" i], [class*="drop-zone" i], [data-automation-id*="attachment" i]');
      if (zone) {
        zone.dispatchEvent(new DragEvent("drop", { bubbles: true, dataTransfer: dt }));
      }
      return target.files && target.files.length > 0;
    } catch (e) {
      return false;
    }
  }

  function base64ToFile(b64, filename, mime) {
    const binary = atob(b64);
    const bytes = new Uint8Array(binary.length);
    for (let i = 0; i < binary.length; i += 1) bytes[i] = binary.charCodeAt(i);
    return new File([bytes], filename, { type: mime || "application/pdf" });
  }

  TA.base64ToFile = base64ToFile;

  /** Answers this dropdown will accept, best first. `values` is optional. */
  function comboCandidates(fill) {
    if (Array.isArray(fill.values) && fill.values.length) return fill.values;
    return [fill.value];
  }

  /**
   * Lever's Current location box (`#location-input` / `.location-input`) runs a
   * typeahead into `.dropdown-results .dropdown-location` and stores the chosen
   * place in a hidden `selectedLocation` input. Clicking a matching suggestion
   * sets that hidden field; if no dropdown renders, keep the typed text.
   */
  async function fillLeverLocation(el, value) {
    if (!fillText(el, value, true)) return false;
    const scope = el.closest(".application-field, .application-question") || document;
    const findItems = () =>
      Array.from(scope.querySelectorAll(".dropdown-results .dropdown-location, .dropdown-location"))
        .filter(isVisible);
    const appeared = await waitFor(() => findItems().length > 0, 1200);
    if (appeared) {
      const items = findItems();
      const texts = items.map((n) => n.innerText || n.textContent || "");
      const city = String(value).split(",")[0].trim();
      let idx = bestOptionIndex(texts, value, false);
      if (idx < 0 && city) idx = bestOptionIndex(texts, city, false);
      if (idx >= 0) {
        items[idx].click();
        await sleep(100);
        return true;
      }
    }
    el.dispatchEvent(new Event("blur", { bubbles: true }));
    return el.value.length > 0;
  }

  /**
   * Apply every fill in order. `resumeFile` may be null — file fills are then
   * reported as failures so the widget can tell the user to attach it by hand.
   */
  TA.applyFills = async function applyFills(fills, elements, resumeFile, onProgress) {
    const applied = [];
    const failed = [];

    // Run file uploads last: Lever's resume input sits at the top of the form
    // and triggers an async `/parseResume` request on change that can race with
    // and overwrite fields we are still filling.
    const ordered = [
      ...fills.filter((f) => f.action !== "file"),
      ...fills.filter((f) => f.action === "file"),
    ];

    for (const fill of ordered) {
      if (cancelRequested) break;
      if (fill.action === "skip") continue;
      const el = elements.get(String(fill.idx));
      if (!el || !el.isConnected) {
        failed.push({ ...fill, why: "element gone" });
        continue;
      }

      let ok = false;
      try {
        switch (fill.action) {
          case "text":
            // A Workday date part will not take a plain typed value reliably,
            // so `fillDatePart` tries spinbutton, React bridge, padded native,
            // and digit-by-digit entry and verifies the result survives render.
            if (isDatePart(el)) {
              ok = await fillDatePart(el, fill.value);
            } else if (el.id === "location-input" || el.classList.contains("location-input")) {
              ok = await fillLeverLocation(el, fill.value);
            } else {
              ok = fillText(el, fill.value);
            }
            break;
          case "select":
            ok = fillSelect(el, fill.value);
            if (!ok && !cancelRequested) ok = await fillCombobox(el, comboCandidates(fill), !!fill.pick_first);
            break;
          case "combobox":
            ok = await fillCombobox(el, comboCandidates(fill), !!fill.pick_first);
            break;
          case "multiselect":
            ok = await fillMultiselect(el, fill.values && fill.values.length ? fill.values : [fill.value]);
            break;
          case "checkbox":
            ok = await fillCheckbox(el);
            break;
          case "radio":
            ok = await fillRadio(el);
            break;
          case "file":
            ok = await fillFile(el, resumeFile);
            break;
          default:
            ok = false;
        }
      } catch (e) {
        ok = false;
      }

      if (ok) {
        TA.mark(el, fill.confidence === "low" ? "low" : "ok");
        applied.push(fill);
      } else if (cancelRequested) {
        break;
      } else {
        TA.mark(el, "fail");
        failed.push({ ...fill, why: "could not set" });
      }
      if (onProgress) onProgress(applied.length, failed.length);
      if (cancelRequested) break;
      if (fill.action === "combobox" || fill.action === "multiselect") await sleep(20);
    }

    return { applied, failed, stopped: cancelRequested };
  };

  // Repeating sections start collapsed behind an Add button. Each kind is
  // matched by its Workday container id first, then by explicit aria-label,
  // then by the tightest container holding its heading, so a portal that does
  // not use standard container ids still expands each section cleanly.
  const SECTION_SPECS = {
    experience: {
      entry: '[data-automation-id^="workExperience-"], [data-automation-id^="work-experience-"]',
      section: '[data-automation-id="workExperienceSection"], [data-automation-id*="workExperience"]',
      heading: /work experience|employment/i,
      ariaAdd: /\badd(\s+another)?\s+(work\s+experience|employment)\b/i,
    },
    education: {
      entry: '[data-automation-id^="education-"]',
      section: '[data-automation-id="educationSection"], [data-automation-id*="education"]',
      heading: /education|qualification/i,
      ariaAdd: /\badd(\s+another)?\s+education\b/i,
    },
    language: {
      entry: '[data-automation-id^="language-"], [data-automation-id^="languages-"], [data-automation-id^="languageSection-"]',
      section: '[data-automation-id="languageSection"], [data-automation-id*="languageSection"], [data-automation-id*="languagesSection"]',
      heading: /^languages?$/i,
      ariaAdd: /\badd(\s+another)?\s+languages?\b/i,
    },
    website: {
      entry: '[data-automation-id^="websitePanelSet-"], [data-automation-id^="website-"]',
      section: '[data-automation-id="websiteSection"], [data-automation-id*="website"]',
      heading: /websites?|social|links?/i,
      ariaAdd: /\badd(\s+another)?\s+websites?\b/i,
    },
  };

  // A label that appears exactly once per entry, used to count entries on a
  // tenant whose container ids we do not recognise.
  const ENTRY_ANCHORS = {
    experience: /^(job\s*title|company|employer)$/i,
    education: /^(school(\s+or\s+university)?|university|institution)$/i,
    language: /^language$/i,
    website: /^(url|website)$/i,
  };

  const ADD_BTN_SELECTOR =
    'button, [role="button"], a[role="button"], [data-automation-id="Add"],' +
    ' [data-automation-id="Add Another"], [data-automation-id="add-button"]';

  function anchorCount(kind) {
    const pattern = ENTRY_ANCHORS[kind];
    if (!pattern || typeof TA.scrape !== "function") return 0;
    try {
      return TA.scrape().fields.filter((f) =>
        pattern.test(norm(f.label || f.group_label || ""))
      ).length;
    } catch (e) {
      return 0;
    }
  }

  /**
   * How many entries of this section are on the page.
   *
   * The id-based count is the accurate one, but it returns 0 on any tenant
   * that does not use `workExperience-N`. That zero used to make
   * `expandSections` click Add once and then break on its own runaway guard
   * (`countEntries(spec) <= i` is `0 <= 0`), so a second employer was never
   * opened and the profile's entry 2 silently vanished from the application.
   * Counting the per-entry anchor label recovers the real number.
   */
  function countEntries(spec, kind) {
    const byId = document.querySelectorAll(spec.entry).length;
    if (byId) return byId;
    return anchorCount(kind);
  }

  /** The accessible name of a control, however the page chose to provide it. */
  function buttonName(el) {
    const aria = el.getAttribute("aria-label") || "";
    const auto = el.getAttribute("data-automation-id") || "";
    return norm([el.innerText, aria, auto].filter(Boolean).join(" "));
  }

  function isAddControl(b) {
    const text = norm(b.innerText || "");
    const aria = norm(b.getAttribute("aria-label") || "");
    const auto = norm(b.getAttribute("data-automation-id") || "");
    return (
      /^add( another)?$/.test(text) ||
      /(^| )add( another)?( |$)/.test(aria) ||
      auto === "add" ||
      auto === "add another" ||
      auto === "add-button"
    );
  }

  function sectionContainer(spec) {
    // An entry id like workExperience-1 also matches a loose *="workExperience"
    // selector, so a naive querySelector can return a single entry and the Add
    // button search is then scoped inside it, where no Add button exists.
    const candidates = Array.from(document.querySelectorAll(spec.section))
      .filter((node) => !node.matches(spec.entry));
    if (candidates.length) {
      // Outermost wins, so the section is not confused with a panel inside it.
      return candidates.reduce((a, b) => (a.contains(b) ? a : b));
    }
    // Heading fallback: pick the SMALLEST container that holds this section's
    // heading AND an Add button (never an outer page wrapper like #root that
    // contains every section's heading and would click Work Experience's Add
    // button when looking for Education or Languages).
    const heads = Array.from(
      document.querySelectorAll("h2, h3, h4, legend, [role='heading']")
    ).filter((h) => isVisible(h) && spec.heading.test(norm(h.innerText || "")));
    for (const head of heads) {
      let node = head.parentElement;
      for (let depth = 0; depth < 6 && node && node !== document.body; depth += 1) {
        const hasBtn = Array.from(node.querySelectorAll(ADD_BTN_SELECTOR))
          .some((b) => isVisible(b) && isAddControl(b));
        if (hasBtn) return node;
        node = node.parentElement;
      }
    }
    return null;
  }

  function addButtonFor(spec) {
    // Workday's real Add buttons name their own section in aria-label
    // ("Add Work Experience", "Add Education", "Add Languages", "Add Websites").
    if (spec.ariaAdd) {
      const explicit = Array.from(document.querySelectorAll(ADD_BTN_SELECTOR)).find(
        (b) => isVisible(b) && spec.ariaAdd.test(norm(b.getAttribute("aria-label") || ""))
      );
      if (explicit) return explicit;
    }
    const scope = sectionContainer(spec);
    if (!scope) return null;
    const buttons = Array.from(scope.querySelectorAll(ADD_BTN_SELECTOR)).filter(isVisible);
    // Exact match first, so "Add Another" wins over an unrelated "Add to list".
    return (
      buttons.find((b) => /^add( another)?$/.test(norm(b.innerText || ""))) ||
      buttons.find((b) => /^add( another)?$/.test(buttonName(b))) ||
      buttons.find((b) => isAddControl(b)) ||
      buttons.find((b) => /(^| )add( |$)/.test(buttonName(b))) ||
      null
    );
  }

  /** True if the page currently shows an Add button for any repeating section. */
  TA.hasExpandableSections = function hasExpandableSections() {
    return Object.values(SECTION_SPECS).some((spec) => !!addButtonFor(spec));
  };

  /**
   * Open as many entries as the profile can fill. Returns how many were added,
   * so the caller knows whether to re-scrape.
   */
  TA.expandSections = async function expandSections(needed) {
    let added = 0;
    for (const [kind, want] of Object.entries(needed || {})) {
      if (cancelRequested) break;
      const spec = SECTION_SPECS[kind];
      if (!spec || !want) continue;
      let have = countEntries(spec, kind);
      let guard = 0;
      while (have < want && guard < want + 2 && !cancelRequested) {
        guard += 1;
        const button = addButtonFor(spec);
        if (!button) break;
        try {
          button.scrollIntoView({ block: "center" });
        } catch (e) { /* ignore scroll errors */ }
        button.click();
        added += 1;
        // Poll until Workday mounts the new entry instead of guessing a fixed
        // 700ms sleep — handles both fast (200ms) and slow (1500ms) tenants.
        await waitFor(() => countEntries(spec, kind) > have, 1800);
        const now = countEntries(spec, kind);
        // Stop only if the click genuinely opened nothing — measured against
        // the count before the click, not against the loop index.
        if (now <= have) break;
        have = now;
      }
    }
    if (added) await sleep(100);
    return added;
  };

  // ── Section picking ────────────────────────────────────────────────────────
  //
  // Filling one part of a long form at a time. Workday's My Experience step is
  // the case that needs it: the user wants to deal with Work Experience, check
  // it, then move on to Education — rather than have every block written at
  // once and audit the lot.

  const PICK_FIELD_SELECTOR =
    'input:not([type="hidden"]), textarea, select, [role="combobox"],' +
    ' [data-automation-id="multiSelectContainer"], button[aria-haspopup="listbox"]';

  /**
   * The smallest block around `el` that holds more than one field.
   *
   * Stopping at the first container with two or more fields is what keeps the
   * selection tight — walking to the outermost match would just reselect the
   * whole form, which is the thing being avoided.
   */
  function sectionAround(el) {
    let node = el;
    let fallback = null;
    while (node && node !== document.body && node !== document.documentElement) {
      const count = node.querySelectorAll ? node.querySelectorAll(PICK_FIELD_SELECTOR).length : 0;
      if (count >= 1 && !fallback) fallback = node;
      if (count >= 2) return node;
      node = node.parentElement;
    }
    return fallback || el;
  }

  function fieldCount(node) {
    try {
      return node.querySelectorAll(PICK_FIELD_SELECTOR).length;
    } catch (e) {
      return 0;
    }
  }

  /**
   * Let the user point at a section. Resolves with the chosen element, or
   * null if they cancelled.
   */
  let activePick = null;

  TA.pickSection = function pickSection() {
    return new Promise((resolve) => {
      const box = document.createElement("div");
      box.setAttribute("data-ta-picker", "");
      box.style.cssText = [
        "position:fixed", "z-index:2147483646", "pointer-events:none",
        "border:2px solid #2563eb", "background:rgba(37,99,235,.10)",
        "border-radius:6px", "transition:all .06s linear", "display:none",
      ].join(";");

      const tip = document.createElement("div");
      tip.setAttribute("data-ta-picker", "");
      tip.style.cssText = [
        "position:fixed", "z-index:2147483647", "pointer-events:none",
        "background:#111827", "color:#fff", "font:12px/1.4 system-ui,sans-serif",
        "padding:5px 9px", "border-radius:6px", "box-shadow:0 2px 8px rgba(0,0,0,.3)",
      ].join(";");
      tip.textContent = "Click a section to fill it · Esc to cancel";

      document.documentElement.append(box, tip);
      const previousCursor = document.documentElement.style.cursor;
      document.documentElement.style.cursor = "crosshair";

      let current = null;

      const cleanup = () => {
        activePick = null;
        document.removeEventListener("mousemove", onMove, true);
        document.removeEventListener("click", onClick, true);
        document.removeEventListener("keydown", onKey, true);
        box.remove();
        tip.remove();
        document.documentElement.style.cursor = previousCursor;
      };

      // So another frame winning the click can tear this one down — and
      // actually settle the promise, not just remove the overlay.
      activePick = () => {
        cleanup();
        resolve(null);
      };

      const onMove = (e) => {
        const target = document.elementFromPoint(e.clientX, e.clientY);
        // Never offer our own overlay or the panel as a section.
        if (!target || target.closest("[data-ta-picker], #Quill-widget-host")) return;
        const section = sectionAround(target);
        if (!section) return;
        current = section;
        const r = section.getBoundingClientRect();
        box.style.display = "block";
        box.style.left = `${r.left}px`;
        box.style.top = `${r.top}px`;
        box.style.width = `${r.width}px`;
        box.style.height = `${r.height}px`;
        const n = fieldCount(section);
        tip.textContent = `${n} field${n === 1 ? "" : "s"} · click to fill · Esc to cancel`;
        tip.style.left = `${Math.min(e.clientX + 14, window.innerWidth - 240)}px`;
        tip.style.top = `${Math.max(e.clientY - 34, 4)}px`;
      };

      // Capture phase, and swallow the event: the click is for choosing a
      // section, and must never reach the portal's own button underneath.
      const onClick = (e) => {
        e.preventDefault();
        e.stopPropagation();
        cleanup();
        resolve(current);
      };

      const onKey = (e) => {
        if (e.key !== "Escape") return;
        e.preventDefault();
        e.stopPropagation();
        cleanup();
        resolve(null);
      };

      document.addEventListener("mousemove", onMove, true);
      document.addEventListener("click", onClick, true);
      document.addEventListener("keydown", onKey, true);
    });
  };

  TA.cancelPick = function cancelPick() {
    if (activePick) {
      activePick();
      return;
    }
    document.querySelectorAll("[data-ta-picker]").forEach((n) => n.remove());
  };

  // ── Auto-next-page readiness & safe Next button finder ─────────────────────
  //
  // Quill NEVER submits an application. `findNextButton` mirrors the backend's
  // `reads_as_submit` + `is_submit_control` rules and adds final-step/review
  // guards so auto-advance can only move between intermediate wizard steps.

  const SUBMIT_WORDS_RE =
    /\b(submit|send(\s+(my|your))?\s+application|finish(\s+(my|your))?\s+application|complete(\s+(my|your))?\s+application|review\s*(and|&)\s*submit|apply(\s+now)?|confirm\s*(and|&)\s*submit)\b|submit[-_]?button|pagefootersubmitbutton/i;
  const NEXT_LABEL_RE =
    /^(save\s*(and|&)\s*(continue|next)|next(\s*(step|page))?|continue(\s+to\s+next(\s*(step|page))?)?)$/i;
  const FINAL_STEP_RE = /\b(review|submit|confirm|final|summary)\b/i;
  const PLACEHOLDER_VAL_RE =
    /^(select(\s+(one|an option))?|please select|choose(\s+one)?|none|-|--)$/i;

  function inWidget(el) {
    return Boolean(el && el.closest && el.closest("#Quill-widget-host"));
  }

  function controlText(el) {
    return [
      el.innerText || "",
      el.value || "",
      el.getAttribute("aria-label") || "",
      el.getAttribute("title") || "",
      el.getAttribute("data-automation-id") || "",
    ]
      .join(" ")
      .replace(/\s+/g, " ")
      .trim()
      .toLowerCase();
  }

  function labelText(el) {
    return norm(el.innerText || el.value || el.getAttribute("aria-label") || "");
  }

  function isUnsafeSubmitControl(el) {
    const auto = (el.getAttribute("data-automation-id") || "").toLowerCase();
    // Workday renders its footer button as type="submit" on every wizard step;
    // the Review step uses Submit text / pageFooterSubmitButton which the text
    // checks already refuse.
    if (auto === "bottom-navigation-next-button" || auto === "pagefooternextbutton") {
      return false;
    }
    const tag = (el.tagName || "").toLowerCase();
    const type = (el.getAttribute("type") || "").toLowerCase();
    const submits =
      tag === "input"
        ? type === "submit" || type === "image"
        : tag === "button"
        ? type === "submit" || (type === "" && !!el.form)
        : false;
    if (!submits || !el.form) return false;
    return !!el.form.querySelector('input[type="file"], input[type="email"], textarea');
  }

  function fieldLabelForBlocker(el) {
    if (el.labels && el.labels.length) {
      const t = norm(el.labels[0].innerText || "");
      if (t) return t;
    }
    const aria = norm(el.getAttribute("aria-label") || "");
    if (aria) return aria;
    const ff = el.closest && el.closest('[data-automation-id^="formField-"]');
    if (ff) {
      const lbl = ff.querySelector("label, legend");
      if (lbl) {
        const t = norm(lbl.innerText || "");
        if (t) return t;
      }
    }
    return norm(el.name || el.id || "required field");
  }

  function leafFormFieldRequired(el) {
    const ff = el.closest && el.closest('[data-automation-id^="formField-"]');
    if (!ff || ff.querySelector('[data-automation-id^="formField-"]')) return false;
    const lbl = ff.querySelector("label, legend");
    if (!lbl) return false;
    if (lbl.getAttribute("aria-required") === "true") return true;
    const txt = (lbl.innerText || "").trim();
    return /\*\s*$/.test(txt) || Boolean(lbl.querySelector("abbr"));
  }

  /**
   * Check the live DOM for anything that must block auto-advancing: visible
   * validation error messages, `[aria-invalid="true"]` fields, or visible
   * required controls that are still empty.
   */
  TA.pageBlockers = function pageBlockers() {
    const reasons = [];

    const errNodes = document.querySelectorAll(
      '[data-automation-id="errorMessage"], [data-automation-id="formFieldError"], ' +
        '[data-automation-id="validationError"], [data-automation-id="errorBanner"], ' +
        ".field-error, .error-message"
    );
    for (const node of errNodes) {
      if (inWidget(node) || !isVisible(node)) continue;
      const txt = (node.innerText || "").replace(/\s+/g, " ").trim();
      if (txt) reasons.push(txt.slice(0, 80));
    }

    for (const alert of document.querySelectorAll('[role="alert"]')) {
      if (inWidget(alert) || !isVisible(alert)) continue;
      const txt = (alert.innerText || "").replace(/\s+/g, " ").trim();
      if (
        txt &&
        /\b(error|required|invalid|must|please\s+(enter|select|provide|complete|fix)|missing|fix|cannot|unable|failed|incomplete)\b/i.test(
          txt
        )
      ) {
        reasons.push(txt.slice(0, 80));
      }
    }

    for (const inv of document.querySelectorAll('[aria-invalid="true"]')) {
      if (inWidget(inv) || !isVisible(inv)) continue;
      reasons.push(`invalid: ${fieldLabelForBlocker(inv)}`);
    }

    const seenMs = new Set();
    const seenRadio = new Set();
    const controls = document.querySelectorAll(
      'input, textarea, select, button[aria-haspopup="listbox"], [role="combobox"]'
    );
    for (const el of controls) {
      if (inWidget(el) || !isVisible(el) || el.disabled) continue;
      if ((el.getAttribute("aria-disabled") || "").toLowerCase() === "true") continue;
      const tag = (el.tagName || "").toLowerCase();
      const type = (el.type || "").toLowerCase();
      if (tag === "input" && ["hidden", "submit", "button", "reset", "image"].includes(type)) {
        continue;
      }

      const ms = el.closest && el.closest('[data-automation-id="multiSelectContainer"]');
      if (ms) {
        if (seenMs.has(ms)) continue;
        seenMs.add(ms);
        const req =
          el.required ||
          el.getAttribute("aria-required") === "true" ||
          ms.getAttribute("aria-required") === "true" ||
          leafFormFieldRequired(ms);
        if (!req) continue;
        const hasChips = workdayChips(ms) > 0;
        const hasList = Boolean(ms.querySelector('[data-automation-id="selectedItemList"]'));
        const shown = shownIn(ms);
        const filled = hasChips || (!hasList && !!shown && !PLACEHOLDER_VAL_RE.test(shown));
        if (!filled) reasons.push(`missing: ${fieldLabelForBlocker(el)}`);
        continue;
      }

      const req =
        el.required ||
        el.getAttribute("aria-required") === "true" ||
        leafFormFieldRequired(el);
      if (!req) continue;

      if (tag === "input" && type === "radio") {
        const groupKey =
          el.name ||
          (el.closest('fieldset, [role="radiogroup"]') &&
            `rg:${fieldLabelForBlocker(el)}`) ||
          `id:${el.id}`;
        if (seenRadio.has(groupKey)) continue;
        seenRadio.add(groupKey);
        const scope =
          el.name && el.form
            ? el.form.querySelectorAll(`input[type="radio"][name="${CSS.escape(el.name)}"]`)
            : el.name
            ? document.querySelectorAll(`input[type="radio"][name="${CSS.escape(el.name)}"]`)
            : (el.closest('fieldset, [role="radiogroup"]') || document).querySelectorAll(
                'input[type="radio"]'
              );
        const anyChecked = [...scope].some(
          (r) => r.checked || r.getAttribute("aria-checked") === "true"
        );
        if (!anyChecked) reasons.push(`missing: ${fieldLabelForBlocker(el)}`);
        continue;
      }

      if (tag === "input" && type === "checkbox") {
        if (!el.checked && el.getAttribute("aria-checked") !== "true") {
          reasons.push(`missing: ${fieldLabelForBlocker(el)}`);
        }
        continue;
      }

      if (tag === "input" && type === "file") {
        const hasFile =
          (el.files && el.files.length > 0) ||
          Boolean(
            TA.hasUploadedResume &&
              TA.hasUploadedResume(el.closest('[data-automation-id^="formField-"]') || document)
          );
        if (!hasFile) reasons.push(`missing: ${fieldLabelForBlocker(el)}`);
        continue;
      }

      if (tag === "select") {
        const opt = el.options && el.options[el.selectedIndex];
        const optText = opt ? norm(opt.textContent || "") : "";
        if (!(el.value || "").trim() || PLACEHOLDER_VAL_RE.test(optText)) {
          reasons.push(`missing: ${fieldLabelForBlocker(el)}`);
        }
        continue;
      }

      if (
        (el.getAttribute("role") || "").toLowerCase() === "spinbutton" ||
        /datesection/i.test(el.getAttribute("data-automation-id") || "")
      ) {
        if (readDatePartNum(el) === null) {
          reasons.push(`missing: ${fieldLabelForBlocker(el)}`);
        }
        continue;
      }

      if (tag === "button" || (tag !== "input" && tag !== "textarea")) {
        const shown = norm(el.innerText || el.value || "");
        if (!shown || PLACEHOLDER_VAL_RE.test(shown)) {
          reasons.push(`missing: ${fieldLabelForBlocker(el)}`);
        }
        continue;
      }

      if (!(el.value || "").trim()) {
        reasons.push(`missing: ${fieldLabelForBlocker(el)}`);
      }
    }

    const unique = [...new Set(reasons)].slice(0, 8);
    return { ok: unique.length === 0, reasons: unique };
  };

  function isFinalOrSubmitPage() {
    if (TA.detectStage) {
      const st = TA.detectStage();
      if (st.stage !== "form") return true;
      if (st.step) {
        if (FINAL_STEP_RE.test(st.step)) return true;
        const m = st.step.match(/step\s+(\d+)\s+of\s+(\d+)/i);
        if (m && parseInt(m[1], 10) >= parseInt(m[2], 10)) return true;
      }
    }
    const headings = document.querySelectorAll(
      'h1, h2, [data-automation-id="progressBarActiveStep"]'
    );
    for (const h of headings) {
      if (inWidget(h) || !isVisible(h)) continue;
      const t = norm(h.innerText || "");
      if (/^(review(\s*(and|&)\s*submit)?|submit(\s+application)?|review\s+application)$/i.test(t)) {
        return true;
      }
    }
    // If a visible Submit button exists on this page, treat it as the final
    // submission step and never auto-advance.
    const buttons = document.querySelectorAll('button, input[type="submit"], [role="button"]');
    for (const b of buttons) {
      if (inWidget(b) || !isVisible(b)) continue;
      const auto = (b.getAttribute("data-automation-id") || "").toLowerCase();
      if (auto === "pagefootersubmitbutton") return true;
      const lbl = labelText(b);
      if (/^submit(\s+(my|your))?(\s+application)?$/i.test(lbl)) return true;
      if (/\bsubmit(\s+(my|your))?\s+application\b/i.test(controlText(b))) return true;
    }
    return false;
  }
  TA.isFinalOrSubmitPage = isFinalOrSubmitPage;

  /**
   * Locate a safe intermediate-step Next / Save & Continue button.
   * Returns `null` on any Review/Submit step or if the only candidate reads as
   * Submit or is a native submitter of an application form.
   */
  TA.findNextButton = function findNextButton() {
    if (isFinalOrSubmitPage()) return null;
    const isValid = (b) => {
      if (!b || inWidget(b) || !isVisible(b)) return false;
      if (b.disabled || (b.getAttribute("aria-disabled") || "").toLowerCase() === "true") {
        return false;
      }
      if (SUBMIT_WORDS_RE.test(controlText(b))) return false;
      if (!NEXT_LABEL_RE.test(labelText(b))) return false;
      if (isUnsafeSubmitControl(b)) return false;
      return true;
    };

    const wd = document.querySelectorAll(
      '[data-automation-id="pageFooterNextButton"], [data-automation-id="bottom-navigation-next-button"]'
    );
    for (const b of wd) {
      if (isValid(b)) return b;
    }

    const candidates = document.querySelectorAll(
      'button, [role="button"], input[type="button"], input[type="submit"], a'
    );
    for (const b of candidates) {
      if (isValid(b)) return b;
    }
    return null;
  };

  /** Outline a field so the user can see, at a glance, what was touched. */
  TA.mark = function mark(el, kind) {
    const target =
      el.type === "radio" || el.type === "checkbox"
        ? el.closest("label, fieldset, .field, .form-field") || el
        : el;
    target.classList.remove("ta-mark-ok", "ta-mark-low", "ta-mark-fail", "ta-mark-todo");
    target.classList.add(`ta-mark-${kind}`);
  };

  TA.clearMarks = function clearMarks() {
    document
      .querySelectorAll(".ta-mark-ok, .ta-mark-low, .ta-mark-fail, .ta-mark-todo")
      .forEach((el) => el.classList.remove("ta-mark-ok", "ta-mark-low", "ta-mark-fail", "ta-mark-todo"));
  };

  /** Flag required questions nobody answered, so they are easy to find. */
  TA.markTodo = function markTodo(labels, fields, elements) {
    const wanted = new Set(labels.map(norm));
    let first = null;
    for (const field of fields) {
      const text = norm(field.group_label || field.label || field.placeholder || field.name);
      if (!wanted.has(text)) continue;
      const el = elements.get(String(field.idx));
      if (!el || !el.isConnected) continue;
      if (el.classList.contains("ta-mark-ok") || el.classList.contains("ta-mark-low")) continue;
      TA.mark(el, "todo");
      if (!first) first = el;
    }
    return first;
  };

  TA.injectStyles = function injectStyles() {
    if (document.getElementById("ta-fill-styles")) return;
    const style = document.createElement("style");
    style.id = "ta-fill-styles";
    style.textContent = `
      .ta-mark-ok   { outline: 2px solid #10b981 !important; outline-offset: 1px !important;
                      border-radius: 4px; transition: outline-color .3s ease; }
      .ta-mark-low  { outline: 2px solid #f59e0b !important; outline-offset: 1px !important;
                      border-radius: 4px; }
      .ta-mark-fail { outline: 2px dashed #ef4444 !important; outline-offset: 1px !important;
                      border-radius: 4px; }
      .ta-mark-todo { outline: 2px dashed #f59e0b !important; outline-offset: 1px !important;
                      border-radius: 4px; }
    `;
    (document.head || document.documentElement).appendChild(style);
  };
})();
