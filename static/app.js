/* USB Buddy front end: one page, no build step, no libraries. */
"use strict";

const $ = (s, el = document) => el.querySelector(s);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const pick = (a) => a[Math.floor(Math.random() * a.length)];

let S = null;                 // last /api/state
let lastEvent = null;         // newest event id we've shown
let known = new Set();        // disk keys on screen, to animate newcomers
const ghosts = new Map();     // key -> {disk, until}: ejected drives waving goodbye
let busyUntil = 0;            // pause re-rendering while a button is working
let openSelect = false;
let firstRender = true;     // no "arrive" animation for drives already here when the page opens

function bytes(n) {
  n = Number(n || 0);
  const u = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (n >= 1000 && i < u.length - 1) { n /= 1000; i++; }
  return (i < 2 || n >= 100 ? n.toFixed(0) : n.toFixed(1)) + " " + u[i];
}
function ago(t) {
  if (!t) return "";
  const s = Date.now() / 1000 - t;
  if (s < 60) return "just now";
  if (s < 3600) return Math.round(s / 60) + " min ago";
  if (s < 86400) return Math.round(s / 3600) + " h ago";
  const d = new Date(t * 1000);
  return d.toLocaleDateString(undefined, { month: "short", day: "numeric" });
}
async function api(path, body) {
  const opt = body === undefined ? {} : {
    method: "POST", headers: { "Content-Type": "application/json", "X-USB-Buddy": "1" }, body: JSON.stringify(body),
  };
  const r = await fetch(path, opt);
  let j = {};
  try { j = await r.json(); } catch { /* empty */ }
  if (!r.ok && j.ok === undefined) j.ok = false;
  return j;
}

/* ------------------------------------------------------------------ fun */
const GREETINGS = ["Well hello there, {n}!", "A wild {n} appeared!", "{n} has entered the chat.", "Ooh, {n}. What secrets do you hold?",
  "Welcome aboard, {n}.", "{n} reporting for duty."];
const BYES = ["Bye, {n}! Safe to unplug.", "{n} can go now. Drive safe.", "So long, {n}. Safe to unplug.", "{n} has left the building. Safe to unplug."];
const TIPS = ["Mounts are read-only unless you ask for read-write, so poking around old drives can't change them.",
  "Hit Eject before pulling a drive. It unmounts, flushes and powers it down.",
  "Leave yourself a note on each old key (✏️), then Drive history shows which ones you've already gone through.",
  "Mounted drives show up in the files share under the same folder name.",
  "Click a path to copy it.",
  "Can't unmount? I'll tell you exactly who's still holding on.",
  "Pick 'Auto-mount' on a partition and I'll mount it every time that drive comes back.",
  "🧹 Format wipes a drive clean, but only after you type its name. exFAT is the one that works everywhere.",
  "Pull a drive out while it's mounted and you'll meet the angry face. Ask me how I know."];

function quip(d) {
  const s = d.size, sm = d.smart || {};
  if (sm.available && sm.passed === false) return "😬 SMART says this drive is not well. Copy what you need off it, then let it retire.";
  if (sm.available && sm.hours > 35000) return `Spinning for ${(sm.hours / 8766).toFixed(1)} years. Somebody get this drive a pension.`;
  if (s && s < 1.1e9) return "Fun-size. Holds roughly one (1) MP3 album from 2005.";
  if (s && s < 8.5e9) return "Vintage swag-bag edition. Was this from a conference in 2009?";
  if (s && s >= 4e12) return "Absolute unit.";
  if (d.timesSeen > 3) return `We meet again (visit #${d.timesSeen}).`;
  return "";
}

function confetti(n = 26, chars = ["🎉", "✨", "💾", "🔌", "🎊", "⭐"]) {
  const box = $("#confetti");
  for (let i = 0; i < n; i++) {
    const b = document.createElement("span");
    b.className = "bit";
    b.textContent = pick(chars);
    b.style.left = Math.random() * 100 + "vw";
    b.style.animationDelay = Math.random() * 0.4 + "s";
    b.style.fontSize = 16 + Math.random() * 20 + "px";
    box.appendChild(b);
    setTimeout(() => b.remove(), 2200);
  }
}

function toast(title, detail = "", kind = "") {
  const t = document.createElement("div");
  t.className = "toast " + kind;
  t.innerHTML = `<div class="t">${esc(title)}</div>${detail ? `<div class="d">${esc(detail)}</div>` : ""}`;
  $("#toasts").appendChild(t);
  setTimeout(() => { t.classList.add("out"); setTimeout(() => t.remove(), 450); }, kind === "bad" ? 9000 : 5000);
}

$("#brand").addEventListener("click", () => {
  const b = $("#brand");
  b.classList.remove("spin"); void b.offsetWidth; b.classList.add("spin");
  toast(pick(["Boop.", "Bzzt. Still plugged in.", "That tickles.", "*plug noises*"]));
});

/* ------------------------------------------------------------------ rendering */
function diskName(d) {
  if (d.nickname) return d.nickname;
  const labels = d.volumes.map((v) => v.label).filter(Boolean);
  return labels[0] || d.model || d.kname;
}
function diskIcon(d) {
  if (!d.usb) return "🖴";
  if (d.rota) return "🗄️";
  if (d.size && d.size < 300e9) return "🧷";
  return "💽";
}

function smartBadge(d) {
  const s = d.smart;
  if (!d.usb) return "";
  if (!s) return `<span class="badge" title="Checking…">SMART …</span>`;
  if (!s.available) return `<span class="badge" title="This USB adapter doesn't pass SMART through">SMART unavailable</span>`;
  let cls = s.passed === false ? "bad" : (s.reallocated > 0 || s.pending > 0) ? "warn" : "good";
  let txt = s.passed === false ? "SMART: failing" : cls === "warn" ? "SMART: passed, with bad sectors" : "SMART: healthy";
  let extra = [];
  if (s.temp != null) extra.push(`${s.temp}°C`);
  if (s.hours != null) extra.push(`${Number(s.hours).toLocaleString()} h`);
  if (s.reallocated > 0) extra.push(`${s.reallocated} reallocated`);
  if (s.pending > 0) extra.push(`${s.pending} pending`);
  return `<span class="badge ${cls}" title="Refresh: click" data-smart="${esc(d.kname)}">${esc(txt)}</span>` +
    extra.map((e) => `<span class="badge">${esc(e)}</span>`).join("");
}

