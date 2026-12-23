(() => {
  "use strict";
  const $ = (s) => document.querySelector(s);
  const els = {
    scroller: $("#scroller"), messages: $("#messages"), empty: $("#empty"), input: $("#input"),
    send: $("#send"), form: $("#composer"), file: $("#fileInput"), attachment: $("#attachment"),
    quick: $("#quick"), status: $("#status"), overlay: $("#dropOverlay"),
    newChat: $("#newChat"), newChatTop: $("#newChatTop"), chatList: $("#chatList"), chatTitle: $("#chatTitle"),
    openSide: $("#openSide"), closeSide: $("#closeSide"), backdrop: $("#backdrop"), retention: $("#retention"),
    pinDialog: $("#pinDialog"), pinForm: $("#pinForm"), pinInput: $("#pinInput"), pinError: $("#pinError"),
    viewer: $("#viewer"), viewerImg: $("#viewerImg"),
  };

  let sessionId = null;      // null = new chat not yet created on the server
  let chats = [];
  let pendingFile = null;
  let currentImage = null;
  let busy = false;
  let loadToken = 0;         // ignore stale chat loads when switching quickly

  const QUICK = [
    { label: "½ size", name: "resize", args: { percent: 50 } },
    { label: "Under 500 KB", name: "compress", args: { target_kb: 500 } },
    { label: "Under 200 KB", name: "compress", args: { target_kb: 200 } },
    { label: "→ JPG", name: "convert_format", args: { format: "jpeg" } },
    { label: "→ WebP", name: "convert_format", args: { format: "webp" } },
    { label: "→ PNG", name: "convert_format", args: { format: "png" } },
    { label: "Square crop", name: "crop", args: { aspect_ratio: "1:1" } },
    { label: "Rotate ↻", name: "rotate", args: { degrees: 90 } },
    { label: "Remove metadata", name: "strip_metadata", args: {} },
    { label: "Undo", name: "undo", args: {}, needsUndo: true },
    { label: "Original", name: "reset_to_original", args: {}, needsUndo: true },
  ];

  const ICON = {
    trash: '<svg viewBox="0 0 24 24"><path d="M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13"/></svg>',
    image: '<svg viewBox="0 0 24 24"><rect x="3" y="4" width="18" height="16" rx="3"/><path d="M3 16l5-5 4 4 3-3 6 6"/></svg>',
    download: '<svg viewBox="0 0 24 24"><path d="M12 4v12m0 0l-5-5m5 5l5-5M5 20h14"/></svg>',
  };

  // ---------------------------------------------------------------- storage (best effort)
  const store = {
    get(k) { try { return localStorage.getItem(k); } catch { return null; } },
    set(k, v) { try { localStorage.setItem(k, v); } catch {} },
    del(k) { try { localStorage.removeItem(k); } catch {} },
  };

  // ---------------------------------------------------------------- api
  async function api(path, opts = {}) {
    const res = await fetch(path, { credentials: "same-origin", ...opts });
    if (res.status === 401) {
      await askPin();
      return api(path, opts);
    }
    let body = null;
    try { body = await res.json(); } catch {}
    if (!res.ok) {
      const err = new Error((body && body.detail) || `HTTP ${res.status}`);
      err.status = res.status;
      throw err;
    }
    return body;
  }

  function askPin() {
    return new Promise((resolve) => {
      els.pinError.hidden = true;
      els.pinInput.value = "";
      if (!els.pinDialog.open) els.pinDialog.showModal();
      els.pinForm.onsubmit = async (e) => {
        e.preventDefault();
        const r = await fetch("/api/login", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ pin: els.pinInput.value }),
        });
        if (r.ok) { els.pinDialog.close(); resolve(); return; }
        let msg = "Wrong PIN";
        try { msg = (await r.json()).detail || msg; } catch {}
        els.pinError.textContent = msg;
        els.pinError.hidden = false;
        els.pinInput.select();
      };
    });
  }

  async function checkHealth() {
    try {
      const h = await api("/api/health");
      const ok = h.ollama && h.model_available;
      els.status.className = "status " + (ok ? "ok" : "bad");
      els.status.querySelector("span").textContent = ok ? h.model : (h.ollama ? `${h.model} missing` : "Ollama offline");
      els.status.title = ok ? `Local model: ${h.model}` : "The local LLM isn't available — quick buttons still work.";
    } catch {
      els.status.className = "status bad";
      els.status.querySelector("span").textContent = "server offline";
    }
  }

  // ---------------------------------------------------------------- chat list (sidebar)
  function ago(ts) {
    const s = Date.now() / 1000 - ts;
    if (s < 60) return "just now";
    if (s < 3600) return `${Math.floor(s / 60)} min ago`;
    if (s < 86400) return `${Math.floor(s / 3600)} h ago`;
    return `${Math.floor(s / 86400)} d ago`;
  }

  function leftText(expires) {
    const s = expires - Date.now() / 1000;
    if (s <= 0) return "deleting soon";
    const h = Math.floor(s / 3600);
    if (h >= 24) return `${Math.floor(h / 24)} d ${h % 24} h`;
    if (h >= 1) return `${h} h`;
    return `${Math.max(1, Math.floor(s / 60))} min`;
  }

  function groupOf(ts) {
    const d = new Date(ts * 1000);
    const today = new Date(); today.setHours(0, 0, 0, 0);
    const yest = new Date(today); yest.setDate(yest.getDate() - 1);
    if (d >= today) return "Today";
    if (d >= yest) return "Yesterday";
    return "Earlier";
  }

  async function loadChats() {
    try {
      const r = await api("/api/chats");
      chats = r.chats;
      if (r.retention_hours) {
        const h = r.retention_hours;
        const label = h % 24 === 0 ? `${h / 24} day${h === 24 ? "" : "s"}` : `${h} hours`;
        els.retention.lastChild.textContent = ` Chats auto-delete ${label} after last use`;
      }
      renderChats();
    } catch { /* offline — keep what we have */ }
  }

  function renderChats() {
    els.chatList.innerHTML = "";
    if (!chats.length) {
      els.chatList.append(el("div", "chat-empty", "No chats yet.<br>Upload an image to start."));
      return;
    }
    let group = null;
    for (const c of chats) {
      const g = groupOf(c.updated);
      if (g !== group) { els.chatList.append(el("div", "chat-group", g)); group = g; }
      const item = el("div", "chat-item" + (c.id === sessionId ? " active" : ""));
      item.setAttribute("role", "button");
      item.tabIndex = 0;
      item.dataset.id = c.id;
      const left = c.expires - Date.now() / 1000;
      item.title = `${c.title}\nAuto-deletes in ${leftText(c.expires)} if unused`;

      let th;
      if (c.thumb) { th = el("img", "th"); th.src = c.thumb; th.alt = ""; th.loading = "lazy"; }
      else th = el("div", "th", ICON.image);
      const tx = el("div", "tx");
      tx.append(el("b", "", esc(c.title)));
      const sub = left < 6 * 3600
        ? el("span", "soon", `deletes in ${leftText(c.expires)}`)
        : el("span", "", esc([ago(c.updated), c.subtitle].filter(Boolean).join(" · ")));
      tx.append(sub);
      const del = el("button", "del", ICON.trash);
      del.type = "button";
      del.title = "Delete chat";
      del.setAttribute("aria-label", `Delete chat ${c.title}`);
      del.onclick = (e) => { e.stopPropagation(); deleteChat(c.id, c.title); };
      item.append(th, tx, del);
      item.onclick = () => openChat(c.id);
      item.onkeydown = (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); openChat(c.id); } };
      els.chatList.append(item);
    }
  }

  function markActive() {
    els.chatList.querySelectorAll(".chat-item").forEach((x) => x.classList.toggle("active", x.dataset.id === sessionId));
  }

  async function openChat(id) {
    closeSide();
    if (busy || id === sessionId) return;
    const token = ++loadToken;
    try {
      const s = await api(`/api/session/${id}`);
      if (token !== loadToken) return;
      sessionId = s.id;
      store.set("pixchat_last", sessionId);
      clearAttachment();
      els.messages.innerHTML = "";
      s.messages.forEach(renderMessage);
      setTitle(s.title);
      setImage(s.image);
      refreshEmpty();
      markActive();
      scrollDown(false);
    } catch (e) {
      if (e.status === 404) { await loadChats(); newChat(); flash("That chat no longer exists (it may have auto-deleted)."); }
      else flash(`Couldn't open chat: ${e.message}`);
    }
  }

  function newChat() {
    closeSide();
    if (busy) return;
    ++loadToken;
    sessionId = null;
    store.del("pixchat_last");
    clearAttachment();
    els.messages.innerHTML = "";
    setTitle("");
    setImage(null);
    refreshEmpty();
    markActive();
    els.input.focus({ preventScroll: true });
  }

  async function deleteChat(id, title) {
    if (!confirm(`Delete “${title}”? Its images will be removed from this computer.`)) return;
    try { await api(`/api/session/${id}`, { method: "DELETE" }); } catch { /* already gone */ }
    if (id === sessionId) newChat();
    await loadChats();
  }

  function setTitle(t) {
    els.chatTitle.textContent = t || "New chat";
    document.title = t ? `${t} · PixChat` : "PixChat";
  }

  // mobile drawer
  function openSide() { document.body.classList.add("side-open"); els.backdrop.hidden = false; }
  function closeSide() { document.body.classList.remove("side-open"); els.backdrop.hidden = true; }
  els.openSide.onclick = openSide;
  els.closeSide.onclick = closeSide;
  els.backdrop.onclick = closeSide;
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeSide(); });

  // ---------------------------------------------------------------- rendering
  const esc = (s) => String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const md = (s) => esc(s)
    .replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>")
    .replace(/(^|[\s(])\*(?!\s)(.+?)\*(?=[\s).,!?:]|$)/g, "$1<em>$2</em>")
    .replace(/`([^`]+)`/g, "<code>$1</code>");

  function fmtBytes(n) {
    if (n < 1024) return `${n} B`;
    if (n < 1048576) return `${(n / 1024).toFixed(1)} KB`;
    return `${(n / 1048576).toFixed(2)} MB`;
  }

  function el(tag, cls, html) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (html != null) e.innerHTML = html;
    return e;
  }

  function renderMessage(m) {
    const li = el("li", `msg ${m.role}${m.quick ? " quick" : ""}`);
    if (m.role === "user" && m.image) {
      const img = el("img", "thumb-user");
      img.src = m.image.preview;
      img.alt = "Uploaded image";
      img.onclick = () => openViewer(m.image.preview);
      li.append(img);
    }
    if (m.text) li.append(el("div", "bubble", md(m.text)));
    if (m.role === "bot" && m.image) li.append(card(m.image));
    if (m.role === "bot" && m.ms) li.append(el("div", "meta", `local LLM · ${(m.ms / 1000).toFixed(1)}s`));
    els.messages.append(li);
    return li;
  }

  function card(info) {
    const c = el("div", "card");
    const pic = el("div", "pic");
    const img = el("img");
    img.src = info.preview;
    img.alt = `Result ${info.width}×${info.height}`;
    img.loading = "lazy";
    img.onclick = () => openViewer(info.preview);
    pic.append(img);
    c.append(pic);

    const stats = el("div", "stats");
    stats.append(el("span", "chip", `${info.width}×${info.height}`));
    stats.append(el("span", "chip", info.format.toUpperCase()));
    stats.append(el("span", "chip", info.size_human));
    if (info.quality) stats.append(el("span", "chip", `q${info.quality}`));
    if (info.original_size && info.version !== info.original_version) {
      const d = Math.round((info.size / info.original_size - 1) * 100);
      if (d !== 0) stats.append(el("span", "chip " + (d < 0 ? "good" : "up"), `${d > 0 ? "+" : ""}${d}% vs original`));
    }
    c.append(stats);
    if (info.notes && info.notes.length) c.append(el("div", "notes", esc(info.notes.join(" · "))));

    const actions = el("div", "actions");
    const dl = el("a", "btn primary", `${ICON.download}Download`);
    dl.href = `${info.url}?download=1`;
    dl.setAttribute("download", info.download_name);
    const open = el("a", "btn secondary", "Full size");
    open.href = info.url;
    open.target = "_blank";
    open.rel = "noopener";
    actions.append(dl, open);
    c.append(actions);
    return c;
  }

  function openViewer(src) {
    els.viewerImg.src = src;
    els.viewer.showModal();
  }
  els.viewer.addEventListener("click", (e) => { if (e.target === els.viewer) els.viewer.close(); });

  function typing() {
    const li = el("li", "msg bot typing");
    const b = el("div", "bubble", `<span class="dots"><i></i><i></i><i></i></span><span class="t">thinking…</span>`);
    li.append(b);
    els.messages.append(li);
    const t0 = Date.now();
    const timer = setInterval(() => {
      const s = Math.floor((Date.now() - t0) / 1000);
      if (s >= 2) b.querySelector(".t").textContent = `thinking… ${s}s`;
    }, 500);
    scrollDown();
    return () => { clearInterval(timer); li.remove(); };
  }

  function scrollDown(smooth = true) {
    requestAnimationFrame(() => els.scroller.scrollTo({ top: els.scroller.scrollHeight, behavior: smooth ? "smooth" : "auto" }));
  }

  function refreshEmpty() {
    els.empty.hidden = els.messages.children.length > 0;
  }

  function setImage(info) {
    currentImage = info;
    els.quick.hidden = !info;
    els.quick.innerHTML = "";
    if (info) {
      QUICK.forEach((q) => {
        const b = el("button", "", esc(q.label));
        b.type = "button";
        b.disabled = busy || (q.needsUndo && !info.can_undo);
        b.onclick = () => quickAction(q);
        els.quick.append(b);
      });
      requestAnimationFrame(fadeQuick);
    }
    updatePlaceholder();
    updateSend();
  }

  function updatePlaceholder() {
    const narrow = window.matchMedia("(max-width: 520px)").matches;
    els.input.placeholder = currentImage
      ? (narrow ? "Tell me what to change…" : "What should I do with it? e.g. “800px wide, WebP, under 150 KB”")
      : (narrow ? "Attach an image to start…" : "Upload an image, then tell me what to do…");
  }
  window.addEventListener("resize", updatePlaceholder);

  function fadeQuick() {
    const q = els.quick;
    q.classList.toggle("more", q.scrollWidth - q.clientWidth - q.scrollLeft > 4);
  }
  els.quick.addEventListener("scroll", fadeQuick, { passive: true });
  window.addEventListener("resize", fadeQuick);

  function updateSend() {
    els.send.disabled = busy || (!els.input.value.trim() && !pendingFile);
  }

  // ---------------------------------------------------------------- attachment
  function attach(file) {
    if (!file) return;
    if (!/^image\//.test(file.type) && !/\.(heic|heif|avif|tiff?|ico|bmp)$/i.test(file.name)) {
      flash("That doesn't look like an image.");
      return;
    }
    pendingFile = file;
    const ext = (file.name.split(".").pop() || "").toUpperCase().slice(0, 4);
    els.attachment.innerHTML = "";
    let thumb;
    if (/^image\/(jpeg|png|webp|gif|avif|bmp)$/.test(file.type)) {
      thumb = el("img");
      thumb.src = URL.createObjectURL(file);
      thumb.alt = "";
    } else {
      thumb = el("div", "ph", esc(ext));
    }
    const info = el("div", "info", `<b>${esc(file.name)}</b><span>${fmtBytes(file.size)}</span>`);
    const x = el("button", "", "×");
    x.type = "button";
    x.title = "Remove";
    x.onclick = clearAttachment;
    els.attachment.append(thumb, info, x);
    els.attachment.hidden = false;
    els.input.focus();
    updateSend();
  }

  function clearAttachment() {
    pendingFile = null;
    els.attachment.hidden = true;
    els.attachment.innerHTML = "";
    els.file.value = "";
    updateSend();
  }

  function flash(text) {
    renderMessage({ role: "bot", text: `⚠️ ${text}` });
    refreshEmpty();
    scrollDown();
  }

  // ---------------------------------------------------------------- actions
  function setBusy(b) {
    busy = b;
    els.quick.querySelectorAll("button").forEach((x) => (x.disabled = b || x.disabled));
    if (!b) setImage(currentImage);
    updateSend();
  }

  function applyResponse(r) {
    r.messages.forEach(renderMessage);
    setImage(r.image);
    if (r.chat) {
      setTitle(r.chat.title);
      chats = [r.chat, ...chats.filter((c) => c.id !== r.chat.id)];
      renderChats();
    }
    refreshEmpty();
    scrollDown();
  }

  async function ensureSession() {
    if (sessionId) return sessionId;
    const s = await api("/api/session", { method: "POST" });
    sessionId = s.id;
    store.set("pixchat_last", sessionId);
    return sessionId;
  }

  async function sendMessage() {
    const text = els.input.value.trim();
    if (busy || (!text && !pendingFile)) return;
    const file = pendingFile;

    // optimistic user bubble (text only; uploads render once the server has a preview)
    let optimistic = null;
    if (!file) {
      optimistic = renderMessage({ role: "user", text });
      refreshEmpty();
    }
    els.input.value = "";
    autosize();
    clearAttachment();
    setBusy(true);
    const stop = typing();
    try {
      const fd = new FormData();
      fd.append("session_id", await ensureSession());
      fd.append("message", text);
      if (file) fd.append("file", file, file.name);
      const r = await api("/api/chat", { method: "POST", body: fd });
      stop();
      if (optimistic) optimistic.remove();
      applyResponse(r);
    } catch (e) {
      stop();
      if (optimistic) optimistic.remove();
      if (e.status === 404) {
        newChat();
        await loadChats();
        flash("That chat no longer exists (it may have auto-deleted). Started a new one — please send again.");
      } else {
        flash(`Something went wrong: ${e.message}`);
      }
      if (file) attach(file);
      els.input.value = text;
      autosize();
    } finally {
      setBusy(false);
      els.input.focus();
    }
  }

  async function quickAction(q) {
    if (busy || !sessionId) return;
    setBusy(true);
    const stop = typing();
    try {
      const r = await api("/api/tool", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ session_id: sessionId, name: q.name, arguments: q.args, label: q.label }),
      });
      stop();
      applyResponse(r);
    } catch (e) {
      stop();
      if (e.status === 404) { newChat(); await loadChats(); flash("That chat no longer exists — please upload the image again."); }
      else flash(e.message);
    } finally {
      setBusy(false);
    }
  }

  // ---------------------------------------------------------------- input wiring
  function autosize() {
    els.input.style.height = "auto";
    els.input.style.height = Math.min(els.input.scrollHeight, 160) + "px";
  }
  els.input.addEventListener("input", () => { autosize(); updateSend(); });
  els.input.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
      e.preventDefault();
      sendMessage();
    }
  });
  els.form.addEventListener("submit", (e) => { e.preventDefault(); sendMessage(); });
  els.file.addEventListener("change", () => attach(els.file.files[0]));

  document.addEventListener("paste", (e) => {
    const f = [...(e.clipboardData?.files || [])].find((x) => x.type.startsWith("image/"));
    if (f) { e.preventDefault(); attach(f); }
  });

  let dragDepth = 0;
  window.addEventListener("dragenter", (e) => {
    if (![...(e.dataTransfer?.types || [])].includes("Files")) return;
    e.preventDefault();
    dragDepth++;
    els.overlay.hidden = false;
  });
  window.addEventListener("dragover", (e) => e.preventDefault());
  window.addEventListener("dragleave", () => { if (--dragDepth <= 0) { dragDepth = 0; els.overlay.hidden = true; } });
  window.addEventListener("drop", (e) => {
    e.preventDefault();
    dragDepth = 0;
    els.overlay.hidden = true;
    const f = e.dataTransfer?.files?.[0];
    if (f) attach(f);
  });

  document.querySelectorAll(".examples span").forEach((s) => {
    s.style.cursor = "pointer";
    s.onclick = () => { els.input.value = s.textContent; autosize(); updateSend(); els.input.focus(); };
  });

  els.newChat.addEventListener("click", newChat);
  els.newChatTop.addEventListener("click", newChat);

  // ---------------------------------------------------------------- boot
  (async () => {
    checkHealth();
    setInterval(checkHealth, 30000);
    setInterval(() => { if (!busy) loadChats(); }, 60000); // keeps "x min ago" / expiry fresh
    await loadChats();
    const last = store.get("pixchat_last");
    if (last && chats.some((c) => c.id === last)) await openChat(last);
    else newChat();
  })();
})();
