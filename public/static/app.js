"use strict";
const $ = (id) => document.getElementById(id);
const uniq = (list) => [...new Set(list)];

function fill(select, items, first) {
  select.replaceChildren(...(first ? [new Option(first, "")] : []),
    ...items.map((i) => (Array.isArray(i) ? new Option(i[0], i[1]) : new Option(i, i))));
}

const wait = (ms) => new Promise((done) => setTimeout(done, ms));

// Sends a request again when the site is busy. The waits grow and differ, so 500 phones do not return together.
async function send(url, options, tries = 6, busy = () => {}) {
  for (let n = 1; ; n += 1) {
    try {
      const r = await fetch(url, { ...options, headers: { Accept: "application/json", ...options.headers } });
      if (n >= tries || ![429, 502, 503, 504].includes(r.status)) return r;
    } catch (e) {
      if (n >= tries) throw e;
    }
    busy();
    await wait(Math.min(8000, 400 * 2 ** n) * (0.5 + Math.random() / 2));
  }
}

// Follows this device's location from the moment the page opens and keeps improving it.
// onChange(place, problem) runs after every reading or error.
function follow(onChange) {
  let readings = [];
  let problem = "";
  let watch = null;
  let started = 0;
  const add = (p) => {
    const { latitude, longitude, accuracy } = p.coords;
    readings.push({ latitude, longitude, accuracy, at: Date.now() });
    problem = "";
    onChange(me.best(), "");
  };
  const fail = (e) => {
    if (e.code === e.PERMISSION_DENIED) {
      problem = "Location is blocked. Tap the icon beside the web address, allow Location, then try again.";
      me.stop();
    } else if (!readings.length) {
      problem = e.code === e.POSITION_UNAVAILABLE
        ? "This device could not find its location. Turn on GPS on a phone, or Location services in the settings of a laptop."
        : "Still looking. Turn on GPS, connect to Wi-Fi if you can, and move near a window.";
    }
    if (problem) onChange(me.best(), problem);
  };
  const me = {
    // The most accurate recent reading, or the last one if the device has been still.
    best() {
      const recent = readings.filter((r) => Date.now() - r.at < 30000);
      if (!recent.length) return readings[readings.length - 1] || null;
      return recent.reduce((x, y) => (y.accuracy <= x.accuracy ? y : x));
    },
    // For a classroom: all good readings together, trusting accurate ones more.
    average() {
      if (!readings.length) return null;
      const accuracy = Math.min(...readings.map((r) => r.accuracy));
      const good = readings.filter((r) => r.accuracy <= accuracy * 1.5);
      const weight = (r) => 1 / Math.max(r.accuracy, 1) ** 2;
      const total = good.reduce((sum, r) => sum + weight(r), 0);
      const mean = (key) => good.reduce((sum, r) => sum + r[key] * weight(r), 0) / total;
      return { latitude: mean("latitude"), longitude: mean("longitude"), accuracy };
    },
    start() {
      me.stop();
      readings = [];
      problem = "";
      started = Date.now();
      if (!window.isSecureContext) problem = "Location works only on an https link. Open the site with https.";
      else if (!navigator.geolocation) problem = "This browser cannot share a location. Open the link in Chrome or Safari.";
      if (problem) return onChange(null, problem);
      watch = navigator.geolocation.watchPosition(add, fail, { enableHighAccuracy: true, maximumAge: 0, timeout: 20000 });
      // A quick first answer from Wi-Fi, for devices where GPS is slow or missing.
      navigator.geolocation.getCurrentPosition(add, () => {}, { enableHighAccuracy: false, maximumAge: 15000, timeout: 10000 });
      return undefined;
    },
    stop() {
      if (watch !== null) navigator.geolocation.clearWatch(watch);
      watch = null;
    },
    // Waits for a good reading, but not longer than needed.
    async settle(goal, patience, limit) {
      if (watch === null) me.start();
      for (;;) {
        const waited = Date.now() - started;
        const place = me.best();
        if (place && (place.accuracy <= goal || waited > patience)) return place;
        if (watch === null || waited > limit) throw new Error(problem || "Your location was not found. Turn on GPS, move near a window and try again.");
        await wait(250);
      }
    },
  };
  // Start again by itself when the person allows location after blocking it.
  if (navigator.permissions) {
    navigator.permissions.query({ name: "geolocation" }).then((state) => {
      state.addEventListener("change", () => { if (state.state === "granted" && watch === null) me.start(); });
    }).catch(() => {});
  }
  return me;
}

// Printing the permanent QR code
document.querySelectorAll("[data-print]").forEach((b) => b.addEventListener("click", () => window.print()));