// Mounted somewhere other than the folder its name asks for (a -2, -3… twin of it doesn't count).
function movesLater(v) {
  if (!v.folder || !v.mountpoint) return false;
  const want = v.folder.split("/").pop(), have = v.mountpoint.split("/").pop();
  return have !== want && !(have.startsWith(want + "-") && /^\d+$/.test(have.slice(want.length + 1)));
}
// Same rules as the server's clean_name(): what a nickname turns into as a folder.
function folderFor(nick) {
  return nick.replace(/[^A-Za-z0-9 ._-]/g, "_").replace(/^[ .]+|[ .]+$/g, "").slice(0, 48);
}

function volHTML(d, v) {
  const name = v.label || v.partlabel || v.kname;
  const fsClass = v.fstype || "none";
  let h = `<div class="vol ${v.mounted ? "mounted" : ""}" data-vol="${esc(v.kname)}">
    <div class="volhead"><span class="volname">${esc(name)}</span><span class="fs ${esc(fsClass)}">${esc(v.fsNice)}</span>
    <span class="dimtext">${bytes(v.size)}</span>`;
  if (v.mounted) h += v.readonly ? `<span class="badge ro">read-only</span>` : `<span class="badge rw">read-write</span>`;
  h += `</div><div class="volmeta"><code data-copy="${esc(v.path)}" title="Copy">${esc(v.path)}</code>`;
  if (v.uuid) h += ` · UUID <code data-copy="${esc(v.uuid)}" title="Copy">${esc(v.uuid)}</code>`;
  if (v.parttype && !v.fstype) h += ` · ${esc(v.parttype)}`;
  h += `</div>`;
  if (v.mounted) {
    h += `<div class="volmeta">Mounted at <code data-copy="${esc(v.mountpoint)}" title="Copy">${esc(v.mountpoint)}</code>`;
    if (v.lxcPath) h += ` · in the files LXC: <code data-copy="${esc(v.lxcPath)}" title="Copy">${esc(v.lxcPath)}</code>`;
    if (v.mountpoints.length > 1) h += ` (+${v.mountpoints.length - 1} more)`;
    h += `</div>`;
    if (v.ours && movesLater(v)) h += `<div class="volmeta pending">🚚 New name, new folder: moves to <code>${esc(v.folder)}</code> on its next mount (it was busy when you renamed it).</div>`;
    if (v.usage && v.usage.total) {
      const pct = Math.round((v.usage.used / v.usage.total) * 100);
      h += `<div class="bar ${pct >= 90 ? "bad" : pct >= 75 ? "warn" : ""}"><div style="width:${pct}%"></div></div>
        <div class="usage"><span><b>${bytes(v.usage.used)}</b> used (${pct}%)${pct >= 99 ? " · stuffed like a Thanksgiving turkey" : pct <= 1 ? " · echo… echo…" : ""}</span><span><b>${bytes(v.usage.free)}</b> free</span></div>`;
    }
  }
  if (!v.mounted && v.folder) h += `<div class="volmeta">Mounts at <code>${esc(v.folder)}</code></div>`;
  if (v.note) h += `<div class="volnote ${v.canMount ? "plain" : ""}">${esc(v.note)}</div>`;
  if (d.usb) {
    h += `<div class="actions">`;
    if (v.mounted) {
      h += `<button class="primary small" data-act="browse" data-dev="${esc(v.kname)}">📂 Browse</button>
            <button class="small" data-act="unmount" data-dev="${esc(v.kname)}">⏏ Unmount</button>`;
      if (!v.ours) h += `<span class="dimtext" style="font-size:12px">mounted by something else</span>`;
    } else if (v.canMount) {
      h += `<button class="primary small" data-act="mount" data-mode="ro" data-dev="${esc(v.kname)}">Mount (read-only)</button>`;
      if (!v.alwaysRO) h += `<button class="small rw" data-act="mount" data-mode="rw" data-dev="${esc(v.kname)}">Mount read-write</button>`;
    }
    if (v.hint) h += `<button class="small" data-act="hint" data-dev="${esc(v.kname)}">Show commands</button>`;
    if (v.canMount && v.uuid) {
      h += `<select data-auto="${esc(v.uuid)}" title="What to do when this drive is plugged in">
        <option value="off" ${v.automount === "off" ? "selected" : ""}>When plugged in: just show it</option>
        <option value="ro" ${v.automount === "ro" ? "selected" : ""}>Auto-mount read-only</option>
        <option value="rw" ${v.automount === "rw" ? "selected" : ""}>Auto-mount read-write</option></select>`;
    }
    h += `</div>`;
  }
  return h + `</div>`;
}

