/**
 * Per-frame orchestrator.
 *
 * Every frame scrapes and fills itself — that is how Glassdoor (smartapply
 * iframe), embedded Greenhouse boards and Workday's nested frames get covered
 * without any frame-specific code. Only the top frame draws the widget; the
 * child frames report their counts up to it through the service worker.
 */
(function () {
  const TA = (window.__TA = window.__TA || {});
  const isTop = window.top === window.self;

  const state = {
    fields: [],
    elements: new Map(),
    lastResolve: null,
    busy: false,
    pending: null,     // aggregation across frames, top frame only
    widgetShown: false,
    dismissed: false,  // the user closed the panel; only an explicit Show reopens it
    autoNext: false,   // persisted user toggle ("autoNextPage" in chrome.storage.local)
    autoChain: null,   // active multi-step auto-advance session
    advancing: false,  // currently waiting to click Next / waiting for next step
    storageWired: false,
  };

  const AUTO_NEXT_STORAGE_KEY = "autoNextPage";
  const AUTO_CHAIN_SESSION_KEY = "Quill:autoChain";
  const MAX_CHAIN_STEPS = 10;

  // `message()` renders HTML, and labels scraped off the page, frame reports
  // and backend errors are not ours. Everything of theirs goes through this.
  const esc = (text) => TA.widget.escape(text);

  // How long the top frame waits for a frame that announced it was starting
  // before closing the tally without it. Generous: a Workday frame with ten
  // skills and two employers takes well over the old fixed 15 seconds. A test
  // may lower it through `TA.frameReportCapMs`.
  const FRAME_REPORT_CAP_MS = 240000;
  const frameCap = () => TA.frameReportCapMs || FRAME_REPORT_CAP_MS;

  let runSeq = 0;
  const newRunId = () => `${Date.now().toString(36)}-${(runSeq += 1)}`;

  const EMPTY_REPORT = { scraped: 0, filled: 0, low: 0, failed: 0, unresolved: [] };

  /**
   * Reloading the extension orphans the content scripts already running in open
   * tabs: `chrome.runtime` goes undefined and every call throws. That is not a
   * backend problem, and saying so sends the user off fixing the wrong thing —
   * so it is reported as its own condition.
   */
  function contextAlive() {
    try {
      return typeof chrome !== "undefined" && !!chrome.runtime && !!chrome.runtime.id;
    } catch (e) {
      return false;
    }
  }

  const CONTEXT_LOST = {
    ok: false,
    contextLost: true,
    error: "extension reloaded — refresh this page",
  };

  const send = (message) =>
    new Promise((resolve) => {
      if (!contextAlive()) {
        resolve(CONTEXT_LOST);
        return;
      }
      try {
        chrome.runtime.sendMessage(message, (reply) => {
          const err = chrome.runtime.lastError;
          if (err) {
            const lost = /context invalidated|receiving end does not exist|message port closed/i.test(
              err.message || ""
            );
            resolve(lost ? CONTEXT_LOST : { ok: false, error: err.message });
          } else {
            resolve(reply || { ok: false, error: "no reply" });
          }
        });
      } catch (e) {
        const text = String(e && e.message ? e.message : e);
        const lost = !contextAlive() || /sendMessage|context invalidated/i.test(text);
        resolve(lost ? CONTEXT_LOST : { ok: false, error: text });
      }
    });

  // ── Filling ────────────────────────────────────────────────────────────────

  /** Ask the backend what this form wants, for the fields we can currently see. */
  async function resolveFields(fields, opts) {
    return send({
      type: "resolve",
      payload: {
        url: location.href,
        page_title: document.title,
        overwrite: !!(opts && opts.overwrite),
        fields,
      },
    });
  }

  async function runFrame(opts) {
    if (TA.resetCancel) TA.resetCancel();
    // `opts.root` scopes the run to one section the user pointed at. Section
    // runs never expand the Add-an-entry blocks: the user chose a region, and
    // opening new ones underneath it would be filling what they did not pick.
    const root = (opts && opts.root) || null;
    let { fields, elements } = TA.scrape(root);
    state.fields = fields;
    state.elements = elements;

    const stage = root ? { stage: "form", step: "" } : TA.detectStage();
    state.stage = stage;
    // A gate or a credentials step has nothing fillable behind it yet; say so
    // rather than reporting "0 filled".
    if (stage.stage !== "form") {
      return { scraped: 0, filled: 0, low: 0, failed: 0, unresolved: [], stage };
    }
    const hasExistingResume = !!(TA.hasUploadedResume && TA.hasUploadedResume(root || document));
    if (
      !fields.length &&
      !hasExistingResume &&
      (root || !TA.hasExpandableSections || !TA.hasExpandableSections())
    ) {
      return { scraped: 0, filled: 0, low: 0, failed: 0, unresolved: [], stage };
    }

    TA.injectStyles();

    let resolved = await resolveFields(fields, opts);
    if (TA.isCancelled && TA.isCancelled()) {
      return { scraped: fields.length, filled: 0, low: 0, failed: 0, unresolved: [], stopped: true };
    }
    if (!resolved.ok) {
      return {
        scraped: fields.length, filled: 0, low: 0, failed: 0, unresolved: [],
        error: resolved.error, httpStatus: resolved.httpStatus || 0,
        contextLost: !!resolved.contextLost,
      };
    }

    // Workday's My Experience step hides Work Experience, Education, Languages
    // and Websites behind Add buttons — there is nothing to fill until they are
    // opened. Open as many entries as the profile can fill, then look again.
    const added = root ? 0 : await TA.expandSections(resolved.data.sections_needed);
    if (TA.isCancelled && TA.isCancelled()) {
      return { scraped: fields.length, filled: 0, low: 0, failed: 0, unresolved: [], stopped: true };
    }
    if (added) {
      ({ fields, elements } = TA.scrape(root));
      state.fields = fields;
      state.elements = elements;
      const again = await resolveFields(fields, opts);
      if (TA.isCancelled && TA.isCancelled()) {
        return { scraped: fields.length, filled: 0, low: 0, failed: 0, unresolved: [], stopped: true };
      }
      if (again.ok) resolved = again;
    }
    if (!fields.length && !hasExistingResume) return { scraped: 0, filled: 0, low: 0, failed: 0, unresolved: [], stage };

    const data = resolved.data;
    state.lastResolve = data;

    let resumeFile = null;
    let resumeTailored = false;
    const needsFileFill = data.fills.some((f) => f.action === "file");
    const hasHiddenResume = !needsFileFill && TA.hasUploadedResume && TA.hasUploadedResume(root || document);
    if (needsFileFill || hasHiddenResume) {
      // The URL picks this job's tailored PDF when one exists.
      const resume = await send({ type: "resume", url: location.href });
      if (TA.isCancelled && TA.isCancelled()) {
        return { scraped: fields.length, filled: 0, low: 0, failed: 0, unresolved: [], stopped: true };
      }
      if (resume.ok) {
        resumeFile = TA.base64ToFile(resume.data.b64, resume.data.filename, resume.data.mime);
        resumeTailored = !!resume.data.tailored;
      }
    }

    const { applied, failed, stopped } = await TA.applyFills(data.fills, elements, resumeFile);
    let wasStopped = !!stopped || !!(TA.isCancelled && TA.isCancelled());

    // Some portals hide/unmount the <input type="file"> while an old resume is
    // attached; delete the uploaded resume and attach the new one after texts.
    if (hasHiddenResume && !wasStopped) {
      if (resumeFile && TA.replaceUploadedResume) {
        const replaced = await TA.replaceUploadedResume(root || document, resumeFile);
        wasStopped = wasStopped || !!(TA.isCancelled && TA.isCancelled());
        if (replaced) {
          applied.push({ action: "file", key: "resume", label: "Resume", confidence: "high" });
        } else if (!wasStopped) {
          failed.push({ action: "file", key: "resume", label: "Resume", why: "could not replace" });
        }
      } else if (!resumeFile) {
        failed.push({ action: "file", key: "resume", label: "Resume", why: "no resume on file" });
      }
    }

    const first = wasStopped ? null : TA.markTodo(data.unresolved, fields, elements);
    if (first && isTop) first.scrollIntoView({ block: "center", behavior: "smooth" });
    const blockers = wasStopped || !TA.pageBlockers ? [] : TA.pageBlockers().reasons;

    return {
      scraped: fields.length,
      filled: applied.length,
      low: applied.filter((f) => f.confidence === "low").length,
      failed: failed.length,
      failedLabels: failed.map((f) => f.label || f.key || "unnamed field").slice(0, 6),
      unresolved: data.unresolved,
      blockers,
      job_title: data.job_title,
      company: data.company,
      ats: data.ats,
      known_job: data.known_job,
      has_resume: data.has_resume,
      needed_resume: needsFileFill || hasHiddenResume,
      got_resume: !!resumeFile,
      resume_tailored: resumeTailored,
      stopped: wasStopped,
    };
  }

  // ── Top-frame aggregation ──────────────────────────────────────────────────

  function blankTotals() {
    return {
      scraped: 0, filled: 0, low: 0, failed: 0, frames: 0,
      unresolved: [], blockers: [], job_title: "", company: "", ats: "",
      known_job: false, missingResume: false, resume: "", error: "", httpStatus: 0,
      stage: null, contextLost: false,
      failedLabels: [],
      busyFrames: 0,   // frames that were still filling from an earlier run
      unreported: 0,   // frames that said "starting" and never reported
      stopped: false,
      isSection: false,
    };
  }

  function merge(totals, r) {
    if (r.busyFrame) {
      totals.busyFrames += 1;
      return totals;
    }
    totals.scraped += r.scraped || 0;
    totals.filled += r.filled || 0;
    totals.low += r.low || 0;
    totals.failed += r.failed || 0;
    totals.frames += 1;
    if (r.stopped) totals.stopped = true;
    if (r.unresolved && r.unresolved.length) totals.unresolved.push(...r.unresolved);
    if (r.blockers && r.blockers.length) totals.blockers.push(...r.blockers);
    if (r.failedLabels && r.failedLabels.length) totals.failedLabels.push(...r.failedLabels);
    if (!totals.job_title && r.job_title) totals.job_title = r.job_title;
    if (!totals.company && r.company) totals.company = r.company;
    if (!totals.ats && r.ats && r.ats !== "unknown") totals.ats = r.ats;
    if (r.known_job) totals.known_job = true;
    if (r.needed_resume && !r.got_resume) totals.missingResume = true;
    if (r.got_resume) totals.resume = r.resume_tailored ? "tailored" : totals.resume || "default";
    if (r.error && !totals.error) {
      totals.error = r.error;
      totals.httpStatus = r.httpStatus || 0;
    }
    if (r.contextLost) totals.contextLost = true;
    // A gate in any frame is what the user has to act on first.
    if (r.stage && r.stage.stage !== "form" && !totals.stage) totals.stage = r.stage;
    if (r.stage && r.stage.step && !(totals.stage && totals.stage.step)) {
      totals.stage = totals.stage || r.stage;
    }
    return totals;
  }

  function finish(totals) {
    state.busy = false;
    TA.widget.setBusy(false);

    if (totals.contextLost) {
      TA.widget.message(
        "The extension was reloaded, so this page is running a stale copy. " +
        "<b>Refresh the page (F5)</b> and try again.",
        "err"
      );
      TA.widget.setBackend(false, "extension reloaded — refresh the page");
      return;
    }

    if (totals.error) {
      const errText = String(totals.error);
      const shortErr = errText.length > 240 ? `${errText.slice(0, 240)}…` : errText;
      if (totals.httpStatus) {
        TA.widget.message(
          `Autofill failed (HTTP ${esc(totals.httpStatus)}).<br><span style="opacity:.7">${esc(shortErr)}</span>`,
          "err"
        );
        TA.widget.setBackend(true, `HTTP ${totals.httpStatus}`);
      } else {
        TA.widget.message(
          `Backend unreachable — start it with <b>python run.py</b>.<br><span style="opacity:.7">${esc(shortErr)}</span>`,
          "err"
        );
        TA.widget.setBackend(false, shortErr);
      }
      return;
    }

    TA.widget.setBackend(true, "backend connected");
    TA.widget.setJob(totals.job_title, totals.company, totals.ats);

    // Portal gate: show the button that moves the user forward, not the stats.
    if (totals.stage && totals.stage.stage !== "form") {
      TA.widget.setStage(totals.stage, { onAction: clickThrough });
      TA.widget.showTodo([]);
      TA.widget.message(totals.stage.message, "info");
      return;
    }
    TA.widget.setStage({ stage: "form", step: totals.stage ? totals.stage.step : "" }, { onAction: clickThrough });
    TA.widget.showResults({
      filled: totals.filled,
      low: totals.low,
      todo: totals.unresolved.length,
    });
    TA.widget.showTodo(totals.unresolved);
    TA.widget.setAppliedLabel(totals.known_job ? "Mark applied" : "Track + applied");

    const notes = [];
    if (totals.stopped) notes.push("Stopped filling.");
    if (totals.scraped === 0 && !totals.stopped) notes.push("No form fields found on this page.");
    if (totals.missingResume) notes.push("No resume on file — attach it by hand.");
    if (totals.resume === "tailored") notes.push("Attached the resume tailored for this job.");
    if (totals.resume === "default") notes.push("Attached your default resume — none tailored for this job.");
    if (totals.failed) {
      // Naming the field is the difference between "something broke" and
      // "click this one yourself" — they are outlined red on the page too.
      // The labels are scraped off the page, so they are escaped: a label is
      // page-controlled text, and this lands in innerHTML.
      const unique = [...new Set(totals.failedLabels.map((l) => String(l)))];
      const shown = unique
        .slice(0, 6)
        .map((l) => esc(l.length > 34 ? `${l.slice(0, 34)}…` : l))
        .join(", ");
      const extra = unique.length > 6 ? ` (+${unique.length - 6} more)` : "";
      notes.push(
        `Set by hand (outlined red): <b>${shown || `${totals.failed} field(s)`}</b>${extra}.`
      );
    }
    // A frame that never answered is named, not silently left out of the
    // tally — its fields may be half filled.
    if (totals.unreported) {
      notes.push(
        `<b>${totals.unreported} embedded form(s) did not report back</b> — ` +
        "these counts are incomplete. Check that part of the page before you submit."
      );
    }
    if (totals.busyFrames) {
      notes.push(
        `<b>${totals.busyFrames} embedded form(s) were still filling</b> from the previous run ` +
        "and were not filled again."
      );
    }
    if (maybeAutoAdvance(totals, notes)) return;
    TA.widget.message(notes.join(" "), totals.unreported || totals.busyFrames ? "err" : "info");
  }

  // ── Auto next page (multi-step chain; never submits) ───────────────────────

  function saveChainSession(chain) {
    try {
      sessionStorage.setItem(
        AUTO_CHAIN_SESSION_KEY,
        JSON.stringify({ at: Date.now(), stepsTaken: chain.stepsTaken, maxSteps: chain.maxSteps })
      );
    } catch (e) { /* storage unavailable */ }
  }

  function clearChainSession() {
    try { sessionStorage.removeItem(AUTO_CHAIN_SESSION_KEY); } catch (e) { /* ignore */ }
  }

  function consumeChainSession() {
    try {
      const raw = sessionStorage.getItem(AUTO_CHAIN_SESSION_KEY);
      if (!raw) return null;
      sessionStorage.removeItem(AUTO_CHAIN_SESSION_KEY);
      const data = JSON.parse(raw);
      if (!data || Date.now() - (data.at || 0) > 30000) return null;
      if ((data.stepsTaken || 0) >= (data.maxSteps || MAX_CHAIN_STEPS)) return null;
      return { stepsTaken: data.stepsTaken || 0, maxSteps: data.maxSteps || MAX_CHAIN_STEPS, stopped: false };
    } catch (e) {
      return null;
    }
  }

  function cancelAutoChain(msg) {
    if (state.autoChain) state.autoChain.stopped = true;
    state.autoChain = null;
    clearChainSession();
    if (state.advancing) {
      state.advancing = false;
      state.busy = false;
      TA.widget.setBusy(false);
      if (msg) TA.widget.message(msg, "info");
    }
  }

  function saveAutoNext(on) {
    state.autoNext = !!on;
    TA.widget.setAutoNext(state.autoNext);
    try {
      if (typeof chrome !== "undefined" && chrome.storage && chrome.storage.local) {
        chrome.storage.local.set({ [AUTO_NEXT_STORAGE_KEY]: state.autoNext });
      }
    } catch (e) { /* storage unavailable */ }
    if (!state.autoNext) cancelAutoChain("Auto next page turned off.");
  }

  function loadAutoNext(onLoaded) {
    try {
      if (typeof chrome !== "undefined" && chrome.storage && chrome.storage.local) {
        chrome.storage.local.get(AUTO_NEXT_STORAGE_KEY, (res) => {
          state.autoNext = Boolean(res && res[AUTO_NEXT_STORAGE_KEY]);
          TA.widget.setAutoNext(state.autoNext);
          if (onLoaded) onLoaded(state.autoNext);
        });
        if (!state.storageWired && chrome.storage.onChanged) {
          state.storageWired = true;
          chrome.storage.onChanged.addListener((changes, area) => {
            if (area !== "local" || !changes[AUTO_NEXT_STORAGE_KEY]) return;
            state.autoNext = Boolean(changes[AUTO_NEXT_STORAGE_KEY].newValue);
            TA.widget.setAutoNext(state.autoNext);
            if (!state.autoNext) cancelAutoChain();
          });
        }
        return;
      }
    } catch (e) { /* fall through */ }
    TA.widget.setAutoNext(state.autoNext);
    if (onLoaded) onLoaded(state.autoNext);
  }

  function pageSignature() {
    const st = TA.detectStage ? TA.detectStage() : { stage: "form", step: "" };
    const heads = [...document.querySelectorAll("h1, h2")]
      .filter((h) => !h.closest("#Quill-widget-host"))
      .slice(0, 3)
      .map((h) => (h.innerText || "").replace(/\s+/g, " ").trim().toLowerCase())
      .filter(Boolean)
      .join("|");
    const scraped = TA.scrape ? TA.scrape(null).fields : [];
    const fieldSig = scraped
      .slice(0, 12)
      .map((f) => `${f.automation || ""}:${f.label || f.name || f.id || ""}`)
      .join("|");
    return `${location.href}##${st.stage}##${st.step || ""}##${heads}##${fieldSig}`;
  }

  function isPageLoading() {
    const spinners = document.querySelectorAll(
      '[data-automation-id="applyFlowLoadingPage"], [data-automation-id="loadingIndicator"], [aria-busy="true"]'
    );
    for (const s of spinners) {
      if (s.closest("#Quill-widget-host")) continue;
      const style = window.getComputedStyle(s);
      if (style.display !== "none" && style.visibility !== "hidden" && style.opacity !== "0") {
        const r = s.getBoundingClientRect();
        if (r.width > 0 && r.height > 0) return true;
      }
    }
    return false;
  }

  function sleepMs(ms) {
    return new Promise((r) => setTimeout(r, ms));
  }

  function pageHasFormInputs() {
    return (
      (TA.scrape && TA.scrape(null).fields.length > 0) ||
      Boolean(TA.hasExpandableSections && TA.hasExpandableSections()) ||
      Boolean(TA.hasUploadedResume && TA.hasUploadedResume(document))
    );
  }

  // SPA steps and full page loads often swap the heading before the fields
  // exist. Acting on the first render with no inputs either stops the chain
  // at a fieldless step or clicks Next again before the step is ready.
  async function waitForFormInputs(chain, timeoutMs) {
    const pollMs = TA.autoNextPollMs != null ? TA.autoNextPollMs : 250;
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
      if (chain.stopped || !state.autoNext) return false;
      if (isPageLoading()) {
        await sleepMs(pollMs);
        continue;
      }
      if (pageHasFormInputs()) return true;
      await sleepMs(pollMs);
    }
    return pageHasFormInputs();
  }

  async function resumeChain(chain) {
    const st = TA.detectStage ? TA.detectStage() : { stage: "form", step: "" };
    if (st.stage !== "form") return;
    if (TA.isFinalOrSubmitPage && TA.isFinalOrSubmitPage()) {
      TA.widget.message("Reached the final review step — check your answers before you submit.", "info");
      return;
    }
    const waitMs = TA.autoNextWaitMs != null ? TA.autoNextWaitMs : 15000;
    if (!pageHasFormInputs() && !(await waitForFormInputs(chain, waitMs))) return;
    if (chain.stopped || !state.autoNext || state.busy) return;
    runAll({ overwrite: false, _chain: chain });
  }

  function maybeAutoAdvance(totals, notes) {
    const chain = state.autoChain;
    if (!isTop || !state.autoNext || !chain || chain.stopped || totals.isSection) {
      state.autoChain = null;
      clearChainSession();
      return false;
    }
    if (
      totals.stopped ||
      totals.error ||
      totals.contextLost ||
      totals.scraped === 0 ||
      totals.failed > 0 ||
      totals.unresolved.length > 0 ||
      totals.missingResume ||
      totals.unreported > 0 ||
      totals.busyFrames > 0
    ) {
      state.autoChain = null;
      clearChainSession();
      return false;
    }

    const domBlockers = TA.pageBlockers ? TA.pageBlockers().reasons : [];
    const blockers = [...new Set([...(totals.blockers || []), ...domBlockers])];
    if (blockers.length) {
      state.autoChain = null;
      clearChainSession();
      notes.push(`Auto-next paused: <b>${esc(blockers[0])}</b>.`);
      return false;
    }

    if (chain.stepsTaken >= chain.maxSteps) {
      state.autoChain = null;
      clearChainSession();
      notes.push(`Auto-next stopped after ${chain.maxSteps} steps — review this page.`);
      return false;
    }

    const nextBtn = TA.findNextButton ? TA.findNextButton() : null;
    if (!nextBtn) {
      const tookSteps = chain.stepsTaken > 0;
      state.autoChain = null;
      clearChainSession();
      if (tookSteps) {
        notes.push("Reached the final review step — check everything before you submit.");
      }
      return false;
    }

    advanceAndContinue(chain);
    return true;
  }

  async function advanceAndContinue(chain) {
    state.busy = true;
    state.advancing = true;
    TA.widget.setBusy(true, "Advancing…", true);
    TA.widget.message("All filled with no errors — moving to the next page…", "info");

    const delayMs = TA.autoNextDelayMs != null ? TA.autoNextDelayMs : 450;
    await sleepMs(delayMs);
    if (chain.stopped || !state.autoNext) {
      cancelAutoChain("Stopped auto-advance.");
      return;
    }

    const liveBlockers = TA.pageBlockers ? TA.pageBlockers().reasons : [];
    if (liveBlockers.length) {
      state.autoChain = null;
      state.advancing = false;
      state.busy = false;
      clearChainSession();
      TA.widget.setBusy(false);
      TA.widget.message(`Auto-next paused: <b>${esc(liveBlockers[0])}</b>.`, "err");
      return;
    }

    const btn = TA.findNextButton ? TA.findNextButton() : null;
    if (!btn) {
      state.autoChain = null;
      state.advancing = false;
      state.busy = false;
      clearChainSession();
      TA.widget.setBusy(false);
      TA.widget.message("Reached the final review step — check everything before you submit.", "info");
      return;
    }

    const beforeSig = pageSignature();
    chain.stepsTaken += 1;
    saveChainSession(chain);
    try { btn.scrollIntoView({ block: "center" }); } catch (e) { /* ignore */ }
    btn.click();

    const pollMs = TA.autoNextPollMs != null ? TA.autoNextPollMs : 250;
    const waitMs = TA.autoNextWaitMs != null ? TA.autoNextWaitMs : 15000;
    const settleMs = TA.autoNextSettleMs != null ? TA.autoNextSettleMs : 350;
    const deadline = Date.now() + waitMs;

    while (Date.now() < deadline) {
      await sleepMs(pollMs);
      if (chain.stopped || !state.autoNext) {
        cancelAutoChain("Stopped auto-advance.");
        return;
      }
      if (isPageLoading()) continue;

      const curSig = pageSignature();
      if (curSig === beforeSig) {
        const afterBlockers = TA.pageBlockers ? TA.pageBlockers().reasons : [];
        if (afterBlockers.length) {
          state.autoChain = null;
          state.advancing = false;
          state.busy = false;
          clearChainSession();
          TA.widget.setBusy(false);
          TA.widget.message(
            `Could not advance — fix this on the page: <b>${esc(afterBlockers[0])}</b>.`,
            "err"
          );
          return;
        }
        continue;
      }

      // Page transitioned in-place (SPA wizard). Wait briefly for its DOM to settle.
      await sleepMs(settleMs);
      if (chain.stopped || !state.autoNext) {
        cancelAutoChain("Stopped auto-advance.");
        return;
      }
      if (isPageLoading()) continue;

      clearChainSession();
      state.advancing = false;
      state.busy = false;
      state.stageKey = null;
      refreshStage();

      const st = TA.detectStage ? TA.detectStage() : { stage: "form", step: "" };
      if (st.stage !== "form") {
        state.autoChain = null;
        TA.widget.setBusy(false);
        TA.widget.setStage(st, { onAction: clickThrough });
        TA.widget.message(st.message, "info");
        return;
      }

      const final = !!(TA.isFinalOrSubmitPage && TA.isFinalOrSubmitPage());
      const hasInputs = final ? false : await waitForFormInputs(chain, waitMs);
      if (chain.stopped || !state.autoNext) {
        cancelAutoChain("Stopped auto-advance.");
        return;
      }
      if (!hasInputs) {
        state.autoChain = null;
        TA.widget.setBusy(false);
        const finalNow = final || !!(TA.isFinalOrSubmitPage && TA.isFinalOrSubmitPage());
        TA.widget.message(
          finalNow
            ? "Reached the final review step — check your answers before you submit."
            : "Page did not advance — check this step and continue manually.",
          "info"
        );
        return;
      }

      runAll({ overwrite: false, _chain: chain });
      return;
    }

    clearChainSession();
    state.autoChain = null;
    state.advancing = false;
    state.busy = false;
    TA.widget.setBusy(false);
    TA.widget.message("Page did not advance — check this step and continue manually.", "info");
  }

  async function runAll(opts) {
    if (state.busy) return;
    if (state.autoNext) {
      state.autoChain =
        (opts && opts._chain) || { stepsTaken: 0, maxSteps: MAX_CHAIN_STEPS, stopped: false };
    } else {
      state.autoChain = null;
      clearChainSession();
    }
    state.busy = true;
    TA.widget.setBusy(true, "Filling…");
    TA.widget.message("");

    // Every child frame acks before it starts work, so we know how many
    // reports to wait for. Without the ack the top frame finishes its own
    // (usually tiny) form first and finalises the tally before the embedded
    // form — the one that holds all the fields — has even answered.
    const runId = newRunId();
    const pending = {
      runId, totals: blankTotals(), expected: 0, reported: 0, ownDone: false, timer: null, cap: null,
    };
    state.pending = pending;

    const done = () => {
      if (state.pending !== pending) return;
      state.pending = null;
      clearTimeout(pending.timer);
      clearTimeout(pending.cap);
      // A frame that announced itself and never answered is counted as
      // missing, so the panel says the tally is incomplete.
      pending.totals.unreported += Math.max(0, pending.expected - pending.reported);
      finish(pending.totals);
    };

    pending.maybeDone = () => {
      clearTimeout(pending.timer);
      if (pending.ownDone && pending.reported >= pending.expected) {
        // Brief grace in case a slower frame is still acking.
        pending.timer = setTimeout(done, 150);
      }
    };
    pending.noteStarting = () => {
      pending.expected += 1;
      clearTimeout(pending.timer);
    };

    // The cap runs from the start, not from when our own frame finished, and
    // it only ever fires while some frame that said "starting" is still out.
    pending.cap = setTimeout(done, frameCap());

    // Ask the other frames first so they ack while we fill our own.
    send({ type: "broadcast", message: { type: "TA_RUN_FRAME", opts: { ...(opts || {}), runId } } });

    let mine;
    try {
      mine = await runFrame(opts);
    } catch (e) {
      mine = { ...EMPTY_REPORT, error: String(e && e.message ? e.message : e) };
    }
    if (state.pending === pending) {
      merge(pending.totals, mine);
      pending.ownDone = true;
      pending.maybeDone();
    }
  }

  // ── Fill one section ───────────────────────────────────────────────────────
  //
  // The picker has to be armed in every frame, because on Glassdoor and
  // embedded Greenhouse boards the form the user wants to point at is not in
  // the top frame at all. Whichever frame gets the click wins; the rest are
  // told to stand down.

  let picking = false;

  async function armPicker(runId) {
    if (picking) return;
    picking = true;
    TA.injectStyles();
    let section = null;
    try {
      section = await TA.pickSection();
    } finally {
      picking = false;
    }
    if (!section) {
      if (isTop) {
        // Esc in the top frame has to stand the other frames down too —
        // otherwise every embedded frame keeps its crosshair and its capture
        // listeners, and the next click in the form is swallowed by a picker
        // the user thought they had cancelled.
        send({ type: "broadcast", message: { type: "TA_PICK_CANCEL" } });
        // Drop the aggregation we armed, or its grace timer fires later and
        // overwrites the panel with an empty tally.
        state.pending = null;
        finishSection(null);
      }
      return;
    }
    // Claim it, so the other frames drop out of picking mode.
    send({ type: "broadcast", message: { type: "TA_PICK_CANCEL" } });
    // overwrite:true stays for a section run — pointing at a block is asking
    // for it to be (re)done. It is safe only because the scraper numbers the
    // block's entry against the whole page, so what it writes is that same
    // entry's answer, never employer 1's data over employer 2.
    if (isTop) {
      state.pending = null;
      await fillSection(section);
    } else {
      send({ type: "starting" });
      if (state.busy) {
        send({ type: "report", result: { ...EMPTY_REPORT, busyFrame: true, runId } });
        return;
      }
      state.busy = true;
      let result;
      try {
        result = await runFrame({ overwrite: true, root: section });
      } catch (e) {
        result = { ...EMPTY_REPORT };
      } finally {
        state.busy = false;
      }
      send({ type: "report", result: { ...result, runId } });
    }
  }

  async function fillSection(section) {
    state.autoChain = null;
    clearChainSession();
    state.busy = true;
    TA.widget.setBusy(true, "Filling section…");
    TA.widget.message("");
    let result;
    try {
      result = await runFrame({ overwrite: true, root: section });
    } catch (e) {
      result = { ...EMPTY_REPORT, error: String(e && e.message ? e.message : e) };
    }
    const totals = merge(blankTotals(), result);
    totals.isSection = true;
    finish(totals);
  }

  function finishSection(totals) {
    state.busy = false;
    TA.widget.setBusy(false);
    if (!totals) TA.widget.message("Section fill cancelled.", "info");
  }

  /** Top frame: arm every frame's picker and wait for whichever one is used. */
  async function pickAndFill() {
    if (state.busy || picking) return;
    TA.widget.message(
      "Click the part of the form you want filled — <b>Esc</b> to cancel.",
      "info"
    );

    const runId = newRunId();
    const pending = {
      runId, totals: { ...blankTotals(), isSection: true }, expected: 0, reported: 0, ownDone: true, timer: null, cap: null,
    };
    state.pending = pending;
    const done = () => {
      if (state.pending !== pending) return;
      state.pending = null;
      clearTimeout(pending.timer);
      clearTimeout(pending.cap);
      pending.totals.unreported += Math.max(0, pending.expected - pending.reported);
      finish(pending.totals);
    };
    pending.maybeDone = () => {
      clearTimeout(pending.timer);
      if (pending.reported >= pending.expected && pending.expected > 0) {
        pending.timer = setTimeout(done, 100);
      }
    };
    pending.noteStarting = () => {
      state.busy = true;
      TA.widget.setBusy(true, "Filling section…");
      pending.expected += 1;
      clearTimeout(pending.timer);
      // Only once a frame has actually started: until then the user may
      // still be choosing where to click.
      if (!pending.cap) pending.cap = setTimeout(done, frameCap());
    };

    send({ type: "broadcast", message: { type: "TA_PICK", runId } });
    await armPicker(runId);
  }

  // ── Messaging ──────────────────────────────────────────────────────────────

  chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
    if (!message || !message.type) return;

    if (message.type === "TA_STOP") {
      if (TA.cancelFill) TA.cancelFill();
      sendResponse({ ok: true });
      return;
    }

    if (message.type === "TA_RUN" && isTop) {
      if (!TA.widget.isMounted()) {
        state.dismissed = false;
        mountWidget(true);
      }
      runAll(message.opts);
      sendResponse({ ok: true });
      return;
    }

    // A child frame was told to fill itself. Ack first so the top frame knows
    // to wait for us, then always report — even a zero-field frame, so the
    // tally can close without waiting out the hard timeout.
    //
    // A frame still filling from the last run does not start a second fill on
    // top of it — two runs writing the same widgets at once is how a Refill
    // pressed mid-run corrupted an iframe. It says so instead, so the tally
    // names it rather than leaving it out.
    if (message.type === "TA_RUN_FRAME" && !isTop) {
      const runId = message.opts && message.opts.runId;
      send({ type: "starting" });
      if (state.busy) {
        send({ type: "report", result: { ...EMPTY_REPORT, busyFrame: true, runId } });
        sendResponse({ ok: true, busy: true });
        return;
      }
      state.busy = true;
      runFrame(message.opts)
        .then(
          (result) => result,
          () => ({ ...EMPTY_REPORT })
        )
        .then((result) => {
          state.busy = false;
          send({ type: "report", result: { ...result, runId } });
        });
      sendResponse({ ok: true });
      return;
    }

    // Arm the picker in a child frame; the form is often not in the top one.
    if (message.type === "TA_PICK" && !isTop) {
      armPicker(message.runId);
      sendResponse({ ok: true });
      return;
    }

    // Another frame got the click: stand down.
    if (message.type === "TA_PICK_CANCEL") {
      TA.cancelPick();
      sendResponse({ ok: true });
      return;
    }

    // A child frame is about to work: count it.
    if (message.type === "TA_FRAME_STARTING" && isTop) {
      if (state.pending) state.pending.noteStarting();
      sendResponse({ ok: true });
      return;
    }

    // A child frame reported its counts back to us.
    // A report carrying another run's id is a late answer to a run whose
    // tally already closed, and would inflate this one's counts.
    if (message.type === "TA_REPORT" && isTop) {
      const runId = message.result && message.result.runId;
      if (state.pending && (!runId || runId === state.pending.runId)) {
        merge(state.pending.totals, message.result);
        state.pending.reported += 1;
        state.pending.maybeDone();
      }
      sendResponse({ ok: true });
      return;
    }

    if (message.type === "TA_STATUS" && isTop) {
      sendResponse({
        ok: true,
        visible: TA.widget.isMounted(),
        job: state.lastResolve
          ? { title: state.lastResolve.job_title, company: state.lastResolve.company, ats: state.lastResolve.ats }
          : null,
      });
      return;
    }

    // The user asked for the panel: this is the one thing that undoes a close.
    if (message.type === "TA_SHOW" && isTop) {
      state.dismissed = false;
      mountWidget(true);
      sendResponse({ ok: true });
      return;
    }

    // A child frame found an application form. On Glassdoor and embedded
    // Greenhouse boards the whole form lives in that frame, so the top frame
    // would otherwise never show the panel.
    if (message.type === "TA_FRAME_HAS_FORM" && isTop) {
      mountWidget(true);
      sendResponse({ ok: true });
      return;
    }
  });

  // ── Widget wiring (top frame) ──────────────────────────────────────────────

  async function markApplied() {
    const resolved = state.lastResolve;
    const reply = await send({
      type: "track",
      payload: {
        url: location.href,
        title: (resolved && resolved.job_title) || document.title,
        company: (resolved && resolved.company) || "",
        status: "applied",
        notes: "marked from the extension",
      },
    });
    if (reply.ok) {
      TA.widget.message(
        reply.data.created ? "Tracked as a new applied job." : "Marked applied in the dashboard.",
        "info"
      );
      TA.widget.setAppliedLabel("Applied ✓");
    } else {
      TA.widget.message(`Could not reach the dashboard: ${esc(reply.error)}`, "err");
    }
  }

  // ── Tailor the resume to this job ──────────────────────────────────────────
  //
  // The description, best source first: text the user selected; the ATS's own
  // description container; one remembered from the posting page earlier in
  // this tab (Workday's form steps show none); a generic container last. The
  // backend prefers the description the scanner saved, when the job is known.
  const TAILOR_POLL_MS = 3000;
  const TAILOR_MAX_MS = 8 * 60 * 1000;
  let rememberedLength = 0;

  /** Keep the description a posting page shows, for the steps that do not. */
  function rememberDescription() {
    if (!isTop || !TA.jobDescription) return;
    const jd = TA.jobDescription();
    // Only an ATS's own description container: a generic `main` on a form
    // step is the form, and must not overwrite the real description.
    if (!jd || jd.source !== "page" || !jd.specific) return;
    if (jd.text.length <= rememberedLength) return;
    rememberedLength = jd.text.length;
    send({ type: "rememberJd", jd: { text: jd.text } });
  }

  async function findDescription() {
    let jd = TA.jobDescription ? TA.jobDescription() : null;
    if (jd && jd.specific) return jd;
    const recalled = await send({ type: "recallJd" });
    if (recalled.ok && recalled.data && recalled.data.text) {
      return { text: recalled.data.text, source: "remembered", specific: true };
    }
    return jd; // a generic container, or nothing — the backend may still have one saved
  }

  async function tailorResume() {
    if (state.tailoring) return;
    state.tailoring = true;
    TA.widget.setTailoring(true);
    try {
      const jd = await findDescription();
      const resolved = state.lastResolve;
      const start = await send({
        type: "tailor",
        payload: {
          url: location.href,
          title: (resolved && resolved.job_title) || document.title,
          company: (resolved && resolved.company) || "",
          jd_text: jd ? jd.text : "",
          jd_source: jd ? jd.source : "",
        },
      });
      if (!start.ok) {
        TA.widget.message(`Could not tailor: ${esc(start.error)}`, "err");
        return;
      }
      TA.widget.message(
        `Tailoring your resume from ${esc(start.data.source)}… this takes one to four minutes.`,
        "info"
      );
      const began = Date.now();
      while (Date.now() - began < TAILOR_MAX_MS) {
        await new Promise((r) => setTimeout(r, TA.tailorPollMs || TAILOR_POLL_MS));
        const s = await send({ type: "tailorStatus", jobId: start.data.job_id });
        if (!s.ok) {
          TA.widget.message(`Lost track of the tailoring run: ${esc(s.error)}`, "err");
          return;
        }
        if (s.data.state === "running") {
          TA.widget.setTailoring(true, `Tailoring… ${Math.round((Date.now() - began) / 1000)}s`);
          continue;
        }
        if (!s.data.ok) {
          TA.widget.message(`Tailoring failed: ${esc(s.data.error)} Your default resume will be used.`, "err");
          return;
        }
        const reworded = s.data.reworded
          ? `${s.data.reworded} line(s) reworded${s.data.refused ? `, ${s.data.refused} refused by the fact check` : ""}`
          : "reordered for this job, not reworded (the model was unavailable)";
        TA.widget.message(
          `Tailored resume ready — ${esc(reworded)}. ` +
            `<a href="${esc(s.data.pdf_url)}" target="_blank" rel="noopener">View PDF</a><br>` +
            "Autofill will attach it.",
          "info"
        );
        return;
      }
      TA.widget.message("Still tailoring after 8 minutes — check the dashboard's review queue.", "err");
    } finally {
      state.tailoring = false;
      TA.widget.setTailoring(false);
    }
  }

  function stopFilling() {
    if (state.advancing) {
      cancelAutoChain("Stopped auto-advance.");
      return;
    }
    if (state.autoChain) state.autoChain.stopped = true;
    clearChainSession();
    if (!state.busy) return;
    if (TA.cancelFill) TA.cancelFill();
    if (TA.widget && TA.widget.setStopping) TA.widget.setStopping();
    send({ type: "broadcast", message: { type: "TA_STOP" } });
  }

  /**
   * Click a portal's own gate button (Workday's "Apply Manually" / "Apply"),
   * then wait for the form it opens and refresh the panel. Never touches a
   * submit control — this only moves forward into the form.
   */
  async function clickThrough(selector) {
    const el = document.querySelector(selector);
    if (!el) {
      TA.widget.message("That button is gone — reload the page.", "err");
      return;
    }
    TA.widget.setBusy(true, "Opening…", false);
    el.click();

    // Workday swaps the whole page in; poll rather than guess a delay.
    for (let i = 0; i < 24; i += 1) {
      await new Promise((r) => setTimeout(r, 500));
      const stage = TA.detectStage();
      if (stage.stage !== "gate") {
        state.stageKey = `${stage.stage}|${stage.actionLabel || ""}|${stage.step || ""}`;
        TA.widget.setBusy(false);
        TA.widget.setStage(stage, { onAction: clickThrough });
        TA.widget.message(
          stage.stage === "auth" ? stage.message : "Form is open — press Autofill.",
          "info"
        );
        return;
      }
    }
    TA.widget.setBusy(false);
    TA.widget.message("The form did not open. Click the portal's own button.", "err");
  }

  function focusTodo(label) {
    const norm = (s) => (s || "").replace(/\s+/g, " ").trim().toLowerCase();
    const field = state.fields.find(
      (f) => norm(f.group_label || f.label || f.placeholder || f.name) === norm(label)
    );
    if (!field) return;
    const el = state.elements.get(String(field.idx));
    if (!el) return;
    el.scrollIntoView({ block: "center", behavior: "smooth" });
    try { el.focus({ preventScroll: true }); } catch (e) { /* not focusable */ }
  }

  /** Re-read the page's stage and update the panel, but only when it changed. */
  function refreshStage() {
    if (!isTop || state.busy || !TA.widget.isMounted()) return;
    const stage = TA.detectStage();
    const key = `${stage.stage}|${stage.actionLabel || ""}|${stage.step || ""}`;
    if (key === state.stageKey) return;
    state.stageKey = key;
    state.stage = stage;
    TA.widget.setStage(stage, { onAction: clickThrough });
    if (stage.stage !== "form") TA.widget.message(stage.message, "info");
  }

  function mountWidget(force) {
    if (!isTop) return;
    if (TA.widget.isMounted()) return;
    // Closed by the user: stays closed through every later DOM mutation and
    // frame announcement until they ask for it again (TA_SHOW clears this).
    if (state.dismissed) return;
    if (!force && !TA.looksLikeApplication()) return;
    const fresh = TA.widget.mount({
      onFill: () => runAll({ overwrite: false }),
      onStop: stopFilling,
      onFillSection: pickAndFill,
      onRefill: () => runAll({ overwrite: true }),
      onApplied: markApplied,
      onTailor: tailorResume,
      onAutoNextChange: saveAutoNext,
      onTodoClick: focusTodo,
      onAction: clickThrough,
      onClose: () => {
        state.dismissed = true;
        cancelAutoChain();
      },
    });
    state.widgetShown = true;
    // Only a newly built panel needs the stage and the handshake.
    if (!fresh) return;

    // Show the gate before the user even presses Autofill.
    state.stageKey = null;
    refreshStage();
    loadAutoNext((enabled) => {
      if (!enabled) return;
      const resumed = consumeChainSession();
      if (!resumed || state.busy) return;
      resumeChain(resumed);
    });
    send({ type: "ping" }).then((reply) => {
      if (reply.ok) {
        TA.widget.setBackend(true, `Profile: ${reply.data.name || "unnamed"}`);
        if (!reply.data.ready) {
          TA.widget.message(`Profile incomplete: ${esc((reply.data.missing || []).join(", "))}`, "err");
        } else if (!reply.data.has_resume) {
          TA.widget.message("No resume on file — upload one in Settings.", "err");
        }
      } else if (reply.contextLost) {
        TA.widget.setBackend(false, "extension reloaded — refresh the page");
        TA.widget.message(
          "The extension was reloaded. <b>Refresh this page (F5)</b> to reconnect.",
          "err"
        );
      } else {
        TA.widget.setBackend(false, reply.error);
        TA.widget.message("Backend offline — start it with <b>python run.py</b>.", "err");
      }
    });
  }

  // Portals render their forms late and swap them per step, so keep looking.
  function watch() {
    let timer = null;
    let announced = false;
    let routeTimer = null;

    const stopWatching = () => {
      clearTimeout(timer);
      observer.disconnect();
      if (routeTimer !== null) {
        clearInterval(routeTimer);
        routeTimer = null;
      }
    };

    const check = () => {
      if (!contextAlive()) {
        stopWatching();
        return;
      }
      clearTimeout(timer);
      timer = setTimeout(() => {
        if (!contextAlive()) {
          stopWatching();
          return;
        }
        if (isTop) {
          rememberDescription();
          mountWidget(false);
          // Workday renders its chooser well after the widget mounts, and
          // swaps the whole page on every wizard step — so the stage has to be
          // re-read, not just read once.
          refreshStage();
        } else if (!announced && TA.looksLikeApplication()) {
          announced = true;
          send({ type: "broadcast", message: { type: "TA_FRAME_HAS_FORM" } });
        }
      }, 700);
    };

    const observer = new MutationObserver(check);
    observer.observe(document.documentElement, { childList: true, subtree: true });
    check();

    // SPA route changes: Workday's wizard steps and Glassdoor's modal replace
    // the whole form without a page load.
    let href = location.href;
    routeTimer = setInterval(() => {
      if (!contextAlive()) {
        stopWatching();
        return;
      }
      if (location.href !== href) {
        href = location.href;
        announced = false;
        rememberedLength = 0;     // a new page may be a new posting
        TA.clearMarks();
        check();
      }
    }, 1200);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", watch, { once: true });
  } else {
    watch();
  }
})();
