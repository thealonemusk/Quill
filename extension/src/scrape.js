/**
 * DOM -> field descriptors.
 *
 * Runs in every frame. Three portal families need special care and the whole
 * scraper is shaped around them:
 *
 *   Workday    — no <select> at all. Every dropdown is a <button
 *                aria-haspopup="listbox"> or a multiSelectContainer, and the
 *                label lives on a `[data-automation-id*="formField"]` wrapper.
 *   Glassdoor  — the apply flow is an iframe (smartapply.indeed.com). We run in
 *                all frames, so the inner form is scraped like any other page.
 *   Greenhouse — the embedded board is an iframe too, and the newer boards use
 *   /Lever      react-select comboboxes rather than native selects.
 *
 * Everything else falls through the generic input/select/textarea path.
 */
(function () {
  const TA = (window.__TA = window.__TA || {});

  // Text a widget shows when it holds no answer yet.
  const PLACEHOLDER_TEXT = new Set([
    "", "-", "--", "select", "select one", "select...", "select an option",
    "please select", "choose", "choose one", "choose...", "none", "n/a",
    "select a value", "search", "type to search", "select or search",
    "press enter to search", "0 items selected", "no items selected",
  ]);
  const EMPTY_WIDGET_RE = /^(?:(?:0|no)\s+items?\s+selected|search(?:\s+for\s+\w+)?|type\s+to\s+search|press\s+enter\s+to\s+search)\.?$/i;

  const WORKDAY_FORM_FIELD = '[data-automation-id*="formField"], [data-automation-id*="FormField"]';

  // Custom widgets that behave like a dropdown but are not a <select>.
  const CUSTOM_WIDGET_SELECTOR = [
    'button[aria-haspopup="listbox"]',
    'button[aria-haspopup="true"]',
    '[role="combobox"]',
    '[data-automation-id="multiSelectContainer"]',
    '[data-automation-id="multiselectInputContainer"]',
    '[data-automation-id="selectWidget"]',
    '.select__control',
    '[class*="select__control"]',
    '[contenteditable="true"]',
  ].join(", ");

  const NATIVE_SELECTOR = 'input, textarea, select';

  const SKIP_TYPES = new Set(["hidden", "submit", "button", "reset", "image"]);

  function isVisible(el) {
    if (!el || !el.isConnected) return false;
    const style = window.getComputedStyle(el);
    if (style.display === "none" || style.visibility === "hidden") return false;
    if (parseFloat(style.opacity) === 0) return false;
    const rect = el.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return false;
    // Parked off the canvas (left: -9999px) — the classic spam trap, and the
    // one thing that marks an application as bot-filled. Compare in document
    // space so a field the user has merely scrolled past still counts.
    if (rect.right + window.scrollX < 0) return false;
    if (rect.bottom + window.scrollY < 0) return false;
    return true;
  }

  function clean(text) {
    return (text || "").replace(/\s+/g, " ").replace(/[*✱﹡＊]/g, " ").trim();
  }

  function isPlaceholder(text) {
    const t = clean(text).toLowerCase();
    return PLACEHOLDER_TEXT.has(t) || EMPTY_WIDGET_RE.test(t);
  }

  /** Walk light DOM plus any open shadow roots. */
  function queryDeep(root, selector, out) {
    out = out || [];
    let nodes = [];
    try {
      nodes = Array.from(root.querySelectorAll(selector));
    } catch (e) {
      nodes = [];
    }
    out.push(...nodes);
    let hosts = [];
    try {
      hosts = Array.from(root.querySelectorAll("*")).filter(
        (el) => el.shadowRoot && el.id !== "Quill-widget-host"
      );
    } catch (e) {
      hosts = [];
    }
    for (const host of hosts) queryDeep(host.shadowRoot, selector, out);
    return out;
  }

  function labelFromAria(el) {
    const aria = el.getAttribute("aria-label");
    if (aria) return aria;
    const ref = el.getAttribute("aria-labelledby");
    if (ref) {
      const text = ref
        .split(/\s+/)
        .map((id) => {
          const node = document.getElementById(id);
          return node ? node.innerText : "";
        })
        .filter(Boolean)
        .join(" ");
      if (text) return text;
    }
    return "";
  }

  /** The wrapper that owns this control's question text. */
  function wrapperFor(el) {
    return el.closest(
      [
        WORKDAY_FORM_FIELD,
        "fieldset",
        ".field",
        ".form-field",
        ".application-question",
        '[class*="question"]',
        '[class*="FormField"]',
        '[data-test*="question"]',
        '[class*="form-group"]',
        "label",
      ].join(", ")
    );
  }

  // Workday splits a date into separate Month and Year boxes whose own labels
  // are just "Month" and "Year". Unqualified they are ambiguous, and the
  // resolver has to assume — so it assumes "start", and an end-date pair comes
  // back filled with the start date. A job running from 01/2025 to Present
  // then reads as 01/2025 to 01/2025.
  const BARE_DATE_LABEL = /^(month|year|day|mm|yy|yyyy)$/i;
  const DATE_PART_WORD_RE = /\b(month|year|day)\b/i;
  const DATE_GROUP_RE = /\b(from|to|start|end|through|graduat\w*|expected|first\s+year|last\s+year|date|signed|today|available)\b/i;
  const DATE_PLACEHOLDER_RE = /^(mm|dd|yy|yyyy|mm\s*\/\s*yyyy|mm\s*\/\s*dd\s*\/\s*yyyy)$/i;

  /** Which date segment ("Month" | "Day" | "Year") a Workday spinbutton represents. */
  function datePartName(el) {
    const blob = `${el.getAttribute("data-automation-id") || ""} ${el.id || ""}`;
    if (/dateSectionMonth/i.test(blob)) return "Month";
    if (/dateSectionDay/i.test(blob)) return "Day";
    if (/dateSectionYear/i.test(blob)) return "Year";
    const ph = clean(el.getAttribute("placeholder") || "").toLowerCase();
    if (ph === "mm") return "Month";
    if (ph === "dd") return "Day";
    if (ph === "yyyy" || ph === "yy") return "Year";
    return "";
  }

  function dateContextFromId(text) {
    if (!text) return "";
    if (/startDate|firstYearAttended/i.test(text)) return "From";
    if (/endDate|lastYearAttended|graduationDate/i.test(text)) return "To";
    return "";
  }

  /** Give a bare "Month"/"Year" box the From/To context of its date group. */
  function qualifyDateLabel(el, label) {
    let cur = clean(label);
    const part = datePartName(el);
    if (part && cur && !DATE_PART_WORD_RE.test(cur) && !BARE_DATE_LABEL.test(cur)) {
      return `${cur} ${part}`;
    }
    const barePart = BARE_DATE_LABEL.test(cur) ? (part || cur) : "";
    if (!barePart) return label;

    const ownCtx = dateContextFromId(`${el.id || ""} ${el.getAttribute("data-fkit-id") || ""}`);
    let node = el.parentElement;
    for (let i = 0; i < 12 && node && node !== document.body; i += 1) {
      const auto = node.getAttribute("data-automation-id") || "";
      if (/^(workExperience|work-experience|education|websitePanelSet|website)-\d+$/i.test(auto)) {
        break;
      }
      const headings = node.querySelectorAll(
        "legend, [data-automation-id$='label'], [data-automation-id$='Label'], label"
      );
      for (const h of headings) {
        if (h === el || h.contains(el)) continue;
        const text = clean(h.innerText);
        if (text && !BARE_DATE_LABEL.test(text) && DATE_GROUP_RE.test(text)) {
          return `${text} ${barePart}`;
        }
      }
      const aria = clean(labelFromAria(node));
      if (aria && !BARE_DATE_LABEL.test(aria) && DATE_GROUP_RE.test(aria)) {
        return `${aria} ${barePart}`;
      }
      const idCtx = dateContextFromId(`${auto} ${node.id || ""} ${node.getAttribute("data-fkit-id") || ""}`);
      if (idCtx) return `${idCtx} ${barePart}`;
      node = node.parentElement;
    }
    return ownCtx ? `${ownCtx} ${barePart}` : label;
  }

  function labelFor(el) {
    return qualifyDateLabel(el, baseLabelFor(el));
  }

  /**
   * Read the question text from a label element without pulling in a wrapped
   * control's options or helper copy. Lever wraps both `.application-label`
   * and `.application-field` (including `<select>` with 200 `<option>`s)
   * inside one `<label>`, so raw `label.innerText` dumps every option into
   * the label and breaks field matching.
   */
  function labelText(node, controlEl) {
    if (!node) return "";
    if (node.matches && node.matches(".application-label")) {
      const primary = node.querySelector(".text");
      if (primary && (!controlEl || !primary.contains(controlEl))) {
        const text = clean(primary.innerText);
        if (text) return text;
      }
    }
    if (controlEl && node.contains(controlEl)) {
      const sub =
        node.querySelector(".application-label > .text") ||
        node.querySelector(
          '.application-label, [data-automation-id$="label"],' +
            ' [data-automation-id$="Label"], .field-label, .label-text'
        );
      if (sub && sub !== controlEl && !sub.contains(controlEl)) {
        const text = clean(sub.innerText);
        if (text) return text;
      }
      const clone = node.cloneNode(true);
      clone
        .querySelectorAll(
          'select, input, textarea, button, ul, ol, [role="listbox"],' +
            " .application-field, .dropdown-results, .description"
        )
        .forEach((n) => n.remove());
      return clean(clone.textContent || "");
    }
    return clean(node.innerText || node.textContent || "");
  }

  function baseLabelFor(el) {
    const aria = labelFromAria(el);
    if (clean(aria)) return clean(aria);

    if (el.labels && el.labels.length) {
      const text = labelText(el.labels[0], el);
      if (text) return text;
    }
    if (el.id) {
      let node = null;
      try {
        node = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
      } catch (e) {
        node = null;
      }
      if (node) {
        const text = labelText(node, el);
        if (text) return text;
      }
    }

    const wrap = wrapperFor(el);
    if (wrap) {
      const candidates = wrap.querySelectorAll(
        '.application-label > .text, .application-label, [data-automation-id$="label"],' +
          ' [data-automation-id$="Label"], legend, label, [class*="label"]'
      );
      for (const node of candidates) {
        if (node === el || node.contains(el)) continue;
        if (node.tagName === "LABEL" && node.querySelector('input[type="radio"], input[type="checkbox"]')) {
          continue;
        }
        const text = labelText(node, el);
        if (text) return text;
      }
      // Workday renders the question as the wrapper's first line of text.
      const first = clean((wrap.innerText || "").split("\n")[0]);
      if (first) return first.slice(0, 180);
    }

    return clean(el.placeholder || el.getAttribute("data-automation-id") || el.name || "");
  }

  /** The question a radio/checkbox group answers, as opposed to one option's text. */
  function groupLabelFor(el) {
    const isCheckbox = (el.getAttribute("type") || "").toLowerCase() === "checkbox";
    // Workday wraps an entire Work Experience / Education / Language entry in
    // a <fieldset><legend>Work Experience 1</legend>. For a standalone checkbox
    // inside that block ("I currently work here", "I am fluent in this
    // language"), climbing to the section's fieldset overwrote the checkbox's
    // own label with "Work Experience 1". Only use a fieldset/group legend for
    // a checkbox when that container is an actual multi-checkbox question.
    const isCheckboxGroupContainer = (box) => {
      if (!box) return false;
      if (!isCheckbox) return true;
      const checkboxes = box.querySelectorAll('input[type="checkbox"]').length;
      const otherInputs = box.querySelectorAll(
        'input:not([type="checkbox"]):not([type="hidden"]), textarea, select'
      ).length;
      return checkboxes > 1 && otherInputs === 0;
    };

    const fieldset = el.closest("fieldset");
    if (fieldset && isCheckboxGroupContainer(fieldset)) {
      const legend = fieldset.querySelector("legend");
      if (legend) {
        const text = clean(legend.innerText);
        if (text) return text;
      }
    }
    const group = el.closest('[role="radiogroup"], [role="group"]');
    if (group && isCheckboxGroupContainer(group)) {
      const aria = clean(labelFromAria(group));
      if (aria) return aria;
    }
    const wrap = el.closest(
      `${WORKDAY_FORM_FIELD}, .application-question, [class*="question"], .field, .form-field`
    );
    if (wrap && (!isCheckbox || !wrap.querySelector('input:not([type="checkbox"]):not([type="hidden"]), textarea, select'))) {
      // Explicit question labels first (Lever uses <div class="application-label">,
      // while each radio option has its own <label>). A naive querySelector('label')
      // grabbed the first radio's "Yes" label as the question for the "No" radio.
      const candidates = wrap.querySelectorAll(
        '.application-label > .text, .application-label, legend,' +
          ' [data-automation-id$="label"], [data-automation-id$="Label"],' +
          ' [class*="question-label"], [class*="field-label"], label'
      );
      for (const node of candidates) {
        if (node.contains(el)) continue;
        if (node.querySelector('input[type="radio"], input[type="checkbox"]')) continue;
        const text = labelText(node, el);
        if (text) return text;
      }
      const first = clean((wrap.innerText || "").split("\n")[0]);
      if (first) return first.slice(0, 180);
    }
    return "";
  }

  // Which radio group a control belongs to, for radios with no `name`. The
  // backend groups radios by name, and a nameless one used to become a group
  // of one — answered "yes" whatever the question wanted, because a list of
  // one option has only one pick. The shared question container is the group.
  const GROUP_IDS = new WeakMap();
  let groupSeq = 0;

  function groupKeyFor(el) {
    const container =
      el.closest('fieldset, [role="radiogroup"], [role="group"]') ||
      el.closest(`${WORKDAY_FORM_FIELD}, .application-question, [class*="question"], .field, .form-field`);
    if (!container) return "";
    if (!GROUP_IDS.has(container)) {
      groupSeq += 1;
      GROUP_IDS.set(container, `g${groupSeq}`);
    }
    return GROUP_IDS.get(container);
  }

  /** This radio's or checkbox's own option text. */
  function optionLabelFor(el) {
    if (el.labels && el.labels.length) {
      const text = clean(el.labels[0].innerText);
      if (text) return text;
    }
    if (el.id) {
      try {
        const node = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
        if (node) {
          const text = clean(node.innerText);
          if (text) return text;
        }
      } catch (e) {
        /* ignore malformed ids */
      }
    }
    const aria = clean(labelFromAria(el));
    if (aria) return aria;
    const parentLabel = el.closest("label");
    if (parentLabel) {
      const text = clean(parentLabel.innerText);
      if (text) return text;
    }
    return clean(el.value || "");
  }

  /**
   * Which repeating entry does this control belong to?
   *
   * Workday's My Experience step repeats blocks — workExperience-1,
   * workExperience-2, education-1, websitePanelSet-2 — and the same label
   * ("Company", "From", "Year") means a different answer in each. Without this
   * the resolver would give every entry the same value.
   */
  const SECTION_PATTERNS = [
    [/^workExperience-(\d+)(?:--|$)/i, "experience"],
    [/^work-experience-(\d+)(?:--|$)/i, "experience"],
    [/^education-(\d+)(?:--|$)/i, "education"],
    [/^language-(\d+)(?:--|$)/i, "language"],
    [/^languages-(\d+)(?:--|$)/i, "language"],
    [/^languageSection-(\d+)(?:--|$)/i, "language"],
    [/^websitePanelSet-(\d+)(?:--|$)/i, "website"],
    [/^website-(\d+)(?:--|$)/i, "website"],
    [/^websiteSection-(\d+)(?:--|$)/i, "website"],
  ];

  const SECTION_HEADING_PATTERNS = [
    [/^work\s+experience\s+(\d+)$/i, "experience"],
    [/^education\s+(\d+)$/i, "education"],
    [/^languages?\s+(\d+)$/i, "language"],
    [/^websites?\s+(\d+)$/i, "website"],
  ];

  function matchSectionId(str) {
    if (!str) return null;
    for (const [pattern, kind] of SECTION_PATTERNS) {
      const m = str.match(pattern);
      if (m) return { kind, index: parseInt(m[1], 10) || 1 };
    }
    return null;
  }

  function matchSectionHeading(text) {
    const t = clean(text);
    if (!t) return null;
    for (const [pattern, kind] of SECTION_HEADING_PATTERNS) {
      const m = t.match(pattern);
      if (m) return { kind, index: parseInt(m[1], 10) || 1 };
    }
    return null;
  }

  function sectionFor(el) {
    // Workday's newer date/field inputs carry `workExperience-16--startDate-...`
    // directly on `id` or `data-fkit-id` even when nested in a separate date wrapper.
    const own =
      matchSectionId(el.id) ||
      matchSectionId(el.getAttribute && el.getAttribute("data-fkit-id"));
    if (own) return own;

    let node = el;
    while (node && node !== document.documentElement) {
      const auto = node.getAttribute && node.getAttribute("data-automation-id");
      const hit =
        matchSectionId(auto) ||
        matchSectionId(node.getAttribute && node.getAttribute("data-fkit-id")) ||
        matchSectionId(node.id);
      if (hit) return hit;

      if (
        node.tagName === "FIELDSET" ||
        (node.getAttribute && node.getAttribute("role") === "group")
      ) {
        const ariaHit = matchSectionHeading(labelFromAria(node));
        if (ariaHit) return ariaHit;
        const head = node.querySelector(":scope > legend, :scope > h3, :scope > h4");
        const headHit = head && matchSectionHeading(head.innerText);
        if (headHit) return headHit;
      }
      node = node.parentElement;
    }
    return { kind: "", index: 0 };
  }

  // Field names that only ever occur inside a repeating block. Used to recover
  // the entry when the container ids are not the ones we know about — real
  // Workday tenants do not all use `workExperience-1`, and an untagged field
  // falls through to the flat resolver, which has no answer for a bare
  // "Company" or "Role Description" and so leaves them empty.
  const REPEATING_LABELS = [
    [/^job\s*title$/i, "experience"],
    [/^company$/i, "experience"],
    [/^role\s*description$/i, "experience"],
    [/^(work\s*)?location$/i, "experience"],
    [/^(from|to)(\s+(month|year|day))?$/i, "experience"],
    [/^(start|end)(\s+date)?\s+(month|year|day)$/i, "experience"],
    [/currently\s+work\s+here/i, "experience"],
    [/^school(\s+or\s+university)?$/i, "education"],
    [/^degree$/i, "education"],
    [/^field\s*of\s*study$/i, "education"],
    [/^overall\s+result/i, "education"],
    [/^(first|last)\s+year\s+attended(\s+year)?$/i, "education"],
    [/^(actual\s+or\s+expected\s+)?graduat\w*(\s+(month|year|date))?$/i, "education"],
    [/^to\s*\(actual\s+or\s+expected\)(\s+(month|year))?$/i, "education"],
    [/^language$/i, "language"],
    [/i\s+am\s+fluent|fluent\s+in\s+this\s+language/i, "language"],
    [/^(reading|speaking|writing|comprehension|listening|overall)(\s+proficiency)?$/i, "language"],
    [/^url$/i, "website"],
    [/^website$/i, "website"],
  ];

  function repeatingKind(label) {
    const text = clean(label);
    for (const [pattern, kind] of REPEATING_LABELS) {
      if (pattern.test(text)) return kind;
    }
    return "";
  }

  /**
   * Remap non-consecutive Workday container numbers (`workExperience-16`,
   * `workExperience-17` after resume parsing or deleting a block) into 1-based
   * ordinal entry numbers so `sections.py` matches them against the profile.
   */
  function normalizeSectionIndices(fields) {
    const maps = new Map(); // kind -> Map(rawIndex -> ordinal)
    for (const field of fields) {
      if (!field.section_kind || !field.section_index) continue;
      let m = maps.get(field.section_kind);
      if (!m) {
        m = new Map();
        maps.set(field.section_kind, m);
      }
      if (!m.has(field.section_index)) {
        m.set(field.section_index, m.size + 1);
      }
      field.section_index = m.get(field.section_index);
    }
  }

  function enclosingSectionKind(el) {
    if (!el || !el.closest) return "";
    if (el.closest('[data-automation-id*="educationSection" i], [data-automation-id*="education-" i]')) {
      return "education";
    }
    if (el.closest('[data-automation-id*="languageSection" i], [data-automation-id*="language-" i]')) {
      return "language";
    }
    if (el.closest('[data-automation-id*="workExperienceSection" i], [data-automation-id*="workExperience-" i]')) {
      return "experience";
    }
    return "";
  }

  /**
   * Give untagged fields an entry number from their order on the page.
   *
   * Two "Company" boxes down the page are employer 1 and employer 2 — that
   * holds however the tenant names its containers, so it recovers the mapping
   * when the id patterns miss.
   */
  function inferSectionsByOrder(fields, elements) {
    const counts = new Map();          // "experience|company" -> how many seen
    const websiteHits = fields.filter(
      (f) => !f.section_kind && /^website$/i.test(clean(f.group_label || f.label || ""))
    ).length;
    const isWorkday = /myworkday/i.test(location.hostname || "");
    for (const field of fields) {
      if (field.section_kind) continue;
      const label = field.group_label || field.label || "";
      let kind = repeatingKind(label);
      if (!kind) continue;
      // Both Work Experience and Education have From/To dates; respect an
      // enclosing educationSection so Education dates do not count as jobs.
      if (kind === "experience" && /^(from|to|start|end)\b/i.test(clean(label))) {
        const el = elements && elements.get(field.idx);
        const enc = enclosingSectionKind(el);
        if (enc) kind = enc;
      }
      // A lone "Website" box on Lever/Greenhouse sits next to "LinkedIn URL"
      // and wants the portfolio, not Workday's repeating website[1] (= LinkedIn).
      if (kind === "website" && /^website$/i.test(clean(label)) && !isWorkday && websiteHits < 2) {
        continue;
      }
      const key = `${kind}|${clean(label).toLowerCase()}`;
      const seen = (counts.get(key) || 0) + 1;
      counts.set(key, seen);
      field.section_kind = kind;
      field.section_index = seen;
    }
    return fields;
  }

  function selectorFor(el) {
    const auto = el.getAttribute("data-automation-id");
    if (auto) return `[data-automation-id="${auto}"]`;
    if (el.id) return `#${el.id}`;
    const name = el.getAttribute("name");
    if (name) return `${el.tagName.toLowerCase()}[name="${name}"]`;
    return el.tagName.toLowerCase();
  }

  /** The value a custom widget is currently showing, blank when it is a placeholder. */
  function widgetValue(el) {
    // Workday's multiSelectContainer holds helper text like "0 items selected"
    // or "Search" even when empty. Read its committed chips when a list exists
    // (either inside the widget or as a sibling inside its formField) so an
    // empty Skills picker is never skipped as "already filled".
    const auto = el.getAttribute("data-automation-id") || "";
    if (auto === "multiSelectContainer" || auto === "multiselectInputContainer") {
      const scope = el.closest(WORKDAY_FORM_FIELD) || el;
      const list =
        el.querySelector('[data-automation-id="selectedItemList"]') ||
        scope.querySelector('[data-automation-id="selectedItemList"]');
      if (list) {
        const items = Array.from(
          list.querySelectorAll(':scope > li, [data-automation-id="selectedItem"]')
        )
          .filter((n, _, all) => !all.some((other) => other !== n && n.contains(other)))
          .map((n) => clean(n.innerText || n.textContent || ""))
          .filter(Boolean);
        return items.join(", ").slice(0, 2000);
      }
    }
    const text = clean(el.innerText || el.textContent || el.value || "");
    return isPlaceholder(text) ? "" : text.slice(0, 120);
  }

  function isVisibleChoice(el) {
    if (isVisible(el)) return true;
    const style = window.getComputedStyle(el);
    if (style.display === "none" || style.visibility === "hidden") return false;
    const label = (el.labels && el.labels[0]) || el.closest("label");
    if (label && isVisible(label)) return true;
    const panel = el.closest('[data-automation-id="checkboxPanel"], [data-automation-id^="formField-"]');
    return !!(panel && isVisible(panel));
  }

  /** Workday overlays dateSection*-display over the spinbutton, sometimes with opacity: 0. */
  function isVisibleDatePart(el) {
    if (!datePartName(el) && el.getAttribute("role") !== "spinbutton") return false;
    if (isVisible(el)) return true;
    const style = window.getComputedStyle(el);
    if (style.display === "none" || style.visibility === "hidden") return false;
    const wrap = el.closest('[data-automation-id="dateInputWrapper"], [data-automation-id="dateWidget"]') || el.parentElement;
    return !!(wrap && isVisible(wrap));
  }

  function describeNative(el, idx) {
    const tag = el.tagName.toLowerCase();
    const type = (el.getAttribute("type") || (tag === "select" ? "select-one" : tag) || "").toLowerCase();
    if (SKIP_TYPES.has(type)) return null;
    const isChoice = type === "radio" || type === "checkbox";
    if (
      type !== "file" &&
      !(isChoice ? isVisibleChoice(el) : isVisible(el) || isVisibleDatePart(el))
    ) {
      return null;
    }
    // Phone-widget country lists render as inputs; the real field is next to them.
    if (el.closest(".iti__country-list") || el.classList.contains("iti__search-input")) return null;
    if (el.disabled || el.readOnly) return null;

    const options =
      tag === "select" ? Array.from(el.options).map((o) => clean(o.text)).filter(Boolean) : [];
    const section = sectionFor(el);
    const rawVal = isChoice ? "" : clean(el.value || "");
    const value =
      (datePartName(el) || el.getAttribute("role") === "spinbutton") &&
      DATE_PLACEHOLDER_RE.test(rawVal)
        ? ""
        : rawVal;

    return {
      idx: String(idx),
      selector: selectorFor(el),
      tag,
      type,
      name: el.getAttribute("name") || "",
      id: el.id || "",
      automation: el.getAttribute("data-automation-id") || "",
      autocomplete: el.getAttribute("autocomplete") || "",
      placeholder: el.getAttribute("placeholder") || "",
      label: isChoice ? groupLabelFor(el) || optionLabelFor(el) : labelFor(el),
      group_label: isChoice ? groupLabelFor(el) : "",
      option_label: isChoice ? optionLabelFor(el) : "",
      group_key: type === "radio" ? groupKeyFor(el) : "",
      value,
      checked: isChoice ? (!!el.checked || el.getAttribute("aria-checked") === "true") : false,
      required: !!el.required || el.getAttribute("aria-required") === "true",
      options,
      role: el.getAttribute("role") || "",
      section_kind: section.kind,
      section_index: section.index,
    };
  }

  function describeWidget(el, idx) {
    if (!isVisible(el)) return null;
    if (el.getAttribute("aria-disabled") === "true") return null;
    const section = sectionFor(el);
    return {
      idx: String(idx),
      selector: selectorFor(el),
      tag: el.tagName.toLowerCase(),
      type: "",
      name: el.getAttribute("name") || "",
      id: el.id || "",
      automation: el.getAttribute("data-automation-id") || "",
      autocomplete: "",
      placeholder: el.getAttribute("placeholder") || "",
      label: labelFor(el),
      group_label: "",
      option_label: "",
      group_key: "",
      value: widgetValue(el),
      checked: false,
      required: el.getAttribute("aria-required") === "true",
      options: [],
      role: el.getAttribute("role") || "combobox",
      section_kind: section.kind,
      section_index: section.index,
    };
  }

  /**
   * Scrape the frame.
   * Returns { fields, elements } — `elements` is an idx -> Element map so the
   * filler never has to re-find a node by selector (Workday ids repeat).
   */
  TA.scrape = function scrape(root) {
    // `root` scopes the result to one part of the page, so the user can fill
    // a single section of a long form instead of all of it. The scan itself
    // is still of the whole page, and entries are numbered there: numbering
    // inside the picked block restarted at 1, so employer 2's block was
    // tagged experience 1 and overwritten with employer 1's answers.
    const scoped = !!(root && root.querySelectorAll) && root !== document;
    const scope = document;
    const seen = new Set();
    const fields = [];
    const elements = new Map();
    let idx = 0;

    const push = (el, describe) => {
      if (seen.has(el)) return;
      seen.add(el);
      const field = describe(el, idx);
      if (!field) return;
      // A control nested inside an already-captured custom widget is that
      // widget's internals, not a separate question.
      fields.push(field);
      elements.set(String(idx), el);
      idx += 1;
    };

    // Custom widgets first, so their inner inputs can be recognised as internals.
    const widgets = queryDeep(scope, CUSTOM_WIDGET_SELECTOR);
    const pushedWidgets = new Set();
    for (const el of widgets) {
      if (el.matches("input, textarea, select")) continue; // handled natively below
      // Workday nests multiSelectContainer and multiselectInputContainer in
      // either order depending on tenant; keep only one widget per picker.
      if (Array.from(pushedWidgets).some((w) => w.contains(el))) continue;
      if (
        el.getAttribute("data-automation-id") === "multiselectInputContainer" &&
        el.querySelector('[data-automation-id="multiSelectContainer"]')
      ) {
        continue;
      }
      const before = fields.length;
      push(el, describeWidget);
      if (fields.length > before) pushedWidgets.add(el);
    }

    for (const el of queryDeep(scope, NATIVE_SELECTOR)) {
      const ownerWidget = Array.from(pushedWidgets).find((w) => w !== el && w.contains(el));
      if (ownerWidget && el.type !== "file") {
        // An inner searchBox/input inside an already-captured custom widget
        // (even if it carries role="combobox") belongs to that widget.
        const type = (el.getAttribute("type") || "").toLowerCase();
        if (type !== "checkbox" && type !== "radio") continue;
      }
      push(el, describeNative);
    }

    // Remap non-consecutive Workday block ids (e.g. workExperience-16 -> 1)
    // and recover repeating-entry membership for anything container ids missed.
    // Page-wide, before any scoping, so the second "Company" on the page is
    // employer 2 whichever block the user pointed at.
    normalizeSectionIndices(fields);
    inferSectionsByOrder(fields, elements);

    if (!scoped) return { fields, elements };
    const kept = [];
    const keptElements = new Map();
    for (const field of fields) {
      const el = elements.get(field.idx);
      if (!insideRoot(root, el)) continue;
      kept.push(field);
      keptElements.set(field.idx, el);
    }
    return { fields: kept, elements: keptElements };
  };

  /** Is `el` inside `root`, looking through open shadow roots too? */
  function insideRoot(root, el) {
    let node = el;
    while (node) {
      if (node === root) return true;
      node = node.parentNode || node.host || null;
    }
    return false;
  }

  /**
   * What kind of page is this, before we try to fill anything?
   *
   * Workday's `/apply` URL is not a form — it is a chooser ("Autofill with
   * Resume" / "Apply Manually" / "Use My Last Application"), and behind that
   * sits a six-step wizard whose first step is Create Account / Sign In. Both
   * scrape to zero usable fields, so without this the panel just reports
   * "0 filled" and gives the user nothing to act on.
   */
  TA.detectStage = function detectStage() {
    const vis = (sel) => {
      const el = document.querySelector(sel);
      return el && isVisible(el) ? el : null;
    };

    // Workday's application wizard shows "step N of M".
    let step = "";
    const active = document.querySelector('[data-automation-id="progressBarActiveStep"]');
    const raw = active ? clean(active.innerText) : "";
    const m = (raw || (document.body ? document.body.innerText : "")).match(
      /(?:current )?step (\d+) of (\d+)\s*(.*)/i
    );
    if (m) {
      const name = clean(m[3]).slice(0, 28);
      step = `Step ${m[1]} of ${m[2]}${name ? ` · ${name}` : ""}`;
    } else if (raw) {
      step = raw.slice(0, 40);
    }

    // The chooser that stands between the /apply URL and the actual form.
    // "Use My Last Application" is listed first on purpose: it carries your
    // previous Workday answers forward, so there is far less left to fill.
    const CHOICES = [
      ["Use My Last Application", '[data-automation-id="useMyLastApplication"]'],
      ["Autofill with Resume", '[data-automation-id="autofillWithResume"]'],
      ["Apply Manually", '[data-automation-id="applyManually"]'],
    ];
    const actions = CHOICES.filter(([, sel]) => vis(sel)).map(([label, selector]) => ({ label, selector }));
    if (actions.length) {
      return {
        stage: "gate",
        step,
        message: "Workday has not opened the form yet — pick how to start.",
        actions,
        actionLabel: actions[0].label,
        actionSelector: actions[0].selector,
      };
    }

    // The job posting itself, before the apply flow starts.
    const applySelector =
      '[data-automation-id="adventureButton"], [data-automation-id="jobPostingApplyButton"]';
    if (vis('[data-automation-id="adventureButton"]') || vis('[data-automation-id="jobPostingApplyButton"]')) {
      return {
        stage: "gate",
        step,
        message: "This is the job posting, not the form.",
        actions: [{ label: "Start application", selector: applySelector }],
        actionLabel: "Start application",
        actionSelector: applySelector,
      };
    }

    // Lever posting page (no form yet, just the Apply link to /apply).
    const leverApply = 'a.postings-btn[href*="/apply"]';
    if (
      /lever\.co/i.test(location.hostname || "") &&
      !document.querySelector('form input:not([type="hidden"]), form textarea, form select') &&
      vis(leverApply)
    ) {
      return {
        stage: "gate",
        step,
        message: "This is the job posting, not the form.",
        actions: [{ label: "Start application", selector: leverApply }],
        actionLabel: "Start application",
        actionSelector: leverApply,
      };
    }

    // Credentials. We never fill these — the account is the user's to create.
    if (vis('input[type="password"]') || vis('[data-automation-id="password"]')) {
      return {
        stage: "auth",
        step,
        message: "Sign in or create your Workday account first. Quill never fills passwords.",
      };
    }

    return { stage: "form", step };
  };

  /** Cheap check: does this frame look like a job application at all? */
  TA.looksLikeApplication = function looksLikeApplication() {
    const host = location.hostname.toLowerCase();
    const atsHost = /greenhouse|lever\.co|myworkdayjobs|myworkday|ashbyhq|smartrecruiters|icims|jobvite|smartapply|glassdoor|indeed|bamboohr|workable|successfactors|taleo|rippling|dover/.test(
      host
    );
    const controls = document.querySelectorAll(
      'input:not([type="hidden"]):not([type="submit"]):not([type="button"]), textarea, select'
    ).length;
    const customs = document.querySelectorAll(CUSTOM_WIDGET_SELECTOR).length;
    if (atsHost && controls + customs >= 1) return true;
    const hasEmail = !!document.querySelector('input[type="email"], input[name*="email" i], input[id*="email" i]');
    const hasResume = !!document.querySelector('input[type="file"]');
    if (hasEmail && (hasResume || controls >= 4)) return true;
    const text = (document.body ? document.body.innerText : "").slice(0, 4000).toLowerCase();
    const applyWords = /apply for|application form|submit your application|job application|personal information/.test(text);
    return applyWords && controls + customs >= 3;
  };

  // ── The job description, for tailoring ─────────────────────────────────────
  //
  // Most ATSs show the description on the page the form lives on (Greenhouse,
  // Lever, Ashby) or on the posting page one click earlier (Workday), each in
  // a container of its own. The ATS-specific selectors come first; the
  // generic ones are last because `main`/`article` can hold the form too.
  const JD_SELECTORS = [
    '[data-automation-id="jobPostingDescription"]',          // Workday
    ".job__description", ".job-post-content", "#content .job-post", // Greenhouse
    '[data-qa="job-description"]', ".posting-page .section-wrapper", // Lever
    '[class*="_descriptionText"]', ".ashby-job-posting-right-pane",  // Ashby
    '[itemprop="description"]',                                  // SmartRecruiters, schema.org
    ".iCIMS_JobContent",
    '[class*="job-description" i]', '[id*="job-description" i]',
    '[class*="jobDescription"]', '[id*="jobDescription"]',
    '[data-testid*="description" i]',
    "article", '[role="main"]', "main",
  ];
  // From here on the selectors are generic and may hold a form, not a job.
  const JD_GENERIC_FROM = JD_SELECTORS.indexOf("article");
  const JD_MIN = 300;
  const JD_MAX = 20000;

  /**
   * The description on this page: `{ text, source, specific }`, or null.
   * `specific` is false for a generic container (`main`, `article`), which
   * on a form step is the form: it must not overwrite a description the
   * posting page supplied, and ranks below one.
   * A selection of at least JD_MIN characters wins — it is the user saying
   * "this is the description" on a page whose markup nothing here recognises.
   */
  TA.jobDescription = function jobDescription() {
    const tidy = (s) => (s || "").replace(/\s+/g, " ").trim().slice(0, JD_MAX);
    const picked = tidy(window.getSelection ? String(window.getSelection()) : "");
    if (picked.length >= JD_MIN) return { text: picked, source: "selection", specific: true };
    for (const [i, sel] of JD_SELECTORS.entries()) {
      let nodes;
      try {
        nodes = document.querySelectorAll(sel);
      } catch (e) {
        continue; // a selector this browser does not support
      }
      for (const node of nodes) {
        const text = tidy(node.innerText || node.textContent);
        if (text.length >= JD_MIN) return { text, source: "page", specific: i < JD_GENERIC_FROM };
      }
    }
    return null;
  };
})();