function diskHTML(d, cls = "") {
  const q = quip(d);
  let seen = "";
  if (d.usb) seen = d.timesSeen > 1 ? `Seen ${d.timesSeen} times since ${ago(d.firstSeen)}` : "First time I've seen this one";
  return `<article class="card ${d.usb ? "" : "internal"} ${cls}" data-key="${esc(d.key)}">
    <div class="diskhead">
      <div class="diskicon">${cls.includes("leaving") ? "👋" : diskIcon(d)}</div>
      <div style="min-width:0;flex:1">
        <div class="diskname">${esc(diskName(d))}
          ${d.usb ? `<button class="edit" data-act="edit" data-key="${esc(d.key)}" title="Nickname and notes. The nickname is also its folder under ${esc(S.root)}">✏️</button>
          <span class="namehint" title="The nickname is also the folder it mounts at">📁 also its folder</span>` : ""}</div>
        <div class="meta">${esc([d.vendor, d.model].filter(Boolean).join(" ") || "Unknown model")} · <b>${bytes(d.size)}</b> ·
          <code>${esc(d.path)}</code>${d.serial ? ` · S/N <code data-copy="${esc(d.serial)}" title="Copy">${esc(d.serial)}</code>` : ""}${d.usb ? "" : " · internal"}</div>
        ${seen ? `<div class="meta">${esc(seen)}</div>` : ""}
        ${q ? `<div class="quip">${esc(q)}</div>` : ""}
        ${d.note ? `<div class="note">${esc(d.note)}</div>` : ""}
        <div class="badges">${smartBadge(d)}</div>
      </div>
      ${d.usb && !cls.includes("leaving") ? `<div class="headbtns"><button class="small format" data-act="format" data-dev="${esc(d.kname)}" title="Erase it and start fresh (asks for its name first)">🧹 Format</button><button class="danger small" data-act="eject" data-dev="${esc(d.kname)}" title="Unmount everything and power it down">⏏ Eject</button></div>` : ""}
    </div>
    ${cls.includes("leaving") ? `<div class="quip" style="font-size:16px;margin-top:10px">Safe to unplug!</div>` : d.volumes.map((v) => volHTML(d, v)).join("")}
  </article>`;
}

function render() {
  if (!S || Date.now() < busyUntil || openSelect) return;
  const showInternal = $("#showInternal").checked;
  const usb = S.disks.filter((d) => d.usb);
  const shown = S.disks.filter((d) => d.usb || showInternal);
  const now = Date.now();
  let html = "";
  for (const d of shown) {
    const isNew = !firstRender && !known.has(d.key) && d.usb;
    html += diskHTML(d, isNew ? "arrive" : "");
  }
  for (const [k, g] of ghosts) {
    if (g.until < now) { ghosts.delete(k); continue; }
    if (!shown.some((d) => d.key === k)) html += diskHTML(g.disk, "leaving");
  }
  if (!usb.length && !ghosts.size) {
    html += `<div class="empty"><div class="big">🦗</div><h2>The USB ports are lonely.</h2>
      <div>Plug something in and it'll show up here.</div></div>`;
  }
  const scroll = window.scrollY;
  $("#disks").innerHTML = html;
  window.scrollTo(0, scroll);
  known = new Set(usb.map((d) => d.key));
  firstRender = false;
  const mounted = usb.reduce((n, d) => n + d.volumes.filter((v) => v.mounted).length, 0);
  $("#summary").textContent = `${S.host} · ${usb.length} USB drive${usb.length === 1 ? "" : "s"} · ${mounted} mounted under ${S.root}`;
  renderActivity();
}

function renderActivity() {
  const ev = (S.events || []).slice(-8).reverse();
  $("#activity").classList.toggle("hidden", !ev.length);
  $("#activityList").innerHTML = ev.map((e) => `<li>${esc(ago(e.at))} · <b>${esc(e.title)}</b>${e.detail ? " · " + esc(e.detail) : ""}</li>`).join("");
}

function handleEvents() {
  const evs = S.events || [];
  if (lastEvent === null) { lastEvent = evs.length ? evs[evs.length - 1].id : 0; return; }
  for (const e of evs) {
    if (e.id <= lastEvent) continue;
    lastEvent = e.id;
    const n = e.title.replace(/ (plugged in|unplugged|was pulled out while mounted|is safe to unplug)$/, "");
    if (e.kind === "plugged") { toast(pick(GREETINGS).replace("{n}", n), e.detail, "good"); confetti(); }
    else if (e.kind === "yanked") { /* the big angry face handles this one */ }
    else if (e.kind === "unplugged") toast(e.title, "", "");
    else if (e.kind === "ejected") { /* the Eject button already celebrated */ }
    else if (e.kind === "error") toast(e.title, e.detail, "bad");
    else if (e.kind === "formatted") { /* the Format dialog already celebrated */ }
    else if (e.title.startsWith("Auto-mounted")) toast("✨ " + e.title, e.detail, "good");
  }
}

/* ------------------------------------------------------------------ yanked while mounted: the angry face */
const FACES = ["😡", "🤬", "😤", "👺", "💢"];
const SCOLD = ["I had files open on that!", "Do you pull the tablecloth out from under dinner too?",
  "That's how filesystems get trust issues.", "The Eject button is RIGHT THERE. It's red. It says Eject.",
  "Somewhere, a FAT table just cried.", "I'm not mad. I'm just disappointed. (I'm also mad.)",
  "Bits were in flight! In FLIGHT!", "My therapist is going to hear about this."];
const SORRY = ["I'm sorry, I'll hit Eject next time", "It won't happen again (it will)", "I promise to use Eject",
  "Forgive me, USB Buddy", "My bad. Eject first. Got it."];
let yankShown = "";      // which yanks the overlay is showing, so polling doesn't redraw it every 2 s

function since(sec) {
  const d = sec / 86400;
  if (d >= 1) return `${Math.floor(d)} day${Math.floor(d) === 1 ? "" : "s"}`;
  const h = sec / 3600;
  if (h >= 1) return `${Math.floor(h)} hour${Math.floor(h) === 1 ? "" : "s"}`;
  const m = Math.max(1, Math.round(sec / 60));
  return `${m} minute${m === 1 ? "" : "s"}`;
}