// Popups
document.querySelectorAll("button[data-open]").forEach((b) => b.addEventListener("click", () => $(b.dataset.open).showModal()));
document.querySelectorAll("[data-close]").forEach((b) => b.addEventListener("click", () => b.closest("dialog").close()));
document.querySelectorAll("dialog[data-show]").forEach((d) => d.showModal());

document.querySelectorAll("form[data-confirm]").forEach((f) =>
  f.addEventListener("submit", (e) => { if (!window.confirm(f.dataset.confirm)) e.preventDefault(); }));

// Add student: the RHN ID is often the email
if ($("rhn-same")) {
  const copy = () => {
    $("rhn").readOnly = $("rhn-same").checked;
    if ($("rhn-same").checked) $("rhn").value = $("email").value;
  };
  $("email").addEventListener("input", copy);
  $("rhn-same").addEventListener("change", () => { if (!$("rhn-same").checked) $("rhn").value = ""; copy(); });
  copy();
}

// Classroom location, found again every time attendance is taken
if ($("place")) {
  const status = $("place-status");
  const help = $("place-help");
  const form = $("place").closest("form");
  let byHand = false;
  const say = (text, kind, more = "") => {
    status.textContent = text;
    status.className = `place-line ${kind}`;
    help.textContent = more;
    help.hidden = !more;
  };
  const mapLink = () => {
    const ok = $("lat").value && $("lng").value;
    $("place-map").hidden = !ok;
    if (ok) $("place-map").href = `https://www.google.com/maps?q=${encodeURIComponent(`${$("lat").value},${$("lng").value}`)}`;
  };
  const place = follow((best, problem) => {
    if (byHand) return;
    if (!best) return say(problem, "bad");
    const c = place.average();
    const metres = Math.round(c.accuracy);
    $("lat").value = c.latitude.toFixed(6);
    $("lng").value = c.longitude.toFixed(6);
    $("accuracy").value = metres;
    mapLink();
    if (metres <= 50) return say(`Location found, accurate to ${metres} m.`, "good");
    return say(`Location found, but only accurate to ${metres} m.`, "bad",
      "This is common on laptops, which have no GPS. For an exact location, open this page on your phone in the classroom, or enter the location by hand below.");
  });
  const find = () => {
    byHand = false;
    // Never start with a location left over from an earlier class.
    ["lat", "lng", "accuracy"].forEach((id) => { $(id).value = ""; });
    mapLink();
    say("Finding your location…", "");
    place.start();
  };
  $("place-again").addEventListener("click", find);
  // Google Maps copies "13.010500, 80.235400" as one piece of text
  const typed = () => {
    const m = $("lat").value.match(/^\s*\(?\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*\)?\s*$/);
    if (m) [, $("lat").value, $("lng").value] = m;
    byHand = true;
    place.stop();
    $("accuracy").value = "";
    mapLink();
    say("Using the location you entered.", "good");
  };
  $("lat").addEventListener("input", typed);
  $("lng").addEventListener("input", typed);
  form.addEventListener("submit", (e) => {
    if (form.elements.mode.value !== "geo") return;
    if ($("lat").value && $("lng").value) return;
    e.preventDefault();
    say(status.classList.contains("bad") ? status.textContent : "Still finding your location. Wait a moment, then try again.", "bad",
      "You can also enter the location by hand below.");
  });
  // The location is asked for only when Geo location is chosen.
  const chosen = () => (form.elements.mode.value === "geo" ? find() : place.stop());
  form.querySelectorAll("[name=mode]").forEach((m) => m.addEventListener("change", chosen));
  if (form.elements.mode.value === "geo") find();
}

// Running class: take the location from this device, usually the teacher's phone
if ($("move")) {
  const place = follow(() => {});
  $("move").addEventListener("submit", async (e) => {
    e.preventDefault();
    const button = $("move").querySelector("button");
    button.disabled = true;
    $("move-status").textContent = "Finding your location…";
    try {
      place.start();
      await place.settle(10, 12000, 25000);
      const c = place.average();
      $("move").elements.lat.value = c.latitude;
      $("move").elements.lng.value = c.longitude;
      $("move").elements.accuracy.value = c.accuracy;
      $("move").submit();
    } catch (err) {
      $("move-status").textContent = err.message;
      button.disabled = false;
    }
  });
}

