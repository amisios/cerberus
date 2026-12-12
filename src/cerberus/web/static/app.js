// Light / dark switch in the header: Auto (follow the system) → Light → Dark. The choice is a cookie, so the
// server renders the next page in it straight away (no flash of the other theme).
(function () {
  const LABELS = { auto: "◐ Auto", light: "☀︎ Light", dark: "☾ Dark" };
  const COLORS = { light: "#ffffff", dark: "#1f1f1f" };
  document.addEventListener("click", function (e) {
    const b = e.target.closest("[data-theme-switch]");
    if (!b) return;
    const order = ["auto", "light", "dark"];
    const next = order[(order.indexOf(b.dataset.themeNow || "auto") + 1) % order.length];
    const root = document.documentElement;
    if (next === "auto") {
      delete root.dataset.theme;
      document.cookie = "theme=; path=/; max-age=0; samesite=strict";
    } else {
      root.dataset.theme = next;
      document.cookie = "theme=" + next + "; path=/; max-age=31536000; samesite=strict";
    }
    b.dataset.themeNow = next;
    b.textContent = LABELS[next];
    const dark = next === "dark" || (next === "auto" && window.matchMedia("(prefers-color-scheme: dark)").matches);
    document.querySelectorAll('meta[name="theme-color"]').forEach(function (m) {
      m.removeAttribute("media");
      m.setAttribute("content", dark ? COLORS.dark : COLORS.light);
    });
  });
})();

// Tag fields take several tags, separated by spaces (or commas); project fields take several note names, separated
// by commas (names may have spaces). A browser's suggestion list matches the whole field, so after the first one it
// would stop helping: the options are rebuilt to "what's typed so far + one more", leaving out what's there already.
(function () {
  const all = {};
  function suggest(input) {
    const list = document.getElementById(input.getAttribute("list"));
    if (!list) return;
    if (!all[list.id]) all[list.id] = Array.from(list.options).map(function (o) { return o.value; });
    const value = input.value;
    const names = input.hasAttribute("data-projects");
    const cut = names ? value.lastIndexOf(",") : Math.max(value.lastIndexOf(" "), value.lastIndexOf(","));
    const before = cut >= 0 ? value.slice(0, cut + 1) + (names ? " " : "") : "";
    const have = new Set(before.split(names ? /,/ : /[\s,]+/).map(function (t) { return t.trim().toLowerCase(); })
      .filter(Boolean));
    list.replaceChildren.apply(list, all[list.id].filter(function (t) { return !have.has(t.toLowerCase()); })
      .map(function (t) { const o = document.createElement("option"); o.value = before + t; return o; }));
  }
  ["input", "focusin"].forEach(function (ev) {
    document.addEventListener(ev, function (e) {
      if (e.target.matches && e.target.matches("input[data-tags][list], input[data-projects][list]")) suggest(e.target);
    });
  });
})();

// Details panel: filled by htmx (task rows) or by calendar.js; closed with × or Escape.
(function () {
  const panel = () => document.getElementById("details-panel");

  window.cbShowPanel = function (html) {
    const p = panel();
    if (!p) return;
    if (html !== undefined) document.getElementById("details-body").innerHTML = html;
    p.hidden = false;
  };

  window.cbHidePanel = function () {
    const p = panel();
    if (p) p.hidden = true;
  };

  document.addEventListener("htmx:afterSwap", function (e) {
    if (e.detail && e.detail.target && e.detail.target.id === "details-body") window.cbShowPanel();
  });

  document.addEventListener("htmx:responseError", function (e) {
    if (e.detail && e.detail.xhr && e.detail.xhr.status === 401) window.location.href = "/login";
  });

  document.addEventListener("click", function (e) {
    if (e.target.closest("[data-close-details]")) window.cbHidePanel();
  });

  document.addEventListener("keydown", function (e) {
    if (e.key === "Escape") window.cbHidePanel();
    if (e.key === "Enter" && e.target.matches && e.target.matches("[hx-get][tabindex]")) e.target.click();
  });
})();

// Keep my place: a button press sends its form, the server makes the change and sends the browser back to the page,
// which would start at the top. So the scroll position is noted when a form is sent, and when the same page comes
// back with the server's message (within a minute) it scrolls there again. The calendar also reopens on the month or
// week it showed (calendar.js reads cbReturning) and restores the position itself once it has drawn.
(function () {
  const KEY = "cerberus.place";
  const url = new URL(window.location.href);
  let saved = null;
  try {
    saved = JSON.parse(window.sessionStorage.getItem(KEY) || "null");
    window.sessionStorage.removeItem(KEY);
  } catch (e) {
    saved = null;
  }
  window.cbReturning = !!(saved && saved.path === url.pathname && url.searchParams.has("msg") &&
    Date.now() - saved.at < 60000);
  window.cbRestoreScroll = function () {
    if (window.cbReturning && saved.y > 0) window.scrollTo(0, saved.y);
  };
  if (!document.getElementById("calendar")) window.cbRestoreScroll();

  document.addEventListener("submit", function (e) {
    const form = e.target;
    if (!(form instanceof HTMLFormElement) || form.method !== "post") return;
    try {
      window.sessionStorage.setItem(KEY, JSON.stringify({
        path: window.location.pathname, y: Math.round(window.scrollY), at: Date.now() }));
    } catch (err) { /* private mode: the page just starts at the top */ }
  });

  // the message: × closes it, it fades by itself (not while the pointer is on it); and it leaves the address, so a
  // reload or a bookmark doesn't show it again
  const box = document.querySelector("main > .msg");
  if (box) {
    const hide = function () { box.classList.add("fading"); setTimeout(function () { box.remove(); }, 400); };
    let timer = setTimeout(hide, 10000);
    box.addEventListener("mouseenter", function () { clearTimeout(timer); });
    box.addEventListener("mouseleave", function () { timer = setTimeout(hide, 4000); });
    box.querySelector("[data-close-msg]").addEventListener("click", hide);
  }
  if (url.searchParams.has("msg")) {
    url.searchParams.delete("msg");
    window.history.replaceState(window.history.state, "", url.pathname + url.search + url.hash);
  }
})();