function showYanks() {
  const y = (S && S.yanks) || [];
  const box = $("#yank");
  document.title = y.length ? "😡 YANKED! · USB Buddy" : "USB Buddy";
  if (!y.length) { box.classList.add("hidden"); yankShown = ""; return; }
  const sig = y.map((x) => x.at).join(",");
  if (sig === yankShown) return;
  const fresh = !yankShown;
  yankShown = sig;
  const names = y.map((x) => x.name);
  const list = names.length === 1 ? `<b>${esc(names[0])}</b>` : names.slice(0, -1).map((n) => `<b>${esc(n)}</b>`).join(", ") + ` and <b>${esc(names[names.length - 1])}</b>`;
  const last = y[y.length - 1];
  const where = y.flatMap((x) => x.mountpoints || []);
  const before = y[0].streak;   // the streak that this batch of yanks broke
  const streak = before ? `You'd gone <b>${since(before)}</b> without yanking a drive. Back to zero.` : "Your first offense. It's on your permanent record now.";
  $("#yankFace").textContent = y.length > 1 ? "🤬" : pick(FACES);
  $("#yankTitle").textContent = y.length > 1 ? `YOU YANKED ${y.length} OF THEM.` : "YOU YANKED IT.";
  $("#yankBody").innerHTML = `<p class="yanklead">${list} ${names.length === 1 ? "was" : "were"} pulled out while mounted${where.length ? ` at <code>${where.map(esc).join("</code>, <code>")}</code>` : ""}, ${esc(ago(last.at))}.</p>
    <p class="yankscold">${esc(pick(SCOLD))}</p>
    <div class="board"><div class="days">0</div><div>DAYS WITHOUT<br>A YANK</div></div>
    <p class="dimtext">${streak} Lifetime yanks: <b>${S.yankCount || y.length}</b>. I cleaned up the mess, but next time hit <b>⏏ Eject</b> first.</p>`;
  $("#yankAck").textContent = pick(SORRY);
  $("#yankAck").disabled = false;
  box.classList.remove("hidden");
  if (fresh) flashYank();
}

// a yank that happened while this tab was in the background still gets its full red flash when you come back
let flashOwed = false;
function flashYank() {
  const box = $("#yank");
  if (document.hidden) { flashOwed = true; return; }
  flashOwed = false;
  box.classList.remove("flashing"); void box.offsetWidth; box.classList.add("flashing");
}
document.addEventListener("visibilitychange", () => {
  if (!document.hidden && flashOwed && !$("#yank").classList.contains("hidden")) flashYank();
  if (!document.hidden) poll.now().catch(() => {});
});

$("#yankAck").onclick = async () => {
  const b = $("#yankAck");
  b.disabled = true;
  const r = await api("/api/yank/ack", {});
  if (!r.ok) { b.disabled = false; return toast("Couldn't hear your apology", r.error || "", "bad"); }
  S.yanks = []; showYanks();
  toast(pick(["Apology accepted. This time.", "Fine. We're good. 🙂", "Forgiven, not forgotten.", "Okay. Hug it out. 🫂"]), "", "good");
  confetti(12, ["🕊️", "💾", "🙏"]);
};

async function poll() {
  try {
    const j = await api("/api/state");
    if (j.disks) { S = j; handleEvents(); render(); showYanks(); }
  } catch { $("#summary").textContent = "Can't reach USB Buddy. Retrying…"; }
  setTimeout(poll, document.hidden ? 10000 : 2000);
}

/* ------------------------------------------------------------------ actions */
function findDisk(dev) { return S.disks.find((d) => d.kname === dev || d.volumes.some((v) => v.kname === dev)); }
function findVol(dev) { for (const d of S.disks) for (const v of d.volumes) if (v.kname === dev) return [d, v]; return [null, null]; }

async function act(btn, fn) {
  busyUntil = Date.now() + 60000;
  const was = btn.innerHTML;
  btn.disabled = true;
  btn.innerHTML = "⏳ " + was;
  try { await fn(); } finally { btn.disabled = false; btn.innerHTML = was; busyUntil = 0; }
  const j = await api("/api/state"); if (j.disks) { S = j; handleEvents(); render(); }
}

document.addEventListener("click", async (ev) => {
  const c = ev.target.closest("[data-copy]");
  if (c) { navigator.clipboard?.writeText(c.dataset.copy).then(() => toast("Copied", c.dataset.copy)); return; }
  const sm = ev.target.closest("[data-smart]");
  if (sm) { toast("Asking the drive how it feels…"); await api("/api/smart", { dev: sm.dataset.smart }); return; }
  const b = ev.target.closest("button[data-act]");
  if (!b) return;
  const dev = b.dataset.dev;
  switch (b.dataset.act) {
    case "mount": return act(b, async () => {
      const r = await api("/api/mount", { dev, mode: b.dataset.mode });
      if (r.ok) toast(`Mounted ${r.mode === "rw" ? "read-write" : "read-only"}`, r.mountpoint, "good");
      else toast("Couldn't mount it", r.error, "bad");
    });
    case "unmount": return act(b, async () => {
      const r = await api("/api/unmount", { dev });
      if (r.ok) toast("Unmounted", (r.unmounted || []).join(", "), "good");
      else if (r.busy) showBusy(dev, r);
      else toast("Couldn't unmount it", r.error, "bad");
    });
    case "eject": {
      const d = findDisk(dev);
      const mounted = d.volumes.filter((v) => v.mounted).map((v) => v.mountpoint);
      if (mounted.length && !confirm(`Eject ${diskName(d)}?\nThis unmounts ${mounted.join(", ")} and powers the drive down.`)) return;
      return act(b, async () => {
        const r = await api("/api/eject", { dev });
        if (r.ok) {
          ghosts.set(d.key, { disk: d, until: Date.now() + 2400 });
          known.delete(d.key);
          toast("👋 " + pick(BYES).replace("{n}", diskName(d)), "", "good");
          confetti(14, ["👋", "💨", "✌️"]);
          setTimeout(render, 2500);
        } else if (r.busy) showBusy(dev, r);
        else toast("Couldn't eject it", r.error, "bad");
      });
    }
    case "browse": return openBrowser(dev, "");
    case "hint": { const [, v] = findVol(dev); return showModal(`<h2>${esc(v.fsNice)} on ${esc(v.path)}</h2><p>${esc(v.note)}</p>
      <p class="dimtext">These are for a shell on Picard. I don't run them for you, on purpose.</p><pre>${esc(v.hint)}</pre>
      <div class="row"><button data-copytext="1">Copy</button></div>`, (m) => { $("[data-copytext]", m).onclick = () => navigator.clipboard?.writeText(v.hint).then(() => toast("Copied")); }); }
    case "edit": return editDisk(b.dataset.key);
    case "format": return formatDisk(dev);
  }
});