// The changing QR code. The server sends the codes before their turn, so each one appears exactly on time
// and stays for its full time, even if an update is late.
function rotating() {
  const codes = new Map();
  let shown = null;
  let rotate = 7000;
  let ahead = null;        // server clock minus this page's clock
  let doubt = Infinity;    // how wrong "ahead" can be
  const tick = () => {
    const now = performance.now() + ahead;
    const id = Math.floor(now / rotate);
    const code = ahead === null ? null : codes.get(id);
    $("qr").classList.toggle("wait", !code);
    if (code) {
      if (shown !== id) {
        $("qr").innerHTML = code.qr;
        $("qr").dataset.link = code.link;
        shown = id;
      }
      const left = (id + 1) * rotate - now;
      $("timer").textContent = `Scan now. New code in ${Math.ceil(left / 1000)}`;
      $("bar").style.transform = `scaleX(${left / rotate})`;
    } else {
      $("timer").textContent = "Getting the next code…";
      $("bar").style.transform = "scaleX(0)";
    }
    codes.forEach((c, old) => { if (old < id) codes.delete(old); });
    requestAnimationFrame(tick);
  };
  requestAnimationFrame(tick);
  return (d, asked) => {
    const half = (performance.now() - asked) / 2;
    const guess = d.now - asked - half;
    // Keep the best measurement, unless a new one proves that a clock has moved (the laptop slept).
    if (half < doubt || Math.abs(guess - ahead) > half + doubt) { ahead = guess; doubt = half; }
    rotate = d.rotate;
    d.codes.forEach((c) => codes.set(c.id, c));
  };
}

// Live QR code and roster
if ($("live") && $("live").dataset.open === "1") {
  const showCodes = $("timer") ? rotating() : null;
  const refresh = async () => {
    try {
      const asked = performance.now();
      const r = await fetch($("live").dataset.url, { signal: AbortSignal.timeout ? AbortSignal.timeout(10000) : undefined });
      if (!r.ok || r.redirected) throw new Error("bad response");
      const d = await r.json();
      if (!d.left) return window.location.reload();
      $("offline").hidden = true;
      if (showCodes) {
        showCodes(d, asked);
        const total = Number($("live").dataset.total);
        const present = Object.keys(d.marks).length;
        $("waiting").textContent = d.waiting;
        $("absent").textContent = total - present;
        $("percent").textContent = `${total ? Math.round((100 * present) / total) : 0}%`;
      } else if ($("qr").dataset.link !== d.link) { $("qr").innerHTML = d.qr; $("qr").dataset.link = d.link; }
      $("closing").textContent = d.no_end ? "Open until you close it" : `Closes in ${Math.floor(d.left / 60)}:${String(d.left % 60).padStart(2, "0")}`;
      $("present").textContent = Object.keys(d.marks).length;
      document.querySelectorAll("tr[data-student]").forEach((row) => {
        const m = d.marks[row.dataset.student];
        const status = row.querySelector(".status");
        status.textContent = m ? "Present" : "Absent";
        status.classList.toggle("ok", Boolean(m));
        const details = row.querySelector(".details");
        details.textContent = m ? `${m.at}, ${m.how} ` : "";
        if (m && m.flag) {
          const flag = document.createElement("strong");
          flag.className = "flag";
          flag.textContent = m.flag;
          details.append(flag);
        }
        row.querySelector("input[name=to]").value = m ? "absent" : "present";
        row.querySelector("button").textContent = m ? "Mark absent" : "Mark present";
      });
    } catch {
      $("offline").hidden = false;
    }
    setTimeout(refresh, showCodes ? 2000 : 3000);
  };
  refresh();
}

// Student page
if ($("student")) {
  const all = JSON.parse($("students").textContent);
  const inDept = () => all.filter((s) => s.dept === $("dept").value);
  const names = () => fill($("name"), inDept().filter((s) => s.section === $("section").value)
    .map((s) => [`${s.name} (${s.roll})`, s.id]), "Choose your name");
  const sections = () => {
    const list = uniq(inDept().map((s) => s.section));
    fill($("section"), list, list.length === 1 ? "" : "Choose your section");
    names();
  };
  const depts = uniq(all.map((s) => s.dept));
  fill($("dept"), depts, depts.length === 1 ? "" : "Choose your department");
  $("dept").addEventListener("change", sections);
  $("section").addEventListener("change", names);
  const last = all.find((s) => String(s.id) === $("student").dataset.last);
  if (last) $("dept").value = last.dept;
  sections();
  if (last) {
    // The name chosen last time on this phone
    $("section").value = last.section;
    names();
    $("name").value = last.id;
  }

  const show = (text, kind) => {
    $("result").hidden = false;
    $("result").className = `result ${kind}`;
    $("result").textContent = text;
  };
  const place = follow((best, problem) => {
    $("where").textContent = best ? `Location found, accurate to ${Math.round(best.accuracy)} m.` : problem;
    $("where").className = `place-line ${best ? "good" : "bad"}`;
  });
  place.start();
  $("mark").addEventListener("submit", async (e) => {
    e.preventDefault();
    const button = $("mark").querySelector("button");
    button.disabled = true;
    show("Checking your location…", "");
    try {
      const c = await place.settle(25, 12000, 25000);
      const r = await send($("student").dataset.url, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ticket: $("student").dataset.ticket, student: Number($("name").value),
          lat: c.latitude, lng: c.longitude, accuracy: c.accuracy }),
      }, 6, () => show("Many students are marking now. Trying again, keep this page open…", ""));
      const d = await r.json().catch(() => ({ ok: false, text: "The site did not answer properly. Try again." }));
      show(d.text, d.ok ? "good" : "bad");
      if (d.ok) { $("mark").hidden = true; place.stop(); }
    } catch (err) {
      show(err instanceof TypeError ? "No internet connection. Try again." : err.message, "bad");
    }
    button.disabled = false;
  });
}

