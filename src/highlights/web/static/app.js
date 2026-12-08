// Small helpers for the admin panel. HTMX does the rest.

const units = [["day", 86400], ["h", 3600], ["min", 60]];

function ago(date) {
  const s = (Date.now() - date.getTime()) / 1000;
  const future = s < 0;
  const a = Math.abs(s);
  if (a < 45) return future ? "in a moment" : "just now";
  for (const [name, n] of units) {
    if (a >= n) {
      const v = Math.round(a / n);
      const label = name === "day" ? (v === 1 ? "day" : "days") : name;
      return future ? `in ${v} ${label}` : `${v} ${label} ago`;
    }
  }
  return "";
}

// <time datetime="..." data-format="ago|date|datetime|time">: local time, readable.
function localTimes(root) {
  root.querySelectorAll("time[datetime]").forEach((el) => {
    const d = new Date(el.getAttribute("datetime"));
    if (isNaN(d)) return;
    const fmt = el.dataset.format || "datetime";
    const full = d.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
    el.title = full;
    if (fmt === "ago") el.textContent = ago(d);
    else if (fmt === "date") el.textContent = d.toLocaleDateString(undefined, { dateStyle: "medium" });
    else if (fmt === "time") el.textContent = d.toLocaleTimeString(undefined, { timeStyle: "short" });
    else el.textContent = d.toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
  });
}

// Character counters: <textarea data-max="100"> followed by <div class="counter">.
function counters(root) {
  root.querySelectorAll("[data-max]").forEach((el) => {
    const out = el.parentElement.querySelector(".counter");
    if (!out) return;
    const max = +el.dataset.max;
    const update = () => {
      out.textContent = `${el.value.length} / ${max}`;
      out.classList.toggle("over", el.value.length > max);
    };
    el.addEventListener("input", update);
    update();
  });
}

// Keep a log scrolled to the end, unless the reader scrolled up.
function stickyLogs(root) {
  root.querySelectorAll(".log[data-follow]").forEach((el) => {
    el.scrollTop = el.scrollHeight;
  });
}

function setup(root) {
  localTimes(root);
  counters(root);
  stickyLogs(root);
}

document.addEventListener("DOMContentLoaded", () => {
  setup(document);
  // Messages from the URL (?ok=... / ?err=...) are shown once.
  const url = new URL(location.href);
  if (url.searchParams.has("ok") || url.searchParams.has("err")) {
    url.searchParams.delete("ok");
    url.searchParams.delete("err");
    history.replaceState(null, "", url.pathname + url.search + url.hash);
  }
  document.querySelectorAll(".toast").forEach((t) => {
    setTimeout(() => { t.style.opacity = 0; setTimeout(() => t.remove(), 500); }, t.classList.contains("err") ? 9000 : 4000);
  });
  setInterval(() => localTimes(document), 30000);
});

// Before HTMX replaces a followed log, remember whether the reader was at the end.
let logWasAtEnd = true;
document.addEventListener("htmx:beforeSwap", () => {
  const log = document.querySelector(".log[data-follow]");
  logWasAtEnd = !log || log.scrollHeight - log.scrollTop - log.clientHeight < 40;
});
document.addEventListener("htmx:afterSwap", (e) => {
  localTimes(e.target);
  counters(e.target);
  if (logWasAtEnd) stickyLogs(document);
});

// Confirmations: <form data-confirm="Sure?"> or <button data-confirm="...">.
document.addEventListener("submit", (e) => {
  const msg = e.submitter?.dataset.confirm || e.target.dataset.confirm;
  if (msg && !confirm(msg)) e.preventDefault();
});

// Chapters: <button data-seek="12.3"> jumps the video on the page.
document.addEventListener("click", (e) => {
  const seek = e.target.closest("[data-seek]");
  if (seek) {
    const video = document.querySelector("video");
    if (video) {
      video.currentTime = +seek.dataset.seek;
      video.play();
    }
  }
  const zoom = e.target.closest("img[data-zoom]");
  if (zoom) {
    const box = document.createElement("div");
    box.className = "lightbox";
    box.innerHTML = `<img src="${zoom.src}" alt="">`;
    box.addEventListener("click", () => box.remove());
    document.body.appendChild(box);
  }
  const row = e.target.closest("tr[data-href]");
  if (row && !e.target.closest("a, button, input, select, label, form")) location.href = row.dataset.href;
});

// Charts (web/charts.py): a tooltip on each column (<g data-tip-value data-tip-label>),
// and a crosshair on line charts (<svg data-points="[{x, y, v, l}]">).
const chartTip = document.createElement("div");
chartTip.className = "chart-tip";
document.addEventListener("DOMContentLoaded", () => document.body.appendChild(chartTip));

function showTip(value, label, x, y) {
  chartTip.replaceChildren();
  const strong = document.createElement("strong");
  strong.textContent = value;
  const span = document.createElement("span");
  span.textContent = label;
  chartTip.append(strong, span);
  chartTip.style.display = "block";
  const w = chartTip.offsetWidth;
  chartTip.style.left = `${Math.min(x + 14, window.innerWidth - w - 8)}px`;
  chartTip.style.top = `${y - chartTip.offsetHeight - 10}px`;
}
function hideTip() { chartTip.style.display = "none"; }

function markTip(mark, x, y) { showTip(mark.dataset.tipValue, mark.dataset.tipLabel, x, y); }
document.addEventListener("pointermove", (e) => {
  const mark = e.target.closest?.(".chart [data-tip-value]");
  if (mark) markTip(mark, e.clientX, e.clientY);
  const svg = e.target.closest?.("svg.chart[data-points]");
  if (svg) lineHover(svg, e);
  if (!mark && !svg) hideTip();
});
document.addEventListener("focusin", (e) => {
  const mark = e.target.closest?.(".chart [data-tip-value]");
  if (!mark) return;
  const box = mark.getBoundingClientRect();
  markTip(mark, box.left + box.width / 2, box.top);
});
document.addEventListener("focusout", hideTip);

function lineHover(svg, e) {
  const points = svg._points || (svg._points = JSON.parse(svg.dataset.points));
  const ctm = svg.getScreenCTM();
  if (!ctm || !points.length) return;
  const at = new DOMPoint(e.clientX, e.clientY).matrixTransform(ctm.inverse());
  let best = points[0];
  for (const p of points) if (Math.abs(p.x - at.x) < Math.abs(best.x - at.x)) best = p;
  const cross = svg.querySelector(".cross");
  const dot = svg.querySelector(".dot");
  cross.setAttribute("x1", best.x);
  cross.setAttribute("x2", best.x);
  dot.setAttribute("cx", best.x);
  dot.setAttribute("cy", best.y);
  svg.classList.add("hovering");
  showTip(best.v, best.l, e.clientX, e.clientY);
}
document.addEventListener("pointerout", (e) => {
  const svg = e.target.closest?.("svg.chart[data-points]");
  if (svg && !svg.contains(e.relatedTarget)) {
    svg.classList.remove("hovering");
    hideTip();
  }
});
