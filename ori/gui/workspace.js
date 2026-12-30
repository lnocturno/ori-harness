import { access, requestCode } from "./access.js"
import { card, sections } from "./catalog.js"
import { icon } from "./icons.js"
import { esc } from "./views.js"

const $ = selector => document.querySelector(selector)
const root = $("#desk")
const compact = matchMedia("(max-width: 920px)")
const entries = $("#records")
const inspector = $("#inspect")
const search = $("#lookup")
const initialCount = 50
let page, query, section, data, request, facet, chosen, shown, limit, opened
const key = r => JSON.stringify([r.project, r.id || r.host_id || r.name, r.scope, r.group, r.kind])

export function workspacePage(name) {
  return name === "more" || Object.hasOwn(sections, name)
}

function links() {
  const groups = [
    ["Activity", ["runs", "jobs", "journal"]],
    ["Reports", ["usage", "metrics"]],
    ["Workstation", ["skills", "storage"]],
  ]
  const device = data.access === "desktop" ? "pair" : data.access === "phone" ? "signout" : null
  const link = id => {
    const s = sections[id]
    return `<a href="#${id}">${icon(s.icon, 21)}
      <span><b>${esc(s.title)}</b><small>${esc(s.description)}</small></span>${icon("right")}</a>`
  }
  return `<nav class="directory" aria-label="More sections">
    ${groups.map(([name, keys]) => `<section><h3>${name}</h3>${keys.map(link).join("")}</section>`).join("")}
    ${device ? `<section><h3>Device</h3><button data-device="${device}">${icon("phone", 21)}
      <span><b>${device === "pair" ? "Pair phone" : "Disconnect this phone"}</b>
      <small>${device === "pair" ? "Manage access on your local network" : "Forget this device"}</small></span>
      ${icon("right")}</button></section>` : ""}</nav>`
}

function showDetail(reset = true) {
  const wasOpen = !inspector.hidden
  const active = document.activeElement
  const move = active.dataset.move
  const i = shown.findIndex(row => key(row) === chosen)
  const row = shown[i]
  inspector.hidden = !row || (compact.matches && !opened)
  $("#collection").inert = !inspector.hidden && compact.matches
  for (const button of entries.querySelectorAll(".record")) {
    button.setAttribute("aria-pressed", Number(button.dataset.item) === i && !inspector.hidden)
  }
  if (inspector.hidden) {
    inspector.replaceChildren()
    if (wasOpen && compact.matches) {
      const item = entries.querySelector(`[data-item="${i}"]`)
      item?.focus({ preventScroll: true })
      item?.scrollIntoView({ block: "nearest" })
    }
    return
  }
  const top = reset ? 0 : $("#facts")?.scrollTop || 0
  inspector.innerHTML = `<div class="detail-title line">
    <button data-return aria-label="Back to list">${icon("back", 20)}</button>
    <strong>${icon(section.icon, 16)}${esc(section.title)}</strong><small>${i + 1} / ${shown.length}</small>
    <button data-move="-1" aria-label="Previous" ${i === 0 ? "disabled" : ""}>${icon("up", 19)}</button>
    <button data-move="1" aria-label="Next" ${i === shown.length - 1 ? "disabled" : ""}>${icon("down", 19)}</button>
  </div>
  <div id="facts"><h2>${esc(section.titleOf(row))}</h2>${section.detail(row, data)}</div>`
  $("#facts").scrollTop = top
  const step = move && inspector.querySelector(`[data-move="${move}"]:enabled`)
  if (step) step.focus({ preventScroll: true })
  else if (compact.matches && (!wasOpen || !active.isConnected)) {
    inspector.querySelector("[data-return]").focus({ preventScroll: true })
  }
}

