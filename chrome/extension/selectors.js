// gemweb tab mode: the selector table of the Gemini page and the pure helpers shared by the page
// driver (content.js) and the tests. Nothing here touches the page when the file loads.
// After a live probe ("gemweb.py tab-probe") only the SELECTORS and TEXT_MATCH tables should need edits.
(function (root) {
  "use strict";

  // key -> ordered CSS candidates, the first one that matches wins
  const SELECTORS = {
    editor: [
      'rich-textarea div.ql-editor[contenteditable="true"]',
      'div.ql-editor[role="textbox"]',
      '[contenteditable="true"][role="textbox"]',
    ],
    input_area: ["input-area-v2", "input-container", ".input-area"],
    send: [
      'button[aria-label="Send message"]',
      "button.send-button",
      '[data-test-id="send-button"]',
      'button[aria-label*="Send" i]',
    ],
    stop: [
      'button[aria-label="Stop response"]',
      "button.stop",
      '[data-test-id="stop-button"]',
      'button[aria-label*="Stop" i]',
    ],
    tools_button: ['button[aria-label="Upload & tools"]', "toolbox-drawer button"],
    images_chip: ['button[data-test-id="images-tool-chip"]', 'toolbox-drawer button[aria-label*="image" i]'],
    images_chip_on: [
      'button[aria-label="Deselect Images"]',
      'button[data-test-id="images-tool-chip"][aria-pressed="true"]',
      'toolbox-drawer button.is-selected[aria-label*="image" i]',
    ],
    aspect_button: ['button[data-test-id="aspect-ratio-button"]', 'button[aria-label*="Aspect ratio" i]'],
    aspect_item: [
      '[data-test-id="aspect-ratio-option"]',
      '.cdk-overlay-container [role="menuitemradio"]',
      '.cdk-overlay-container [role="menuitem"]',
      '.cdk-overlay-container [role="option"]',
      ".cdk-overlay-container button",
    ],
    temp_toggle: [
      'button[data-test-id="temp-chat-button"]',
      'button[aria-label*="Temporary chat" i]',
      '[mattooltip*="Temporary" i]',
    ],
    temp_on: [
      "chat-window.is-temporary-chat",
      'button[aria-label="Turn off temporary chat"]',
      ".temporary-chat-card",
      'button[data-test-id="temp-chat-button"][aria-pressed="true"]',
      ".temp-chat-on",
      '[data-test-id="temp-chat-banner"]',
    ],
    file_input: [
      'images-files-uploader input[type="file"]',
      'uploader input[type="file"]',
      'input[type="file"][data-test-id="hidden-file-input"]',
      'input[type="file"].hidden-file-input',
      'input[type="file"]',
    ],
    attachment: [
      '[data-test-id="file-preview"]',
      '[data-test-id="attachment-preview"]',
      '[data-test-id="image-preview"]',
      "uploader-file-preview",
      "file-preview",
      "image-preview",
      ".file-preview-chip",
    ],
    upload_busy: ['[role="progressbar"]', 'mat-progress-spinner', 'mat-progress-bar',
      '[data-test-id="upload-progress"]', 'uploader-file-preview[aria-busy="true"]'],
    notice: ['[role="alert"]', '[role="alertdialog"]', '[role="dialog"]',
      'mat-snack-bar-container', 'snack-bar-container', '[data-test-id="snackbar"]'],
    response: ["model-response", "response-container", ".model-response"],
    response_image: [
      "generated-image img",
      "single-image img",
      "img.image.loaded",
      'img[src*="googleusercontent.com"]',
    ],
    response_text: ["message-content", ".model-response-text", ".markdown"],
    thoughts: ["model-thoughts", '[data-test-id="thoughts-header-button"]', ".thoughts-container"],
    signin_link: ['a[href*="accounts.google.com/ServiceLogin"]', 'a[aria-label="Sign in"]'],
    overlay: [".cdk-overlay-container"],
    // the controls below were written into content.js before; here the probe reports them too
    new_chat: ['a[aria-label="New chat"]', 'button[aria-label="New chat"]'],
    temp_off: ['button[aria-label="Turn off temporary chat"]'],
    mode_button: ['button[data-test-id="bard-mode-menu-button"]', 'button[aria-label^="Open mode picker"]'],
    mode_item: ['[role="menuitemradio"]', '[role="menuitem"]', '[role="option"]', "button"],
    // the chip that switches the Images tool off (images_chip_on without its placeholder fallback: this one is pressed)
    images_off: [
      'button[aria-label="Deselect Images"]',
      'button[data-test-id="images-tool-chip"][aria-pressed="true"]',
      'toolbox-drawer button.is-selected[aria-label*="image" i]',
    ],
    reply_actions: ["message-actions"],
    redo_holder: ["regenerate-button"],
    redo_button: ['regenerate-button button[aria-label="Redo"]', "regenerate-button button", 'button[aria-label="Redo"]'],
    // the menu the Redo press opens: it sits inside the reply beside the button, not in the overlay layer
    redo_menu: ["regenerate-button gem-menu", 'regenerate-button [role="menu"]'],
    pic_holder: ["generated-image", "single-image", "img.image"],
    chat_pics: ['model-response img[src^="blob:"]'],
  };

  // text fallbacks, used only when no CSS candidate of the key matches:
  // elements of `tag` inside the regions `within` (selector keys; null = the whole page) whose
  // whitespace-collapsed text matches `re`
  const TEXT_MATCH = {
    images_chip: {within: ["overlay", "input_area"], tag: 'gem-menu-item, [role="menuitemcheckbox"], button', re: /^(create )?images?$/i},
    aspect_button: {within: ["input_area"], tag: "button", re: /aspect ratio/i},
    temp_toggle: {within: null, tag: "button", re: /temporary chat/i},
    // the row of the Redo menu (text only, so it has no entry in SELECTORS): at most 40 characters, ending in "Try again"
    redo_item: {within: null, tag: 'button, [role="menuitem"], [role="button"], gem-menu-item', re: /^.{0,31}try again$/i},
  };

  // the mode picker: the configured mode ("4 Hydrogen" = Everyday help) and what the button reads once it is picked
  const MODE_PICK = /hydrogen/i;
  const MODE_IS_PICKED = /everyday|hydrogen/i;

  // the editor's placeholder while the Images tool is selected (fallback of images_chip_on)
  const IMAGES_PLACEHOLDER = "Describe your image";

  // keys whose match must be visible on the page (the others may be hidden elements)
  const VISIBLE_KEYS = ["editor", "send", "stop", "tools_button", "images_chip", "images_chip_on",
    "aspect_button", "aspect_item", "temp_toggle", "signin_link", "new_chat", "temp_off", "mode_button", "images_off",
    "redo_menu"];

  // response_image candidates from this index on are generic: the caller also checks
  // isGeneratedImage(url) and a width of at least MIN_IMAGE_WIDTH
  const GENERIC_IMAGE_FROM = 3;
  const MIN_IMAGE_WIDTH = 200;

  const LIMITS = {
    BRIDGE_V: 1,
    TABS_MAX: 4,
    CHUNK_BYTES: 262144,
    NATIVE_MAX: 1048576,
    FILES_MAX: 10,
    FILE_MAX_BYTES: 20 * 1048576,
    JOB_FILES_BYTES: 60 * 1048576,
    FETCH_MAX: 64 * 1048576,
    TEXT_MAX: 20000,
    JOB_TIMEOUT_S: 600,
    QUEUE_TIMEOUT_S: 900,
    NAV_TIMEOUT_MS: 30000,
    UPLOAD_TIMEOUT_MS: 60000,
    TICK_MS: 250,
  };

  const ASPECTS = ["1:1", "9:16", "3:4", "4:3", "16:9"];
  const NOTES = ["temp_chat_not_found", "images_tool_not_found", "stop_not_seen", "sent_by_enter",
    "upload_by_paste", "upload_by_drop", "upload_by_input", "text_by_paste", "aspect_kept",
    "redo_not_found", "redo_exhausted", "mode_not_set", "temp_chat_stays", "chat_is_saved", "images_tool_stays",
    "aspect_not_shown", "redo_skipped", "redo_budget", "redo_no_time", "images_tool_unconfirmed", "images_tool_lost"];

  // What a reply without a picture says. The twin of classify_reply in smartplan.py: the same
  // phrases in the same order (limit first, then policy, then error), matched in lower case.
  // One step past the plain lists: a "can't" phrase that is only for now counts as an error (below).
  const REPLY_LIMIT = ["reached your limit", "reached the limit", "usage limit", "daily limit", "limit for image",
    "image generation limit", "try again tomorrow", "come back later", "quota",
    "too many requests", "too many image requests", "rate limit", "rate-limit", "slow down",
    "request limit", "reached your image", "run out of image", "out of credits", "limit resets",
    "limit will reset", "try again in ", "try again after ", "try again at ", "hit your limit",
    "hit the limit", "temporarily blocked", "unusual traffic"];
  const REPLY_POLICY = ["can't help with that", "cannot help with that", "can't create", "cannot create",
    "can't generate", "cannot generate", "unable to generate", "against my guidelines", "violat", "policy",
    "policies", "guidelines", "not able to help"];
  const REPLY_ERROR = ["encountered an error", "encountering an error", "hard time fulfilling", "something went wrong",
    "try again later"];

  // The policy phrases that name a rule: such a reply is a refusal whatever else it says.
  const REPLY_POLICY_HARD = ["against my guidelines", "violat", "policy", "policies", "guidelines"];
  // Wording that says "only for now" (the same words as _FOR_NOW_RE in gemweb.py). A short plain
  // "I can't generate images right now" is Google's side, not the prompt: it counts as an error
  // reply, so Try again is pressed and the run's health counts it.
  const REPLY_FOR_NOW = ["right now", "at the moment", "at this time", "temporar"];
  const REPLY_FOR_NOW_MAX = 400;  // only a short reply (HICCUP_MAX_CHARS in gemweb.py)

  // the typographic apostrophes a reply may use in "can't" (code points 2018, 2019 and 02BC; this file stays plain ASCII)
  const CURLY_APOSTROPHE = new RegExp("[" + String.fromCharCode(0x2018, 0x2019, 0x02bc) + "]", "g");

  // Whether a reply that holds a policy phrase is only a passing "not right now": short, for-now
  // wording, no phrase that names a rule, and not about "more images" (that reads as a usage limit,
  // which gemweb decides from the text: Try again stays unpressed for it).
  function onlyForNow(s) {
    return s.trim().length <= REPLY_FOR_NOW_MAX && REPLY_FOR_NOW.some(p => s.includes(p))
      && !REPLY_POLICY_HARD.some(p => s.includes(p)) && !s.includes("more image");
  }

  // "limit" (a usage limit: nothing more is asked of the page), "policy" (the prompt was refused),
  // "error" (Google's passing error text), else "text". A typographic apostrophe counts as a plain one.
  function classifyReply(text) {
    const s = String(text == null ? "" : text).toLowerCase().replace(CURLY_APOSTROPHE, "'").replace(/\s+/g, " ");
    if (REPLY_LIMIT.some(p => s.includes(p))) return "limit";
    if (REPLY_POLICY.some(p => s.includes(p))) return onlyForNow(s) ? "error" : "policy";
    if (REPLY_ERROR.some(p => s.includes(p))) return "error";
    return "text";
  }

  // Only an explicit duration is safe to interpret here. Clock times without a date or time zone
  // and phrases such as "a few minutes" use the caller's conservative default pause.
  function retryAfterSeconds(text) {
    const marker = /\b(?:try again (?:in|after)|wait(?: for)?|(?:limit|quota) (?:will )?resets? in)\s+/i;
    const rest = collapse(text).split(marker)[1];
    if (!rest) return 0;
    const unit = /^(\d+(?:\.\d+)?)\s*(days?|d|hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)\b/i;
    let left = rest, seconds = 0;
    for (let i = 0; i < 4; i++) {
      const match = unit.exec(left);
      if (!match) break;
      seconds += Number(match[1]) * ({d: 86400, h: 3600, m: 60, s: 1})[match[2][0].toLowerCase()];
      left = left.slice(match[0].length).replace(/^[,\s]+(?:and\s+)?/i, "");
    }
    return Number.isSafeInteger(Math.ceil(seconds)) ? Math.ceil(seconds) : 0;
  }

  // a picture the page holds inline (a data: link) goes into a result under this name plus its
  // number in the reply; the page copy (fetch) resolves it. The link itself never crosses the bridge.
  const PAGE_IMAGE = "page-image:";

  // probe: the only labels of controls outside the input area, the reply and the open menu that
  // are reported (whole value, case ignored). Everything else there is reported without any text.
  const HEADER_LABEL = new RegExp("^(temporary chat|new chat|open mode picker, currently [a-z0-9 .]{1,24}|main menu"
    + "|(expand|collapse|open|close) (menu|sidebar)|settings( (&|and) help)?|search( for chats)?)$", "i");
  // probe: a value that holds an address or names the account is never reported
  const PRIVATE_TEXT = /[^\s@]@[^\s@]|google account/i;
  const STAGES = ["queued", "tab", "navigated", "ready", "temporary", "tool", "aspect", "files", "typed",
    "send_attempted", "sent", "generating", "image", "done"];

  // all whitespace runs (also no-break and zero-width spaces) become one space, ends trimmed
  function collapse(text) {
    return String(text == null ? "" : text).replace(/[\u00a0\u200b\u200c\u200d\ufeff]/g, " ").replace(/\s+/g, " ").trim();
  }

  function clip(text, n) {
    const s = String(text == null ? "" : text);
    return s.length > n ? s.slice(0, n) : s;
  }

  // the largest candidate of a srcset (by its w or x descriptor), or src when there is none
  function bestSrc(src, srcset) {
    const plain = String(src || "");
    const set = String(srcset || "").trim();
    if (!set) return plain;
    let best = "", bestSize = -1;
    for (const part of set.split(/,\s+/)) {
      const bits = part.trim().split(/\s+/);
      if (!bits[0]) continue;
      const m = /^([0-9.]+)([wx])$/.exec(bits[1] || "1x");
      const size = m ? parseFloat(m[1]) * (m[2] === "x" ? 100000 : 1) : 0;
      if (size > bestSize) { best = bits[0]; bestSize = size; }
    }
    return best || plain;
  }

  // a generated picture is served from googleusercontent.com, or is a blob: or data: copy
  // (the caller also checks that it is at least MIN_IMAGE_WIDTH wide)
  function isGeneratedImage(url) {
    const s = String(url || "");
    if (/^(blob:|data:image\/)/i.test(s)) return true;
    const m = /^https:\/\/([^\/?#:@]+)(?::\d+)?(?:[\/?#]|$)/i.exec(s);
    if (!m) return false;
    const host = m[1].toLowerCase();
    return host === "googleusercontent.com" || host.endsWith(".googleusercontent.com");
  }

  // the hosts a picture or a hop of its address chain may be on (host name only, lower or upper case)
  function isPictureHost(host) {
    return /(^|\.)(googleusercontent\.com|usercontent\.google\.com)$/i.test(String(host || ""));
  }

  // the chat id: the path segment after /app/ ("" on a new chat page)
  function chatId(pathname) {
    const m = /\/app\/([A-Za-z0-9_-]+)/.exec(String(pathname || ""));
    return m ? m[1] : "";
  }

  // the only page a worker tab is ever sent to, built from the account number alone
  // (null: the browser's default account; 0..9: that account). Anything else gives null.
  function accountUrl(account) {
    const origin = ["https:", "", "gemini.google.com"].join("/");
    if (account === null || account === undefined) return origin + "/app";
    if (Number.isInteger(account) && account >= 0 && account <= 9) return origin + "/u/" + account + "/app";
    return null;
  }

  // base64 parts -> one Uint8Array
  function chunkJoin(parts) {
    const pieces = [];
    let total = 0;
    for (const part of parts || []) {
      const bin = atob(String(part || ""));
      const bytes = new Uint8Array(bin.length);
      for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
      pieces.push(bytes);
      total += bytes.length;
    }
    const out = new Uint8Array(total);
    let at = 0;
    for (const p of pieces) { out.set(p, at); at += p.length; }
    return out;
  }

  // bytes -> base64 strings of at most `size` raw bytes each (an empty input gives one empty part)
  function chunkSplit(bytes, size) {
    const step = Math.max(1, size | 0);
    const out = [];
    for (let at = 0; at < bytes.length || !out.length; at += step) {
      const piece = bytes.subarray(at, at + step);
      let bin = "";
      for (let i = 0; i < piece.length; i += 0x8000) {
        bin += String.fromCharCode.apply(null, piece.subarray(i, i + 0x8000));
      }
      out.push(btoa(bin));
      if (!bytes.length) break;
    }
    return out;
  }

  function hostOf(url) {
    const s = String(url || "");
    if (/^blob:/i.test(s)) return "blob:";
    if (/^data:/i.test(s)) return "data:";
    const m = /^[a-z][a-z0-9+.-]*:\/\/([^\/?#]*)/i.exec(s);
    return m ? m[1].replace(/^.*@/, "").toLowerCase() : "";
  }

  function pathStart(url, n) {
    const s = String(url || "");
    if (/^(blob:|data:)/i.test(s)) return "";
    const m = /^[a-z][a-z0-9+.-]*:\/\/[^\/?#]*([^?#]*)/i.exec(s);
    return clip(m ? m[1] : s.split(/[?#]/)[0], n);
  }

  // one node of a probe dump: short, no page text beyond 40 characters, no full URLs, and no value
  // that holds an address or names the account
  function nodeInfo(f) {
    const node = {d: f.d | 0, tag: clip(String(f.tag || "").toLowerCase(), 40)};
    const put = (key, value, n) => {
      const s = collapse(value);
      if (s && !PRIVATE_TEXT.test(s)) node[key] = clip(s, n);
    };
    put("id", f.id, 40);
    put("cls", f.cls, 60);
    put("aria", f.aria, 40);
    put("testid", f.testid, 60);
    put("role", f.role, 30);
    put("type", f.type, 30);
    put("text", f.text, 40);
    if (f.text_len > 0) node.text_len = f.text_len | 0;
    put("ph", f.ph, 40);
    put("tip", f.tip, 40);
    put("pressed", f.pressed, 10);
    if (f.disabled) node.disabled = true;
    if (f.hidden) node.hidden = true;
    if (f.href) put("href_host", hostOf(f.href) || "(same page)", 60);
    if (f.src) {
      put("src_host", hostOf(f.src) || "(same page)", 60);
      put("src_path", pathStart(f.src, 24), 24);
    }
    node.kids = f.kids | 0;
    return node;
  }

  const api = {
    SELECTORS, TEXT_MATCH, IMAGES_PLACEHOLDER, VISIBLE_KEYS, GENERIC_IMAGE_FROM, MIN_IMAGE_WIDTH,
    LIMITS, ASPECTS, NOTES, STAGES, PAGE_IMAGE, HEADER_LABEL, PRIVATE_TEXT, MODE_PICK, MODE_IS_PICKED,
    REPLY_LIMIT, REPLY_POLICY, REPLY_ERROR, REPLY_POLICY_HARD, REPLY_FOR_NOW, REPLY_FOR_NOW_MAX, classifyReply, retryAfterSeconds, isPictureHost,
    collapse, clip, bestSrc, isGeneratedImage, chatId, accountUrl, chunkJoin, chunkSplit, nodeInfo, hostOf,
  };
  root.GEMWEB_SEL = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof globalThis !== "undefined" ? globalThis : this);
