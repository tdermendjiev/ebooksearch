"use strict";
// The in-browser EPUB reader: one chapter file at a time in a frame, with the
// passage a search hit pointed at scrolled into view and marked.
(function () {
  const state = JSON.parse(document.getElementById("epub-state").textContent);
  const frame = document.getElementById("epub-frame");
  const prev = document.getElementById("epub-prev");
  const next = document.getElementById("epub-next");
  const pos = document.getElementById("epub-pos");
  const chapter = document.getElementById("epub-chapter");
  const XHTML = "http://www.w3.org/1999/xhtml";
  const INVISIBLE = /[­​-‍﻿]/g;
  const BLOCKS = "p,li,blockquote,h1,h2,h3,h4,h5,h6,dd,dt,td,th,pre,figcaption,div";
  let index = state.start;
  let find = state.find; // only for the first page shown

  const squash = (text) => text.normalize("NFKC").replace(INVISIBLE, "").replace(/\s+/g, "");

  function show(i, fragment) {
    index = Math.max(0, Math.min(state.spine.length - 1, i));
    frame.src = state.base + state.spine[index] + (fragment || "");
  }

  function updateBar() {
    pos.textContent = (index + 1) + " / " + state.spine.length;
    prev.disabled = index <= 0;
    next.disabled = index >= state.spine.length - 1;
    if (chapter) {
      let chosen = 0;
      Array.from(chapter.options).forEach((option, n) => { if (Number(option.value) <= index) chosen = n; });
      chapter.selectedIndex = chosen;
    }
    const url = new URL(location.href);
    url.searchParams.set("at", index);
    if (!find) { url.searchParams.delete("chunk"); }
    history.replaceState(null, "", url);
  }

  // ---- the book's page, restyled to fit the app (and its dark theme)
  function restyle(doc) {
    const css = getComputedStyle(document.documentElement);
    const v = (name) => css.getPropertyValue(name).trim();
    const forced = document.documentElement.dataset.theme;
    const dark = forced ? forced === "dark" : matchMedia("(prefers-color-scheme: dark)").matches;
    let style = doc.getElementById("es-style");
    if (!style) {
      style = doc.createElementNS(XHTML, "style");
      style.id = "es-style";
      (doc.head || doc.documentElement).appendChild(style);
    }
    style.textContent =
      "html{background:" + v("--bg") + " !important}" +
      "body{max-width:44rem !important;margin:0 auto !important;padding:1.2rem 1.2rem 5rem !important;" +
      "line-height:1.6;font-size:1.08rem;overflow-wrap:break-word}" +
      "img,svg,video{max-width:100% !important;height:auto}" +
      "pre{white-space:pre-wrap}" +
      ".es-target{box-shadow:-.8rem 0 0 " + v("--bg") + ",-1rem 0 0 " + v("--accent") + "}" +
      "mark.es{background:" + v("--mark") + " !important;color:" + v("--mark-ink") + " !important}" +
      (dark
        ? "html,body{color:" + v("--ink") + " !important}" +
          "body *:not(mark){color:inherit !important;background-color:transparent !important;border-color:" +
          v("--line") + " !important}a,a *{color:" + v("--accent") + " !important}"
        : "html{color:" + v("--ink") + "}");
  }

  // ---- find the passage and mark it
  function mark(doc) {
    const nodes = [];
    const walker = doc.createTreeWalker(doc.body, NodeFilter.SHOW_TEXT);
    let text = "";
    for (let node = walker.nextNode(); node; node = walker.nextNode()) {
      const tag = node.parentNode && node.parentNode.localName;
      if (tag === "script" || tag === "style") continue;
      const piece = squash(node.nodeValue);
      if (!piece) continue;
      nodes.push({ node, start: text.length, end: text.length + piece.length });
      text += piece;
    }
    let needle = squash(find.needle);
    let at = text.indexOf(needle);
    if (at < 0) { needle = needle.slice(0, 24); at = text.indexOf(needle); }
    if (at < 0) return;
    const from = Math.max(0, at - find.before);
    const to = from + find.length;
    const blocks = [];
    const words = state.words.map((w) => w.toLowerCase()).filter((w) => w.length > 1);
    const inside = nodes.filter((entry) => entry.end > from && entry.start < to);
    inside.forEach((entry) => {
      const block = entry.node.parentElement.closest(BLOCKS) || entry.node.parentElement;
      if (!blocks.includes(block)) blocks.push(block);
    });
    blocks.forEach((block) => block.classList.add("es-target"));
    if (words.length) inside.forEach((entry) => markWords(doc, entry.node, words));
    if (!blocks.length) return;
    const scroller = doc.scrollingElement || doc.documentElement;
    const place = () => {
      blocks[0].scrollIntoView({ block: "start" });
      scroller.scrollTop = Math.max(0, scroller.scrollTop - 60);
    };
    place();
    // Pictures above the passage that finish loading later push it down: put it back.
    Array.from(doc.images).forEach((img) => { if (!img.complete) img.addEventListener("load", place, { once: true }); });
  }

  function markWords(doc, node, words) {
    const value = node.nodeValue;
    const lower = value.toLowerCase();
    const spans = [];
    const letter = /[\p{L}\p{N}]/u;
    words.forEach((word) => {
      for (let i = lower.indexOf(word); i >= 0; i = lower.indexOf(word, i + 1)) {
        if (i > 0 && letter.test(lower[i - 1])) continue; // start of a word only
        let end = i + word.length;
        while (end < lower.length && letter.test(lower[end])) end++;
        spans.push([i, end]);
      }
    });
    if (!spans.length) return;
    spans.sort((a, b) => a[0] - b[0]);
    const fragment = doc.createDocumentFragment();
    let cursor = 0;
    spans.forEach(([start, end]) => {
      if (start < cursor) return;
      fragment.appendChild(doc.createTextNode(value.slice(cursor, start)));
      const el = doc.createElementNS(XHTML, "mark");
      el.className = "es";
      el.textContent = value.slice(start, end);
      fragment.appendChild(el);
      cursor = end;
    });
    fragment.appendChild(doc.createTextNode(value.slice(cursor)));
    node.parentNode.replaceChild(fragment, node);
  }

  frame.addEventListener("load", () => {
    let doc;
    try { doc = frame.contentDocument; } catch (e) { return; }
    if (!doc || !doc.body) return;
    // A link inside the book may have moved to another chapter file.
    const path = frame.contentWindow.location.pathname;
    if (path.startsWith(state.base)) {
      const where = state.spine.findIndex((p) => decodeURIComponent(p) === decodeURIComponent(path.slice(state.base.length)));
      if (where >= 0) index = where;
    }
    restyle(doc);
    Array.from(doc.querySelectorAll("a[href]")).forEach((a) => {
      const href = a.getAttribute("href") || "";
      if (/^[a-z][a-z0-9+.-]*:/i.test(href)) { a.setAttribute("target", "_blank"); a.setAttribute("rel", "noopener noreferrer"); }
    });
    if (find) {
      try { mark(doc); } catch (e) { /* the chapter still opens, just not at the passage */ }
      find = null;
    }
    updateBar();
  });

  prev.addEventListener("click", () => show(index - 1));
  next.addEventListener("click", () => show(index + 1));
  if (chapter) chapter.addEventListener("change", () => show(Number(chapter.value)));
  document.addEventListener("keydown", (event) => {
    if (event.target.closest("input, textarea, select") || event.metaKey || event.ctrlKey || event.altKey) return;
    if (event.key === "ArrowLeft") show(index - 1);
    else if (event.key === "ArrowRight") show(index + 1);
  });
  document.getElementById("theme").addEventListener("click", () => {
    setTimeout(() => { try { restyle(frame.contentDocument); } catch (e) { /* no page yet */ } }, 0);
  });

  show(index);
})();