function render() {
  if (!data) return
  if (page === "more") {
    entries.innerHTML = links()
    return
  }
  const focusedFacet = document.activeElement.dataset.facet
  const filters = { All: () => true, ...section.filters }
  const scope = data.rows.filter(row => ["project", "host_id", "name"].every(field =>
    !query.has(field) || query.get(field) === row[field]))
  $("#scope-link").textContent = [...query].map(([field, value]) =>
    field === "host_id" ? scope[0]?.host || scope[0]?.name || "Host" : value).join(" · ") + " ×"
  $("#scope-link").hidden = !query.size
  const terms = search.value.toLowerCase().trim().split(/\s+/)
  const results = terms[0] ? scope.filter(row => {
    const text = [section.titleOf(row), ...section.meta(row), ...(section.hint?.(row) || []),
      row.name, row.id, row.snapshot, row.revision, row.state, row.status,
      ...(row.skills || []), ...(row.stages?.map(s => s.name) || []),
      ...Object.keys(row.projects || {}), ...(row.issues?.map(i => i.requirement) || [])].join(" ").toLowerCase()
    return terms.every(t => text.includes(t))
  }) : scope
  $("#totals").innerHTML = section.stats(scope, data).map(([name, value]) =>
    `<div><b>${esc(value)}</b><small>${esc(name)}</small></div>`).join("")
  $("#facets").innerHTML = Object.entries(filters).map(([name, match]) =>
    `<button data-facet="${esc(name)}" aria-pressed="${facet === name}">${esc(name)}
      <b>${results.filter(match).length}</b></button>`).join("")
  if (focusedFacet) $("#facets [aria-pressed=true]").focus({ preventScroll: true })
  shown = results.filter(filters[facet])
  const index = shown.findIndex(row => key(row) === chosen)
  if (index >= limit) limit = Math.ceil((index + 1) / initialCount) * initialCount
  if (index < 0) {
    chosen = shown.length ? key(shown[0]) : null
    opened = false
  }
  const more = shown.length - limit
  entries.innerHTML = shown.slice(0, limit).map((r, i) => card(section, r, data, i)).join("")
    + (more > 0 ? `<button id="load-more">Show ${Math.min(more, initialCount)} more</button>` : "")
    || `<div class="empty">${icon(section.icon, 28)}${data.rows.length ? "No matching records" : "No records yet"}
      ${data.rows.length ? "<button data-clear>Clear filters</button>" : ""}</div>`
  showDetail(false)
}

function warn(message) {
  $("#desk-message").textContent = message
}

async function load(probe) {
  request?.abort()
  const controller = request = new AbortController()
  $("#desk-refresh").disabled = true
  for (const btn of root.querySelectorAll("[data-probe]")) btn.disabled = true
  warn("")
  $("#reading").textContent = probe ? "Contacting configured hosts…" : "Reading local data…"
  try {
    const response = await fetch("/workspace/" + (probe || page), {
      signal: controller.signal, method: probe ? "POST" : "GET", headers: { "X-ORI-View": "1" },
    })
    const result = await response.json()
    if (request !== controller) return
    if (response.status === 401) {
      if (data) location.reload()
      else requestCode()
      return
    }
    access(result.access)
    if (!response.ok) throw new Error(result.error || response.statusText)
    if (probe) {
      // Keep the other probe only if both observed the same host configuration.
      if (result.inventory.revision !== data.revision) data = result.inventory
      const byName = new Map(result.rows.map(row => [row.name, row]))
      for (const row of data.rows) {
        const sample = byName.get(row.name)
        if (sample) Object.assign(row, sample, { [probe + "At"]: result.observed_at })
      }
    } else {
      data = result
      if (section?.order) data.rows.sort(section.order)
    }
    $("#reading").textContent = `Updated ${new Date(result.observed_at * 1000).toLocaleTimeString("en-GB")}`
    if (result.incomplete) warn("Some data is unavailable. Showing partial results.")
    if (result.skipped) warn(`Skipped ${result.skipped} unreadable reports`)
    render()
  } catch (error) {
    if (request !== controller) return
    warn(error.message)
    $("#reading").textContent = data ? "Showing previous data" : "Unavailable"
    if (!data) entries.innerHTML = '<div class="empty"><button data-reload-page>Try again</button></div>'
  } finally {
    if (request === controller) {
      request = null
      $("#desk-refresh").disabled = false
      for (const btn of root.querySelectorAll("[data-probe]")) btn.disabled = !data
    }
  }
}

