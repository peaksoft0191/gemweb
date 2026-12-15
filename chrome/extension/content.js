// gemweb tab mode: the page driver. Injected into a worker tab on gemini.google.com by bridge.js.
// It works the page the way a person would: picks the options, attaches the pictures, types the
// prompt, presses send and waits for the reply. The page itself talks to Google; nothing here builds
// a request to Google's chat service or reads a sign-in value. Of the page's own traffic it notes only
// the addresses of the pictures a reply loads (from the browser's own list of loads; nothing in it is changed).
// The driver is a step machine moved forward by "tick" messages from the background and by page
// changes (MutationObserver). It has no timers of its own, because hidden tabs slow those down. The
// one deadline it sets is the browser's own (an abort signal with a time limit) on the fetch of a
// picture, which gets no ticks.
(function () {
  "use strict";
  const G = typeof globalThis !== "undefined" ? globalThis : this;
  // changed with every edit of this file: a tab that is kept open then takes the new driver at its next job
  const BUILD = "2026-12-13-local-copy";
  const before = G.__gemwebTab;
  if (before) {
    if (before.build === BUILD) return;
    // an older build of this file stops listening, so that only one driver answers
    if (typeof before.retire === "function") before.retire();
  }
  const SEL = G.GEMWEB_SEL || (typeof require === "function" ? require("./selectors.js") : null);
  if (!SEL) return;
  const {SELECTORS, TEXT_MATCH, LIMITS, collapse, clip} = SEL;
  const VISIBLE = new Set(SEL.VISIBLE_KEYS);

  const FIND_WAIT = 3000;      // a control that should be there: how long to look for it
  const CONFIRM_WAIT = 3000;   // after a click: how long to wait for the page to show the new state
  const ATTACH_WAIT = 5000;    // per upload method, for the attachment chips to show
  const ATTACH_PER_MIB = 1000; // more of that wait per MiB of attachments
  const ATTACH_MAX = 30000;    // and at most this long
  const NO_REPLY_WAIT = 20000; // after send: how long neither a reply nor the stop control may stay away
  const ATTACH_SLOW = 15000;   // when some of the chips showed, wait this long for the rest
  const CLEAR_WAIT = 4000;     // for attachments an earlier job left in the prompt box to leave it
  const TYPE_WAIT = 1500;      // per typing method, for the editor to show the text
  const SEND_WAIT = 5000;      // for the send control to appear
  const SEND_CONFIRM = 8000;   // a click without confirmation is ambiguous. Never click a second time.
  const ATTACH_SETTLE = 200;   // the final chip must survive a page redraw before typing
  const BUSY_WAIT = 10000;     // a reply still running when the send is due: waited this long, then stopped
  const PROBE_WAIT = 15000;    // a probe reports what is there after this long at the latest
  const STALL_MS = 25000;      // a reply with no stop control and no change for this long is taken as it is
  const STOP_STALL_MS = 120000; // a stop control over a reply that has not changed for this long (plus 30 s per further expected picture): the page hangs
  const REDO_MAX = 2;          // only explicit, transient error replies are candidates for Redo
  const REDO_BUDGET = 4;       // per page inside REDO_BUDGET_MS, across messages
  const REDO_BUDGET_MS = 600000;
  const REDO_FIND_WAIT = 12000; // how long the Redo control of a reply without a picture is looked for
  const REDO_FIND_SHORT = 4000; // that wait once this page has seen where the control stands (or twice that it does not come)
  const REDO_NO_ACTIONS_WAIT = 4000; // that wait for an error reply with no row of buttons at all (Google gives such a reply none)
  const REDO_BAR_WAIT = 2000;  // a reply whose row of buttons shows this long without a Redo control gets none
  const REDO_MENU_WAIT = 3000; // an open Redo menu without a Try again row is looked at this long
  const REDO_DELAYS = [2000, 6000];  // waits after successive transient replies, before opening Redo
  const REDO_START_WAIT = 8000; // after Try again: no second press if the first was never confirmed
  const REDO_NEED_MS = 30000;  // Try again is pressed only when this much time per expected picture is left
  const MODE_MISS_MS = 600000; // a mode pick that did not take is not tried again in that chat for this long
  const ORIGINAL_WAIT = 20000; // the page's fetch of a picture's original, all its address hops together
  const COPY_WAIT = 20000;     // the page's fetch of its own display copy
  const REUSE_MAX_REPLIES = 30; // a kept chat with this many replies gets a new chat
  const REUSE_MAX_PICS = 40;    // or with this many drawn pictures (each about 17 MB once decoded)
  const REUSE_MAX_AGE_MS = 12 * 3600000;  // or one this page has shown for this long
  const PIC_PATH = /^https?:\/\/[^\/?#]+\/(?:rd-)?gg-dl\//i;  // a picture's link (gg-dl) or a later hop of its chain (rd-gg-dl)
  const QUIET_AFTER_STOP = 5000;  // ms without change after the stop control went away
  const QUIET_NO_STOP = 8000;     // ms without change when no stop control was ever seen
  const QUIET_SHORT = 12000;      // ms without change before a reply with fewer pictures than asked is taken
  const UPLOAD_METHODS = ["input", "input_alt", "paste", "drop"];
  const MAX_UPLOAD_ATTEMPTS = 3;

  // The same reply can be read by several short-lived fetch ports. Keep only a
  // thumbnail of each loaded display node and let the browser reclaim it with that node.
  const previewCache = new WeakMap();
  // Keep the actual blobs already measured for this one reply. The next job
  // discards them, each fetch consumes its own, and no earlier chat is searched.
  const measuredCopies = new WeakMap();

  function makeDriver(env) {
    const doc = env.document;
    const win = env.window;
    const now = env.now || (() => Date.now());
    const post = msg => { try { env.post(msg); } catch (e) { /* the port is gone */ } };
    let cur = null;        // the running job or probe
    let observer = null;
    let pumping = false;

    // ---------------------------------------------------------------- finding things
    function visible(el) {
      if (!el) return false;
      if (el.hidden || (el.getAttribute && el.getAttribute("hidden") != null)) return false;
      if (typeof el.getClientRects === "function") return el.getClientRects().length > 0;
      return true;
    }

    function q(root, css) {
      try { return Array.from((root || doc).querySelectorAll(css)); } catch (e) { return []; }
    }

    function textOf(el) {
      return collapse(el ? (el.innerText !== undefined && el.innerText !== null ? el.innerText : el.textContent) : "");
    }

    // every element of the first candidate that matches; via = its index, "text" for the text
    // fallback, -1 for nothing
    function all(key, root) {
      const cands = SELECTORS[key] || [];
      for (let i = 0; i < cands.length; i++) {
        let list = q(root, cands[i]);
        if (VISIBLE.has(key)) list = list.filter(visible);
        if (list.length) return {list, via: i};
      }
      const rule = TEXT_MATCH[key];
      if (rule) {
        const regions = root ? [root]
          : rule.within ? rule.within.map(k => all(k).list[0]).filter(Boolean) : [doc];
        const list = [];
        for (const region of regions) {
          for (const el of q(region, rule.tag)) {
            if (visible(el) && rule.re.test(textOf(el)) && !list.includes(el)) list.push(el);
          }
        }
        if (list.length) return {list, via: "text"};
      }
      if (key === "images_chip_on" && !root) {
        const ed = all("editor").list[0];
        if (ed && placeholder(ed) === SEL.IMAGES_PLACEHOLDER) return {list: [ed], via: "text"};
      }
      return {list: [], via: -1};
    }

    const one = (key, root) => all(key, root).list[0] || null;
    const count = key => all(key).list.length;

    // every element that any candidate of the key matches, hidden ones too, in the order of the candidates
    function raw(key, root) {
      const out = [];
      for (const css of SELECTORS[key] || []) for (const el of q(root, css)) if (!out.includes(el)) out.push(el);
      return out;
    }

    // whether el stands inside another reply than resp (resp null: inside any reply)
    function inOtherReply(el, resp) {
      return all("response").list.some(o => o !== resp && typeof o.contains === "function" && o.contains(el));
    }

    const pathNow = () => String((win.location && win.location.pathname) || "");

    // the box around the prompt box that also holds its buttons (attachments show inside it)
    function composer() {
      let n = one("editor");
      if (!n) return null;
      // Gemini can keep the previous (hidden) input area in its DOM. Never count its chips, send
      // to its input or press its remove controls. Prefer the outer input-area-v2 around the editor.
      if (typeof n.closest === "function") for (const css of SELECTORS.input_area) {
        const here = n.closest(css);
        if (here) return here;
      }
      const mark = one("tools_button") || one("send");
      for (let i = 0; n && i < 10; i++) {
        n = n.parentElement;
        if (!n || n === doc.body || n === doc.documentElement) break;
        if (mark && n.contains(mark)) return n;
      }
      return null;
    }

    // In Gemini's compact layout the empty editor can hide the model, shape and file previews.
    // Expand only that editor, through its normal focus/click events. Never focus the window.
    function expandComposer(s) {
      const root = composer();
      if (!root || !q(root, ".text-input-field.compact-mode, .input-companion-wrapper-hidden").length) return false;
      if (s.sub.focusedAt !== undefined) return now() - s.sub.focusedAt < 650;
      const ed = one("editor");
      if (!ed || !root.contains(ed)) return false;
      s.sub.focusedAt = now();
      if (s.timing) s.timing.compact_focus = (s.timing.compact_focus || 0) + 1;
      try { ed.focus({preventScroll:true}); } catch (e) { /* a redraw can replace the editor */ }
      if (ed.isConnected !== false && doc.activeElement !== ed) click(ed);
      return true;
    }

    function hiddenPreviews() {
      // Count only evidence inside this composer, never previews left in an older hidden chat.
      const root = composer();
      if (!root) return [];
      return [...raw("attachment", root), ...q(root, 'img[src^="blob:"], img[src^="data:image/"]')]
        .filter(el => !visible(el) && (tagOf(el) === "img" || q(el,"img").length || textOf(el)));
    }

    // the attachments waiting in the prompt box: every candidate, the outermost match only, and
    // never the pictures of older messages (a kept chat shows those above)
    function chips() {
      const root = composer();
      if (!root) return [];
      let found = raw("attachment", root).filter(visible);
      for (const el of q(root, 'img[src^="blob:"], img[src^="data:image/"]')) {
        if (visible(el) && !found.includes(el)) found.push(el);
      }
      if (!found.length) found = q(root, 'button[aria-label^="Remove file" i], button[aria-label^="Remove attachment" i]').filter(visible);
      return found.filter(el => !found.some(o => o !== el && typeof o.contains === "function" && o.contains(el)));
    }

    function wrongPreview(list, files) {
      if (!files?.length || list.length !== files.length) return false;
      // Some layouts show only a thumbnail. When a complete local filename
      // is present, it must belong to the handoff; never report it in a log.
      const remain = files.map(f=>collapse(f.name).toLowerCase());
      for (const chip of list) {
        const label = collapse(attrOf(chip,"data-file-name") || textOf(chip)).toLowerCase();
        if (label.includes("...") || label.includes("\u2026") || !/^[^\\/:*?"<>|]{1,250}\.(?:png|jpe?g|webp|gif|avif)$/i.test(label)) continue;
        const pos = remain.indexOf(label);
        if (pos < 0) return true;
        remain.splice(pos,1);
      }
      return false;
    }

    // presses the remove button of each of these attachments (best effort)
    function dropChips(list) {
      const root = composer();
      const pressed = [];
      for (const chip of list) {
        if (tagOf(chip) === "button" && /^remove (file|attachment)/i.test(attrOf(chip, "aria-label") || "")) {
          pressed.push(chip); click(chip); continue;
        }
        for (let n = chip, i = 0; n && i < 4; n = n.parentElement, i++) {
          if (n === root) break;
          if (!root || !root.contains(n)) break;
          const btn = q(n, "button").find(b => !pressed.includes(b) && /remove|delete|cancel|close|dismiss/i.test(
            [attrOf(b, "aria-label"), attrOf(b, "data-test-id"), attrOf(b, "mattooltip"), attrOf(b, "class")].join(" ")));
          if (btn) { pressed.push(btn); click(btn); break; }
        }
      }
      return pressed.length;
    }

    // This wrapper is mounted before Gemini has painted its first thumbnail. In
    // a background tab it can stay empty even though the input change was accepted.
    function pendingShell() {
      const root = composer();
      if (!root) return null;
      return q(root, ".text-input-field.with-file-preview .attachment-preview-wrapper")[0] || null;
    }

    // A hidden, reused page can retain an empty attachment wrapper from the
    // previous turn. Do not start another upload while that state persists.
    // The bridge may transfer a job only up to the first handoff of files.
    function blockedBeforeUpload(s) {
      return !!(doc.hidden && !s.fileObjs && !s.stages.files && !s.stages.typed &&
        !s.timing.send_attempted && s.writtenText === undefined && s.job.files?.length &&
        pendingShell() && !chips().length && !uploadBusy() && count("response"));
    }

    function waitVisible(s, preflight) {
      if (s.waitVisibleAt === undefined || s.waitBeforeFiles !== preflight) {
        s.waitVisibleAt = now();
        s.waitBeforeFiles = preflight;
        stage("waiting_visible", preflight ? "before_upload" : "pending_upload");
        post({ev:"need_visible", preflight});
      }
      s.timing.visibility_wait_ms = Math.round(now() - s.waitVisibleAt);
      return s.timing.visibility_wait_ms < (preflight ? 20000 : 30000);
    }

    function yieldHidden(s) {
      Object.assign(s.timing, {hidden_tab:true, reused_chat:true, upload_stale_shell:true, visibility_preflight:true,
        upload_want:s.job.files.length, upload_peak:0, upload_methods:[], upload_preflight:true,
        visibility_wait_ms:Math.round(now()-s.waitVisibleAt)});
      return fail("timeout", "no free tab for attachments: hidden worker is waiting for the previous previews to clear");
    }

    function uploadBusy() {
      const root = composer();
      return !!root && raw("upload_busy", root).some(visible);
    }

    function uploadInput(files, method) {
      const root = composer();
      if (!root) return null;
      const accepts = el => {
        if (!enabled(el) || el.isConnected === false || el.closest("fieldset[disabled]")) return false;
        if (files.length > 1 && !el.multiple && el.getAttribute("multiple") === null) return false;
        const types = String(el.getAttribute("accept") || "").toLowerCase().split(",").map(s => s.trim()).filter(Boolean);
        return !types.length || files.every(f => types.some(t => t === "*/*" || t === f.type.toLowerCase()
          || (t.endsWith("/*") && f.type.toLowerCase().startsWith(t.slice(0, -1)))
          || (t.startsWith(".") && f.name.toLowerCase().endsWith(t))));
      };
      const local = raw("file_input", root).filter(accepts);
      if (method === "input_alt") {
        // Some layouts have both an Images uploader and a general uploader. Only try the latter
        // when the first produced no observable upload and it too belongs to the active composer.
        return local.slice(1).find(el => el.closest("images-files-uploader, uploader")) || null;
      }
      if (local.length) return local[0];
      // A separate uploader can live beside the input area. Only an unambiguous Gemini uploader
      // outside every other editor is usable there, never an unrelated file input or a hidden chat.
      const detached = raw("file_input").filter(el => accepts(el) && el.closest("images-files-uploader, uploader")
        && !el.closest(SELECTORS.input_area.join(","))
        && !el.parentElement.closest('[hidden], [aria-hidden="true"], model-response, user-query'));
      return detached.length === 1 ? detached[0] : null;
    }

    // Read only active notices, never earlier messages or the prompt itself. A limit can be a toast
    // during upload or after a click, with no model-response at all. Never put its text in timing.
    function notices() {
      return q(doc, SELECTORS.notice.join(",")).filter(el => visible(el) && !el.closest('model-response, response-container, user-query, rich-textarea, [role="textbox"]')
        && !q(el, 'rich-textarea, model-response, [role="textbox"]').length).map(textOf);
    }

    function noteLimit(s, text) {
      s.timing.rate_limited = true;
      s.redoOff = true;
      const seconds = SEL.retryAfterSeconds(text);
      if (seconds) s.timing.retry_after_s = Math.max(seconds, s.timing.retry_after_s || 0);
    }

    function noticeStops(s, checkFiles = false) {
      const list = notices();
      const limit = list.find(t => SEL.classifyReply(t) === "limit");
      const pause = pausedFetch();
      if (limit || pause) {
        noteLimit(s, limit || "");
        if (pause) s.timing.retry_after_s = Math.max(pause, s.timing.retry_after_s || 0);
        fail("rate_limited", "Gemini asked to pause requests");
        return true;
      }
      if (!checkFiles || !list.length) return false;
      const permanent = list.some(t => /\b(?:file (?:too large|not supported)|unsupported file|invalid file type|file (?:size|type) (?:is )?not supported)\b/i.test(t));
      if (!permanent && !list.some(t => /(?:upload (?:has )?failed|failed to upload|could(?:n['\u2019]t| not) upload)/i.test(t))) return false;
      if (s.upAt !== undefined) s.timing.upload_ms = Math.round(now() - s.upAt);
      dropChips(chips());
      fail(permanent ? "file_unreadable" : "upload_failed",
        permanent ? "Gemini refused the file size or type" : "Gemini reported an upload failure");
      return true;
    }

    // the page's own control for a new chat (no page load)
    const newChatLink = () => one("new_chat");

    // what this page remembers about its chat ends with the chat
    function chatReset() {
      win.__gemwebTempOn = false;
      win.__gemwebTempPath = "";
      win.__gemwebChatAt = 0;
      win.__gemwebModeMiss = 0;
    }

    // "this page's driver switched this very chat to temporary": true only while the page still
    // shows the chat it was said about (a chat the owner opened from the side bar is another one)
    function tempKnown() {
      if (!win.__gemwebTempOn) return false;
      // set by an older build of this file, which kept no path: taken as it was, the path is noted at the next result
      return win.__gemwebTempPath === undefined || win.__gemwebTempPath === pathNow();
    }

    function placeholder(ed) {
      for (const name of ["data-placeholder", "aria-placeholder", "placeholder"]) {
        const v = ed.getAttribute && ed.getAttribute(name);
        if (v) return collapse(v);
      }
      return "";
    }

    function enabled(btn) {
      return !btn.disabled && btn.getAttribute("aria-disabled") !== "true";
    }

    // the overlay entry whose trimmed text is exactly the aspect ("16:9")
    function aspectItem(aspect) {
      for (const css of SELECTORS.aspect_item) {
        const hit = q(doc, css).find(el => visible(el) && textOf(el) === aspect);
        if (hit) return hit;
      }
      const overlay = one("overlay");
      if (!overlay) return null;
      const hits = q(overlay, "*").filter(el => visible(el) && textOf(el) === aspect);
      return hits.length ? hits[hits.length - 1] : null;  // the innermost one
    }

    // ---------------------------------------------------------------- acting like a person
    function fire(el, Ctor, type, init) {
      const C = win[Ctor] || win.Event;
      if (!C) return false;
      try {
        return el.dispatchEvent(new C(type, Object.assign({bubbles: true, cancelable: true, composed: true}, init || {})));
      } catch (e) { return false; }
    }

    function click(el) {
      fire(el, "PointerEvent", "pointerdown");
      fire(el, "MouseEvent", "mousedown");
      fire(el, "PointerEvent", "pointerup");
      fire(el, "MouseEvent", "mouseup");
      if (typeof el.click === "function") el.click(); else fire(el, "MouseEvent", "click");
    }

    function key(el, name, code) {
      const init = {key: name, code: name, keyCode: code, which: code};
      fire(el, "KeyboardEvent", "keydown", init);
      if (name === "Enter") fire(el, "KeyboardEvent", "keypress", init);
      fire(el, "KeyboardEvent", "keyup", init);
    }

    function escape() {
      key(doc.activeElement || doc.body, "Escape", 27);
    }

    function focusAll(ed) {
      try { ed.focus(); } catch (e) { /* not focusable */ }
      try {
        const sel = win.getSelection && win.getSelection();
        if (sel && doc.createRange) {
          const range = doc.createRange();
          range.selectNodeContents(ed);
          sel.removeAllRanges();
          sel.addRange(range);
        }
      } catch (e) { /* no selection API */ }
    }

    function exec(cmd, value) {
      try { return doc.execCommand(cmd, false, value); } catch (e) { return false; }
    }

    // the editor's text with its paragraphs kept apart, whitespace-collapsed
    function editorText(ed) {
      let out = "";
      const walk = node => {
        for (const child of Array.from(node.childNodes || [])) {
          if (child.nodeType === 3) out += child.nodeValue;
          else if (child.nodeType === 1) {
            const tag = String(child.tagName || "").toUpperCase();
            if (tag === "BR") { out += "\n"; continue; }
            const block = tag === "P" || tag === "DIV" || tag === "LI" || tag === "PRE";
            if (block) out += "\n";
            walk(child);
            if (block) out += "\n";
          }
        }
      };
      walk(ed);
      return collapse(out);
    }

    function transfer(files, text) {
      const dt = new win.DataTransfer();
      for (const f of files || []) dt.items.add(f);
      if (text !== undefined) dt.setData("text/plain", text);
      return dt;
    }

    // ---------------------------------------------------------------- reading the reply
    // tests only: the mock page serves its pictures itself (the real page driver is made without this hook)
    function hostHook(url) {
      if (!env.allowHost) return false;
      try { return !!env.allowHost(new win.URL(url)); } catch (e) { return false; }
    }

    // The pictures of a reply. Every one must be on a picture host (or be the page's own blob: or
    // data: copy), whichever selector found it: gemweb later asks for that link with the saved
    // sign-in. `real` is the link itself and stays in the page; `url` is what the result carries
    // (a data: link becomes page-image:<n>). `refused` collects the hosts of pictures left out.
    function imagesOf(resp, refused) {
      const found = all("response_image", resp);
      const generic = typeof found.via === "number" && found.via >= SEL.GENERIC_IMAGE_FROM;
      const out = [];
      for (const img of found.list) {
        let url = SEL.bestSrc(img.currentSrc || img.src || img.getAttribute("src") || "", img.getAttribute("srcset"));
        if (url && !/^[a-z][a-z0-9+.-]*:/i.test(url)) {
          try { url = new win.URL(url, doc.baseURI).href; } catch (e) { /* kept as shown */ }
        }
        if (!url) continue;  // not loaded yet
        const width = img.naturalWidth || 0;
        if (!SEL.isGeneratedImage(url) && !hostHook(url)) {
          if (!generic && refused) refused.push(SEL.hostOf(url) || "(no host)");
          continue;
        }
        if (generic && width < SEL.MIN_IMAGE_WIDTH) continue;
        if (out.some(o => o.real === url)) continue;
        out.push({node:img, url: /^data:/i.test(url) ? SEL.PAGE_IMAGE + out.length : url, real: url, width,
          height: img.naturalHeight || 0, alt: clip(img.getAttribute("alt") || "", 200),
          complete: !!(img.complete && width > 0)});
      }
      return out;
    }

    function replyText(resp) {
      const parts = all("response_text", resp).list;
      const raw = parts.length ? parts.map(p => p.innerText || p.textContent || "").join("\n")
        : (resp.innerText || resp.textContent || "");
      return clip(String(raw).trim(), LIMITS.TEXT_MAX);
    }

    function newest(base) {
      const list = all("response").list;
      return list.length > base ? list[list.length - 1] : null;
    }

    // ---------------------------------------------------------------- the step machine
    function stage(name, detail) {
      if (!cur || cur.kind !== "job" || cur.stages[name]) return;
      cur.stages[name] = true;
      const msg = {ev: "progress", stage: name};
      if (detail !== undefined) msg.detail = clip(String(detail), 80);
      post(msg);
    }

    function note(name) {
      if (cur && !cur.notes.includes(name)) cur.notes.push(name);
    }

    function end() {
      if (cur) {
        cur.done = true;
        if (cur.perfObs) { try { cur.perfObs.disconnect(); } catch (e) { /* gone */ } cur.perfObs = null; }
      }
      cur = null;
      if (observer) { try { observer.disconnect(); } catch (e) { /* gone */ } observer = null; }
    }

    // always returns false, so a step can write: return fail(...)
    // A failed job says what it measured too (timing): the step it stopped in, the time since the
    // send and the Redo presses it made, each of which was one more request to Google.
    function fail(code, message) {
      if (cur && !cur.done) {
        const s = cur;
        const msg = {ev: "error", code, message: clip(String(message || code), 200)};
        if (s.kind === "job" && s.timing) {
          const fn = s.steps[s.step];
          if (fn && fn.name) {
            const st = s.timing.steps || (s.timing.steps = {});
            st[fn.name] = (st[fn.name] || 0) + Math.max(0, Math.round(now() - (s.stepAt || now())));
            s.timing.failed_step = fn.name;
          }
          if (s.sentAt) s.timing.done_ms = Math.max(0, Math.round(now() - s.sentAt));
          s.timing.redos = s.redos | 0;
          // also in the text: a bridge from before this build passes on the text only
          if (s.timing.redos && code !== "cancelled") {
            msg.message = clip(msg.message, 170) + " (after " + s.timing.redos + " Redo presses)";
          }
          msg.timing = s.timing;
        }
        end();
        post(msg);
      }
      return false;
    }

    function pump() {
      if (!cur || cur.done || pumping) return;
      pumping = true;
      try {
        for (let guard = 0; guard < 24 && cur && !cur.done; guard++) {
          const fn = cur.steps[cur.step];
          if (!fn) break;
          if (!fn(cur)) break;
          if (!cur) break;
          if (cur.timing && fn.name) {  // how long each step took (a step that runs twice adds up)
            const st = cur.timing.steps || (cur.timing.steps = {});
            st[fn.name] = (st[fn.name] || 0) + Math.round(now() - (cur.stepAt || now()));
          }
          cur.step++;
          cur.sub = {};
          cur.stepAt = now();
        }
      } catch (e) {
        fail("internal", "page driver: " + ((e && e.message) || e));
      } finally {
        pumping = false;
      }
    }

    function watch() {
      if (observer || !win.MutationObserver || !doc.body) return;
      try {
        observer = new win.MutationObserver(() => pump());
        observer.observe(doc.body, {childList: true, subtree: true, attributes: true, characterData: true});
      } catch (e) { observer = null; }
    }

    // Only this job's own staged text may be edited. If a person took the
    // composer meanwhile, leave the draft and its attachments alone.
    function otherDraft(s, ed) {
      if (!ed) return false;
      const t = editorText(ed);
      if (!t || t === s.writtenText) return false;
      if (s.writtenText !== undefined && t === collapse(s.prompt)) return false;
      s.timing.foreign_draft = true;
      fail("upload_failed", "another draft is in the prompt box; nothing sent or cleared");
      return true;
    }

    // 1. the prompt box is there and the page is signed in
    function stepEditor(s) {
      const ed = one("editor");
      if (one("signin_link")) {
        if (s.sub.sign === undefined) s.sub.sign = now();
        // a page that is still loading shows the link for a moment: only one that keeps it is signed out
        if (now() - s.sub.sign >= 8000) return fail("signed_out", "the Gemini page shows a sign-in link");
        return false;
      }
      s.sub.sign = undefined;
      if (noticeStops(s)) return false;
      if (ed) {
        // a chat that is still drawing: that reply belongs to no job any more (a tab has one job at a
        // time, and a job that ends while its reply is drawn was given up), so it is stopped, never
        // waited for and never typed under. A chat that will not stop is given up: nothing was typed.
        const busy = one("stop");
        const prior = win.__gemwebUnconfirmed;
        if (prior && prior.path === pathNow() && now() - prior.at < 180000
            && (busy || count("response") <= prior.base)) {
          // Never type over or stop a late response. Hand the unsent work to another worker.
          s.timing.prior_unconfirmed = true;
          return fail("upload_failed", "an earlier send on this page is still unconfirmed; this job was not sent");
        }
        if (otherDraft(s, ed)) return false;
        if (s.job.files?.length && s.job.new_chat && busy) {
          s.timing.prior_unconfirmed = true;
          return fail("upload_failed", "the earlier turn is still drawing; its worker was left alone");
        }
        delete win.__gemwebUnconfirmed;
        if (busy) {
          if (!s.sub.busyAt) s.sub.busyAt = now() || 1;
          if (!s.sub.stopAt || now() - s.sub.stopAt >= 3000) { click(busy); s.sub.stopAt = now() || 1; }
          if (now() - s.sub.busyAt < 9000) return false;
          return fail("chat_gone", "the chat is still answering an earlier message");
        }
        // a menu an earlier job left open, also a Redo menu (that one sits inside its reply)
        if (!s.sub.esc && (overlayOpen() || redoMenuOpen(null))) { s.sub.esc = now() || 1; s.sub.how = closeMenus(null); return false; }
        if (s.sub.esc && !s.sub.shut && redoMenuOpen(null)) {
          // the Redo menu is still open: half a second for the page, then the other way of closing it, once
          if (now() - s.sub.esc < 500) return false;
          s.sub.shut = true;
          closeMenusAgain(null, s.sub.how);
          return false;
        }
        // a new chat (asked for, or the kept one has grown long or is of the wrong kind) starts the way
        // a person starts one: the page's New chat control, never a page load
        const replies = count("response");
        if (!replies) win.__gemwebChatAt = 0;
        else if (!win.__gemwebChatAt) win.__gemwebChatAt = now() || 1;
        if (!s.sub.fresh && replies > 0) {
          const wanted = s.job.new_chat
            || replies >= REUSE_MAX_REPLIES
            || raw("chat_pics").length >= REUSE_MAX_PICS
            || now() - win.__gemwebChatAt > REUSE_MAX_AGE_MS
            // --keep-chat in a chat that is temporary: that chat can never be saved
            || (s.job.temporary === "off" && !!one("temp_on"));
          const link = wanted ? newChatLink() : null;
          const stalled = s.job.new_chat && s.job.files?.length && doc.hidden && pendingShell();
          if (stalled && (!link || !enabled(link))) {
            s.timing.composer_reset = true;
            return fail("upload_failed", "the hidden attachment area cannot be reset safely");
          }
          if (link) {
            if (s.job.files?.length) {
              if (one("stop") || uploadBusy() || hiddenPreviews().length || chips().length) {
                return fail("upload_failed", "the prior composer is not idle; nothing changed");
              }
              s.timing.composer_reset = true;
            }
            click(link); chatReset(); s.sub.fresh = now() || 1; return false;
          }
        }
        if (s.sub.fresh) {
          // after the New chat control: the old replies must be gone (at most 8 s), then half a second to settle
          if (count("response") > 0 || (s.timing.composer_reset && (q(doc, "user-query").length
              || pendingShell() || hiddenPreviews().length || chips().length || uploadBusy()))) {
            if (now() - s.sub.fresh < 8000) return false;
            return fail("upload_failed", "the in-page chat reset did not clear the previous turn; nothing uploaded or sent");
          }
          if (!s.sub.gone) s.sub.gone = now() || 1;
          if (now() - s.sub.gone < 500) return false;
        }
        stage("ready");
        return true;
      }
      if (now() - s.stepAt > LIMITS.NAV_TIMEOUT_MS) return fail("selector_missing", "editor: the prompt box did not appear");
      return false;
    }

    // 2. temporary chat. A new chat gets the switch. A chat that goes on is looked at too: one that is
    // not temporary gets one new chat by the page's New chat control (no page load, once per page)
    // and the switch there.
    function stepTemporary(s) {
      const mode = s.job.temporary;
      const replies = count("response");
      if (mode !== "prefer" && mode !== "require") {
        // --keep-chat: an empty chat that is still temporary is switched back, so that the chat is saved
        if (mode !== "off" || !one("temp_on")) return true;
        if (replies > 0) { note("temp_chat_stays"); return true; }
        if (!s.sub.clicked) {
          const off = one("temp_off");
          if (off) { click(off); s.sub.clicked = now() || 1; return false; }
          if (now() - s.stepAt < FIND_WAIT) return false;
        } else if (now() - s.sub.clicked < CONFIRM_WAIT) {
          return false;
        }
        note("temp_chat_stays");
        return true;
      }
      // "require" never sends into a chat that is saved. In a chat that goes on nothing was sent yet,
      // so gemweb sends that job once more in a new chat (chat_gone)
      const giveUp = (why, kept) => {
        if (mode === "require") return fail(kept ? "chat_gone" : "selector_missing", why);
        note(kept ? "chat_is_saved" : "temp_chat_not_found");
        return true;
      };
      if (!s.job.new_chat && !s.sub.hop && replies > 0) {
        // a chat that goes on stays what it is: the mark is showing, or this page's driver switched this very chat on
        if (one("temp_on") || tempKnown()) { s.temporary = true; return true; }
        const link = win.__gemwebTempHop ? null : newChatLink();
        if (!link) return giveUp("the kept chat is not a temporary chat", true);
        win.__gemwebTempHop = true;  // once per page: never a new chat at every prompt
        click(link); chatReset(); s.sub.hop = now() || 1;
        return false;
      }
      if (s.sub.hop) {
        // after the New chat control: the old replies must be gone before the switch is looked at
        if (count("response") > 0) {
          if (now() - s.sub.hop < 8000) return false;
          return giveUp("the New chat control did not open a new chat", true);
        }
        if (now() - s.sub.hop < 1000) return false;
      }
      if (one("temp_on")) {
        // the page redraws the chat window when the switch goes on: only a switch pressed just now needs the settle
        if (!s.sub.onAt) s.sub.onAt = now() || 1;
        if (s.sub.clicked && now() - s.sub.onAt < 1500) return false;
        s.temporary = true; win.__gemwebTempOn = true; win.__gemwebTempPath = pathNow(); stage("temporary"); return true;
      }
      s.sub.onAt = 0;
      if (!s.sub.clicked) {
        const toggle = one("temp_toggle");
        if (toggle) { click(toggle); s.sub.clicked = now() || 1; return false; }
        if (!s.sub.lookAt) s.sub.lookAt = now() || 1;
        if (now() - s.sub.lookAt < FIND_WAIT) return false;
        return giveUp("temp_toggle: the temporary chat switch was not found");
      }
      if (now() - s.sub.clicked < CONFIRM_WAIT) return false;
      return giveUp("temp_on: the temporary chat switch did not show as on");
    }

    // 2b. the mode picker: the configured mode (MODE_PICK, "4 Hydrogen" = Everyday help, no long thinking).
    // A picker that already shows the pick costs nothing: no click, no wait. A pick that did not take
    // is remembered by the page (MODE_MISS_MS, until a new chat), so it is not paid for at every job.
    const {MODE_PICK, MODE_IS_PICKED} = SEL;
    // Newer Gemini builds put this menu and its click shield INSIDE the composer,
    // leaving the old cdk-overlay-container empty. Only touch this composer's menu.
    function inlineModeMenu() {
      const root = composer();
      if (!root) return null;
      return q(root, '[data-test-id="gem-mode-menu"], [data-test-id="bard-mode-desktop-gem-menu"] [role="menu"]').find(visible) || null;
    }
    function stepMode(s) {
      const menu = inlineModeMenu();
      if (menu) {
        if (s.sub.closeAt === undefined) {
          s.sub.closeAt = now();
          s.timing.inline_mode = true;
          key(menu, "Escape", 27);
          return false;
        }
        if (now() - s.sub.closeAt < 500) return false;
        if (!s.sub.toggled) {
          const btn = one("mode_button", composer());
          if (btn && enabled(btn)) click(btn);
          s.sub.toggled = true;
          return false;
        }
        if (now() - s.sub.closeAt < CONFIRM_WAIT) return false;
        return fail("upload_failed", "the inline mode menu is still covering the prompt box");
      }
      if (s.sub.closeAt !== undefined) {
        win.__gemwebModeMiss = now() || 1;
        return true;
      }
      if (s.job.mode === "keep") return true;  // the picker is never touched: the page's own mode stays
      const closeMenu = () => { if (s.sub.opened && overlayOpen()) escape(); };
      // the pick did not take: the menu is closed, the page's own mode stays, the job goes on
      const giveUp = () => { closeMenu(); win.__gemwebModeMiss = now() || 1; note("mode_not_set"); return true; };
      if (!s.sub.opened && !one("mode_button") && expandComposer(s)) return false;
      const btn = one("mode_button");
      if (!btn) {
        if (s.sub.opened) return now() - s.sub.opened < FIND_WAIT ? false : giveUp();
        // a chat that goes on and shows replies is a settled page: no picker there means none to wait for
        const settled = !s.job.new_chat && count("response") > 0;
        return settled || now() - s.stepAt >= 1500;
      }
      const label = collapse(attrOf(btn, "aria-label") || "") + " " + textOf(btn);
      // The simplified layout uses an inline picker. The current Auto selection is
      // acceptable here. Do not open a second menu over the reference controls.
      const area = composer();
      if (area && q(area, "simplified-input-menu").length && /\bauto\b/i.test(label)) {
        s.timing.mode_kept = true;
        return true;
      }
      if (MODE_IS_PICKED.test(label)) {
        // just picked: the menu closes itself. It gets a moment, so that no Escape lands on a page
        // without a menu (that can undo the tool pick of a chat that goes on)
        if (s.sub.picked && overlayOpen() && now() - s.sub.picked < 1000) return false;
        closeMenu();
        return true;
      }
      if (!s.sub.opened) {
        // it did not take a moment ago in this chat: the menu is not opened again, the note is said again
        if (win.__gemwebModeMiss && now() - win.__gemwebModeMiss < MODE_MISS_MS) { note("mode_not_set"); return true; }
        if (!enabled(btn)) return now() - s.stepAt < FIND_WAIT ? false : giveUp();
        click(btn); s.sub.opened = now() || 1; return false;
      }
      if (!s.sub.picked) {
        const overlay = one("overlay");
        const shown = overlay ? raw("mode_item", overlay).filter(visible) : [];
        const rows = shown.filter(el => MODE_PICK.test(textOf(el)));
        const row = rows.find(enabled);
        if (row) { click(row); s.sub.picked = now() || 1; return false; }
        if (!rows.length) {
          // an empty menu is waited for; an open one that shows its rows for half a second without the pick has none
          if (!shown.length || !overlayOpen()) s.sub.rowsAt = 0; else if (!s.sub.rowsAt) s.sub.rowsAt = now() || 1;
          const settled = s.sub.rowsAt && now() - s.sub.rowsAt >= 500;
          if (!settled && now() - s.sub.opened < FIND_WAIT) return false;
        }
        return giveUp();  // the entry is not offered or is switched off
      }
      if (now() - s.sub.picked < 2000) return false;
      return giveUp();  // picked, the label did not say so
    }

    // 3. the Images tool
    function stepTool(s) {
      const closeMenu = () => { if (s.sub.menu && overlayOpen()) escape(); };
      if (s.job.tool !== "images") {
        // plain chat (--chat) in a chat that goes on: the Images tool an earlier job picked is switched off
        const on = one("images_off");
        if (!on) return true;
        if (!s.sub.offAt) { click(on); s.sub.offAt = now() || 1; return false; }
        if (now() - s.sub.offAt < CONFIRM_WAIT) return false;
        note("images_tool_stays");
        return true;
      }
      if (one("images_chip_on")) {
        s.toolOn = true;  // this page shows the pick in a way this code reads: a pick that is gone later was lost
        // a chat that still shows the tool as picked: nothing was pressed here, nothing to wait for
        if (!s.sub.clicked && !s.sub.menu) { stage("tool"); return true; }
        // picked just now: the menu closes itself; the controls of the tool need a moment to show.
        // Over as soon as its aspect button is there and the menu is gone, at most a second.
        if (!s.sub.onAt) s.sub.onAt = now() || 1;
        if (now() - s.sub.onAt < 1000 && !(aspectButton() && !overlayOpen())) return false;
        stage("tool");
        return true;
      }
      if (s.sub.clicked) {
        if (now() - s.sub.clicked < CONFIRM_WAIT) return false;
        closeMenu();  // pressed, but the page gave no sign that this code knows: carry on, and say so
        note("images_tool_unconfirmed");
        stage("tool");
        return true;
      }
      const chip = one("images_chip");
      if (chip) {
        // a menu row is a checkbox: one that is ticked is on already (its chip was not seen), and a
        // press would switch the tool off
        const row = (typeof chip.closest === "function" && chip.closest('[role="menuitemcheckbox"]')) || chip;
        const ticked = [chip, row].some(el => attrOf(el, "aria-checked") === "true" || attrOf(el, "aria-pressed") === "true")
          || q(chip, '[aria-checked="true"]').length > 0;
        if (ticked) { closeMenu(); stage("tool"); return true; }
        click(chip);
        s.sub.clicked = now() || 1;
        return false;
      }
      if (!s.sub.menu) {
        const tools = one("tools_button");
        if (tools) { click(tools); s.sub.menu = now() || 1; return false; }
        if (now() - s.stepAt < FIND_WAIT) return false;
      } else if (now() - s.sub.menu < FIND_WAIT) {
        return false;
      }
      closeMenu();
      note("images_tool_not_found");
      return true;
    }

    function overlayOpen() {
      const overlay = one("overlay");
      if (!(overlay && overlay.children && overlay.children.length)) return false;
      // only a menu that is really showing counts: an Escape with no menu open can undo the tool pick
      return q(overlay, '[role="menu"], [role="listbox"], mat-option').some(visible);
    }

    // The Redo menu is not in the overlay layer: it opens inside the reply, beside its button
    // (measured 2026-12-11). resp: only a menu of that reply or outside every reply; null: any.
    function redoMenus(resp) {
      const list = all("redo_menu").list;
      return resp ? list.filter(m => !inOtherReply(m, resp)) : list;
    }
    const redoMenuOpen = resp => redoMenus(resp).length > 0;

    // Closes a menu that is really showing, never anything on a page without one (an Escape with no
    // menu open can undo the tool pick). A menu of the overlay layer gets Escape. The Redo menu is
    // shut by one more press of its own Redo button, which touches nothing else on the page; Escape
    // only when that button is not found. Returns how: "escape", "redo_button" or "".
    function closeMenus(resp) {
      if (overlayOpen()) { escape(); return "escape"; }
      if (!redoMenuOpen(resp)) return "";
      if (shutRedoMenu(resp)) return "redo_button";
      escape();
      return "escape";
    }

    // a Redo menu that is still open half a second after closeMenus: the other way, once
    function closeMenusAgain(resp, how) {
      if (!redoMenuOpen(resp)) return "";
      if (how !== "redo_button" && shutRedoMenu(resp)) return "redo_button";
      escape();
      return "escape";
    }

    // one press of the Redo button whose menu is open (it shuts the menu). True when pressed.
    function shutRedoMenu(resp) {
      const menu = redoMenus(resp)[0];
      const holder = menu ? raw("redo_holder").find(hd => typeof hd.contains === "function" && hd.contains(menu)) : null;
      const btn = holder ? raw("redo_button", holder).find(b => visible(b) && !(typeof menu.contains === "function" && menu.contains(b))) : null;
      if (!btn) return false;
      click(btn);
      return true;
    }

    // the Redo control of a reply: inside it, else the first one after it on the page that belongs
    // to no other reply (never one of an older reply)
    function redoButton(resp) {
      const inside = raw("redo_button", resp).find(visible);
      if (inside) return inside;
      const after = el => typeof resp.compareDocumentPosition === "function" && (resp.compareDocumentPosition(el) & 4) !== 0;
      return raw("redo_button").find(el => visible(el) && after(el) && !inOtherReply(el, resp)) || null;
    }

    // whether a row of buttons or a Redo control (shown or hidden) stands for this reply: inside it,
    // or after it on the page outside every other reply (the places redoButton looks at)
    function replyHasActions(resp) {
      const mine = el => (typeof resp.contains === "function" && resp.contains(el))
        || (typeof resp.compareDocumentPosition === "function" && (resp.compareDocumentPosition(el) & 4) !== 0 && !inOtherReply(el, resp));
      return ["reply_actions", "redo_holder", "redo_button"].some(k => raw(k).some(mine));
    }

    // the "Try again" row of the Redo menu: beside the pressed button, in the reply, in the overlay
    // layer, and last anywhere on the page that is not another reply and not before this one
    function tryAgainItem(resp, btn) {
      const pickIn = root => (root ? all("redo_item", root).list.pop() : null) || null;
      const holders = raw("redo_holder");
      const holder = (btn && holders.find(hd => typeof hd.contains === "function" && hd.contains(btn)))
        || raw("redo_holder", resp)[0] || null;
      const here = pickIn(holder) || pickIn(resp) || pickIn(one("overlay"));
      if (here) return here;
      const follows = el => typeof resp.compareDocumentPosition !== "function" || (resp.compareDocumentPosition(el) & 4) !== 0;
      return all("redo_item").list.filter(el => follows(el) && !inOtherReply(el, resp)).pop() || null;
    }

    // what this page has seen of the Redo control so far, per kind of reply ("error", "text"):
    // how often it was found, how often not, and how long after the reply it showed
    function redoSeen(kind) {
      const store = win.__gemwebRedoSeen || (win.__gemwebRedoSeen = {});
      return store[kind] || (store[kind] = {hit: 0, miss: 0, ms: 0});
    }

    // why no Redo is started now: the page's budget of presses is used up, or the time left for
    // this message cannot cover one more reply (a press would only be cut off by the timeout)
    function redoBarred(s) {
      const log = (win.__gemwebRedoLog || []).filter(t => now() - t < REDO_BUDGET_MS);
      win.__gemwebRedoLog = log;
      if (log.length >= REDO_BUDGET) return "redo_budget";
      const took = Math.max(0, (s.sigAt || now()) - Math.max(s.redoClickAt || 0, s.sentAt || 0));
      const left = s.timeoutMs - (now() - s.sentAt);
      return left < Math.max(took, REDO_NEED_MS * s.expect) ? "redo_no_time" : "";
    }

    // one press of Redo > Try again (or of a Redo button that redid the reply by itself)
    function redoPressed(s) {
      s.redos = (s.redos | 0) + 1;
      (win.__gemwebRedoLog || (win.__gemwebRedoLog = [])).push(now());
    }

    // a shape named in a label ("16:9"), and a text that is nothing but a shape (one icon word may lead)
    const SHAPE = /(^|[^0-9:])(1:1|9:16|3:4|4:3|16:9)(?![0-9:])/;
    const SHAPE_ONLY = /^(\S+ )?(1:1|9:16|3:4|4:3|16:9)$/;
    const labelOf = el => collapse((attrOf(el, "aria-label") || "") + " " + textOf(el));

    // the aspect ratio button: by the table, else the button of the input area whose label names the
    // aspect ratio or is just a shape (the page may show the picked value on it). Never the Format button.
    function aspectButton() {
      const hit = one("aspect_button");
      if (hit) return hit;
      const area = composer();
      if (!area) return null;
      return q(area, "button").find(el => visible(el) && !/format/i.test(labelOf(el))
        && (/aspect/i.test(labelOf(el)) || SHAPE_ONLY.test(textOf(el)))) || null;
    }

    // the shape the button shows as picked; null when its label names none
    function aspectShown(button) {
      const m = button ? SHAPE.exec(labelOf(button)) : null;
      return m ? m[2] : null;
    }

    // what stands under a reply whose Redo control was not found (names of controls only, no reply text)
    // why: "timeout" (looked for the whole wait), "short_wait" (the shortened wait of a page that saw
    // none twice), "no_actions" (an error reply with no row of buttons at all), "bar_without_redo",
    // "menu_not_shown", "no_try_again_row"
    function redoDebug(resp, phase, why, waited) {
      const base = {phase, why: why || "", waited_ms: Math.max(0, Math.round(waited || 0))};
      try {
        const names = root => q(root, "button, [role=button], [role=menuitem]").slice(0, 30)
          .map(el => clip((attrOf(el, "aria-label") || textOf(el) || tagOf(el)) + (visible(el) ? "" : "(hidden)") + (enabled(el) ? "" : "(off)"), 40));
        const list = all("response").list;
        const tags = [];
        for (let n = resp, i = 0; n && n !== doc.body && i < 6; n = n.parentElement, i++) tags.push(tagOf(n));
        const turn = resp.parentElement && resp.parentElement.parentElement;
        return Object.assign(base, {at: list.indexOf(resp), of: list.length, in_reply: names(resp), up: tags.join("<"),
          around: turn ? names(turn).slice(0, 20) : [], actions_in_doc: raw("reply_actions").length,
          actions_in_reply: raw("reply_actions", resp).length, kids: Array.from(resp.children || []).map(tagOf).slice(0, 12),
          redo_doc: raw("redo_button").map(visible), menu_open: redoMenuOpen(resp), overlay_open: overlayOpen(),
          stop: !!one("stop")});
      } catch (e) { return Object.assign(base, {err: String((e && e.message) || e)}); }
    }

    // 4. the aspect ratio (the Format control is never touched). The shape is not in the prompt, so a
    // job never goes out without the pick.
    function stepAspect(s) {
      const aspect = s.job.aspect;
      if (s.job.tool === "images" && !s.sub.opened && !aspectButton() && expandComposer(s)) return false;
      if (!aspect) {
        // no shape asked: a shape an earlier job of this chat picked must not stay. The Images tool
        // is switched off and picked again, which puts its controls back to "no shape" (once per job).
        // s.unpin: 1 = the chip was pressed and is waited for, 2 = it went off and the tool is being
        // picked again, 3 = over.
        if (s.job.tool !== "images") return true;
        if (!s.unpin) {
          if (!aspectShown(aspectButton())) return true;
          const chip = one("images_off");
          if (!chip) { s.unpin = 3; note("aspect_kept"); return true; }  // no chip to press: the shape stays, said so
          click(chip);
          s.unpin = 1; s.unpinAt = now() || 1;
        }
        if (s.unpin === 1) {
          // the page may switch the tool off a moment after the press: the tool is picked again only
          // once its chip is gone, or the pick would find it still on and the message would go out
          // while the tool switches off
          if (one("images_chip_on")) {
            if (now() - s.unpinAt < CONFIRM_WAIT) return false;
            s.unpin = 3; note("aspect_kept");  // the chip never went off: the tool is on, with its shape
            return true;
          }
          s.unpin = 2;
          s.step = JOB_STEPS.indexOf(stepTool) - 1;
          return true;
        }
        if (s.unpin === 2) {
          s.unpin = 3;
          if (aspectShown(aspectButton())) note("aspect_kept");  // picked again and the button still names a shape
        }
        return true;
      }
      const done = () => { stage("aspect", aspect); return true; };
      // nothing was sent yet: gemweb sends the job of a chat that goes on once more, in a new chat (chat_gone)
      const lost = message => fail(s.job.new_chat ? "selector_missing" : "chat_gone", message);
      if (!s.sub.opened) {
        const button = aspectButton();
        if (button) {
          if (aspectShown(button) === aspect) return done();  // it already reads the shape: no click
          click(button); s.sub.opened = now() || 1; return false;
        }
        const waited = now() - s.stepAt;
        if (s.job.tool === "images" && !s.toolAgain && waited >= 1500 && !one("images_chip_on")) {
          // the tool pick did not hold (the page was still drawing, or a chat that goes on dropped it): once more
          s.toolAgain = true;
          s.step = JOB_STEPS.indexOf(stepTool) - 1;
          return true;
        }
        if (waited < FIND_WAIT * 2) return false;
        return lost("aspect_button: the aspect ratio button was not found");
      }
      if (!s.sub.picked) {
        const item = aspectItem(aspect);
        if (!item) {
          if (now() - s.sub.opened < FIND_WAIT) return false;
          if (overlayOpen()) escape();
          // the press may have closed a menu that was open: the button is pressed once more
          if (!s.aspectAgain) { s.aspectAgain = true; s.sub = {}; s.stepAt = now(); return false; }
          return lost("aspect_item: no menu entry reads " + aspect);
        }
        click(item);
        s.sub.picked = now() || 1;
      }
      // picked: over as soon as the button reads the shape or the menu is gone (at most a second)
      const shown = aspectShown(aspectButton());
      const open = overlayOpen();
      if (shown !== aspect && open && now() - s.sub.picked < 1000) return false;
      if (shown !== aspect && open) escape();
      if (shown && shown !== aspect) note("aspect_not_shown");  // the button names another shape than the one picked
      return done();
    }

    // 5. attachments: never through an upload button (that would open a file dialog)
    function stepFiles(s) {
      const want = s.job.files || [];
      if (otherDraft(s, one("editor"))) return false;
      if (noticeStops(s, want.length > 0)) return false;
      if (!one("editor") || (want.length && !composer())) {
        if (now() - s.stepAt < FIND_WAIT) return false;
        return fail("selector_missing", "editor: the upload area is not ready");
      }
      if (!s.fileObjs && want.length && expandComposer(s)) return false;
      if (blockedBeforeUpload(s)) {
        if (now() - s.stepAt < 600 || waitVisible(s,true)) return false;
        return yieldHidden(s);
      }
      if (s.waitBeforeFiles && s.waitVisibleAt !== undefined) {
        if (s.sub.resumeAt === undefined) s.sub.resumeAt = now();
        if (now() - s.sub.resumeAt < 650) return false;
        s.timing.visibility_resumed = true;
        s.timing.visibility_wait_ms = Math.round(now() - s.waitVisibleAt);
        s.waitBeforeFiles = false;
        s.waitVisibleAt = undefined;
        s.cleared = false;
      }
      if (!s.cleared) {
        // the prompt box can still hold the attachments of a job that was cut short (a cancelled run, a
        // failed upload): they are taken out first, or they would go out with this prompt
        const old = chips();
        if (old.length || uploadBusy()) {
          if (!s.sub.clearAt) s.sub.clearAt = now() || 1;
          if (now() - s.sub.clearAt > CLEAR_WAIT) {
            return fail("upload_failed", "the prompt box still holds " + old.length + " attachments of an earlier job");
          }
          if (!s.sub.clearTry || now() - s.sub.clearTry >= 500) { s.sub.clearTry = now() || 1; dropChips(old); }
          return false;
        }
        s.cleared = true;
      }
      if (!want.length) return true;
      // a failed upload leaves nothing behind in the prompt box, so the chat can be used again
      const bad = message => {
        if (s.upAt !== undefined) s.timing.upload_ms = Math.round(now() - s.upAt);
        if (s.sub.last === win.__gemwebUploadMethod) delete win.__gemwebUploadMethod;
        const root = composer();
        if (root) {
          s.timing.upload_slots = q(root,".attachment-preview-wrapper > *").length;
          s.timing.upload_shell = !!q(root,".text-input-field.with-file-preview").length;
          s.timing.upload_menu = !!inlineModeMenu();
          s.timing.upload_previews = hiddenPreviews().length;
          s.timing.upload_notice = notices().length;
          s.timing.upload_pending = uploadBusy();
        }
        if (s.drafted) {
          const ed = one("editor");
          if (ed && editorText(ed) === collapse(s.prompt)) { focusAll(ed); exec("delete"); }
        }
        try { dropChips(chips()); } catch (e) { /* best effort */ }
        return fail("upload_failed", message);
      };
      if (!s.fileObjs) {
        const ready = want.every((f, i) => s.buf[i] && s.buf[i].last);
        if (!ready) {
          if (now() - s.stepAt > LIMITS.UPLOAD_TIMEOUT_MS) return fail("upload_failed", "the attachments did not arrive from the bridge");
          return false;
        }
        const objs = [];
        s.fileBytes = 0;
        for (let i = 0; i < want.length; i++) {
          const bytes = SEL.chunkJoin(s.buf[i].parts);
          s.fileBytes += bytes.length;
          if (Number.isInteger(want[i].size) && bytes.length !== want[i].size) {
            return fail("internal", "attachment " + i + " arrived with " + bytes.length + " bytes, expected " + want[i].size);
          }
          objs.push(new win.File([bytes], String(want[i].name || "image" + i), {type: String(want[i].mime || "application/octet-stream")}));
        }
        // Chunks can take a while to arrive. A stale attachment that appeared during that wait
        // must be removed rather than subtracted from the expected count.
        if (chips().length || uploadBusy()) { s.cleared = false; return false; }
        s.fileObjs = objs;
        const root = composer();
        s.timing.hidden_tab = !!doc.hidden;
        s.timing.reused_chat = count("response") > 0;
        // The simplified Gemini composer can defer file previews until its editor
        // has an actual draft. Stage exactly this job's prompt first. The regular
        // prompt and send steps still verify it and all attachments before sending.
        if (root && q(root, "simplified-input-menu").length && s.prompt && !one("stop")) {
          const ed = one("editor");
          if (ed && root.contains(ed)) {
            focusAll(ed);
            exec("insertText", s.prompt);
            s.writtenText = editorText(ed);
            s.drafted = s.writtenText === collapse(s.prompt);
            s.timing.drafted = s.drafted;
          }
        }
        s.buf = {};
        const methods = UPLOAD_METHODS.slice();
        const prior = methods.indexOf(win.__gemwebUploadMethod);
        if (prior > 0) methods.unshift(methods.splice(prior, 1)[0]);
        s.sub = {methods, tried: 0, oldHidden: new Set(hiddenPreviews()), shell:pendingShell()};
        if (s.sub.shell) s.timing.shell_before_upload = true;
        s.timing.upload_methods = [];
        s.timing.upload_want = want.length;
        s.timing.upload_peak = 0;
        s.upAt = now();
        if (s.drafted) return false;  // let the editor settle and reacquire the current file input
      }
      if (s.drafted && !s.sub.last && now() - s.upAt < 350) return false;
      const have = chips().length;
      const active = uploadBusy();
      if (!s.sub.last && (active || have || hiddenPreviews().length)) {
        return bad("previous attachments appeared before the upload; nothing sent");
      }
      s.timing.upload_peak = Math.max(s.timing.upload_peak, have);
      if (have > want.length) {
        return bad("the page shows " + have + " attachments for " + want.length + " files (attached twice)");
      }
      if (active || have > 0) s.sub.started = true;
      if (!s.sub.started && s.sub.last) {
        const shell = pendingShell();
        if (shell && shell !== s.sub.shell) {
          s.sub.started = true;
          s.timing.upload_deferred = true;  // never replay an accepted change as paste or drop
        } else if (shell && doc.hidden) {
          // An unchanged old wrapper cannot confirm a new upload. Keep the one
          // handoff in doubt until real previews arrive; don't paste/drop again.
          s.sub.started = true;
          s.timing.upload_stale_shell = true;
        }
      }
      if (!s.sub.started && s.sub.last && hiddenPreviews().some(el => !s.sub.oldHidden.has(el))) {
        s.sub.started = true;  // there is a preview, but the composer has not expanded to show it
        s.timing.upload_hidden = true;
        expandComposer(s);
      }
      if (!active && have === want.length && s.sub.last) {
        // A fallback method and a very late first preview must not combine into a duplicate send.
        if (s.sub.steady === undefined) s.sub.steady = now();
        if (now() - s.sub.steady < (s.timing.upload_methods.length > 1 ? 750 : ATTACH_SETTLE)) return false;
        s.uploadMethod = s.sub.last;
        note("upload_by_" + (s.uploadMethod === "input_alt" ? "input" : s.uploadMethod));
        s.timing.upload_ms = Math.round(now() - s.upAt);
        stage("files", want.length);
        return true;
      }
      s.sub.steady = undefined;
      // Any progress, even a transient spinner or a single chip, means the page got the files.
      // Never submit them a second time in that case. Larger files get longer to start.
      const first = Math.min(ATTACH_MAX, ATTACH_WAIT + Math.floor((s.fileBytes || 0) / 1048576) * ATTACH_PER_MIB);
      if (s.sub.started) {
        if (!have && !active && doc.hidden && now() - s.sub.tried >= 2500 &&
            (s.timing.upload_deferred || s.timing.upload_stale_shell || s.timing.upload_hidden)
            && waitVisible(s,false)) return false;
        if (!doc.hidden && s.waitVisibleAt !== undefined && !s.waitBeforeFiles) {
          s.timing.visibility_resumed = true;
          s.timing.visibility_wait_ms = Math.round(now() - s.waitVisibleAt);
          if (s.sub.resumed === undefined) s.sub.resumed = now();
          if (now() - s.sub.resumed < 3000) return false;
        }
        const wait = active ? LIMITS.UPLOAD_TIMEOUT_MS + first : Math.max(ATTACH_SLOW, first);
        if (now() - s.sub.tried < wait) return false;
        if (!have && s.timing.upload_stale_shell && doc.hidden) {
          return bad("the hidden worker still shows an empty attachment area from an earlier turn; nothing sent");
        }
        if (!have && s.timing.upload_deferred && doc.hidden) {
          return bad("a hidden worker deferred its attachment previews; no second upload or send");
        }
        return bad(active ? "upload progress did not finish" : "only " + have + " of " + want.length + " attachments showed");
      }
      if (s.sub.last && now() - s.sub.tried < first) return false;
      while (s.sub.methods.length && s.timing.upload_methods.length < MAX_UPLOAD_ATTEMPTS) {
        const method = s.sub.methods.shift();
        const useInput = method === "input" || method === "input_alt";
        const input = useInput ? uploadInput(s.fileObjs, method) : null;
        if (useInput && (!input || input === s.sub.lastInput)) continue;  // unavailable methods don't cost a timeout
        try {
          const dt = transfer(s.fileObjs);
          if (useInput) {
            // A file change in the collapsed, unfocused prompt box can create invisible chips.
            const ed = one("editor");
            if (ed && doc.activeElement !== ed) try { ed.focus({preventScroll:true}); } catch (e) {}
            if (input.isConnected === false || !composer()?.contains(ed)) continue;
            s.sub.lastInput = input;
            // Clear before setting so selecting the same filename again still fires a change.
            input.value = "";
            input.files = dt.files;
            if (!input.files || input.files.length !== want.length) continue;
            fire(input, "Event", "input");
            fire(input, "Event", "change");
          } else if (method === "paste") {
            const ed = one("editor");
            if (!ed) continue;
            try { ed.focus(); } catch (e) { /* not focusable */ }
            fire(ed, "ClipboardEvent", "paste", {clipboardData: dt});
          } else {
            const target = composer();
            if (!target) continue;
            for (const type of ["dragenter", "dragover", "drop"]) fire(target, "DragEvent", type, {dataTransfer: dt});
          }
          s.timing.upload_methods.push(method);
          s.sub.last = method;
          s.sub.tried = now();
          return false;
        } catch (e) { /* this method cannot be used here */ }
      }
      return bad("the page did not take the attachments");
    }

    // 6. the prompt
    function stepPrompt(s) {
      const ed = one("editor");
      if (!ed) {
        if (now() - s.stepAt < SEND_WAIT) return false;
        return fail("selector_missing", "editor: the prompt box went away");
      }
      if (otherDraft(s, ed)) return false;
      const prompt = s.prompt;
      const want = collapse(prompt);
      const method = s.sub.method || 0;
      if (!want || ((method > 0 || s.drafted) && editorText(ed) === want)) {
        if (method === 2) note("text_by_paste");
        s.timing.type_ms = Math.round(now() - s.stepAt);
        stage("typed");
        return true;
      }
      if (s.sub.tried && now() - s.sub.tried < TYPE_WAIT) return false;
      if (method >= 3) return fail("prompt_not_set", "the prompt box did not take the text");
      s.sub.method = method + 1;
      s.sub.tried = now() || 1;
      focusAll(ed);
      if (method === 0) {
        exec("insertText", prompt);
      } else if (method === 1) {
        exec("delete");
        try { fire(ed, "ClipboardEvent", "paste", {clipboardData: transfer(null, prompt)}); } catch (e) { /* next method */ }
      } else {
        exec("delete");
        prompt.split("\n").forEach((line, i) => {
          if (i) exec("insertParagraph");
          if (line) exec("insertText", line);
        });
      }
      s.writtenText = editorText(ed);
      return stepPrompt(s);
    }

    // 7. send
    function stepSend(s) {
      const want = collapse(s.prompt);
      if (!s.sub.at) s.sub.at = now() || 1;
      if (noticeStops(s, !!s.fileObjs && !s.sub.acted)) return false;
      // taken: the page emptied the prompt box, a new reply began or its stop control came up
      // (no press is made while a stop control is showing, so that control is this message's)
      const taken = () => {
        const box = one("editor");
        return (box && !editorText(box)) || count("response") > s.base || !!one("stop")
          || q(doc, "user-query").length > s.queryBase;
      };
      const confirmed = () => {
        if (s.uploadMethod) win.__gemwebUploadMethod = s.uploadMethod;
        s.confirmedAt = now();
        s.timing.send_confirm_ms = Math.max(0, Math.round(now() - s.sentAt));
        stage("sent");
        return true;
      };
      if (s.sub.acted) {
        if (taken()) return confirmed();
        // A large request can take much longer than eight seconds to clear from the editor.
        // Reserve the page for the full confirmation window. Never press Send a second time.
        const waitFor = s.fileObjs ? Math.min(60000, 25000 + (s.fileObjs.length * 3000)) : SEND_CONFIRM;
        if (now() - s.sub.acted < waitFor) return false;
        s.timing.send_ambiguous = true;
        s.timing.send_confirm_ms = Math.round(now() - s.sub.acted);
        s.timing.upload_left = chips().length;
        s.timing.editor_unchanged = !!one("editor") && editorText(one("editor")) === want;
        win.__gemwebUnconfirmed = {at:now(), base:s.base, path:pathNow()};
        return fail("send_failed", "send was pressed once but the page did not confirm delivery");
      } else {
        const stop = one("stop");
        if (stop) {
          // a reply of this chat is running: its stop control sits where the send button is and the
          // page takes no message until it ends. It is waited for; one that runs on is stopped (it
          // belongs to no job any more).
          if (!s.sub.busy) s.sub.busy = now() || 1;
          if (!s.sub.stopped && now() - s.sub.busy >= BUSY_WAIT) { click(stop); s.sub.stopped = now() || 1; }
          else if (s.sub.stopped && now() - s.sub.stopped >= SEND_WAIT) {
            return fail("send_failed", "the reply before this message did not end");
          }
          s.sub.at = now() || 1;
          return false;
        }
      }
      const ed = one("editor");
      if (!ed) {
        if (now() - s.sub.at < SEND_WAIT) return false;
        return fail("send_failed", "the prompt box disappeared before send");
      }
      if (otherDraft(s, ed)) return false;
      if (want && editorText(ed) !== want) {
        if ((s.retyped | 0) >= 2) return fail("send_failed", "the prompt box did not keep the text");
        // the page redrew the prompt box after the text went in (a tool or aspect pick, a reply that
        // ended): typed again, nothing is pressed on a box that does not hold the prompt
        s.retyped = (s.retyped | 0) + 1;
        s.step = JOB_STEPS.indexOf(stepPrompt) - 1;
        return true;
      }
      const area = composer();
      const button = area ? one("send", area) : one("send");
      const ready = !!button && enabled(button);
      const left = chips();
      const expected = s.fileObjs ? s.fileObjs.length : 0;
      if (wrongPreview(left, s.fileObjs)) {
        s.timing.preview_mismatch = true;
        return fail("upload_failed", "a visible attachment differs from the selected files; nothing sent");
      }
      if (left.length !== expected) {
        // This catches both a rejected file and a late duplicate, even on a plain prompt.
        s.timing.upload_at_send = left.length;
        dropChips(left);
        return fail("upload_failed", left.length + " of " + expected + " attachments were there at the send");
      }
      const uploading = uploadBusy();
      if (!ready || uploading) {
        // With attachments the button stays disabled while they upload: 2 s more per MiB.
        const limit = s.fileObjs
          ? LIMITS.UPLOAD_TIMEOUT_MS + Math.floor((s.fileBytes || 0) / 1048576) * 2000 : SEND_WAIT;
        if (now() - s.sub.at < limit) return false;
        if (button || s.fileObjs || uploading) {
          if (s.fileObjs) dropChips(chips());
          return fail(s.fileObjs || uploading ? "upload_failed" : "send_failed", "the send button did not become ready");
        }
      }
      if (s.job.tool === "images" && s.toolOn && !one("images_chip_on")) {
        // the Images tool was on and is gone at the send (the page dropped the pick): picked once
        // more, the prompt is typed again. With attachments only the note: a pick can redraw the box.
        if (!s.toolAgain && !s.fileObjs) { s.toolAgain = true; s.step = JOB_STEPS.indexOf(stepTool) - 1; return true; }
        note("images_tool_lost");
      }
      // A headless host can grant the next send across all its pages. While waiting we keep
      // rechecking the composer, attachment count and notices. Extension jobs need no hook.
      if (env.allowSend && !env.allowSend("send")) return false;
      if (otherDraft(s, one("editor"))) return false;
      {
        s.base = count("response");
        s.queryBase = q(doc,"user-query").length;
        // how long the kept chat is at the send (to judge the limits of a kept chat from real runs)
        s.timing.chat_replies = s.base;
        s.timing.chat_pics = raw("chat_pics").length;
        // the picture addresses the page loads from here on, handed over as each load finishes. The
        // page's own list of loads is only read, never emptied or resized.
        s.seen = [];
        try {
          s.perfAt = win.performance.now();
          if (win.PerformanceObserver) {
            const seen = s.seen;
            s.perfObs = new win.PerformanceObserver(list => {
              for (const e of list.getEntries()) if (PIC_PATH.test(String(e.name)) && seen.length < 400) seen.push(e);
            });
            s.perfObs.observe({type: "resource"});
          }
        } catch (e) { s.perfAt = s.perfAt || 0; s.perfObs = null; }
      }
      // A delayed acknowledgement must never buy another generation. Tell both old and new
      // callers that a click was attempted, separately from the page's confirmation ("sent").
      s.sub.acted = now() || 1;
      s.sentAt = now();
      s.timing.sent_at = Date.now() / 1000;
      s.timing.send_attempted = true;
      stage("send_attempted");
      if (ready) {
        click(button);
      } else {
        try { ed.focus(); } catch (e) { /* not focusable */ }
        key(ed, "Enter", 13);
        note("sent_by_enter");
      }
      if (taken()) return confirmed();
      return false;
    }

    // the picture loads of an earlier draft are not this draft's
    function freshLinks(s) {
      s.links = undefined;
      if (s.seen) s.seen.length = 0;
      try {
        if (s.perfObs) s.perfObs.takeRecords();
        s.perfAt = win.performance.now();
      } catch (e) { /* the send time stays */ }
    }

    // The page's Redo > Try again on a finished reply without a picture. True while it is under way
    // (the caller waits), false when there is none for this reply (the reply is then the result).
    function redoLook(s, resp, kind) {
      const r = s.redo || (s.redo = {at: now()});
      const seen = redoSeen(kind);
      const giveUp = (phase, why) => {
        // "no_actions" (an error reply with no row of buttons) is the page as measured, not a search
        // that missed: it says nothing about replies that have a row, so it does not shorten their
        // search, and it gets no note (gemweb sends the prompt again; redo_dbg still says what stood there)
        const bare = why === "no_actions";
        if (phase === "button" && !bare) seen.miss++;
        s.timing.redo_dbg = redoDebug(resp, phase, why, now() - r.at);  // always said: the Redo control or its row was not found
        s.redoOff = true;
        if (!bare) note("redo_not_found");
        return false;
      };
      if (!r.menuAt) {
        if (!r.btn) {
          // checked before the Redo control is touched, so that no menu is opened for nothing
          const barred = redoBarred(s);
          if (barred) { s.redoOff = true; note(barred); return false; }
        }
        const btn = redoButton(resp);
        if (btn && enabled(btn)) {
          if (!r.found) {
            const found = Math.max(0, Math.round(now() - r.at));
            if (s.timing.redo_found_ms === undefined) s.timing.redo_found_ms = found;
            r.found = true;
            seen.hit++; seen.ms = found;
          }
          // The cooldown starts when a definite transient error appears, not at the original send.
          // A late image or limit can still replace it during this pause.
          if (now() - r.at < REDO_DELAYS[s.redos | 0]) return true;
          click(btn); r.btn = btn; r.menuAt = now() || 1; return true;
        }
        // the buttons under a reply show a moment after its text, some only under the pointer.
        // Measured 2026-12-11: an error reply has no buttons at all 3 s after it lands.
        if (!r.hoverAt || now() - r.hoverAt > 1000) {
          r.hoverAt = now() || 1;
          fire(resp, "MouseEvent", "mouseover"); fire(resp, "MouseEvent", "mouseenter"); fire(resp, "MouseEvent", "mousemove");
        }
        if (btn) return now() - r.at < REDO_FIND_WAIT ? true : giveUp("button", "timeout");  // there, but switched off
        // the search ends early when the reply's row of buttons is drawn and holds no Redo control
        // (it is not coming), and is shorter on a page that has seen where the control stands
        const bar = raw("reply_actions", resp).some(visible) && !raw("redo_button", resp).length;
        if (bar) { if (!r.barAt) r.barAt = now() || 1; } else r.barAt = 0;
        if (r.barAt && now() - r.barAt >= REDO_BAR_WAIT) return giveUp("button", "bar_without_redo");
        // measured twice 2026-12-11: Google's error reply has no row of buttons at all, also 12 s after
        // it lands, so no Redo control is coming and gemweb sends the prompt again. An error reply with
        // no picture, the stop control gone, and no row of buttons and no Redo control in it or for it
        // on the page (none seen in this whole search, looked at after the hover, which may bring one)
        // is given up on after REDO_NO_ACTIONS_WAIT. Every other reply keeps the waits below.
        // The rule asks for a page with no row of buttons at all: while any row stands anywhere in
        // the document (an older reply's too, which the measured page does not have) the search goes on.
        if (kind === "error" && !r.btn && !r.rowSeen) {
          if (replyHasActions(resp)) r.rowSeen = true;
          else if (now() - r.at >= REDO_NO_ACTIONS_WAIT && !one("stop") && !raw("pic_holder", resp).length
                   && !raw("reply_actions").length) {
            return giveUp("button", "no_actions");
          }
        }
        const limit = seen.hit ? Math.min(REDO_FIND_WAIT, Math.max(REDO_FIND_SHORT, 2 * seen.ms))
          : seen.miss >= 2 ? REDO_FIND_SHORT : REDO_FIND_WAIT;
        if (now() - r.at < limit) return true;
        return giveUp("button", limit < REDO_FIND_WAIT ? "short_wait" : "timeout");
      }
      // measured 2026-12-11: the Redo press opens a menu beside the button, inside the reply
      // (regenerate-button > gem-menu > gem-menu-item), not in the page's overlay layer
      const item = tryAgainItem(resp, r.btn);
      if (item && enabled(item)) {
        const barred = redoBarred(s);
        if (barred) { s.redoOff = true; note(barred); return false; }
        if (env.allowSend && !env.allowSend("redo")) return true;
        s.previousReply = resp;
        s.previousReplyText = replyText(resp);
        click(item);
        redoPressed(s);
        s.redo = null; s.redoAt = s.redoClickAt = now(); s.stopSeen = false; s.sig = null;
        freshLinks(s);
        return true;
      }
      if (overlayOpen() || redoMenuOpen(resp)) {
        // a menu is showing and no row of it reads Try again: it is looked at a little longer and
        // then closed (by the caller, once). The button is not pressed again, that would only shut
        // and open the menu.
        if (now() - r.menuAt < REDO_MENU_WAIT) return true;
        return giveUp("menu", "no_try_again_row");
      }
      if (now() - r.menuAt < REDO_START_WAIT) return true;
      // Some pages start generation directly on Redo. Never press that control twice to find out.
      giveUp("menu", "menu_not_shown");
      s.timing.send_ambiguous = true;
      s.timing.reply_kind = kind;
      fail("send_failed", "Redo was pressed but the page showed neither a menu nor a new reply");
      return true;
    }

    // 8. the reply
    function stepWait(s) {
      const stop = one("stop");
      if (stop) {
        s.stopSeen = true; s.busyAt = now();
        if (!s.stopFrom) s.stopFrom = now() || 1;
        if (s.redo) {
          // the page is drawing again: a Redo menu from before is over. A Redo button that redid the
          // reply by itself (no menu) is one press of the budget.
          if (s.redo.menuAt) {
            closeMenus(null);
            redoPressed(s); s.redoClickAt = now(); s.sig = null;
            freshLinks(s);
          }
          s.redo = null;
        }
      } else {
        s.stopFrom = 0;
      }
      const resp = newest(s.base);
      if (stop || resp) {
        if (s.timing.first_ms === undefined) s.timing.first_ms = Math.round(now() - s.sentAt);
        stage("generating");
      }
      const refused = [];
      const images = resp ? imagesOf(resp, refused) : [];
      const text = resp ? replyText(resp) : "";
      const banner = notices().find(t => SEL.classifyReply(t) === "limit");
      if (banner) noteLimit(s, banner);
      if (s.timing.rate_limited && !images.length && !resp && !stop) return fail("rate_limited", "Gemini asked to pause requests");
      if (s.redoAt) {
        // A menu disappearing is not proof the redraw started. A new reply, actual content
        // change, or the page's Stop control is required before any further Try again.
        if (!stop && !images.length && !s.timing.rate_limited && resp === s.previousReply && text === s.previousReplyText) {
          if (now() - s.redoAt < REDO_START_WAIT) return false;
          s.timing.send_ambiguous = true;
          return fail("send_failed", "Try again was pressed but the page did not confirm a new reply");
        }
        s.redoAt = 0;
        s.previousReply = s.previousReplyText = null;
      }
      if (images.length) stage("image");
      if (!s.cut && now() - s.sentAt > s.timeoutMs) {
        if (stop) click(stop);
        // pictures already drawn are handed over (they cost credits); gemweb sends what is missing again
        if (!(images.length && images.every(i => i.url && i.complete))) {
          return fail("timeout", "no reply in " + Math.round(s.timeoutMs / 1000) + " s");
        }
        s.cut = true;
      }
      // nothing at all after the send (an error toast, a limit dialog, a click the page ignored):
      // the long wait is only for a reply that was seen to begin
      if (s.timing.first_ms === undefined && now() - (s.confirmedAt || s.sentAt) > NO_REPLY_WAIT) {
        return fail("send_failed", "the page showed no reply after send (run gemweb.py tab-probe)");
      }
      const sig = resp ? images.map(i => i.url + (i.complete ? "+" : "-")).join("|") + "#" + text.length : "none";
      if (sig !== s.sig) { s.sig = sig; s.sigAt = now(); }
      if (stop && !s.cut) {
        // a stop control over a reply that does not change: the page hangs. Its stop control is pressed
        // once; what is left is then judged like any finished reply (and redone). If the control
        // stays, the job ends.
        const limit = STOP_STALL_MS + 30000 * (s.expect - 1);
        if (!s.stopPressed) {
          if (now() - Math.max(s.sigAt || 0, s.stopFrom || 0) > limit) { s.stopPressed = now() || 1; click(stop); }
        } else if (now() - s.stopPressed > 10000) {
          return fail("timeout", "the page kept its stop control over a reply that did not change");
        }
        return false;
      }
      s.stopPressed = 0;
      if (!resp) {
        // the reply began and is gone again (a redo the page dropped, a turn it removed, a message it
        // did not keep): not waited on for the whole timeout
        if (s.cut) return fail("timeout", "no reply in " + Math.round(s.timeoutMs / 1000) + " s");
        if (s.timing.first_ms !== undefined
            && now() - Math.max(s.busyAt || 0, s.sigAt || 0, s.redoClickAt || 0) > STALL_MS) {
          return fail("send_failed", "the reply went away and none came back");
        }
        return false;
      }
      // quiet time counts from the last change of the reply or the last look with a stop control,
      // whichever is later
      const quiet = now() - Math.max(s.sigAt || 0, s.busyAt || 0);
      const full = images.length >= s.expect && images.every(i => i.url && i.complete);
      const short = images.length > 0 && images.length < s.expect;  // pictures arrive one by one
      // what the reply says when it has no picture: "limit", "policy", "error" or just "text"
      const kind = s.timing.rate_limited ? "limit" : SEL.classifyReply(text);
      const sorry = kind === "error";
      // a picture frame whose picture the page is still loading is not a reply without a picture
      const pending = !images.length && raw("pic_holder", resp).length > 0;
      let done = false;
      if (s.stopSeen) {
        done = full || (quiet >= (short ? QUIET_SHORT : QUIET_AFTER_STOP) && !pending);
      } else if (full || (quiet >= (short ? QUIET_SHORT : QUIET_NO_STOP) && !pending && (images.length || text || s.redos))) {
        done = true; note("stop_not_seen");
      }
      // A caption can arrive before its picture. Keep the normal quiet period for plain text.
      // An explicit error, limit or refusal needs no extra quiet period.
      if (!done && !images.length && !pending && kind !== "text") done = true;
      // watchdog: a reply that sits still with no stop control (an empty redone reply, a frame that
      // never fills, a page that ignored the press) is not waited on for the whole timeout
      const idle = now() - Math.max(s.busyAt || 0, s.sigAt || 0, s.redoClickAt || 0, s.sentAt || 0);
      if (!done && idle > STALL_MS && !(images.length && !images.every(i => i.complete))) done = true;
      if (!done && !s.cut) return false;
      if (kind === "limit" && images.length < s.expect) noteLimit(s, text);
      if (pending && kind !== "limit" && kind !== "policy" && !refused.length) {
        s.timing.send_ambiguous = true;
        return fail("send_failed", "the image placeholder remained empty after send");
      }
      if (!images.length && (kind === "limit" || kind === "policy")) {
        // Google said stop (a usage limit) or refused the prompt: Try again is never pressed on
        // such a reply. The text goes back at once and gemweb decides.
        s.redoOff = true; s.timing.redo_skipped = kind; note("redo_skipped");
      }
      if (sorry && !pending && !images.length && !refused.length && !s.cut && !s.redoOff && (s.redos | 0) < s.redoMax) {
        // Only explicit transient errors qualify. A question, blank reply or pending image
        // never triggers another generation. Look for the control during the cooldown.
        if (redoLook(s, resp, kind)) return false;
      }
      if (s.redo && s.redo.menuAt) closeMenus(resp);  // a Redo menu opened for a reply that then needed none
      s.redo = null;
      if (!images.length && refused.length) {
        // a picture is there, on a host this code does not take pictures from: said as it is, so
        // that it is not taken for a reply without a picture (which would be sent again)
        return fail("selector_missing", "response_image: the reply's picture is on " + clip(refused[0], 60)
          + ", not on a known picture host");
      }
      if (!images.length && sorry && (s.redos | 0) >= s.redoMax) note("redo_exhausted");
      s.timing.done_ms = Math.round(now() - s.sentAt);
      // when the reply last changed: the quiet time waited after it is not part of the reply's time
      s.timing.reply_ms = Math.max(0, Math.round((s.sigAt || now()) - s.sentAt));
      s.timing.redos = s.redos | 0;  // presses of Redo > Try again for this message
      s.timing.reply_kind = images.length ? "image" : kind;  // what the reply was: image, limit, policy, error or text
      // the page shows a drawn picture as a local copy (blob:). Its own link (the gg-dl address the
      // page loaded it from) is reported instead, so gemweb can fetch the full original from it.
      const map = linkMap();
      for (const k of Object.keys(map)) delete map[k];  // only the newest reply's links are ever looked up
      if (images.some(i => /^blob:/i.test(i.real))) {
        if (s.links === undefined) {
          s.links = null;
          s.linksAt = now();
          const done2 = r => {
            if (cur !== s || s.links !== null) return;
            s.links = (r && r.links) || {};
            if (r && r.stat) Object.assign(s.timing, r.stat);
            pump();
          };
          resolveLinks(images, s.perfAt || 0, s.seen, s.perfObs).then(done2, () => done2(null));
          return false;
        }
        // the link search never holds a finished picture back: after 3 s it goes out as the page's own copy
        if (s.links === null) {
          if (now() - s.linksAt < 3000) return false;
          s.links = {};
        }
        for (const i of images) {
          const link = s.links[i.real];
          if (link) { map[link] = i.real; i.url = link; }
        }
      }
      // The fetch ports use this order only while the same reply remains on screen.
      win.__gemwebDisplayOrder = images.length > 1 && images.length <= 10 && images.every(i => /^blob:/i.test(i.real))
        ? images.map(i => i.real) : null;
      stage("done");
      const path = pathNow();
      const temp = !!(s.temporary || one("temp_on"));
      // the chat this page knows as temporary is the one it shows now (see tempKnown)
      if (temp) { win.__gemwebTempOn = true; win.__gemwebTempPath = path; }
      const result = {
        ev: "result",
        images: images.map(i => ({url: i.url, width: i.width, height: i.height, alt: i.alt})),
        text,
        thoughts: !!one("thoughts", resp),
        chat_url: clip(path, 200),
        cid: SEL.chatId(path),
        temporary: temp,
        notes: s.notes.slice(),
        timing: s.timing,
      };
      end();
      post(result);
      return false;
    }

    // link of the page copy -> the blob it stands for (the page copy fallback looks it up)
    function linkMap() {
      if (!win.__gemwebLinks) win.__gemwebLinks = {};
      return win.__gemwebLinks;
    }

    // blob picture -> the gg-dl link it was loaded from. The page loads each picture as
    // gg-dl (a short answer that names the next address, or a redirect) -> ... -> rd-gg-dl (the bytes).
    // The addresses come from the watcher started at send (seen), then from the browser's own list.
    // A blob is tied to its link, best first:
    //   1. by its byte count: the chain with an entry that carried exactly those bytes
    //   2. one picture left: the newest link not given out
    //   3. several left and exactly as many links: in the order the page asked for them
    // A picture that none of these ties stays a blob and is saved from the page copy.
    // Returns {links, stat}; stat holds counts only (they go out in the result's timing, no address does).
    async function resolveLinks(images, since, seen, watcher) {
      const out = {};
      const stat = {link_watched: 0, link_listed: 0, link_chains: 0, link_blobs: 0, link_by_size: 0, link_found: 0};
      const result = () => { stat.link_found = Object.keys(out).length; return {links: out, stat}; };
      const blobs = images.filter(i => /^blob:/i.test(i.real));
      stat.link_blobs = blobs.length;
      const pool = new Map();
      const take = e => {
        if (e && PIC_PATH.test(String(e.name)) && e.startTime >= since - 50) pool.set(e.name + " " + e.startTime, e);
      };
      try {
        if (watcher && seen) for (const e of watcher.takeRecords()) if (PIC_PATH.test(String(e.name)) && seen.length < 400) seen.push(e);
      } catch (e) { /* nothing pending */ }
      (seen || []).forEach(take);
      stat.link_watched = pool.size;
      try { win.performance.getEntriesByType("resource").forEach(take); } catch (e) { /* the watcher's entries stand */ }
      stat.link_listed = pool.size;
      const entries = Array.from(pool.values()).sort((a, b) => a.startTime - b.startTime);
      const isLink = e => /^https?:\/\/[^\/]+\/gg-dl\//i.test(e.name)
        && (/^https:\/\/(?:[a-z0-9-]+\.)+googleusercontent\.com\//i.test(e.name) || hostHook(e.name));
      const clean = name => String(name).split(/[?#]/)[0];
      const key = e => clean(e.name).replace(/=[^\/=]*$/, "");
      // the chains: each link, then the hops after it. A hop belongs to the chain whose last answer
      // ended just before the hop began (the first such within 250 ms, else the nearest one).
      const chains = [];
      for (const e of entries) {
        if (isLink(e)) { chains.push({link: e, last: e, hops: [e]}); continue; }
        const ready = chains.filter(c => c.last.responseEnd <= e.startTime + 2).sort((a, b) => a.last.responseEnd - b.last.responseEnd);
        const c = ready.find(x => e.startTime - x.last.responseEnd <= 250) || ready[ready.length - 1];
        if (c) { c.last = e; c.hops.push(e); }
      }
      stat.link_chains = chains.length;
      if (!chains.length || !blobs.length) return result();
      const copies = new Map();
      measuredCopies.set(doc, copies);
      let retained = 0;
      const sizes = await Promise.all(blobs.map(async i => {
        try {
          const r = await win.fetch(i.real);
          const blob = await r.blob();
          if (typeof blob.arrayBuffer === "function" && blob.size > 500 && copies.size < 10
              && retained + blob.size <= LIMITS.FETCH_MAX && /^image\//i.test(blob.type)) {
            copies.set(i.real, blob);
            retained += blob.size;
          }
          return blob.size;
        } catch (e) { return 0; }
      }));
      stat.link_readable = sizes.filter(Boolean).length;
      const taken = new Set();
      const open = () => chains.filter(c => !taken.has(key(c.link)));
      const give = (img, c) => { out[img.real] = clean(c.link.name); taken.add(key(c.link)); };
      blobs.forEach((img, k) => {
        if (!sizes[k]) return;
        const c = open().find(x => x.hops.some(e => e.encodedBodySize === sizes[k] || e.decodedBodySize === sizes[k]));
        if (c) { give(img, c); stat.link_by_size++; }
      });
      const left = blobs.filter(i => !out[i.real]);
      const rest = [];
      for (const c of open()) if (!rest.some(x => key(x.link) === key(c.link))) rest.push(c);
      if (left.length === 1 && rest.length) give(left[0], rest[rest.length - 1]);
      else if (left.length > 1 && rest.length === left.length) left.forEach((img, k) => give(img, rest[k]));
      return result();
    }

    const JOB_STEPS = [stepEditor, stepTemporary, stepMode, stepTool, stepAspect, stepFiles, stepPrompt, stepSend, stepWait];

    // ---------------------------------------------------------------- the probe
    function probeWait(s) {
      const there = one("editor") || one("signin_link");
      if (!there && now() - s.stepAt < PROBE_WAIT) return false;
      if (s.sub.seen === undefined) s.sub.seen = now();
      return now() - s.sub.seen >= 2000;  // let the page settle
    }

    const tempMarks = () => q(doc, '[class*="temp" i], [data-test-id*="temp" i], [class*="incognito" i], [aria-label*="temporary" i]').slice(0, 40).map(el => SEL.nodeInfo({
      d: 0, tag: tagOf(el), cls: typeof el.className === "string" ? el.className : attrOf(el, "class"),
      testid: attrOf(el, "data-test-id"), role: attrOf(el, "role"), pressed: attrOf(el, "aria-pressed"),
      // only the known labels of the switch: a chat in the side bar whose title holds the word stays unsaid
      aria: /^(turn (on|off) )?temporary chat$/i.test(collapse(attrOf(el, "aria-label"))) ? attrOf(el, "aria-label") : null,
      hidden: !visible(el), kids: (el.children || []).length}));

    // the full walk (open === "aspect"): temporary chat on, Images tool picked, aspect menu opened.
    // Nothing is typed or sent.
    function probeWalk(s) {
      const w = s.sub;
      // waits are in seconds of the clock (not in ticks: the tick may come more often than once a second)
      if (w.phase === undefined) { w.phase = 0; w.at = now(); }
      const waited = n => now() - w.at >= n * 1000;
      const next = () => { w.phase++; w.at = now(); return false; };
      if (w.phase === 0 && !w.mode) {
        if (!w.modeAt && !one("mode_button") && expandComposer(s)) return false;
        // the mode picker first: opened, its entries reported, closed again (nothing is picked)
        if (w.modeAt === undefined) {
          const m = one("mode_button");
          s.walk = {mode_clicked: !!m};
          if (!m) { w.mode = true; return false; }
          click(m); w.modeAt = now(); return false;
        }
        if (now() - w.modeAt < 2000) return false;
        if (!w.modeRead) { s.walk.mode_menu = region(one("overlay"), null); w.modeRead = true; escape(); return false; }
        if (now() - w.modeAt < 4000) return false;
        w.mode = true; w.at = now(); return false;
      }
      // a switch that is on already is not pressed: that would switch the temporary chat off
      if (w.phase === 0) { const t = one("temp_on") ? null : one("temp_toggle"); if (t) click(t); s.walk.temp_clicked = !!t; return next(); }
      if (w.phase === 1) { if (!waited(3)) return false; s.walk.marks_temp = tempMarks(); s.walk.ph_temp = placeholder(one("editor") || doc.body); return next(); }
      // an Images tool that is on already (a kept chat) is left alone: a press would switch it off
      if (w.phase === 2) {
        s.walk.chip_already_on = !!one("images_chip_on");
        const t = s.walk.chip_already_on ? null : one("tools_button");
        if (t) click(t);
        s.walk.tools_clicked = !!t;
        return next();
      }
      if (w.phase === 3) {
        if (s.walk.chip_already_on) { s.walk.chip_clicked = false; return next(); }
        if (!waited(2)) return false;
        const chip = one("images_chip");
        if (chip) click(chip); else if (overlayOpen()) escape();
        s.walk.chip_clicked = !!chip;
        return next();
      }
      if (w.phase === 4) {
        if (!s.walk.chip_already_on && !waited(3)) return false;
        if (!aspectButton() && expandComposer(s)) return false;
        s.walk.ph_image = placeholder(one("editor") || doc.body);
        s.walk.input_image = region(composer(), null);
        const b = aspectButton();  // the driver's own lookup, with its fallbacks
        if (b) { click(b); s.opened = true; }
        s.walk.aspect_clicked = !!b;
        return next();
      }
      return waited(2);
    }

    function probeOpen(s) {
      if (!s.open) return true;
      if (s.open === "aspect") return probeWalk(s);
      if (s.open === "redo" && !count("response")) { s.walk = {replies: 0}; return true; }
      // "temp" on a chat with replies still gives the Redo look: a bridge from before "redo" was a
      // value of its own passes only "temp" on
      if ((s.open === "redo" || s.open === "temp") && count("response") > 0) {
        // a chat with replies: the look at the Redo control of the newest reply (pressed once, its
        // menu reported and closed again; "Try again" is NOT pressed)
        const list = all("response").list;
        const resp = list[list.length - 1];
        if (s.sub.redoAt === undefined) {
          const inside = raw("redo_button", resp);
          const btn = inside.find(visible) || null;
          s.walk = {redo_inside: inside.length, redo_visible: inside.filter(visible).length, redo_doc: raw("redo_button").length,
            redo_enabled: btn ? enabled(btn) : null, replies: list.length, stop_before: !!one("stop"),
            actions: region(raw("reply_actions", resp)[0] || null, null).slice(0, 80)};
          if (!btn) return true;
          fire(resp, "MouseEvent", "mouseover");
          click(btn);
          s.sub.redoAt = now();
          return false;
        }
        if (s.sub.closeAt === undefined) {
          if (now() - s.sub.redoAt < 1500) return false;
          s.walk.stop_after = !!one("stop");
          s.walk.overlay_open = overlayOpen();
          s.walk.menu_in_reply = redoMenuOpen(resp);
          const tries = all("redo_item").list;
          s.walk.try_count = tries.length;
          s.walk.try_where = tries.slice(0, 4).map(el => {
            const path = [];
            for (let n = el, i = 0; n && n !== doc.body && i < 8; n = n.parentElement, i++) path.push(tagOf(n) + (attrOf(n, "role") ? "[" + attrOf(n, "role") + "]" : ""));
            return clip(path.join(" < "), 200);
          });
          s.walk.try_in_reply = tries.some(el => resp.contains(el));
          // the menu is closed again (only a menu that is really showing is touched), then a look
          s.walk.closed_by = closeMenus(resp) || "none";
          s.sub.closeAt = now();
          return false;
        }
        if (now() - s.sub.closeAt < 500) return false;
        if (!s.sub.shut && redoMenuOpen(resp)) {
          // still open: the other way of closing it, once
          s.sub.shut = true;
          s.walk.closed_by += "+" + closeMenusAgain(resp, s.walk.closed_by);
          s.sub.closeAt = now();
          return false;
        }
        s.walk.menu_closed = !redoMenuOpen(resp) && !overlayOpen();
        return true;
      }
      if (s.sub.at === undefined) {
        if (s.open === "temp" && one("temp_on")) return true;  // already on: a press would switch it off
        if (s.open === "image" && one("images_chip_on")) { s.walk = {chip_already_on: true}; return true; }  // on already: a press would switch it off
        const button = one(s.open === "temp" ? "temp_toggle" : "tools_button");
        if (!button) return true;
        click(button);
        s.opened = s.open !== "temp";
        s.sub.at = now();
        return false;
      }
      if (now() - s.sub.at < 2000) return false;
      if (s.open === "image") {
        // pick the Images tool (nothing is typed or sent) so the controls it adds can be reported
        if (s.sub.chip === undefined) {
          const chip = one("images_chip");
          if (!chip) return true;
          // a menu row that is ticked is on already: a press would switch the tool off
          if (attrOf(chip, "aria-checked") === "true" || attrOf(chip, "aria-pressed") === "true") { s.walk = {chip_already_on: true}; return true; }
          click(chip);
          s.opened = false;
          s.sub.chip = now();
          return false;
        }
        return now() - s.sub.chip >= 3000;
      }
      return true;
    }

    const CONTROL_TAGS = ["button", "a", "mat-option", "mat-chip", "label", "summary"];
    const CONTROL_ROLES = ["button", "menuitem", "menuitemradio", "menuitemcheckbox", "option", "tab", "switch",
      "checkbox", "radio", "link"];
    const attrOf = (el, name) => (el && el.getAttribute ? el.getAttribute(name) : null);
    const tagOf = el => String((el && el.tagName) || "").toLowerCase();

    // whether el is a control or a part of one (a button's label span): only those may show text
    function control(el) {
      for (let n = el, i = 0; n && i < 9; n = n.parentElement, i++) {
        if (CONTROL_TAGS.includes(tagOf(n)) || CONTROL_ROLES.includes(String(attrOf(n, "role") || "").toLowerCase())) return true;
      }
      return false;
    }

    // whether el belongs to the account control or to the list of earlier chats: never reported
    function personal(el) {
      for (let n = el; n && n !== doc.body; n = n.parentElement) {
        const tag = tagOf(n);
        const cls = String(typeof n.className === "string" ? n.className : attrOf(n, "class") || "").toLowerCase();
        const testid = String(attrOf(n, "data-test-id") || "").toLowerCase();
        if (/conversation|chat-history|recent/.test(tag + " " + cls + " " + testid)) return true;
        if (/accounts\.google\.com/i.test(String(attrOf(n, "href") || ""))) return true;
        if (/google account/i.test(String(attrOf(n, "aria-label") || ""))) return true;
      }
      return false;
    }

    // a control outside the input area, the reply and the open menu: its shape only. A label is
    // reported only when it is one of the few known control labels, whole.
    function bare(el) {
      const node = {d: 0, tag: clip(tagOf(el), 40)};
      const testid = collapse(attrOf(el, "data-test-id"));
      const role = collapse(attrOf(el, "role"));
      const pressed = collapse(attrOf(el, "aria-pressed"));
      if (testid && !SEL.PRIVATE_TEXT.test(testid)) node.testid = clip(testid, 60);
      if (role) node.role = clip(role, 30);
      if (pressed) node.pressed = clip(pressed, 10);
      if (el.disabled === true || attrOf(el, "aria-disabled") === "true") node.disabled = true;
      if (!visible(el)) node.hidden = true;
      for (const [key, value] of [["aria", attrOf(el, "aria-label")], ["text", textOf(el)],
        ["tip", attrOf(el, "mattooltip") || attrOf(el, "title")]]) {
        const s = collapse(value);
        if (s && SEL.HEADER_LABEL.test(s)) node[key] = clip(s, 40);
      }
      node.kids = (el.children || []).length;
      return node;
    }

    function region(root, skip) {
      const out = [];
      if (!root) return out;
      const walk = (el, d) => {
        if (out.length >= 400 || d > 14) return;
        const tag = String(el.tagName || "").toLowerCase();
        if (tag === "script" || tag === "style") return;
        if (skip && skip.includes(el)) return;
        const kids = Array.from(el.children || []);
        let own = "";
        for (const child of Array.from(el.childNodes || [])) if (child.nodeType === 3) own += child.nodeValue;
        const attr = name => (el.getAttribute ? el.getAttribute(name) : null);
        const shown = control(el);  // text and labels of controls only: what was typed or answered stays out
        out.push(SEL.nodeInfo({
          d, tag, id: el.id, cls: typeof el.className === "string" ? el.className : attr("class"),
          aria: shown || attr("role") === "textbox" ? attr("aria-label") : null, testid: attr("data-test-id"), role: attr("role"), type: attr("type"),
          text: shown ? own : "", text_len: shown ? 0 : collapse(own).length,
          ph: attr("data-placeholder") || attr("placeholder"),
          tip: shown ? attr("mattooltip") || attr("title") : null, pressed: attr("aria-pressed"),
          disabled: el.disabled === true || attr("aria-disabled") === "true", hidden: !visible(el),
          href: tag === "a" ? attr("href") : null,
          src: tag === "img" ? (el.currentSrc || el.src || attr("src")) : null,
          kids: kids.length,
        }));
        if (tag === "svg") return;
        for (const kid of kids) walk(kid, d + 1);
      };
      walk(root, 0);
      return out;
    }

    // Reconcile an uncertain send in a temporary gemweb worker. Return only a digest of
    // the beginning of our own standard numbered message and outcome counts. No prompt,
    // account, URL, filenames or response text enters the receipt.
    function probeReceipts(s) {
      if (s.open || !one("temp_on") || !win.crypto?.subtle || typeof TextEncoder !== "function") return true;
      if (s.receipts) return true;
      if (s.receiptsAt !== undefined) return now() - s.receiptsAt > 2500;
      const turns = q(doc, "user-query");
      const replies = all("response").list;
      if (!turns.length) return true;
      s.receiptsAt = now();
      const records = [];
      for (const query of turns.slice(-8)) {
        const t = collapse(query.textContent || "");
        const hit = /skip thinking use my prompt strictly just generate (\d+) image\.[\s\S]{0,400}?\b1\s*["\u201c]([^"\u201d]{40,})/i.exec(t);
        if (!hit) continue;
        const next = turns[turns.indexOf(query) + 1];
        const matching = replies.filter(r => (query.compareDocumentPosition(r) & 4)
          && (!next || (r.compareDocumentPosition(next) & 4)));
        const reply = matching[0];
        const images = reply ? imagesOf(reply) : [];
        const busy = !next && !!one("stop");
        const body = reply ? replyText(reply) : "";
        const kind = busy ? "busy" : images.length ? "image" : !reply ? "waiting"
          : /(?:you (?:have )?stopped|response (?:was )?stopped|generation (?:was )?stopped)/i.test(body) ? "stopped"
          : !body ? "empty" : SEL.classifyReply(body);
        const data = new TextEncoder().encode(collapse(hit[2]).slice(0, 164));
        records.push(win.crypto.subtle.digest("SHA-256", data).then(bytes => ({
          signature:Array.from(new Uint8Array(bytes)).map(x => x.toString(16).padStart(2,"0")).join("").slice(0,24),
          expected:Number(hit[1]), replies:matching.length, images:images.length, kind, latest:!next
        })));
      }
      if (!records.length) return true;
      Promise.all(records).catch(() => []).then(list => { if (cur === s) { s.receipts = list; pump(); } });
      return false;
    }

    function probeDump(s) {
      const report = {};
      for (const k of Object.keys(SELECTORS)) {
        const hit = all(k);
        let raw = 0;
        for (const css of SELECTORS[k]) raw += q(doc, css).length;
        report[k] = {count: hit.list.length, via: hit.via, raw};
      }
      const ed = one("editor");
      let input = composer();
      if (!input && ed) {
        input = ed;
        for (let i = 0; i < 6 && input.parentElement && input.parentElement !== doc.body; i++) input = input.parentElement;
      }
      const responses = all("response").list;
      const reply = responses.length ? responses[responses.length - 1] : null;
      const overlay = one("overlay");
      const inside = el => [input, reply, overlay].some(r => r && (r === el || r.contains(el)));
      const header = [];
      for (const el of q(doc, "button, a, [role=\"button\"]")) {
        if (header.length >= 400) break;
        if (!inside(el) && !personal(el)) header.push(bare(el));
      }
      const probe = {
        path: clip(String((win.location && win.location.pathname) || ""), 200),
        title_len: String(doc.title || "").length,
        signed_in: !!ed && !one("signin_link"),
        receipts: s.receipts || [],
        worker: {queries:q(doc,"user-query").length, replies:responses.length,
          results:responses.slice(-8).map(r => imagesOf(r).length),
          attachments:chips().length, uploading:uploadBusy(), waiting:!!one("stop"),
          composer_active:!!ed && ed === doc.activeElement,
          editor_inert:!!ed && !!ed.closest("[inert]"),
          modals:q(doc,'[aria-modal="true"], mat-dialog-container, [role="dialog"]').filter(visible).length,
          compact:!!input && !!q(input, ".text-input-field.compact-mode").length,
          hidden_tab:!!doc.hidden, inline_mode:!!inlineModeMenu(), upload_shell:!!pendingShell(),
          draft_present:!!ed && !!editorText(ed), hidden_previews:hiddenPreviews().length,
          stale_turns:responses.filter(r => !visible(r)).length,
          input_count:raw("input_area").length, active_inputs:raw("input_area").filter(visible).length,
          shell_count:input ? q(input, ".attachment-preview-wrapper").length : 0,
          blocked_preview:!!doc.hidden && !!pendingShell() && !chips().length && !uploadBusy() && !!responses.length,
          control_present:!!newChatLink(),
          upload_slots:input ? q(input, ".attachment-preview-wrapper > *").length : 0},
        selectors: report,
        input: region(input, null),
        reply: region(reply, null),
        overlay: region(overlay, null),
        header,
        marks: tempMarks(),
        walk: s.walk || null,
      };
      if (s.opened) escape();
      end();
      post({ev: "result", probe});
      return false;
    }

    // ---------------------------------------------------------------- the page copy of an image
    // Only a picture shown in the newest reply of this page is ever read, once, the way the page
    // itself loads it (the browser adds its own sign-in; it never enters the bridge).
    // the original of a drawn picture through its own link: each answer is either the picture or
    // the next address (the same hops the page makes for its copy). Only Google picture hosts.
    const onPictureHost = u => u.protocol === "https:" && SEL.isPictureHost(u.hostname);

    // A time limit for the page's own fetches. A fetch gets no ticks, so the deadline is the
    // browser's (an abort signal with a time limit, which also ends the request itself); the clock
    // is looked at between the steps as well. run(promise) ends with "timeout" when the time is up,
    // whether or not the request listens to the signal.
    function timeLimit(ms) {
      const AC = win.AbortController || G.AbortController;
      const AS = win.AbortSignal || G.AbortSignal;
      const t0 = now();
      let late = false, over = false, ctl = null, timer = null;
      const waiting = [];
      const trip = () => {
        if (late || over) return;
        late = true;
        try { if (ctl) ctl.abort(); } catch (e) { /* nothing to end */ }
        for (const no of waiting.splice(0)) no(new Error("timeout"));
      };
      try {
        if (AC) ctl = new AC();
        if (AS && typeof AS.timeout === "function") { timer = AS.timeout(ms); timer.addEventListener("abort", trip); }
      } catch (e) { /* no deadline of the browser: the clock between the steps is left */ }
      const isLate = () => { if (!late && !over && now() - t0 >= ms) trip(); return late; };
      return {
        signal: ctl ? ctl.signal : undefined,
        late: isLate,
        run: promise => {
          const p = Promise.resolve(promise);
          if (isLate()) { p.catch(() => {}); return Promise.reject(new Error("timeout")); }
          return Promise.race([p, new Promise((yes, no) => waiting.push(no))]);
        },
        end: () => {
          over = true; waiting.length = 0;
          try { if (timer) timer.removeEventListener("abort", trip); } catch (e) { /* gone */ }
        },
      };
    }

    // options of a fetch under a time limit (a signal only where the browser has one)
    const fetchOpts = (limit, more) => Object.assign(limit.signal ? {signal: limit.signal} : {}, more || {});

    // Shared by all fetch ports on this page. A 429 or a 503 with Retry-After stops every
    // subsequent network hop, but local bytes already in the reply are still ours to save.
    function pausedFetch() {
      const left = Math.ceil(((win.__gemwebFetchPause || 0) - now()) / 1000);
      return left > 0 ? left : 0;
    }

    function checkDownloadRate(r) {
      if (r.status !== 429 && r.status !== 503) return;
      const value = String(r.headers && r.headers.get("retry-after") || "").trim();
      if (r.status !== 429 && !value) return;
      const sec = /^\d+$/.test(value) ? Number(value) : Math.ceil((Date.parse(value) - Date.now()) / 1000);
      const wait = Number.isSafeInteger(sec) && sec > 0 ? sec : 120;
      win.__gemwebFetchPause = Math.max(win.__gemwebFetchPause || 0, now() + wait * 1000);
      throw new Error("rate_limited");
    }

    async function pageOriginal(link, limit) {
      let nxt = link.split("?")[0].replace(/=[^\/=]*$/, "") + "=d-I?alr=yes";
      for (let hop = 0; hop < 6; hop++) {
        if (limit.late()) throw new Error("timeout");
        const u = new win.URL(nxt);
        if (!onPictureHost(u)) throw new Error("the original's address left the picture hosts");
        if (pausedFetch()) throw new Error("rate_limited");
        const r = await limit.run(win.fetch(nxt, fetchOpts(limit, {credentials: "include"})));
        checkDownloadRate(r);
        // a redirect is followed by the browser: where it ended must be a picture host too
        if (r.url && !onPictureHost(new win.URL(r.url))) throw new Error("the original's address left the picture hosts");
        if (!r.ok) throw new Error("the original answered " + r.status);
        const type = String(r.headers.get("content-type") || "").split(";")[0].trim().toLowerCase();
        if (/^image\//.test(type)) return {bytes: new Uint8Array(await limit.run(r.arrayBuffer())), mime: clip(type, 80)};
        const text = String(await limit.run(r.text())).trim();
        if (!/^https:\/\/\S+$/.test(text) || text.length > 6000) throw new Error("the original gave no next address");
        nxt = text;
      }
      throw new Error("the original took too many hops");
    }

    // a short reason without any address in it
    const reason = e => clip(String((e && e.message) || e).replace(/[a-z][a-z0-9+.-]*:\/\/\S+/gi, "(address)"), 120);

    // Downloads can finish in a different order than adjacent redirect chains.
    // Compare the fetched original with the previews already decoded in this reply.
    // No additional network requests, previews or pixel data go over the bridge.
    async function visualIndex(got, shown, limit) {
      const order = win.__gemwebDisplayOrder;
      if (!order || order.length !== shown.length || order.length < 2 || order.length > 10
          || !win.createImageBitmap || !win.Blob || !win.AbortSignal?.timeout
          || !/^image\/(?:jpeg|png)$/i.test(got.mime)
          || !shown.every((i,k) => i.complete && i.real === order[k] && i.node && i.node.isConnected !== false)) return;
      let bitmap;
      const local = timeLimit(1500);
      try {
        const side = 24;
        const canvas = doc.createElement("canvas");
        canvas.width = canvas.height = side;
        const ctx = canvas.getContext("2d", {willReadFrequently:true});
        if (!ctx) return;
        ctx.imageSmoothingEnabled = true;
        ctx.imageSmoothingQuality = "high";
        const pixels = img => {
          ctx.clearRect(0, 0, side, side);
          ctx.drawImage(img, 0, 0, side, side);
          return ctx.getImageData(0, 0, side, side).data;
        };
        const decode = win.createImageBitmap(new win.Blob([got.bytes], {type:got.mime}));
        try { bitmap = await limit.run(local.run(decode)); }
        catch (e) { decode.then(b => b.close(), () => {}); return; }
        if (win.__gemwebDisplayOrder !== order || local.late() || limit.late()) return;
        const actual = pixels(bitmap);
        const scores = shown.map((s, index) => {
          if (s.node.isConnected === false || (s.node.currentSrc || s.node.src) !== s.real) throw new Error("reply changed");
          let memo = previewCache.get(s.node);
          if (!memo || memo.src !== s.real) {
            memo = {src:s.real, data:pixels(s.node)};
            previewCache.set(s.node, memo);
          }
          let total = 0;
          for (let i = 0; i < actual.length; ++i) if (i % 4 !== 3) total += Math.abs(memo.data[i] - actual[i]);
          return {index, error:total / (side * side * 3)};
        }).sort((a,b) => a.error - b.error);
        // Two similar views, or no close match, must not reorder the downloads.
        const best = scores[0].error;
        if (best <= 6 && scores[1].error >= Math.max(best + 2, best * 1.8)) return scores[0].index;
      } catch (e) { /* a missing/tainted canvas must never lose the original */ }
      finally {
        local.end();
        if (bitmap) try { bitmap.close(); } catch (e) {}
      }
    }

    // the bytes go over the bridge in parts; the answer says which picture they are: the full
    // "original" or the page's display "copy" (then with the short reason why)
    function handOver(bytes, mime, source, why, pause, visual) {
      const parts = SEL.chunkSplit(bytes, LIMITS.CHUNK_BYTES);
      parts.forEach((data, seq) => {
        const msg = {ev: "chunk", seq, last: seq === parts.length - 1, data};
        if (seq === 0) { msg.mime = mime; msg.size = bytes.length; }
        post(msg);
      });
      const result = {ev: "result", bytes: bytes.length, source};
      if (source !== "original") result.why = why || "";
      if (pause) result.timing = {rate_limited: true, retry_after_s: pause};
      else if (source === "original" && Number.isInteger(visual)) result.timing = {visual_index:visual};
      post(result);
    }

    // tests only: a short time limit instead of the real one (the real page driver is made without this hook)
    const waitMs = ms => (Number(env.fetchWaitMs) > 0 ? Number(env.fetchWaitMs) : ms);

    // A page can revoke a blob URL immediately after its <img> decodes. Only the
    // exact, still-loaded result is eligible for a local, native-size display copy.
    // No remote fetch, redraw, resize or attempt to read a tainted canvas.
    async function decodedCopy(hit, limit) {
      const img = hit.node, w = hit.width, h = hit.height;
      const valid = () => img.isConnected && img.complete && img.naturalWidth === w && img.naturalHeight === h
        && (img.currentSrc || img.src) === hit.real;
      if (!/^blob:/i.test(hit.real) || !valid() || !w || !h || w * h * 4 > LIMITS.FETCH_MAX) return null;
      const canvas = doc.createElement("canvas");
      try {
        canvas.width = w;
        canvas.height = h;
        const ctx = canvas.getContext("2d");
        if (!ctx) return null;
        ctx.drawImage(img, 0, 0);
        const png = await limit.run(new Promise(done => canvas.toBlob(done, "image/png")));
        if (!png || png.size <= 500 || png.size > LIMITS.FETCH_MAX || !valid()) return null;
        const bytes = new Uint8Array(await limit.run(png.arrayBuffer()));
        return valid() ? bytes : null;
      } finally {
        canvas.width = canvas.height = 0;
      }
    }

    async function fetchBytes(url, localOnly, retryAfter) {
      let why = "";  // why the answer is the page's copy and not the original
      const paused = () => Math.max(pausedFetch(), localOnly && Number.isSafeInteger(retryAfter) && retryAfter > 0 ? retryAfter : 0);
      const rateWhy = () => "rate_limited" + (paused() ? ":" + paused() : "");
      try {
        const responses = all("response").list;
        const shown = responses.length ? imagesOf(responses[responses.length - 1]) : [];
        const hit = typeof url === "string" ? shown.find(i => i.url === url || linkMap()[url] === i.real) : null;
        if (!hit) throw new Error("that picture is not in the newest reply");
        // a picture with a known link: the full original first, fetched the way the page loads its
        // own copy (same link, the original's size option, the browser's own sign-in), else the copy
        const link = typeof url === "string" && /^https:\/\/[a-z0-9.-]*googleusercontent\.com\/gg-dl\//i.test(url) ? url : null;
        url = hit.real;  // page-image:<n> stands for a picture the page holds inline
        const copies = measuredCopies.get(doc);
        const measured = copies && copies.get(url);
        if (measured) copies.delete(url);
        if (link && !localOnly && !paused()) {
          // at most ORIGINAL_WAIT for all its hops (it takes under a second): a stalled hop must not
          // hold back the copy the page already has
          const limit = timeLimit(waitMs(ORIGINAL_WAIT));
          try {
            const got = await pageOriginal(link, limit);
            if (got.bytes.length <= 500) throw new Error("the original was no full picture");
            if (got.bytes.length > LIMITS.FETCH_MAX) throw new Error("the original is too large");
            const index = await visualIndex(got, shown, limit);
            handOver(got.bytes, got.mime, "original", null, 0, index);
            return;
          } catch (e) {
            why = limit.late() ? "timeout" : reason(e);  // the copy below, with the reason
          } finally {
            limit.end();
          }
        } else {
          why = "no link";  // the page never tied this picture to its link: only its copy is there
        }
        let allowed = /^(blob:|data:image\/)/i.test(url);
        if (localOnly || paused()) {
          if (!allowed) throw new Error("rate_limited");
          why = rateWhy();
        }
        if (!allowed && /answered (401|403)\b/.test(why)) throw new Error("the original was refused");
        if (!allowed) {
          const u = new win.URL(url);
          allowed = onPictureHost(u) || !!(env.allowHost && env.allowHost(u));
        }
        if (!allowed) throw new Error("that address is not a picture host");
        const limit = timeLimit(waitMs(COPY_WAIT));
        try {
          let bytes, mime;
          try {
            const r = measured ? new win.Response(measured) :
              await limit.run(win.fetch(url, fetchOpts(limit, {credentials: "include"})));
            checkDownloadRate(r);
            if (!r.ok) throw new Error("the picture answered " + r.status);
            const declared = Number(r.headers.get("content-length") || 0);
            if (declared > LIMITS.FETCH_MAX) throw new Error("the picture is too large");
            bytes = new Uint8Array(await limit.run(r.arrayBuffer()));
            if (!bytes.length) throw new Error("the picture is empty");
            if (bytes.length > LIMITS.FETCH_MAX) throw new Error("the picture is too large");
            mime = clip(String(r.headers.get("content-type") || "application/octet-stream").split(";")[0].trim(), 80);
          } catch (e) {
            if (!/^blob:/i.test(url) || limit.late() || e.message === "the picture is too large") throw e;
            bytes = await decodedCopy(hit, limit);
            if (!bytes) throw e;
            mime = "image/png";
            why += " (decoded display PNG)";
          }
          handOver(bytes, mime, "copy", why, paused());
        } catch (e) {
          throw limit.late() ? new Error("timeout") : e;
        } finally {
          limit.end();
        }
      } catch (e) {
        if (localOnly || paused()) {
          post({ev: "error", code: "rate_limited", message: rateWhy(),
            timing: {rate_limited: true, retry_after_s: paused(), local_copy_unavailable: true}});
          return;
        }
        const text = "page copy failed: " + reason(e) + (why && why !== "no link" ? " (the original: " + why + ")" : "");
        post({ev: "error", code: "fetch_blocked", message: clip(text, 200)});
      }
    }

    // ---------------------------------------------------------------- messages from the background
    function begin(state) {
      cur = Object.assign({step: 0, sub: {}, stepAt: now(), notes: [], stages: {}, done: false}, state);
      watch();
      pump();
    }

    function handle(msg) {
      if (!msg || typeof msg.cmd !== "string") return;
      if (msg.cmd === "tick") {
        // the bridge gives up a page that stops answering its ticks; the step a job is in goes along,
        // so that the text about a job that hangs can name it
        const at = cur && cur.kind === "job" ? cur.steps[cur.step] : null;
        post({ev:"alive", visible:!doc.hidden, ...(at && at.name ? {step:at.name} : {})});
        if (cur) pump();
      } else if (msg.cmd === "yield_visible") {
        const s = cur;
        if (s?.kind === "job" && s.waitBeforeFiles && s.waitVisibleAt !== undefined &&
            s.steps[s.step] === stepFiles && blockedBeforeUpload(s) && !one("stop") &&
            one("editor") && !editorText(one("editor")) && !noticeStops(s,true)) yieldHidden(s);
      } else if (msg.cmd === "run") {
        if (cur) { post({ev: "error", code: "busy", message: "this tab is already running a job"}); return; }
        measuredCopies.delete(doc);
        const job = msg.job || {};
        const seconds = Number(job.timeout_s) > 0 ? Number(job.timeout_s) : LIMITS.JOB_TIMEOUT_S;
        begin({
          kind: "job", job, steps: JOB_STEPS, buf: {}, timing: {queued_ms: 0, nav_ms: 0, upload_ms: 0, type_ms: 0, build: BUILD},
          prompt: String(job.prompt == null ? "" : job.prompt).replace(/\r\n?/g, "\n"),
          expect: Number.isInteger(job.expect) && job.expect > 0 ? job.expect : 1,
          // The 1.5 bridge drops redo_max. With no remaining budget supplied by the queue, leave
          // recovery to the caller so a split batch or a resend cannot gain another two redraws.
          redoMax: Number.isInteger(job.redo_max) ? Math.min(REDO_MAX, Math.max(0, job.redo_max)) : 0,
          timeoutMs: seconds * 1000, base: 0, sentAt: 0, sig: null, stopSeen: false,
        });
      } else if (msg.cmd === "file") {
        if (!cur || cur.kind !== "job" || !Number.isInteger(msg.index)) return;
        const slot = cur.buf[msg.index] || (cur.buf[msg.index] = {parts: [], last: false});
        slot.parts.push(String(msg.data || ""));
        if (msg.last) slot.last = true;
        pump();
      } else if (msg.cmd === "cancel" && !(msg.if_unsent && cur && cur.timing && cur.timing.send_attempted)) {
        if (!cur) return;
        const stop = !msg.if_unsent && one("stop");
        if (stop) click(stop);
        fail("cancelled", "cancelled");
      } else if (msg.cmd === "calm" || (msg.cmd === "cancel" && msg.if_unsent)) {
        // Google stopped another worker tab (a robot check or a sign-in page): this job goes on to
        // its reply, but Try again is pressed no more for it. A Redo menu that stands open is shut
        // by the wait step. A press already made is waited out, its reply is the result.
        if (Number.isSafeInteger(msg.retry_after_s) && msg.retry_after_s > 0) {
          win.__gemwebFetchPause = Math.max(win.__gemwebFetchPause || 0, now() + msg.retry_after_s * 1000);
        }
        if (cur && cur.kind === "job" && !cur.redoOff) { cur.redoOff = true; note("redo_stopped"); }
      } else if (msg.cmd === "probe") {
        if (cur) { post({ev: "error", code: "busy", message: "this tab is already running a job"}); return; }
        begin({kind: "probe", steps: [probeWait, probeOpen, probeReceipts, probeDump],
          open: ["tools", "aspect", "temp", "image", "redo"].includes(msg.open) ? msg.open : null});
      } else if (msg.cmd === "fetch") {
        fetchBytes(msg.url, msg.local_only === true, msg.retry_after_s);
      }
    }

    return {handle, stop: end, state: () => (cur ? {step: cur.step, kind: cur.kind} : null)};
  }

  const rt = typeof chrome !== "undefined" && chrome && chrome.runtime;
  let onConnect = null;
  // retire: called by a later build of this file before it takes over, so that only one driver answers
  G.__gemwebTab = {makeDriver, build: BUILD, retire: () => {
    if (onConnect) { try { rt.onConnect.removeListener(onConnect); } catch (e) { /* gone */ } onConnect = null; }
  }};
  if (typeof module !== "undefined" && module.exports) module.exports = {makeDriver};

  // in a real worker tab: one driver per connection from the extension's own background
  if (rt && rt.onConnect && typeof document !== "undefined") {
    onConnect = port => {
      // "gemweb-tab2" is this driver's own port name, the only one the bridge opens. A driver from
      // before BUILD existed answers another name, so two drivers never work one page.
      if (!port || port.name !== "gemweb-tab2") return;
      if (port.sender && port.sender.id && port.sender.id !== rt.id) return;
      const env = {
        document, window,
        post: msg => port.postMessage(msg),
        now: () => Date.now(),
      };
      const driver = makeDriver(env);
      let wanted = null, grant = null, used = false, lastTicket = 0;
      function allowSend(kind) {
        if (grant === kind) { grant = null; used = true; return true; }
        if (wanted !== kind) { wanted = kind; env.post({ev: "want", kind}); }
        return false;
      }
      port.onMessage.addListener(msg => {
        // 1.5 sends no pacing flag and keeps its Python handoff pacing. In 1.6 the page
        // rechecks the form on the grant tick. No permission can survive a DOM redraw.
        if (msg && msg.cmd === "run" && msg.paced === true) env.allowSend = allowSend;
        if (!msg || msg.cmd !== "tick" || !msg.grant) return driver.handle(msg);
        if (!env.allowSend || !(msg.ticket > lastTicket) || msg.grant !== wanted) return;
        lastTicket = msg.ticket;
        wanted = null;
        used = false;
        if (Date.now() <= msg.expires) grant = msg.grant;
        try { driver.handle(msg); }
        finally {
          grant = null;
          env.post({ev: "grant_done", ticket: lastTicket, used});
        }
      });
      port.onDisconnect.addListener(() => driver.stop());
    };
    rt.onConnect.addListener(onConnect);
  }
})();
