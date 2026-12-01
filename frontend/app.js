"use strict";

const $ = (id) => document.getElementById(id);
const form = $("search-form");
const cityInput = $("city");
const searchButton = $("search-button");
const statusEl = $("status");
const warningsEl = $("warnings");
const errorEl = $("error");
const errorText = $("error-text");
const filtersEl = $("filters");
const tableWrap = $("table-wrap");
const rowsEl = $("rows");

const CATEGORY_LABELS = { music: "Music", comedy: "Comedy", other: "Other" };
const COLUMN_COUNT = 7;

const state = {
  events: [],
  filter: "all",
  sortKey: "date",
  sortAsc: true,
  running: false,
  stream: null,
  lastCity: "",
};

// --- Formatting -------------------------------------------------------------

function parseDate(iso) {
  const [y, m, d] = iso.split("-").map(Number);
  return new Date(y, m - 1, d);
}

const dayFormat = new Intl.DateTimeFormat(undefined, { weekday: "short", day: "numeric", month: "short" });
const rangeFormat = new Intl.DateTimeFormat(undefined, { day: "numeric", month: "short" });

function sortValue(event, key) {
  if (key === "date") return `${event.date} ${event.time || "99:99"}`;
  if (key === "price") {
    // Compare by amount, not text: "₹1,200" sorts after "₹799"; "Free" counts as 0.
    if (!event.price) return "";
    const amount = event.price.replace(/,/g, "").match(/\d+(\.\d+)?/);
    return String(Math.round((amount ? Number(amount[0]) : 0) * 100)).padStart(14, "0");
  }
  return (event[key] || "").toLowerCase();
}

function visibleEvents() {
  const list = state.filter === "all" ? state.events : state.events.filter((e) => e.category === state.filter);
  const direction = state.sortAsc ? 1 : -1;
  return [...list].sort((a, b) => {
    const av = sortValue(a, state.sortKey);
    const bv = sortValue(b, state.sortKey);
    // Blank values sort last in either direction.
    if (!av !== !bv) return av ? -1 : 1;
    return av < bv ? -direction : av > bv ? direction : sortValue(a, "date").localeCompare(sortValue(b, "date"));
  });
}

// --- Rendering --------------------------------------------------------------

function cell(className, text) {
  const td = document.createElement("td");
  td.className = className;
  if (text) td.textContent = text;
  return td;
}

function eventRow(event) {
  const tr = document.createElement("tr");
  tr.append(cell("date", dayFormat.format(parseDate(event.date))), cell("time", event.time));

  const nameCell = cell("event");
  if (/^https?:\/\//i.test(event.url)) {
    const link = document.createElement("a");
    link.href = event.url;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    link.textContent = event.name;
    nameCell.append(link);
  } else {
    nameCell.textContent = event.name;
  }
  tr.append(nameCell);

  const categoryCell = cell("category");
  const tag = document.createElement("span");
  tag.className = `tag ${event.category}`;
  tag.textContent = CATEGORY_LABELS[event.category] || event.category;
  categoryCell.append(tag);
  tr.append(categoryCell);

  const venueCell = cell("venue", event.venue);
  if (event.area) {
    const area = document.createElement("span");
    area.className = event.venue ? "sub" : "";
    area.textContent = event.area;
    venueCell.append(area);
  }
  tr.append(venueCell, cell("price", event.price), cell("source", event.source));
  return tr;
}

function messageRow(text) {
  const tr = document.createElement("tr");
  tr.className = "empty";
  const td = document.createElement("td");
  td.colSpan = COLUMN_COUNT;
  td.textContent = text;
  tr.append(td);
  return tr;
}

function renderSkeleton() {
  rowsEl.replaceChildren(
    ...Array.from({ length: 6 }, () => {
      const tr = document.createElement("tr");
      tr.className = "skeleton";
      for (let i = 0; i < COLUMN_COUNT; i++) {
        const td = document.createElement("td");
        td.append(document.createElement("span"));
        tr.append(td);
      }
      return tr;
    })
  );
  tableWrap.hidden = false;
}

function renderTable() {
  const events = visibleEvents();
  if (events.length) {
    rowsEl.replaceChildren(...events.map(eventRow));
  } else {
    const label = state.filter === "all" ? "" : `${CATEGORY_LABELS[state.filter].toLowerCase()} `;
    rowsEl.replaceChildren(messageRow(`No ${label}events found for these dates.`));
  }
  document.querySelectorAll("thead button").forEach((button) => {
    if (button.dataset.sort === state.sortKey) {
      button.setAttribute("aria-sort", state.sortAsc ? "ascending" : "descending");
    } else {
      button.removeAttribute("aria-sort");
    }
  });
  tableWrap.hidden = false;
}

