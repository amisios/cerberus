// The Calendar tab: FullCalendar, month view first (Google Calendar style).
// The server converts times into the chosen zone; FullCalendar runs in "UTC" so the browser
// doesn't shift them again. "now" (today's highlight, the red line) is computed in the chosen zone.
(function () {
  function store(key, value) {
    try {
      if (value === undefined) return window.localStorage.getItem(key);
      window.localStorage.setItem(key, value);
    } catch (e) {
      return null;
    }
    return null;
  }

  function nowIn(tz) {
    try {
      const s = new Intl.DateTimeFormat("sv-SE", {
        timeZone: tz, year: "numeric", month: "2-digit", day: "2-digit",
        hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false,
      }).format(new Date());
      return s.replace(" ", "T");
    } catch (e) {
      return new Date().toISOString().slice(0, 19);
    }
  }

  // from=calendar: a press in the panel comes back to the calendar; hover=1: the hover card without buttons
  function detailsUrl(ev, hover) {
    const p = ev.extendedProps || {};
    return "/details/" + encodeURIComponent(p.tid) + "?from=calendar&occ=" + encodeURIComponent(p.occ || "") +
      (hover ? "&hover=1" : "");
  }

  // Place the hover card next to the mouse so it fits on screen: below/right by default,
  // flipped above or to the left when there isn't room, and never past the screen edges.
  function placeCard(card, mx, my) {
    const pad = 8, gap = 12;
    card.style.visibility = "hidden";
    card.hidden = false;
    card.style.left = "0px";
    card.style.top = "0px";
    const r = card.getBoundingClientRect();
    const vw = document.documentElement.clientWidth, vh = document.documentElement.clientHeight;
    let x = mx + gap;
    if (x + r.width > vw - pad) x = mx - gap - r.width;
    x = Math.max(pad, Math.min(x, vw - r.width - pad));
    let y = my + gap;
    if (y + r.height > vh - pad) y = my - gap - r.height;
    y = Math.max(pad, Math.min(y, vh - r.height - pad));
    card.style.left = x + "px";
    card.style.top = y + "px";
    card.style.visibility = "";
  }

  function isoDay(d) { return d.toISOString().slice(0, 10); } // the calendar runs in "UTC": these are its days

  async function fetchDetails(ev, hover) {
    const r = await fetch(detailsUrl(ev, hover), { credentials: "same-origin", headers: { "HX-Request": "true" } });
    if (r.status === 401) { window.location.href = "/login"; return ""; }
    return r.text(); // server-rendered, escaped HTML
  }

  document.addEventListener("DOMContentLoaded", function () {
    const el = document.getElementById("calendar");
    const tzSel = document.getElementById("tz");
    const card = document.getElementById("hover-card");
    const goTo = document.getElementById("goto");
    const notes = el.dataset.obsidian === "1"; // day numbers and week numbers open the notes in Obsidian
    const canHover = window.matchMedia && window.matchMedia("(hover: hover)").matches;
    const savedTz = store("cerberus.tz");
    if (savedTz && [...tzSel.options].some((o) => o.value === savedTz)) tzSel.value = savedTz;
    const savedView = store("cerberus.view") || "dayGridMonth";
    // back from a button press (app.js): the month or week shown before; opened normally: today
    let savedDate = null;
    try { savedDate = window.cbReturning ? window.sessionStorage.getItem("cerberus.date") : null; } catch (e) { /* none */ }
    let hoverToken = 0;
    let placeRestored = false;

    const cal = new FullCalendar.Calendar(el, {
      initialView: savedView,
      ...(savedDate ? { initialDate: savedDate } : {}),
      timeZone: "UTC",
      now: () => nowIn(tzSel.value),
      firstDay: 1,
      height: "auto",
      nowIndicator: true,
      dayMaxEvents: true,
      weekNumbers: notes,
      navLinks: notes,
      navLinkHint: "Open the Obsidian note of $0",
      navLinkDayClick: function (d) { window.location.href = "/obsidian/daily?day=" + isoDay(d); },
      navLinkWeekClick: function (d) { window.location.href = "/obsidian/weekly?day=" + isoDay(d); },
      headerToolbar: { left: "prev,next today", center: "title", right: "dayGridMonth,timeGridWeek,timeGridDay" },
      // text arrows: FullCalendar's arrow icons are a data: font, which the page's security policy blocks
      buttonIcons: false,
      buttonText: { prev: "‹", next: "›", today: "Today", month: "Month", week: "Week", day: "Day" },
      eventTimeFormat: { hour: "2-digit", minute: "2-digit", hour12: false },
      slotLabelFormat: { hour: "2-digit", minute: "2-digit", hour12: false },
      scrollTime: "08:00:00",
      events: function (info, success, failure) {
        const url = "/api/calendar?start=" + encodeURIComponent(info.startStr) + "&end=" +
          encodeURIComponent(info.endStr) + "&tz=" + encodeURIComponent(tzSel.value);
        fetch(url, { credentials: "same-origin" })
          .then((r) => {
            if (r.status === 401) { window.location.href = "/login"; return []; }
            return r.ok ? r.json() : Promise.reject(r.status);
          })
          .then(success)
          .catch(failure);
      },
      datesSet: function (info) {
        store("cerberus.view", info.view.type);
        try { window.sessionStorage.setItem("cerberus.date", isoDay(info.view.currentStart)); } catch (e) { /* none */ }
        // the Obsidian buttons follow the shown day / week: today if it's in view, else the view's first day
        const first = isoDay(info.view.currentStart);
        const last = isoDay(info.view.currentEnd);
        const today = nowIn(tzSel.value).slice(0, 10); // nowIn gives "YYYY-MM-DDTHH:MM:SS"
        const day = today >= first && today < last ? today : first;
        if (goTo) goTo.value = day;
        for (const [id, kind] of [["daily-note", "daily"], ["weekly-note", "weekly"]]) {
          const a = document.getElementById(id);
          if (a) a.href = "/obsidian/" + kind + "?day=" + day;
        }
      },
      loading: function (busy) {
        // the page's height is known once the first events are drawn: then back to where the press was made
        if (busy || placeRestored) return;
        placeRestored = true;
        window.requestAnimationFrame(function () { if (window.cbRestoreScroll) window.cbRestoreScroll(); });
      },
      eventMouseEnter: function (arg) {
        if (!canHover) return;
        const token = ++hoverToken;
        fetchDetails(arg.event, true).then((html) => {
          if (token !== hoverToken) return;
          card.innerHTML = html;
          placeCard(card, arg.jsEvent.clientX, arg.jsEvent.clientY);
        });
      },
      eventMouseLeave: function () { hoverToken++; card.hidden = true; },
      eventClick: function (arg) {
        arg.jsEvent.preventDefault();
        hoverToken++;
        card.hidden = true;
        fetchDetails(arg.event, false).then((html) => window.cbShowPanel(html));
      },
    });
    cal.render();

    if (goTo) goTo.addEventListener("change", function () { if (goTo.value) cal.gotoDate(goTo.value); });

    tzSel.addEventListener("change", function () {
      store("cerberus.tz", tzSel.value);
      cal.refetchEvents();
      cal.render();
    });
  });
})();
