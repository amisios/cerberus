// The "New" form: shows only the parts that fit the chosen type and repeat (elements marked .cond with
// data-kind / data-repeat), and fills in what follows from the first date. Hidden parts are disabled, so they
// aren't sent. The server checks everything again; the preview (htmx) shows exactly what will be written.
(function () {
  const form = document.getElementById("new-form");
  if (!form) return;
  const MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September",
                  "October", "November", "December"];
  const CODES = ["SU", "MO", "TU", "WE", "TH", "FR", "SA"];   // Date.getDay(): 0 = Sunday
  const UNITS = {DAILY: ["day", "days"], WEEKLY: ["week", "weeks"], MONTHLY: ["month", "months"],
                 YEARLY: ["year", "years"]};
  const q = (s) => form.querySelector(s);
  const qa = (s) => form.querySelectorAll(s);
  // once you pick weekdays or "the nth weekday" yourself, the first date no longer changes them
  let ownDays = !!q("input[name=weekdays]:checked");
  let ownNth = !!q("input[name=monthly][value=weekday]:checked");

  function state() {
    const k = q("input[name=kind]:checked");
    return {kind: k ? k.value : "event", repeat: q("select[name=repeat]").value};
  }

  function fits(el, s) {
    const k = el.dataset.kind, r = el.dataset.repeat;
    if (k && k.split(" ").indexOf(s.kind) < 0) return false;
    if (r) {
      const opts = r.split(" ");
      if (opts.indexOf(s.repeat ? "series" : "once") < 0 && opts.indexOf(s.repeat) < 0) return false;
    }
    return true;
  }

  function firstDate() {
    const v = q("input[name=day]").value;
    if (!/^\d{4}-\d{2}-\d{2}$/.test(v)) return null;
    const p = v.split("-").map(Number);
    return new Date(p[0], p[1] - 1, p[2]);
  }

  function update() {
    const s = state();
    qa(".cond").forEach(function (el) {
      const on = fits(el, s);
      el.hidden = !on;
      el.style.display = on ? "" : "none";       // gone, not greyed out, whatever the stylesheet says
      if (el.tagName === "FIELDSET") el.disabled = !on;
    });
    q("input[name=day]").required = !(s.kind === "task" && !s.repeat);
    const unit = UNITS[s.repeat];
    if (unit) {
      const n = parseInt(q("input[name=interval]").value || "1", 10);
      q("[data-unit]").textContent = n === 1 ? unit[0] : unit[1];
    }
    const d = firstDate();
    if (!d) return;
    const code = CODES[d.getDay()];
    q("[data-dom]").textContent = d.getDate();
    q("[data-yday]").textContent = d.getDate() + " " + MONTHS[d.getMonth()];
    if (s.repeat === "WEEKLY" && !ownDays) {
      qa("input[name=weekdays]").forEach(function (c) { c.checked = c.value === code; });
    }
    if (!ownNth) {
      // the last such weekday of its month → "last" (e.g. Fri 27 Nov is the fourth and the last Friday)
      const monthDays = new Date(d.getFullYear(), d.getMonth() + 1, 0).getDate();
      const nth = d.getDate() + 7 > monthDays ? -1 : Math.floor((d.getDate() - 1) / 7) + 1;
      q("select[name=nth]").value = String(nth);
      q("select[name=nthday]").value = code;
    }
  }

  // capture phase: runs before htmx collects the values for the preview
  form.addEventListener("change", function (e) {
    const t = e.target;
    if (t.name === "weekdays") ownDays = true;
    if (t.name === "nth" || t.name === "nthday") {
      ownNth = true;
      q("input[name=monthly][value=weekday]").checked = true;
    }
    if (t.name === "until" && t.value) q("input[name=ends][value=on]").checked = true;
    update();
  }, true);
  form.addEventListener("input", function (e) {
    if (e.target.name === "interval" || e.target.name === "day") update();
  }, true);
  // a fresh form starts in the zone the Calendar is shown in (calendar.js keeps it), e.g. while travelling
  const tz = q("select[name=tz]");
  if (tz && tz.hasAttribute("data-follow-calendar")) {
    let saved = null;
    try { saved = window.localStorage.getItem("cerberus.tz"); } catch (e) { /* none */ }
    if (saved && saved !== tz.value && [...tz.options].some((o) => o.value === saved)) {
      tz.value = saved;
      tz.dispatchEvent(new Event("change", {bubbles: true}));    // the preview follows
    }
  }
  update();
})();