function renderFilters() {
  const counts = { all: state.events.length };
  for (const key of Object.keys(CATEGORY_LABELS)) {
    counts[key] = state.events.filter((e) => e.category === key).length;
  }
  const buttons = Object.entries({ all: "All", ...CATEGORY_LABELS }).map(([key, label]) => {
    const button = document.createElement("button");
    button.type = "button";
    button.dataset.filter = key;
    button.setAttribute("aria-pressed", String(state.filter === key));
    button.textContent = label;
    const count = document.createElement("span");
    count.className = "count";
    count.textContent = counts[key];
    button.append(count);
    return button;
  });
  filtersEl.replaceChildren(...buttons);
  filtersEl.hidden = state.events.length === 0;
}

function setStatus(text, busy = false) {
  statusEl.textContent = text;
  statusEl.classList.toggle("busy", busy);
}

function setRunning(running) {
  state.running = running;
  searchButton.disabled = running;
}

function showWarnings(warnings) {
  warningsEl.replaceChildren(
    ...warnings.map((text) => {
      const li = document.createElement("li");
      li.textContent = text;
      return li;
    })
  );
  warningsEl.hidden = warnings.length === 0;
}

function showError(message) {
  setRunning(false);
  setStatus("");
  tableWrap.hidden = true;
  filtersEl.hidden = true;
  errorText.textContent = message;
  errorEl.hidden = false;
}

function showResult(result) {
  setRunning(false);
  state.events = result.events;
  state.filter = "all";
  state.sortKey = "date";
  state.sortAsc = true;
  const range = `${rangeFormat.format(parseDate(result.start_date))} to ${rangeFormat.format(parseDate(result.end_date))}`;
  const count = result.events.length;
  setStatus(`${count} event${count === 1 ? "" : "s"} in ${result.city}, ${range}`);
  showWarnings(result.warnings || []);
  renderFilters();
  renderTable();
}

// --- Search -----------------------------------------------------------------

async function startSearch(city) {
  if (state.running) return; // one search at a time
  state.lastCity = city;
  setRunning(true);
  errorEl.hidden = true;
  showWarnings([]);
  filtersEl.hidden = true;
  setStatus(`Starting search for ${city}…`, true);
  renderSkeleton();

  let searchId;
  try {
    const response = await fetch("/api/search", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ city }),
    });
    const body = await response.json().catch(() => ({}));
    if (!response.ok) {
      showError(typeof body.detail === "string" ? body.detail : "The search could not be started.");
      return;
    }
    searchId = body.search_id;
  } catch {
    showError("Could not reach the server. Is it running?");
    return;
  }

  const stream = new EventSource(`/api/search/${searchId}/stream`);
  state.stream = stream;
  const finish = () => {
    stream.close();
    state.stream = null;
  };

  stream.addEventListener("progress", (e) => {
    const { message, count } = JSON.parse(e.data);
    setStatus(count ? `${message} · ${count} found so far` : message, true);
  });
  stream.addEventListener("result", (e) => {
    finish();
    showResult(JSON.parse(e.data));
  });
  stream.addEventListener("error", async (e) => {
    finish();
    if (e.data) {
      showError(JSON.parse(e.data).message); // the search itself failed
      return;
    }
    // The connection dropped: fall back to fetching the result directly.
    try {
      const result = await (await fetch(`/api/search/${searchId}`)).json();
      if (result.status === "complete") return showResult(result);
      showError(result.error || "Lost the connection to the server while searching.");
    } catch {
      showError("Lost the connection to the server while searching.");
    }
  });
}

form.addEventListener("submit", (e) => {
  e.preventDefault();
  const city = cityInput.value.trim();
  if (city) startSearch(city);
});

$("retry-button").addEventListener("click", () => {
  if (state.lastCity) startSearch(state.lastCity);
});

filtersEl.addEventListener("click", (e) => {
  const button = e.target.closest("button[data-filter]");
  if (!button) return;
  state.filter = button.dataset.filter;
  renderFilters();
  renderTable();
});

document.querySelector("thead").addEventListener("click", (e) => {
  const button = e.target.closest("button[data-sort]");
  if (!button || state.running) return;
  const key = button.dataset.sort;
  state.sortAsc = state.sortKey === key ? !state.sortAsc : true;
  state.sortKey = key;
  renderTable();
});
