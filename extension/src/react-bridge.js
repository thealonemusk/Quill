/**
 * Runs in the page's own JS world ("world": "MAIN" in the manifest).
 *
 * Workday's prompts are committed through React's `onKeyDown` prop, which
 * React keeps on the input under a `__reactProps$…` key. That key is a JS
 * property of the page's world. A content script runs in an isolated world:
 * it shares the DOM but not the page's JS properties, so from fill.js every
 * input looked prop-less and the Skills picker fell back to typing, which
 * Workday ignores. The harness never showed it because it injects fill.js
 * with a <script> tag, into the page world.
 *
 * Protocol, synchronous both ways (dispatchEvent runs listeners before it
 * returns, whichever world they live in):
 *   the caller tags the input with data-Quill-react=<token>, dispatches
 *   "Quill:react" on document with a JSON string detail
 *   {token, op: "probe" | "keydown", key?, value?}, and reads the answer
 *   from data-Quill-react-result: "ok", "noprops" or "error".
 *
 * Detail is a string because objects do not cross worlds reliably. This only
 * ever calls the page's own handler on the page's own element, so a page
 * script driving it gains nothing it did not already have.
 */
(() => {
  if (window.__QuillReactBridge) return;
  window.__QuillReactBridge = true;

  const TAG = "data-quill-react";
  const RESULT = "data-quill-react-result";
  const FIBER = "data-quill-react-fiber";

  const KEY_CODES = { Tab: 9, Enter: 13, Escape: 27, ArrowUp: 38, ArrowDown: 40 };

  function reactProps(el) {
    for (const key in el) {
      if (key.startsWith("__reactProps")) return el[key];
    }
    return null;
  }

  function hasReactFiber(el) {
    for (const key in el) {
      if (key.startsWith("__reactFiber") || key.startsWith("__reactInternalInstance")) return true;
    }
    return false;
  }

  function findKeyDown(el) {
    let node = el;
    for (let i = 0; i < 5 && node; i += 1) {
      const props = reactProps(node);
      if (props && typeof props.onKeyDown === "function") {
        return { fn: props.onKeyDown, owner: node };
      }
      const auto = node.getAttribute && node.getAttribute("data-automation-id");
      if (auto === "multiSelectContainer" || auto === "multiselectInputContainer") {
        break;
      }
      node = node.parentElement;
    }
    return null;
  }

  function valueProxy(el, val, noopSelection) {
    return new Proxy(el, {
      get(t, prop) {
        if (prop === "value") return val;
        if (noopSelection && prop === "setSelectionRange") return () => {};
        const v = Reflect.get(t, prop, t);
        return typeof v === "function" ? v.bind(t) : v;
      },
    });
  }

  document.addEventListener("Quill:react", (ev) => {
    let msg;
    try {
      msg = JSON.parse(ev.detail);
    } catch (e) {
      return;
    }
    if (!msg || typeof msg.token !== "string") return;
    let el = null;
    try {
      el = document.querySelector(`[${TAG}="${CSS.escape(msg.token)}"]`);
    } catch (e) {
      el = null;
    }
    if (!el) return;

    const hit = findKeyDown(el);
    if (!hit) {
      el.setAttribute(RESULT, "noprops");
      return;
    }
    if (msg.op === "probe") {
      if (hasReactFiber(el) || hasReactFiber(hit.owner)) {
        el.setAttribute(FIBER, "1");
      }
      el.setAttribute(RESULT, "ok");
      return;
    }
    if (msg.op !== "keydown" && msg.op !== "date-spin") return;
    try {
      const key = String(msg.key || "");
      const code = KEY_CODES[key] || 0;
      const val = String(msg.value == null ? "" : msg.value);
      const isSpin = msg.op === "date-spin";
      const target = el.value === val && !isSpin ? el : valueProxy(el, val, isSpin);
      const currentTarget = isSpin
        ? valueProxy(hit.owner, val, true)
        : hit.owner;
      const nativeKey = key === "ArrowUp" ? "Up" : key === "ArrowDown" ? "Down" : key;
      hit.fn({
        key,
        code: key,
        keyCode: code,
        which: code,
        target,
        currentTarget,
        nativeEvent: {
          key: nativeKey,
          code: key,
          keyCode: code,
          which: code,
          setSelectionRange() {},
        },
        preventDefault() {},
        stopPropagation() {},
        persist() {},
      });
      el.setAttribute(RESULT, "ok");
    } catch (e) {
      el.setAttribute(RESULT, "error");
    }
  });
})();
