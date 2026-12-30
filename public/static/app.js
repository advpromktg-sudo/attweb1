"use strict";
const $ = (id) => document.getElementById(id);
const uniq = (list) => [...new Set(list)];

function fill(select, items, first) {
  select.replaceChildren(...(first ? [new Option(first, "")] : []),
    ...items.map((i) => (Array.isArray(i) ? new Option(i[0], i[1]) : new Option(i, i))));
}

// Combine readings, trusting accurate ones more. Vague readings are left out.
function average(readings, best) {
  const good = readings.filter((r) => r.accuracy <= best.accuracy * 1.5);
  const weight = (r) => 1 / Math.max(r.accuracy, 1) ** 2;
  const total = good.reduce((sum, r) => sum + weight(r), 0);
  const mean = (key) => good.reduce((sum, r) => sum + r[key] * weight(r), 0) / total;
  return { latitude: mean("latitude"), longitude: mean("longitude"), accuracy: best.accuracy };
}

// Watch GPS for up to 20 seconds. Students get the most accurate reading, and stop
// early once it is good. A classroom is saved once, so it uses the full time and an average.
function locate(onProgress, forRoom = false) {
  return new Promise((resolve, reject) => {
    if (!window.isSecureContext) return reject(new Error("This page must be opened with an https link to use GPS."));
    if (!navigator.geolocation) return reject(new Error("This browser cannot share a location. Try Chrome or Safari."));
    let best = null;
    const readings = [];
    let failure = null;
    const finish = () => {
      clearTimeout(timer);
      navigator.geolocation.clearWatch(watch);
      if (best) resolve(forRoom ? average(readings, best) : best);
      else reject(new Error(failure || "GPS did not respond. Turn on location on your phone, move near a window and try again."));
    };
    const timer = setTimeout(finish, 20000);
    const watch = navigator.geolocation.watchPosition((p) => {
      readings.push(p.coords);
      if (!best || p.coords.accuracy < best.accuracy) best = p.coords;
      onProgress(best.accuracy);
      if (!forRoom && best.accuracy <= 10) finish();
    }, (e) => {
      if (e.code === e.PERMISSION_DENIED) {
        failure = "Location is blocked. Turn on GPS, allow location for this site in your browser settings and try again.";
        finish();
      }
    }, { enableHighAccuracy: true, maximumAge: 0, timeout: 19000 });
  });
}

document.querySelectorAll("form[data-confirm]").forEach((f) =>
  f.addEventListener("submit", (e) => { if (!window.confirm(f.dataset.confirm)) e.preventDefault(); }));

// Classroom location
if ($("locate")) {
  $("locate").addEventListener("click", async () => {
    const status = $("locate-status");
    $("locate").disabled = true;
    status.textContent = "Finding your location…";
    try {
      const c = await locate((a) => { status.textContent = `Accurate to ${Math.round(a)} m. Improving, keep still…`; }, true);
      if (c.accuracy > 50) {
        throw new Error(`Only accurate to ${Math.round(c.accuracy)} m, so it was not used. Use a phone with GPS on, near a window, or paste the numbers from Google Maps.`);
      }
      $("lat").value = c.latitude.toFixed(6);
      $("lng").value = c.longitude.toFixed(6);
      const a = Math.round(c.accuracy);
      status.textContent = a > 30
        ? `Location found, but only accurate to ${a} m. Try again near a window for a better one.`
        : `Location found, accurate to ${a} m.`;
    } catch (e) {
      status.textContent = e.message;
    }
    $("locate").disabled = false;
  });
}

// Google Maps copies "13.010500, 80.235400" as one piece of text
if ($("locate")) {
  $("lat").addEventListener("input", () => {
    const m = $("lat").value.match(/^\s*\(?\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*\)?\s*$/);
    if (m) [, $("lat").value, $("lng").value] = m;
  });
}

// Start a class: show the usual range of the chosen classroom
if ($("room")) {
  $("room").addEventListener("change", () => { $("radius").value = $("room").selectedOptions[0].dataset.radius; });
}

// Live QR code and roster
if ($("live") && $("live").dataset.open === "1") {
  const refresh = async () => {
    try {
      const r = await fetch($("live").dataset.url);
      if (!r.ok || r.redirected) throw new Error("bad response");
      const d = await r.json();
      if (!d.left) return window.location.reload();
      $("offline").hidden = true;
      if ($("qr").dataset.link !== d.link) { $("qr").innerHTML = d.qr; $("qr").dataset.link = d.link; }
      $("left").textContent = `${Math.floor(d.left / 60)}:${String(d.left % 60).padStart(2, "0")}`;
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
    setTimeout(refresh, 3000);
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
  sections();

  const show = (text, kind) => {
    $("result").hidden = false;
    $("result").className = `result ${kind}`;
    $("result").textContent = text;
  };
  $("mark").addEventListener("submit", async (e) => {
    e.preventDefault();
    const button = $("mark").querySelector("button");
    button.disabled = true;
    show("Checking your location…", "");
    try {
      const c = await locate((a) => show(`Checking your location, accurate to ${Math.round(a)} m…`, ""));
      const r = await fetch($("student").dataset.url, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ticket: $("student").dataset.ticket, student: Number($("name").value),
          lat: c.latitude, lng: c.longitude, accuracy: c.accuracy }),
      });
      const d = await r.json().catch(() => ({ ok: false, text: "The site did not answer properly. Try again." }));
      show(d.text, d.ok ? "good" : "bad");
      if (d.ok) $("mark").hidden = true;
    } catch (err) {
      show(err instanceof TypeError ? "No internet connection. Try again." : err.message, "bad");
    }
    button.disabled = false;
  });
}