document.addEventListener("focusin", (e) => { if (e.target.matches("select[data-auto]")) openSelect = true; });
document.addEventListener("focusout", (e) => { if (e.target.matches("select[data-auto]")) openSelect = false; });
document.addEventListener("change", async (e) => {
  const s = e.target.closest("select[data-auto]");
  if (s) {
    openSelect = false;
    const r = await api("/api/automount", { uuid: s.dataset.auto, mode: s.value });
    toast(r.ok ? (s.value === "off" ? "OK, I'll just show it next time." : `Next time it's plugged in I'll mount it ${s.value === "rw" ? "read-write" : "read-only"}.`) : "Couldn't save that", r.error || "", r.ok ? "good" : "bad");
    s.blur();
  }
});
$("#showInternal").addEventListener("change", () => { localStorage.showInternal = $("#showInternal").checked ? "1" : ""; render(); });
$("#showInternal").checked = !!localStorage.showInternal;

/* ------------------------------------------------------------------ modal bits */
function showModal(html, after) {
  const m = $("#modal");
  $("#modalBody").innerHTML = html;
  m.classList.remove("hidden");
  if (after) after(m);
}
function closeModal() { $("#modal").classList.add("hidden"); $("#modalBody").innerHTML = ""; }
$("#modalClose").onclick = closeModal;
$("#modal").addEventListener("click", (e) => { if (e.target.id === "modal") closeModal(); });
document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeModal(); });

function showBusy(dev, r, retry) {
  const [d, v] = findVol(dev);
  const name = v ? (v.label || v.kname) : diskName(findDisk(dev));
  const list = r.busy.map((p) => `<div class="culprit"><b>${esc(p.name)}</b> (pid ${p.pid}, ${esc(p.user)})${p.container ? ` in container <b>${esc(p.container)}</b>` : " on Picard"}
    ${p.smb ? `<div style="font-size:13px;margin:4px 0">That's Samba: someone has this drive open over the network. Close that folder or file on the other computer, then try again.</div>` : ""}
    <div class="what">${p.what.map(esc).join("<br>")}</div></div>`).join("");
  showModal(`<h2>${esc(name)} isn't ready to let go 😤</h2>
    <p class="dimtext">These still have something open on <code>${esc(r.mountpoint)}</code>. Unmounting now could lose data, so I didn't.</p>${list}
    <div class="row"><button class="primary" id="retry">Try again</button></div>`, (m) => {
    $("#retry", m).onclick = async () => {
      if (retry) return retry();
      const again = await api(r.mountpoint && v ? "/api/unmount" : "/api/eject", { dev });
      if (again.ok) { closeModal(); toast("Let go at last. 🎉", "", "good"); }
      else if (again.busy) { showBusy(dev, again); toast("Still holding on…", "", "warn"); }
      else toast("Couldn't do it", again.error, "bad");
    };
  });
}

function editDisk(key) {
  const d = S.disks.find((x) => x.key === key) || (S.history || []).find((h) => h.key === key);
  showModal(`<h2>✏️ ${esc(d.nickname || d.model || "Drive")}</h2>
    <div class="dimtext">${esc(d.model || "")} · ${bytes(d.size)}${d.serial ? " · S/N " + esc(d.serial) : ""}</div>
    <div class="form">
      <label>Nickname<input id="nick" maxlength="40" value="${esc(d.nickname || "")}" placeholder="e.g. Blue Kingston from the junk drawer">
        <span class="dimtext folderprev" id="folderprev"></span></label>
      <label>Notes (what's on it, keep or wipe…)<textarea id="note" maxlength="500" placeholder="e.g. Old UDM disk. Nothing worth keeping. Wipe later.">${esc(d.note || "")}</textarea></label>
    </div>
    <div class="row"><button id="save" class="primary">Save</button></div>`, (m) => {
    const prev = () => {
      const f = folderFor($("#nick", m).value);
      $("#folderprev", m).innerHTML = f ? `📁 Also its folder: <code>${esc(S.root)}/${esc(f)}</code>`
        : `📁 No nickname: the folder is named after the drive's label.`;
    };
    $("#nick", m).oninput = prev; prev();
    $("#save", m).onclick = async () => {
      const b = $("#save", m); b.disabled = true; b.textContent = "Saving…";
      const r = await api("/api/disk", { key, nickname: $("#nick", m).value, note: $("#note", m).value });
      b.disabled = false; b.textContent = "Save";
      if (!r.ok) return toast("Couldn't save", r.error, "bad");
      closeModal();
      const moves = r.moves || [];
      if (!moves.length) toast("Saved. I'll remember this one.", "", "good");
      for (const mv of moves) {
        if (mv.moved) { toast("📦 Moved into its new folder", mv.to, "good"); confetti(); }
        else if (mv.error) toast("Saved, but the move went sideways", mv.error, "bad");
        else toast("Saved. The folder moves next mount", mv.message, "warn");
      }
      poll.now?.();
    };
  });
}

/* ------------------------------------------------------------------ format */
const DOOM = ["Last chance to rescue those vacation photos.", "There is no Ctrl+Z for this. I checked.",
  "Whatever's on here is about to become a fond memory.", "The bits will be sent to a nice farm upstate.",
  "Once it's gone, it's gone. Like the 2000s.", "Measure twice, format once."];
const READY = ["Okay, you mean it. 😬", "Name checks out. Finger on the button…", "Confirmed. Say goodbye to the old bits.",
  "That's the one. No take-backs."];