export function openWorkspace(name, params) {
  request?.abort()
  request = null
  page = name
  data = null
  chosen = history.state?.record
  opened = Boolean(chosen)
  shown = []
  root.hidden = !page
  inspector.hidden = true
  inspector.replaceChildren()
  entries.replaceChildren()
  $("#collection").inert = false
  if (!page) return
  section = sections[page]
  query = params
  facet = "All"
  limit = initialCount
  search.value = ""
  const title = section?.title || "More"
  document.title = "ORI · " + title
  $("#desk-title").textContent = title
  $("#desk-subtitle").textContent = section?.description || "Activity, reports and settings"
  $("#reading").hidden = !section
  $("#desk-refresh").hidden = !section
  $("#desk-tools").hidden = !section
  $("#host-tools").hidden = page !== "hosts"
  $("#facets").replaceChildren()
  $("#totals").replaceChildren()
  $("#scope-link").hidden = true
  search.placeholder = "Search " + title.toLowerCase()
  entries.scrollTop = 0
  $(".options").scrollLeft = $("#collection").scrollTop = 0
  load()
}

function pick(index) {
  if (!shown[index]) return
  chosen = key(shown[index])
  if (compact.matches) {
    if (history.state?.record) history.replaceState({ record: chosen }, "")
    else history.pushState({ record: chosen }, "")
  }
  opened = true
  if (index >= limit) {
    limit += initialCount
    render()
  }
  showDetail()
  if (!compact.matches) entries.querySelector('[aria-pressed=true]')?.scrollIntoView({ block: "nearest" })
}

function back() {
  if (history.state?.record) history.back()
  else {
    opened = false
    showDetail()
  }
}

function filter() {
  limit = initialCount
  entries.scrollTop = 0
  render()
}

root.addEventListener("click", event => {
  const button = event.target.closest("button")
  if (!button) return
  const d = button.dataset
  if (d.device) return $("#" + d.device).click()
  if ("return" in d) return back()
  if ("item" in d) return pick(Number(d.item))
  if (d.move) return pick(shown.findIndex(r => key(r) === chosen) + Number(d.move))
  if (d.probe) return load(d.probe)
  if ("reloadPage" in d) return load()
  if ("clear" in d || button.id === "scope-link") {
    if ([...query].length) location.hash = page
    else {
      search.value = ""
      facet = "All"
      filter()
    }
  } else if (button.id === "load-more") {
    const start = limit
    limit += initialCount
    render()
    entries.querySelector(`[data-item="${start}"]`)?.focus()
  } else if (d.facet) {
    facet = d.facet
    filter()
  }
})
search.oninput = filter
$("#desk-menu").onclick = () => $("#toggle-nav").click()
$("#desk-refresh").onclick = () => load()
compact.onchange = () => {
  if (section && page && data) showDetail()
}
window.addEventListener("popstate", () => {
  if (page && page === location.hash.slice(1).split("?")[0] && section && data) {
    const record = history.state?.record
    opened = Boolean(record)
    if (record) chosen = record
    showDetail()
  }
})

export function workspaceKey(event) {
  const k = event.key.toLowerCase()
  if (k === "escape") {
    if (opened) back()
    else if (search.value) {
      search.value = ""
      filter()
    }
  } else if (event.target === search) return
  else if (k === "/" || event.ctrlKey && k === "k") search.focus()
  else if (k === "r" && !request) load()
  else if (["j", "k", "arrowdown", "arrowup"].includes(k)) {
    pick(shown.findIndex(row => key(row) === chosen) + (k === "j" || k === "arrowdown" ? 1 : -1))
  } else return
  event.preventDefault()
}
