// Copyright 2027 Bodapati Bharat Chandra. All rights reserved.
// Licensed under the Apache License, Version 2.0
// SPDX-License-Identifier: Apache-2.0
// Project: TruvantaAI � https://github.com/BharatChandra-sys/fake-news-extension
// API is defined in config.js (loaded before this script)
let token = null;
let sessions = [];
let view = "checks";            // "checks" (past fact-checks) or "chats" (conversations)
let checkVerdict = "";
let checks = { items: [], total: 0 };
let searchTimer = null;

function nav(page) { window.location.href = chrome.runtime.getURL(`popup/${page}`); }

chrome.storage.local.get(["token"], async d => {
  if (!d.token) { nav("login.html"); return; }
  token = d.token;
  setView("checks");
});

document.getElementById("clear-btn").addEventListener("click", clearAll);

document.querySelectorAll(".vt").forEach(b => b.addEventListener("click", () => setView(b.dataset.view)));
document.querySelectorAll(".vf").forEach(b => b.addEventListener("click", () => { checkVerdict = b.dataset.verdict; loadChecks(); }));
document.getElementById("checks-q").addEventListener("input", () => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(loadChecks, 250);
});
document.getElementById("export-btn").addEventListener("click", exportChecks);

// ── Navigation ────────────────────────────────────────────────
document.getElementById("back-btn").addEventListener("click",    () => nav("popup.html"));
document.getElementById("bn-chat").addEventListener("click",      () => nav("popup.html"));
document.getElementById("bn-dashboard").addEventListener("click", () => nav("dashboard.html"));
document.getElementById("bn-review").addEventListener("click",    () => nav("review.html"));
document.getElementById("bn-history").addEventListener("click",   () => nav("history.html"));
document.getElementById("bn-settings").addEventListener("click",  () => nav("settings.html"));

function esc(s) {
  return String(s).replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;");
}

async function load() {
  const list = document.getElementById("sessions-list");
  list.innerHTML = `<div style="font-size:12px;color:var(--t3);text-align:center;padding:32px 0">Loading...</div>`;
  try {
    const res = await apiFetch("/history/sessions", {
      headers: buildHeaders({ Authorization: `Bearer ${token}` })
    });
    if (!res.ok) {
      if (res.status === 401) { nav("login.html"); return; }
      throw new Error(`Server error ${res.status}`);
    }
    const data = await readJsonSafe(res) || {};
    sessions = Array.isArray(data) ? data : (data.sessions || []);
    if (view !== "chats") return;                        // the user switched tabs while this loaded
    render();
  } catch(e) {
    list.innerHTML = `
      <div style="text-align:center;padding:40px 16px">
        <div style="font-size:12px;color:var(--fake);margin-bottom:10px">Could not load history</div>
        <div style="font-size:11px;color:var(--t3);margin-bottom:14px">Backend may be waking up. Try again.</div>
        <button id="retry-btn" style="padding:7px 18px;border-radius:8px;border:1px solid var(--a-bdr);background:var(--a-dim);color:var(--accent);font-size:12px;font-family:Inter,sans-serif;cursor:pointer">Retry</button>
      </div>`;
    document.getElementById("retry-btn").addEventListener("click", load);
  }
}

function render() {
  const list = document.getElementById("sessions-list");
  list.innerHTML = "";
  if (!sessions.length) {
    list.innerHTML = `
      <div style="text-align:center;padding:40px 0">
        <span class="material-symbols-outlined ms-24" style="color:var(--t3)">history</span>
        <div style="font-size:12px;color:var(--t3);margin-top:8px">No chat history yet</div>
        <div style="font-size:12px;color:var(--accent);margin-top:4px;cursor:pointer" id="go-chat">Start a conversation</div>
      </div>`;
    document.getElementById("go-chat").addEventListener("click", () => nav("popup.html"));
    return;
  }
  sessions.forEach(s => {
    const el = document.createElement("div");
    el.className = "list-item";
    el.style.display = "flex";
    el.style.alignItems = "center";
    el.style.gap = "10px";
    el.innerHTML = `
      <span class="material-symbols-outlined ms-16" style="color:var(--accent);flex-shrink:0">chat_bubble</span>
      <div style="flex:1;min-width:0;cursor:pointer" class="s-open">
        <div class="list-item-title">${esc(s.title)}</div>
        <div class="list-item-meta">${new Date(s.updated_at).toLocaleDateString()}</div>
      </div>
      <button class="icon-btn s-del" style="flex-shrink:0" aria-label="Delete chat" title="Delete chat">
        <span class="material-symbols-outlined ms-16">delete</span>
      </button>`;
    el.querySelector(".s-open").addEventListener("click", () => openSession(s.id));
    el.querySelector(".s-del").addEventListener("click", () => deleteSession(s.id));
    list.appendChild(el);
  });
}

function openSession(id) {
  chrome.storage.local.set({ currentSessionId: id }, () => nav("popup.html"));
}

async function deleteSession(id) {
  try {
    const res = await apiFetch(`/history/sessions/${id}`, {
      method: "DELETE",
      headers: buildHeaders({ Authorization: `Bearer ${token}` })
    });
    if (res.status === 401) { nav("login.html"); return; }
    sessions = sessions.filter(s => s.id !== id);
    render();
  } catch(e) {}
}