const SWEEPING = ["Sweeping up the old bits…", "Shaking out the rug…", "Laying down a fresh filesystem…", "Fluffing the sectors…"];
const CLEAN = ["Fresh as a daisy.", "Squeaky clean.", "Like it just came out of the box.", "Spotless. Not a byte out of place."];

// Same rules as the server's fs_label(): what the new name turns into as a volume label.
function labelFor(fs, name, max) {
  let s = (name || "").replace(/[^A-Za-z0-9 _-]/g, "").trim();
  if (fs === "vfat") s = s.toUpperCase();
  return s.slice(0, max).trim();
}

function formatDisk(dev) {
  const d = findDisk(dev);
  if (!d) return;
  const name = diskName(d);
  const fmts = S.formats || [];
  const first = (fmts.find((f) => f.ok) || {}).fs;
  const vols = d.volumes.map((v) => `<li><b>${esc(v.label || v.partlabel || v.kname)}</b> · ${esc(v.fsNice)} · ${bytes(v.size)}` +
    (v.usage && v.usage.total ? ` · <b>${bytes(v.usage.used)}</b> of stuff on it` : "") +
    (v.mounted ? ` · mounted at <code>${esc(v.mountpoint)}</code> (I'll unmount it)` : "") + `</li>`).join("");
  const opts = fmts.map((f) => `<label class="fsopt ${f.ok ? "" : "off"}"><input type="radio" name="fs" value="${esc(f.fs)}"
      ${f.fs === first ? "checked" : ""} ${f.ok ? "" : "disabled"}><span><b>${esc(f.nice)}</b>${f.fs === "exfat" ? ` <span class="badge good">recommended</span>` : ""}
      <span class="dimtext">${esc(f.blurb)}</span>${f.ok ? "" : `<span class="dimtext">Picard needs <code data-copy="${esc(f.install)}" title="Copy">${esc(f.install)}</code> first.</span>`}</span></label>`).join("");
  showModal(`<h2>🧹 Format ${esc(name)}?</h2>
    <div class="dimtext">${esc([d.vendor, d.model].filter(Boolean).join(" ") || "Unknown model")} · ${bytes(d.size)} · <code>${esc(d.path)}</code>${d.serial ? " · S/N " + esc(d.serial) : ""}</div>
    <div class="doom">⚠️ <b>Everything on this drive gets erased.</b> No undo. ${esc(pick(DOOM))}<ul>${vols}</ul></div>
    <div class="form">
      <div><div class="dimtext" style="font-size:13px;margin-bottom:4px">Make it</div><div class="fsopts">${opts || `<span class="dimtext">Reload the page.</span>`}</div></div>
      <label>New name (also its folder and volume label)<input id="fname" maxlength="40" value="${esc(d.nickname || name)}">
        <span class="dimtext folderprev" id="fprev"></span></label>
      <label class="check"><input type="checkbox" id="fmount" checked> Mount it read-write when it's done</label>
      <label class="confirm">To prove you mean it, type <b class="say">${esc(name)}</b> below
        <input id="fconfirm" autocomplete="off" spellcheck="false" placeholder="${esc(name)}">
        <span class="dimtext" id="fok">&nbsp;</span></label>
    </div>
    <div class="row"><button id="fcancel">Never mind</button><button id="fgo" class="danger" disabled>Type the name first</button></div>`, (m) => {
    const fsNow = () => ($('input[name="fs"]:checked', m) || {}).value;
    const go = $("#fgo", m), cf = $("#fconfirm", m);
    const update = () => {
      const fs = fsNow(), f = fmts.find((x) => x.fs === fs);
      const nm = $("#fname", m).value, lab = f ? labelFor(fs, nm, f.labelMax) : "", folder = folderFor(nm);
      $("#fprev", m).innerHTML = (folder ? `📁 <code>${esc(S.root)}/${esc(folder)}</code>` : `📁 No name: the folder goes by its label.`) +
        ` · 🏷️ label <code>${esc(lab || "(none)")}</code>${f && nm.trim() && lab !== nm.trim() ? ` <span class="dimtext">(${esc(f.nice)} labels: ${f.labelMax} plain characters${fs === "vfat" ? ", upper-case" : ""})</span>` : ""}`;
      const match = cf.value === name;
      go.disabled = !match || !fs;
      go.textContent = !fs ? "Nothing I can make yet" : match ? `💣 Erase ${name} and make it ${f.nice}` : "Type the name first";
      if (match && !cf.dataset.ready) { cf.dataset.ready = "1"; $("#fok", m).textContent = pick(READY); $("#fgo", m).classList.add("armed"); }
      if (!match) { delete cf.dataset.ready; go.classList.remove("armed");
        $("#fok", m).innerHTML = cf.value && !name.startsWith(cf.value) ? "That's not quite it. Exactly as shown, capitals and all." : "&nbsp;"; }
    };
    m.querySelectorAll('input[name="fs"]').forEach((r) => (r.onchange = update));
    $("#fname", m).oninput = update; cf.oninput = update;
    cf.addEventListener("paste", (e) => { e.preventDefault(); toast("Nice try. 😏", "Type it out. That's the whole point."); });
    $("#fcancel", m).onclick = () => { closeModal(); toast(pick(["Phew. Nothing was harmed.", "Wise. The bits live another day.", "Stand down. All files accounted for."])); };
    update();
    cf.focus();
    const run = async () => {
      const body = { dev, key: d.key, confirm: cf.value, fs: fsNow(), name: $("#fname", m).value, mount: $("#fmount", m).checked };
      $("#modalBody").querySelectorAll("input,button").forEach((x) => (x.disabled = true));
      go.textContent = "⏳ " + pick(SWEEPING);
      const spin = setInterval(() => { go.textContent = "⏳ " + pick(SWEEPING); }, 2500);
      busyUntil = Date.now() + 30 * 60000;
      let r;
      try { r = await api("/api/format", body); } finally { clearInterval(spin); busyUntil = 0; }
      if (r.ok) {
        closeModal();
        toast(`🧹 ${pick(CLEAN)} ${body.name || name} is ${r.fsNice} now.`,
          r.mountpoint ? `Mounted read-write at ${r.mountpoint}` : r.mountError ? `Formatted fine, but mounting it failed: ${r.mountError}` : r.path, r.mountError ? "warn" : "good");
        confetti(30, ["🧹", "🫧", "✨", "🧽", "💾"]);
        known.delete(d.key);
      } else if (r.busy) {
        showBusy(dev, r, () => formatAgain(body));
      } else {
        if ($("#fgo") === go) {           // dialog still open: let them fix it and try again
          $("#modalBody").querySelectorAll("input,button").forEach((x) => (x.disabled = false));
          $("#modalBody").querySelectorAll(".fsopt.off input").forEach((x) => (x.disabled = true));
          update();
        }
        toast("Didn't format it", r.error, "bad");
      }
      poll.now?.();
    };
    go.onclick = run;
    cf.addEventListener("keydown", (e) => { if (e.key === "Enter" && !go.disabled) run(); });
  });
}