// Student chooses a name after a good scan. Without JavaScript the form still works.
if ($("choose")) {
  $("choose").addEventListener("submit", async (e) => {
    e.preventDefault();
    const button = $("choose").querySelector("button");
    const say = (text, kind) => { $("choose-status").textContent = text; $("choose-status").className = `place-line ${kind}`; };
    const body = new FormData($("choose"));
    button.disabled = true;
    say("Marking your attendance…", "");
    try {
      const r = await send(window.location.href, { method: "POST", body }, 6,
        () => say("Many students are marking now. Trying again, keep this page open…", ""));
      const d = await r.json();
      if (d.ok) return window.location.replace(d.url);
      say(d.text, "bad");
    } catch (err) {
      say(err instanceof SyntaxError ? "The site did not answer properly. Try again." : "No internet connection. Try again.", "bad");
    }
    button.disabled = false;
    return undefined;
  });
}

// Student scanner for the changing QR code
if ($("scan")) {
  const status = (text, kind = "") => {
    $("scan-status").textContent = text;
    $("scan-status").className = `place-line ${kind}`;
  };
  const video = $("camera");
  const canvas = document.createElement("canvas");
  const pen = canvas.getContext("2d", { willReadFrequently: true });
  let stream = null;
  let last = "";
  const stop = () => {
    if (stream) stream.getTracks().forEach((t) => t.stop());
    stream = null;
    $("view").hidden = true;
    $("scan-start").hidden = false;
  };
  const read = () => {
    const w = video.videoWidth;
    const h = video.videoHeight;
    if (!w || !h) return "";
    const scale = Math.min(1, 800 / Math.max(w, h));
    canvas.width = Math.round(w * scale);
    canvas.height = Math.round(h * scale);
    pen.drawImage(video, 0, 0, canvas.width, canvas.height);
    const picture = pen.getImageData(0, 0, canvas.width, canvas.height);
    const found = window.jsQR(picture.data, picture.width, picture.height, { inversionAttempts: "dontInvert" });
    return found ? found.data : "";
  };
  const enter = async (token) => {
    const form = new FormData();
    form.set("csrf", $("scan").dataset.csrf);
    form.set("token", token);
    try {
      const r = await send($("scan").dataset.url, { method: "POST", body: form }, 3);
      const d = await r.json();
      if (d.url) {
        status("Accepted. Opening attendance…", "good");
        stop();
        window.location.assign(d.url);
        return true;
      }
      status(d.text, "bad");
      return false;
    } catch (e) {
      status(e instanceof SyntaxError ? "This page is too old. Reload it and try again." : "No internet connection. Keep pointing at the screen.", "bad");
    }
    last = "";      // the same code may be tried again until it changes
    return false;
  };
  const loop = async () => {
    while (stream) {
      const text = read();
      const m = text.match(/\/e\/([\w-]{22})$/);
      if (m && m[1] !== last) {
        last = m[1];
        status("Checking the code…");
        if (await enter(m[1])) return;
      } else if (text && !m) status("That is not the attendance code. Point at the classroom screen.", "bad");
      await wait(80);
    }
  };
  $("scan-start").addEventListener("click", async () => {
    if (!navigator.mediaDevices) return status("The camera works only on an https link, in Chrome or Safari.", "bad");
    $("scan-start").hidden = true;
    status("Opening the camera…");
    try {
      stream = await navigator.mediaDevices.getUserMedia({ video: { facingMode: "environment", width: { ideal: 1280 }, height: { ideal: 720 } } });
      video.srcObject = stream;
      $("view").hidden = false;
      await video.play();
      status("Point at the QR code on the classroom screen.");
      last = "";
      return loop();
    } catch (e) {
      stop();
      return status(e.name === "NotAllowedError"
        ? "The camera is blocked. Tap the icon beside the web address, allow Camera, then try again."
        : "The camera could not be opened. Close other apps that use it, or scan with your phone's own camera app.", "bad");
    }
  });
}
