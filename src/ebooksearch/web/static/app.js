"use strict";
(function () {
  const $ = (sel, root) => (root || document).querySelector(sel);
  const $$ = (sel, root) => Array.from((root || document).querySelectorAll(sel));

  // ---- small helpers
  let toastTimer;
  function toast(message) {
    const el = $("#toast");
    el.textContent = message;
    el.classList.add("show");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.remove("show"), 3500);
  }
  async function post(url, body) {
    const response = await fetch(url, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}),
    });
    let data = {};
    try { data = await response.json(); } catch (e) { /* not JSON */ }
    if (!response.ok) throw new Error(data.error || data.detail || "The request failed (" + response.status + ").");
    return data;
  }
  function confirmed(el) {
    return !el.dataset.confirm || window.confirm(el.dataset.confirm);
  }

  // ---- theme
  $("#theme").addEventListener("click", () => {
    const root = document.documentElement;
    const dark = root.dataset.theme ? root.dataset.theme === "dark"
      : window.matchMedia("(prefers-color-scheme: dark)").matches;
    root.dataset.theme = dark ? "light" : "dark";
    try { localStorage.setItem("theme", root.dataset.theme); } catch (e) { /* private mode */ }
  });

  // ---- search page: spinner only when slow, option changes re-run the search, keyboard
  const form = $("#searchform");
  if (form) {
    form.addEventListener("submit", () => setTimeout(() => form.classList.add("slow"), 300));
    window.addEventListener("pageshow", () => form.classList.remove("slow"));
    $$("input[type=radio]", form).forEach((radio) => radio.addEventListener("change", () => {
      if ($("#q").value.trim() || $$("input[name=f]", form).length) form.requestSubmit();
    }));
  }
  $$("[data-autosubmit]").forEach((el) => el.addEventListener("change", () => el.form.requestSubmit()));

  const hits = $$(".hit");
  let active = -1;
  function activate(index) {
    if (!hits.length) return;
    active = Math.max(0, Math.min(hits.length - 1, index));
    hits.forEach((hit, i) => hit.classList.toggle("active", i === active));
    hits[active].scrollIntoView({ block: "nearest" });
  }
  document.addEventListener("keydown", (event) => {
    const typing = /^(INPUT|TEXTAREA|SELECT)$/.test(document.activeElement.tagName);
    if (event.key === "/" && !typing) {
      const box = $("#q") || $("input[type=search]");
      if (box) { event.preventDefault(); box.focus(); box.select(); }
    } else if (event.key === "Escape" && typing) {
      document.activeElement.blur();
    } else if (!typing && hits.length && !event.metaKey && !event.ctrlKey && !event.altKey) {
      if (event.key === "ArrowDown" || event.key === "j") { event.preventDefault(); activate(active + 1); }
      else if (event.key === "ArrowUp" || event.key === "k") { event.preventDefault(); activate(active - 1); }
      else if (event.key === "Enter" && active >= 0) {
        const url = hits[active].dataset.open;
        if (url.startsWith("/file/")) window.open(url, "_blank", "noopener"); else location.href = url;
      }
    }
  });
  if (document.activeElement === $("#q") && hits.length) { /* keep typing focus */ }

  const save = $("#save-search");
  if (save) save.addEventListener("click", async () => {
    const name = window.prompt("Name for this saved search:", save.dataset.query);
    if (!name) return;
    try { await post("/api/searches", { query: save.dataset.query, params: save.dataset.params, name });
      toast("Saved. It is listed on the search home page."); } catch (e) { toast(e.message); }
  });
  $$("[data-delete-search]").forEach((button) => button.addEventListener("click", async () => {
    try { await post("/api/searches/" + button.dataset.deleteSearch + "/delete"); button.closest("li").remove(); }
    catch (e) { toast(e.message); }
  }));

  // ---- open in the system reader / file manager (book and reader pages)
  const bookEl = $("[data-book]");
  const bookId = bookEl && bookEl.dataset.book;
  $$("button[data-open]").forEach((button) => button.addEventListener("click", async () => {
    try { await post("/api/open/" + bookId, { what: button.dataset.open }); } catch (e) { toast(e.message); }
  }));
  const target = $("#target");
  if (target) target.scrollIntoView({ block: "center" });

  // ---- book page: every field saves on change
  if ($("article.book")) {
    const api = "/api/book/" + bookId;
    const flash = (el, ok) => {
      el.classList.add(ok ? "saved" : "failed");
      setTimeout(() => el.classList.remove("saved", "failed"), 1200);
    };
    async function saveField(el, body) {
      try { const data = await post(api, body); if (el) flash(el, true); return data; }
      catch (e) { if (el) flash(el, false); toast(e.message); return null; }
    }
    $$("[data-field]").forEach((el) => {
      let before = el.value;
      el.addEventListener("change", async () => {
        const data = await saveField(el, { [el.dataset.field]: el.value });
        if (data) { before = el.value; if (el.dataset.field === "title") document.title = el.value; }
        else el.value = before;
      });
    });
    const authors = $("#authors");
    authors.addEventListener("change", () => saveField(authors,
      { authors: authors.value.split(";").map((s) => s.trim()).filter(Boolean) }));

    function applyStatus(book) {
      $$("[data-status]").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.status === book.status)));
      for (const name of ["date_started", "date_finished", "progress"]) {
        const input = $('[data-field="' + name + '"]');
        if (input && book[name] != null) input.value = name === "progress" ? Math.round(book[name]) : book[name];
      }
    }
    $$("[data-status]").forEach((button) => button.addEventListener("click", async () => {
      const data = await saveField(null, { status: button.dataset.status });
      if (data) applyStatus(data.book);
    }));
    $$("[data-rating]").forEach((button) => button.addEventListener("click", async () => {
      const value = button.dataset.rating;
      const data = await saveField(null, { rating: value === "" ? null : Number(value) });
      if (data) $$(".stars-input button[aria-label]").forEach((star) =>
        star.classList.toggle("on", data.book.rating != null && Number(star.dataset.rating) <= data.book.rating));
    }));

    const tagBox = $("#tags"), tagInput = $("#tag-input");
    function renderTags(tags) {
      $$(".chip", tagBox).forEach((chip) => chip.remove());
      tags.forEach((tag) => {
        const chip = document.createElement("span");
        chip.className = "chip on";
        chip.append(tag);
        const remove = document.createElement("button");
        remove.type = "button"; remove.textContent = "×"; remove.dataset.removeTag = tag;
        remove.setAttribute("aria-label", "Remove tag " + tag);
        chip.append(remove);
        tagBox.insertBefore(chip, tagInput);
      });
    }
    tagBox.addEventListener("click", async (event) => {
      const tag = event.target.dataset && event.target.dataset.removeTag;
      if (!tag) return;
      const data = await saveField(null, { remove_tags: [tag] });
      if (data) renderTags(data.book.tags);
    });
    async function addTag() {
      const names = tagInput.value.split(",").map((s) => s.trim()).filter(Boolean);
      if (!names.length) return;
      const data = await saveField(tagInput, { add_tags: names });
      if (data) { renderTags(data.book.tags); tagInput.value = ""; }
    }
    tagInput.addEventListener("keydown", (event) => { if (event.key === "Enter") { event.preventDefault(); addTag(); } });
    tagInput.addEventListener("change", addTag);

    $("#cover-file").addEventListener("change", async (event) => {
      const file = event.target.files[0];
      if (!file) return;
      const body = new FormData();
      body.append("file", file);
      const response = await fetch(api + "/cover", { method: "POST", body });
      if (response.ok) $("#cover").src = "/cover/" + bookId + "?t=" + Date.now();
      else toast((await response.json()).error || "Could not use that image.");
    });
  }

  // ---- library: add books by uploading files (button or drag and drop)
  const uploadInput = $("#upload-files");
  if (uploadInput) {
    const panel = $("#uploads");
    const list = $("ul", panel);
    const note = $("#uploads-note");
    const queue = [];
    let busy = false, added = 0;

    function send(file, row) {
      return new Promise((resolve) => {
        const status = $(".s", row);
        const xhr = new XMLHttpRequest();
        xhr.open("POST", "/api/upload?name=" + encodeURIComponent(file.name));
        xhr.upload.addEventListener("progress", (event) => {
          if (event.lengthComputable) status.textContent = Math.round(100 * event.loaded / event.total) + "%";
        });
        xhr.addEventListener("load", () => {
          let data = {};
          try { data = JSON.parse(xhr.responseText); } catch (e) { /* not JSON */ }
          if (xhr.status === 200 && data.status === "added") {
            added++;
            row.className = "ok";
            status.textContent = data.indexable ? "Added, indexing…" : "Added (this format is listed but not searchable yet)";
          } else if (xhr.status === 200 && data.status === "duplicate") {
            status.innerHTML = "";
            const link = document.createElement("a");
            link.href = "/book/" + data.book_id;
            link.textContent = "Already in the library";
            status.appendChild(link);
          } else {
            row.className = "bad";
            status.textContent = (data.error || data.detail || "Upload failed (" + xhr.status + ")").replace(file.name + ": ", "");
          }
          resolve();
        });
        xhr.addEventListener("error", () => { row.className = "bad"; status.textContent = "Connection lost"; resolve(); });
        xhr.send(file);
      });
    }

    async function waitForIndex() {
      note.textContent = "Indexing the new books. You can keep using the app; this page refreshes when they are searchable.";
      for (;;) {
        await new Promise((r) => setTimeout(r, 1500));
        let info;
        try { info = await (await fetch("/api/index")).json(); } catch (e) { continue; }
        if (!info.running && !busy) break;
        const s = info.state || {};
        if (s.phase === "embedding" && s.total) note.textContent = "Preparing search by meaning: " + s.done + " of " + s.total + " passages…";
      }
      location.href = "/library?sort=added";
    }

    async function run() {
      if (busy) return;
      busy = true;
      const before = added;
      while (queue.length) { const [file, row] = queue.shift(); await send(file, row); }
      busy = false;
      if (added > before && before === 0) waitForIndex();
    }

    function addFiles(files) {
      Array.from(files).forEach((file) => {
        const row = document.createElement("li");
        const name = document.createElement("span"); name.className = "n"; name.textContent = file.name;
        const status = document.createElement("span"); status.className = "s"; status.textContent = "Waiting";
        row.append(name, status);
        list.appendChild(row);
        queue.push([file, row]);
      });
      if (queue.length) { panel.hidden = false; run(); }
    }

    uploadInput.addEventListener("change", () => { addFiles(uploadInput.files); uploadInput.value = ""; });
    const zone = $("#dropzone");
    const hasFiles = (event) => event.dataTransfer && Array.from(event.dataTransfer.types).includes("Files");
    let depth = 0;
    window.addEventListener("dragenter", (event) => { if (hasFiles(event)) { depth++; zone.hidden = false; } });
    window.addEventListener("dragleave", (event) => { if (hasFiles(event) && --depth <= 0) { depth = 0; zone.hidden = true; } });
    window.addEventListener("dragover", (event) => { if (hasFiles(event)) event.preventDefault(); });
    window.addEventListener("drop", (event) => {
      if (!hasFiles(event)) return;
      event.preventDefault();
      depth = 0; zone.hidden = true;
      addFiles(event.dataTransfer.files);
    });
    window.addEventListener("beforeunload", (event) => { if (busy) event.preventDefault(); });
  }

  // ---- library: multi-select and bulk edit
  const bulkbar = $("#bulkbar");
  if (bulkbar) {
    const picks = () => $$(".pick:checked").map((box) => Number(box.value));
    const refresh = () => {
      const n = picks().length;
      bulkbar.hidden = n === 0;
      document.body.classList.toggle("picking", n > 0);
      $("#bulkcount").textContent = n;
    };
    document.addEventListener("change", (event) => {
      if (event.target.id === "selectall") $$(".pick").forEach((box) => { box.checked = event.target.checked; });
      if (event.target.classList.contains("pick") || event.target.id === "selectall") refresh();
    });
    $("#bulk-clear").addEventListener("click", () => { $$(".pick").forEach((box) => { box.checked = false; }); refresh(); });
    $("#bulk-apply").addEventListener("click", async () => {
      const split = (value, sep) => value.split(sep).map((s) => s.trim()).filter(Boolean);
      const body = {
        ids: picks(), status: $("#bulk-status").value, add: split($("#bulk-add").value, ","),
        remove: split($("#bulk-remove").value, ","), authors: split($("#bulk-author").value, ";"),
      };
      if (!body.status && !body.add.length && !body.remove.length && !body.authors.length) {
        toast("Choose a status, a tag or an author to apply."); return;
      }
      if (body.authors.length && !window.confirm(
        "Replace the authors of " + body.ids.length + " books with: " + body.authors.join("; ") + "?")) return;
      try { await post("/api/bulk", body); location.reload(); } catch (e) { toast(e.message); }
    });
  }

  // ---- settings: backup
  const backupButton = $("#backup-now");
  if (backupButton) {
    const line = $("#backup-status");
    const show = (info) => {
      backupButton.disabled = info.running;
      const failed = !info.running && (info.error || !info.last_ok);
      line.className = failed ? "notice error" : "muted";
      if (info.running) line.textContent = "Backing up… " + (info.message || "");
      else if (info.error) line.textContent = "Backup failed: " + info.error;
      else if (info.last) line.textContent = "Last backup " + info.last + ": " + info.last_result;
      return info.running;
    };
    const follow = async () => {
      let running = true;
      try { running = show(await (await fetch("/api/backup")).json()); } catch (e) { /* server restarting */ }
      if (running) setTimeout(follow, 1500);
    };
    backupButton.addEventListener("click", async () => {
      try { show(await post("/api/backup")); setTimeout(follow, 800); } catch (e) { toast(e.message); }
    });
    if (backupButton.dataset.running) follow();
  }

  // ---- settings: indexing controls and live progress
  const progress = $("#progress");
  if (progress) {
    const duration = (s) => s >= 3600 ? Math.floor(s / 3600) + " h " + Math.floor(s % 3600 / 60) + " min"
      : s >= 60 ? Math.floor(s / 60) + " min " + (s % 60) + " s" : s + " s";
    let wasRunning = progress.dataset.running === "true";
    function render(data) {
      const state = data.state, bar = $("#progress-bar");
      $("#progress-message").textContent = state.message || "Idle.";
      bar.hidden = !data.running;
      if (data.running && state.total) bar.value = 100 * state.done / state.total; else bar.removeAttribute("value");
      const unit = state.unit || "books";
      $("#progress-detail").textContent = data.running && state.total
        ? state.done.toLocaleString() + " of " + state.total.toLocaleString() + " " + unit
          + (state.rate ? " · " + state.rate.toLocaleString() + " passages/s" : "")
          + (state.eta ? " · about " + duration(state.eta) + " left" : "")
          + (state.current ? " · " + state.current.split("/").pop() : "")
        : "";
      $("#btn-start").disabled = data.running; $("#btn-rebuild").disabled = data.running;
      $("#btn-pause").disabled = !data.running;
      if ($("#btn-ocr")) $("#btn-ocr").disabled = data.running;
      if (wasRunning && !data.running) location.reload();  // refresh counts and the problems list
      wasRunning = data.running;
    }
    async function poll() {
      try { render(await (await fetch("/api/index")).json()); } catch (e) { /* server restarting */ }
      setTimeout(poll, wasRunning ? 1000 : 5000);
    }
    poll();
    $$("[data-index]").forEach((button) => button.addEventListener("click", async () => {
      if (!confirmed(button)) return;
      try { wasRunning = true; render(await post("/api/index", { action: button.dataset.index })); }
      catch (e) { toast(e.message); }
    }));
    $("#add-root").addEventListener("submit", async (event) => {
      event.preventDefault();
      try { await post("/api/roots", { path: event.target.path.value }); location.reload(); }
      catch (e) { toast(e.message); }
    });
    $$(".root").forEach((root) => {
      const id = root.dataset.root;
      $("[data-root-save]", root).addEventListener("click", async () => {
        try { await post("/api/roots/" + id, { exclude: $(".exclude", root).value }); toast("Saved. Applies at the next scan."); }
        catch (e) { toast(e.message); }
      });
      const del = $("[data-root-delete]", root);
      del.addEventListener("click", async () => {
        if (!confirmed(del)) return;
        try { await post("/api/roots/" + id, { delete: true }); location.reload(); } catch (e) { toast(e.message); }
      });
    });
  }
})();