async function formatAgain(body) {
  toast("Trying again…");
  const r = await api("/api/format", body);
  if (r.ok) { closeModal(); toast(`🧹 ${pick(CLEAN)}`, r.mountpoint ? `Mounted read-write at ${r.mountpoint}` : r.path, "good"); confetti(30, ["🧹", "🫧", "✨"]); }
  else if (r.busy) { showBusy(body.dev, r, () => formatAgain(body)); toast("Still holding on…", "", "warn"); }
  else toast("Didn't format it", r.error, "bad");
  poll.now?.();
}

/* ------------------------------------------------------------------ browsing */
const FILE_ICONS = [[/\.(mkv|mp4|avi|mov|m4v|wmv|ts|webm)$/i, "🎬"], [/\.(jpe?g|png|gif|bmp|heic|webp|tiff?)$/i, "🖼️"],
  [/\.(mp3|flac|wav|m4a|ogg|aac|wma)$/i, "🎵"], [/\.(zip|7z|rar|tar|gz|tgz|xz|bz2|zst)$/i, "📦"], [/\.(iso|img|qcow2|vmdk|vdi)$/i, "💿"],
  [/\.(pdf)$/i, "📕"], [/\.(docx?|odt|rtf|txt|md)$/i, "📄"], [/\.(xlsx?|csv|ods)$/i, "📊"], [/\.(bak|sql|mdf|ldf)$/i, "🗃️"],
  [/\.(exe|msi|deb|rpm|sh|bat|ps1)$/i, "⚙️"]];
const fileIcon = (n) => (FILE_ICONS.find(([re]) => re.test(n)) || [0, "📄"])[1];
let B = { dev: "", path: "", items: [], sort: "name", dir: 1, filter: "" };

async function openBrowser(dev, path) {
  const r = await api(`/api/browse?dev=${encodeURIComponent(dev)}&path=${encodeURIComponent(path)}`);
  if (r.ok === false) return toast("Can't open that", r.error, "bad");
  B = { ...B, dev, path: r.path, items: r.items, truncated: r.truncated, mountpoint: r.mountpoint, filter: "" };
  drawBrowser();
}
function drawBrowser() {
  const [, v] = findVol(B.dev);
  const parts = B.path ? B.path.split("/") : [];
  let crumbs = `<a data-go="">${esc(v ? v.label || v.kname : B.dev)}</a>`;
  parts.forEach((p, i) => { crumbs += ` / <a data-go="${esc(parts.slice(0, i + 1).join("/"))}">${esc(p)}</a>`; });
  let items = B.items.filter((i) => !B.filter || i.name.toLowerCase().includes(B.filter.toLowerCase()));
  const k = B.sort;
  items.sort((a, b) => (b.dir - a.dir) || (k === "name" ? a.name.localeCompare(b.name, undefined, { numeric: true }) : (a[k] - b[k])) * B.dir);
  const files = B.items.filter((i) => !i.dir), dirs = B.items.length - files.length;
  const total = files.reduce((n, f) => n + f.size, 0);
  const rows = items.map((i) => {
    const rel = (B.path ? B.path + "/" : "") + i.name;
    const url = `/api/file?dev=${encodeURIComponent(B.dev)}&path=${encodeURIComponent(rel)}`;
    return i.dir
      ? `<tr class="dir"><td class="name" data-go="${esc(rel)}">📁 ${esc(i.name)}${i.link ? " ↪" : ""}</td><td class="num">—</td><td class="num">${esc(new Date(i.mtime * 1000).toLocaleDateString())}</td><td></td></tr>`
      : `<tr><td class="name"><a href="${url}" target="_blank" rel="noopener">${fileIcon(i.name)} ${esc(i.name)}</a></td><td class="num">${bytes(i.size)}</td>
         <td class="num">${esc(new Date(i.mtime * 1000).toLocaleDateString())}</td><td class="num"><a href="${url}&download=1" title="Download">⬇</a></td></tr>`;
  }).join("");
  const arrow = (c) => (B.sort === c ? (B.dir > 0 ? " ▲" : " ▼") : "");
  showModal(`<h2>📂 Browsing ${esc(v ? v.label || v.kname : B.dev)}</h2>
    <div class="dimtext"><code>${esc(B.mountpoint)}${B.path ? "/" + esc(B.path) : ""}</code> · ${dirs} folder${dirs === 1 ? "" : "s"}, ${files.length} file${files.length === 1 ? "" : "s"} (${bytes(total)} here)${B.truncated ? " · showing the first 5,000" : ""}</div>
    <div class="crumbs">${crumbs}</div>
    <div class="browsebar"><input id="flt" placeholder="Filter this folder…" value="${esc(B.filter)}">
      <button class="small" id="fsize">How big is this folder, really?</button></div>
    <table><thead><tr><th data-sort="name">Name${arrow("name")}</th><th class="num" data-sort="size">Size${arrow("size")}</th><th class="num" data-sort="mtime">Modified${arrow("mtime")}</th><th></th></tr></thead>
    <tbody>${rows || `<tr><td colspan="4" class="dimtext" style="text-align:center;padding:30px">Empty. Not even a Thumbs.db. 🌵</td></tr>`}</tbody></table>`, (m) => {
    m.querySelectorAll("[data-go]").forEach((a) => (a.onclick = () => openBrowser(B.dev, a.dataset.go)));
    m.querySelectorAll("[data-sort]").forEach((th) => (th.onclick = () => {
      if (B.sort === th.dataset.sort) B.dir = -B.dir; else { B.sort = th.dataset.sort; B.dir = th.dataset.sort === "name" ? 1 : -1; }
      drawBrowser();
    }));
    const f = $("#flt", m);
    f.oninput = () => { B.filter = f.value; const pos = f.selectionStart; drawBrowser(); const nf = $("#flt"); nf.focus(); nf.setSelectionRange(pos, pos); };
    $("#fsize", m).onclick = async (e) => {
      e.target.disabled = true; e.target.textContent = "Counting… 🧮";
      const r = await api(`/api/foldersize?dev=${encodeURIComponent(B.dev)}&path=${encodeURIComponent(B.path)}`);
      e.target.textContent = r.ok === false ? "Couldn't count" : `${bytes(r.size)} in ${r.files.toLocaleString()} files${r.partial ? " (gave up counting after 20 s)" : ""}`;
    };
  });
}