async function clearAll() {
  if (!confirm("Delete all chat history?")) return;
  // Try bulk-delete endpoint first (single request instead of N)
  try {
    const ids = sessions.map(s => s.id);
    const res = await apiFetch("/history/sessions/bulk-delete", {
      method: "POST",
      headers: buildHeaders({ Authorization: `Bearer ${token}`, "Content-Type": "application/json" }),
      body: JSON.stringify({ session_ids: ids }),
    });
    if (!res.ok) throw new Error("bulk-delete failed");
  } catch (_) {
    // Fallback: delete in batches of 5 to avoid hammering the backend
    const batchSize = 5;
    for (let i = 0; i < sessions.length; i += batchSize) {
      const batch = sessions.slice(i, i + batchSize);
      await Promise.allSettled(batch.map(s =>
        apiFetch(`/history/sessions/${s.id}`, {
          method: "DELETE",
          headers: buildHeaders({ Authorization: `Bearer ${token}` }),
        })
      ));
    }
  }
  sessions = [];
  chrome.storage.local.remove("currentSessionId");
  render();
}


// ── Past checks: search, filter, export ───────────────────────
const VERDICT_LABEL = {
  real:      { text: "True",      color: "var(--real)" },
  fake:      { text: "False",     color: "var(--fake)" },
  uncertain: { text: "Uncertain", color: "var(--warn)" },
};

function setView(next) {
  view = next;
  document.querySelectorAll(".vt").forEach(b => {
    const on = b.dataset.view === view;
    b.style.background = on ? "var(--a-dim)" : "none";
    b.style.color = on ? "var(--accent)" : "var(--t3)";
    b.style.borderColor = on ? "var(--a-bdr)" : "transparent";
    b.setAttribute("aria-selected", String(on));
  });
  document.getElementById("checks-controls").hidden = view !== "checks";
  document.getElementById("clear-btn").hidden = view !== "chats";
  if (view === "checks") loadChecks(); else load();
}

function checksParams() {
  const p = new URLSearchParams();
  const q = document.getElementById("checks-q").value.trim();
  if (q) p.set("q", q);
  if (checkVerdict) p.set("verdict", checkVerdict);
  return p;
}

async function loadChecks() {
  const list = document.getElementById("sessions-list");
  document.querySelectorAll(".vf").forEach(b => {
    const on = b.dataset.verdict === checkVerdict;
    b.style.background = on ? "var(--a-dim)" : "none";
    b.style.borderColor = on ? "var(--a-bdr)" : "";
  });
  try {
    const res = await apiFetch(`/history/checks?${checksParams()}`, {
      headers: buildHeaders({ Authorization: `Bearer ${token}` })
    });
    if (res.status === 401) { nav("login.html"); return; }
    if (!res.ok) throw new Error(`Server error ${res.status}`);
    if (view !== "checks") return;                       // the user switched tabs while this loaded
    checks = (await readJsonSafe(res)) || { items: [], total: 0 };
    renderChecks();
  } catch (e) {
    if (view !== "checks") return;
    list.innerHTML = `<div style="text-align:center;padding:40px 16px;font-size:12px;color:var(--t3)">Could not load your checks. The backend may be waking up; try again in a moment.</div>`;
  }
}

function renderChecks() {
  const list = document.getElementById("sessions-list");
  list.innerHTML = "";
  if (!checks.items.length) {
    const filtered = checkVerdict || document.getElementById("checks-q").value.trim();
    list.innerHTML = `<div style="text-align:center;padding:40px 16px;font-size:12px;color:var(--t3)">${
      filtered ? "No checks match." : "No checks yet. Highlight a sentence on any page and press Check."}</div>`;
    return;
  }
  checks.items.forEach(c => {
    const v = VERDICT_LABEL[c.verdict] || VERDICT_LABEL.uncertain;
    const when = c.checked_at ? new Date(c.checked_at + (c.checked_at.endsWith("Z") ? "" : "Z")).toLocaleDateString() : "";
    const pct = c.confidence == null ? "" : ` · ${Math.round(c.confidence * 100)}%`;
    const row = document.createElement("div");
    row.className = "list-item";
    row.innerHTML = `
      <div class="list-item-title" style="white-space:normal">${esc(c.claim)}</div>
      <div class="list-item-meta"><span style="color:${v.color};font-weight:600">${v.text}</span>${pct} · ${when}</div>`;
    list.appendChild(row);
  });
  if (checks.total > checks.items.length) {
    const more = document.createElement("div");
    more.style.cssText = "text-align:center;padding:12px 0;font-size:11px;color:var(--t3)";
    more.textContent = `Showing the latest ${checks.items.length} of ${checks.total}. Export to get them all.`;
    list.appendChild(more);
  }
}

async function exportChecks() {
  const btn = document.getElementById("export-btn");
  const label = btn.textContent;
  btn.disabled = true;
  try {
    const res = await apiFetch(`/history/checks/export?${checksParams()}`, {
      headers: buildHeaders({ Authorization: `Bearer ${token}` })
    });
    if (res.status === 401) { nav("login.html"); return; }
    if (!res.ok) throw new Error(`Server error ${res.status}`);
    const url = URL.createObjectURL(await res.blob());
    const a = document.createElement("a");
    a.href = url;
    a.download = "truvanta-checks.csv";
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 2000);
  } catch (e) {
    btn.textContent = "Export failed";
    setTimeout(() => { btn.textContent = label; }, 1800);
  } finally {
    btn.disabled = false;
  }
}