// Back to where I was (8 Dec). Following a link and coming back (the browser's back, a reload, or a page's "←" link)
// returns to the same page — the same filters and tab — at the same spot: the card or row I clicked is put back where
// it was on screen (or, if it's gone, the same scroll height). Positions are kept per page address in this tab.
// The "←" links (data-back="mail" | "incoming" | …) go to the list I came from: with the browser's back when that
// list is the page just before (instant, exactly as it was), otherwise to its remembered address (e.g. the Filter
// with its period and search), and the spot is restored there.
(function () {
  const SPOTS = "cerberus.spots", HERE = "cerberus.here", CAME = "cerberus.came_from", RET = "cerberus.returning";
  const LISTS = { "/mail": "mail", "/incoming": "incoming", "/tasks": "tasks", "/recurring": "recurring",
                  "/accounts": "accounts", "/calendar": "calendar", "/backups": "backups" };
  const KEEP = 40;
  const store = window.sessionStorage;
  function get(key, fallback) {
    try {
      const v = store.getItem(key);
      return v === null ? fallback : JSON.parse(v);
    } catch (e) {
      return fallback;
    }
  }
  function put(key, value) {
    try { store.setItem(key, JSON.stringify(value)); } catch (e) { /* private mode: no memory, pages start on top */ }
  }
  function addr(href) {        // a page's address: path and query, without the one-off message
    const u = new URL(href || window.location.href, window.location.href);
    u.searchParams.delete("msg");
    return u.pathname + u.search;
  }

  const here = addr();
  const calendar = !!document.getElementById("calendar");
  const nav = (window.performance && performance.getEntriesByType) ? performance.getEntriesByType("navigation")[0] : null;
  const how = nav ? nav.type : "navigate";

  // where I came from in this tab (a reload doesn't count). A page shown again after a press (the server sends the
  // browser back to it, with a message) is a new step: the page before is no longer just one step back.
  const pressed = !!nav && (nav.redirectCount > 0 || new URL(nav.name, window.location.href).searchParams.has("msg"));
  const last = pressed ? null : get(HERE, null);
  if (last !== here) {
    put(CAME, last);
    put(HERE, here);
  }
  const list = LISTS[window.location.pathname];
  if (list) put("cerberus.list." + list, here);

  function measure(clicked) {
    const s = { y: Math.round(window.scrollY), at: Date.now() };
    const anchor = clicked && clicked.closest("[id]");
    if (anchor && anchor !== document.body && anchor.tagName !== "MAIN") {
      s.anchor = anchor.id;
      s.offset = Math.round(anchor.getBoundingClientRect().top);
    }
    return s;
  }
  function save(s) {
    const spots = get(SPOTS, {});
    spots[here] = s;
    const keys = Object.keys(spots).sort(function (a, b) { return spots[b].at - spots[a].at; });
    keys.slice(KEEP).forEach(function (k) { delete spots[k]; });
    put(SPOTS, spots);
  }

  function restore() {
    const s = get(SPOTS, {})[here];
    if (!s) return;
    const el = s.anchor ? document.getElementById(s.anchor) : null;
    if (el) window.scrollTo(0, window.scrollY + el.getBoundingClientRect().top - s.offset);
    else window.scrollTo(0, s.y);
  }

  if (!calendar) {
    if ("scrollRestoration" in window.history) window.history.scrollRestoration = "manual";
    const returning = get(RET, null) === here;
    if (returning) store.removeItem(RET);
    if (returning || how === "back_forward" || (how === "reload" && !window.cbReturning)) {
      restore();
      window.addEventListener("load", restore);            // once late parts (pictures) have their size
    }
  }

  // the "←" links point at the remembered address of their list (so hovering and a new tab show it too)
  document.querySelectorAll("a[data-back]").forEach(function (a) {
    const target = get("cerberus.list." + a.dataset.back, null);
    if (target) a.setAttribute("href", target);
  });

  let leaving = null;      // the spot when a link was clicked here: the page is left because of that click
  document.addEventListener("click", function (e) {
    const a = e.target.closest && e.target.closest("a[href]");
    if (!a || e.defaultPrevented) return;
    leaving = measure(a);
    save(leaving);
    if (!a.dataset.back || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    const target = get("cerberus.list." + a.dataset.back, null);
    e.preventDefault();
    if (target && get(CAME, null) === target && window.history.length > 1) {
      window.history.back();                             // the list is the page just before: exactly as it was
      return;
    }
    const url = target || a.getAttribute("href");
    put(RET, addr(url));
    window.location.href = url;
  });

  // a press sends a form and comes back to this page: the page before is no longer just one step back
  document.addEventListener("submit", function (e) {
    if (e.target instanceof HTMLFormElement && e.target.method === "post") put(HERE, null);
  });
  window.addEventListener("pagehide", function () {
    save(leaving && Date.now() - leaving.at < 3000 ? leaving : measure(null));
    leaving = null;
  });
  window.addEventListener("pageshow", function () { leaving = null; });   // back from the browser's memory
})();