/* ------------------------------------------------------------------ drive history */
$("#historyBtn").onclick = () => {
  const h = S.history || [];
  const rows = h.map((d) => `<tr><td>${d.present ? "🟢" : "⚪"} <b>${esc(d.nickname || (d.labels || [])[0] || d.model || "Drive")}</b>
      <div class="dimtext" style="font-size:12px">${esc(d.model || "")}${d.serial ? " · " + esc(d.serial) : ""}${(d.labels || []).length ? " · " + esc(d.labels.join(", ")) : ""}</div>
      ${d.note ? `<div class="note">${esc(d.note)}</div>` : ""}</td>
    <td class="num">${bytes(d.size)}</td><td class="num">${d.timesSeen || 1}×</td><td class="num">${esc(ago(d.lastSeen))}</td>
    <td class="num"><button class="small" data-hedit="${esc(d.key)}">✏️</button> <button class="small" data-hforget="${esc(d.key)}" title="Forget it">🗑</button></td></tr>`).join("");
  showModal(`<h2>📒 Every drive I've met</h2><p class="dimtext">Handy for working through a drawer of old keys: give each one a note, and you'll know which you've already checked.</p>
    <table><thead><tr><th>Drive</th><th class="num">Size</th><th class="num">Seen</th><th class="num">Last</th><th></th></tr></thead><tbody>${rows || `<tr><td colspan="5" class="dimtext">Nobody yet.</td></tr>`}</tbody></table>`, (m) => {
    m.querySelectorAll("[data-hedit]").forEach((b) => (b.onclick = () => editDisk(b.dataset.hedit)));
    m.querySelectorAll("[data-hforget]").forEach((b) => (b.onclick = async () => {
      if (!confirm("Forget this drive and its notes?")) return;
      await api("/api/forget", { key: b.dataset.hforget });
      const j = await api("/api/state"); if (j.disks) S = j;
      $("#historyBtn").onclick();
    }));
  });
};

/* ------------------------------------------------------------------ updates */
async function checkUpdateDot() {
  const u = await api("/api/update");
  $("#updateDot").classList.toggle("hidden", !(u.status && u.status.behind > 0));
  return u;
}
$("#updatesBtn").onclick = async () => {
  const draw = async () => {
    const u = await checkUpdateDot();
    const st = u.status || {}, v = u.version || {};
    const commits = (st.commits || []).map((c) => `<li><code>${esc(c.short)}</code> ${esc(c.subject)}</li>`).join("");
    showModal(`<h2>⚙ Updates</h2>
      <p>Running <code>${esc(v.short || "?")}</code> ${esc(v.subject || "")}${v.date ? ` <span class="dimtext">(${esc(new Date(v.date).toLocaleDateString())})</span>` : ""}</p>
      ${u.enabled ? `<p>${u.running ? "⏳ Working on it…" : esc(st.message || "Not checked yet.")}${st.checkedAt ? ` <span class="dimtext">· checked ${esc(ago(Date.parse(st.checkedAt) / 1000))}</span>` : ""}</p>
        ${commits ? `<div class="dimtext">What's new:</div><ul class="commits">${commits}</ul>` : ""}
        ${st.state === "failed" && st.log ? `<pre>${esc(st.log)}</pre>` : ""}
        <div class="row"><button id="uc">Check now</button>${st.behind > 0 ? `<button class="primary" id="uu">Update now</button>` : ""}</div>`
      : `<p class="dimtext">In-app updates need the GitHub install (see the README). This copy was installed from a folder.</p>`}`, (m) => {
      const c = $("#uc", m), up = $("#uu", m);
      if (c) c.onclick = async () => { await api("/api/update/check", {}); toast("Checking GitHub…"); setTimeout(draw, 4000); };
      if (up) up.onclick = async () => { await api("/api/update/update", {}); toast("Updating. I'll be back in a few seconds. 🛠️"); setTimeout(() => location.reload(), 9000); };
    });
  };
  draw();
};

$("#tip").textContent = "💡 " + pick(TIPS);
poll.now = async () => { const j = await api("/api/state"); if (j.disks) { S = j; render(); showYanks(); } };
poll();
checkUpdateDot();
setInterval(checkUpdateDot, 30 * 60 * 1000);
