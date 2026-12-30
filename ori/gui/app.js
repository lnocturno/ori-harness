import { dragToDismiss, pullToRefresh } from "./gestures.js"
import { access, requestCode } from "./access.js"
import { openWorkspace, workspaceKey, workspacePage } from "./workspace.js"
import { icon } from "./icons.js"
import { author, columns, details, esc, label, mark, projectName, rowView, since } from "./views.js"

const $ = selector => document.querySelector(selector)
const search = $("#search input")
const phone = matchMedia($("#mobile").media)
const list = $("#list")
const panel = $("#details")
const shortcutHelp = $("dialog")
const modes = { changes: "My changes", reviews: "Review queue" }
const narrow = matchMedia("(max-width: 1140px)")

for (const el of document.querySelectorAll("[data-icon]")) {
  el.outerHTML = icon(el.dataset.icon, 17)
}

const state = {
  mode: null, data: null, selected: null, following: "", project: "", filter: "", stage: "",
  error: "", expanded: new Set(), collapsed: new Set(), visible: [], open: !narrow.matches, watch: true,
}

function matches(row) {
  const values = [row.group.name, row.reference, row.title, author(row), row.version?.head, row.version?.base,
    row.published_head, row.version?.source_branch, row.version?.target_branch, row.action, row.review?.last_error,
    row.autofix?.last_error]
  const haystack = values.join(" ").toLowerCase()
  return search.value.trim().toLowerCase().split(/\s+/).every(term => haystack.includes(term))
}

function active(row) {
  return row.review.state === "running" || row.autofix?.state === "running"
}

function requests(group) {
  const roots = new Map()
  return group.merge_requests.map(item => {
    const key = JSON.stringify([group.name, group.account, item.iid])
    const row = { ...item, group, key }
    const root = roots.get(item.parent) || row
    roots.set(item.iid, root)
    if (root !== row) {
      root.stack ??= { size: 1, active: 0, closed: !state.expanded.has(root.key) }
      root.stack.size++
      if (active(row)) root.stack.active++
      row.child = root.key
    }
    return row
  })
}

function projectFilters(groups) {
  const total = groups.reduce((n, g) => n + g.merge_requests.length, 0)
  const button = (name, text, count) => `<button data-project="${esc(name)}"
    aria-pressed="${state.project === name}">${text}<b>${count}</b></button>`
  $("#projects").innerHTML = button("", icon("all") + "All projects", total)
    + groups.map(group => button(group.name, projectName(group), group.merge_requests.length)).join("")
}

function filters(rows) {
  const { inventory_only, reviews } = state.data
  const tests = { "": () => true }
  if (!inventory_only) {
    if (reviews) {
      tests.Findings = r => r.review.open > 0
      tests.Retries = r => r.review.state === "pending" && r.review.last_error
    } else {
      tests.Attention = r => r.action
      tests.Active = active
    }
  }
  if (reviews) tests.Mine = r => r.mine
  else tests.Drafts = r => r.draft
  if (!tests[state.filter]) state.filter = ""
  $("#filters").innerHTML = Object.entries(tests).map(([name, test]) =>
    `<button data-filter="${name}" aria-pressed="${state.filter === name && !state.stage}">
      <b>${rows.filter(test).length}</b><span>${name || "All"}</span></button>`).join("")
  return tests[state.filter]
}

function summary(rows) {
  if (state.data.inventory_only) return $("#summary").replaceChildren()
  const phases = ["running", "pending", "waiting", "complete", "partial", "error", "idle"]
  const totals = phases.map(stage => [stage, rows.filter(r => (r.review.state || "idle") === stage).length])
    .filter(([stage, n]) => n || state.stage === stage)
  const bars = totals.map(([stage, n]) => `<i class="${stage}" data-count="${n}"></i>`).join("")
  const options = totals.map(([stage, n]) => `<button data-stage="${stage}"
    aria-pressed="${stage === state.stage}">${mark(stage)}${stage === "idle" ? "No review" : label(stage)}
    <b>${n}</b></button>`).join("")
  $("#summary").innerHTML = `<h3>Review status</h3><div class="bars">${bars}</div>${options}`
  for (const bar of $("#summary").querySelectorAll("[data-count]")) bar.style.flex = bar.dataset.count
}

function stackButton(groups, filtering) {
  const stacks = groups.flatMap(group => group.rows).filter(row => row.stack)
  const btn = $("#fold")
  btn.hidden = filtering || !stacks.length
  const fold = stacks.some(r => !r.stack.closed)
  btn.title = fold ? "Collapse stacks" : "Expand stacks"
  btn.setAttribute("aria-label", btn.title)
  btn.innerHTML = icon(fold ? "fold" : "expand")
  btn.onclick = () => {
    state.expanded = new Set(fold ? [] : stacks.map(r => r.key))
    render()
  }
}

function section(group) {
  const closed = state.collapsed.has(group.name)
  const count = group.rows.length
  const time = since(state.data.observed_at, group.updated_at)
  return `<section>
    <button class="group" data-group="${esc(group.name)}" aria-expanded="${!closed}">
      ${icon(closed ? "right" : "down", 14)}${projectName(group)}<b>${count}</b>
      <span class="fresh ${group.stale ? "warn" : ""}">${group.stale ? "Stale · " : ""}
        ${time ? time + " ago" : "Unavailable"}</span>
    </button>
    ${closed ? "" : group.shown.map(row => rowView(row, state.selected === row.key, state.data, phone.matches)).join("")}
  </section>`
}

function selected() {
  return state.visible.find(r => r.key === state.selected)
}

function renderPanel(reset) {
  const row = selected()
  panel.hidden = !row || !state.open
  for (const element of [$("#browser"), $("header"), $("#tabs")]) {
    element.inert = phone.matches && !panel.hidden
  }
  $("#toggle-details").setAttribute("aria-pressed", !panel.hidden)
  if (panel.hidden) {
    delete panel.dataset.key
    panel.replaceChildren()
    return
  }
  panel.dataset.key = row.key
  const previous = $("#detail-body")?.scrollTop || 0
  panel.innerHTML = details(row, state.data, state.visible.indexOf(row) + 1, state.visible.length, state.error)
  if (!reset) $("#detail-body").scrollTop = previous
}

function render() {
  const { data } = state
  if (!data) return
  const old = state.selected
  const focus = document.activeElement
  const prior = focus.dataset
  const anchor = focus.closest("a")?.href
  const attempt = focus.closest("[data-attempt]")?.dataset.attempt
  const pane = focus.closest("#list, #details")
  const request = focus.closest("[data-key]")?.dataset.key
  const groups = data.projects.map(group => ({ ...group, rows: requests(group) }))
  const followed = state.following && groups.find(g => g.rows.some(r => r.key === state.selected))
  projectFilters(groups)
  const scope = groups.filter(g => !state.project || state.project === g.name)
  const all = scope.flatMap(g => g.rows)
  $("#scope").textContent = [state.project || "All projects", state.stage && label(state.stage)]
    .filter(Boolean).join("  ·  ")
  $("#capacity").textContent = data.reviews && data.limits
    ? `${data.active_workers}/${data.limits.total} workers` : ""
  $("#refine").classList.toggle("filtered", Boolean(state.project || state.stage))
  const test = filters(all)
  summary(all)
  const filtering = Boolean(search.value.trim() || state.filter || state.stage)
  stackButton(scope, filtering)
  // Keep the registry order within each section. Draft-only projects go last.
  if (!data.reviews) {
    const drafts = g => g.rows.every(r => r.draft)
    scope.sort((a, b) => Number(drafts(a)) - Number(drafts(b)))
  }
  for (const group of scope) {
    group.rows = group.rows.filter(r => test(r) && matches(r)
      && (!state.stage || (r.review.state || "idle") === state.stage))
    if (filtering) {
      for (const row of group.rows) row.stack = row.child = null
    }
    group.shown = group.rows.filter(r => !r.child || state.expanded.has(r.child))
  }
  const shown = scope.filter(g => g.rows.length)
  state.visible = shown.filter(g => !state.collapsed.has(g.name)).flatMap(g => g.shown)
  if (selected()) {
    state.following = ""
  } else if (!state.following) {
    // A poll can remove the open ticket from a filtered phone list.
    if (phone.matches && state.open && history.state?.detail) {
      state.open = false
      history.back()
    }
    const preferred = state.visible.find(r => r.review?.state === "running")
      || state.visible.find(r => r.action) || state.visible[0]
    state.selected = preferred?.key
  }
  $("#columns").innerHTML = data.inventory_only ? "" : columns(state.mode, data.roles)
  const unavailable = scope.some(group => group.errors.length)
  const empty = state.project && !scope.length ? `Project ${esc(state.project)} is unavailable in this view`
    : all.length ? "No matching requests"
    : unavailable ? "Inventory incomplete · try Refresh" : "No open requests in this scope"
  const scroll = list.scrollTop
  list.innerHTML = shown.map(section).join("") || `<div class="empty">${icon("layers", 30)}${empty}
    ${filtering ? '<button data-reset>Clear filters</button>' : ""}</div>`
  list.scrollTop = scroll
  renderPanel(state.selected !== old)
  if (focus !== document.body && !focus.isConnected) {
    const attr = Object.keys(prior)[0]
    if (attr) {
      const match = [...document.querySelectorAll("main button, #sidebar button")].find(b => b.dataset[attr] === prior[attr])
      match?.focus({ preventScroll: true })
    } else if (anchor && pane && request) {
      // The Autofix shortcut and its latest attempt open the same worker chat.
      const link = [...pane.querySelectorAll("a")].find(a =>
        a.href === anchor && a.closest("[data-key]")?.dataset.key === request
        && a.closest("[data-attempt]")?.dataset.attempt === attempt)
      link?.focus({ preventScroll: true })
    }
  }
  const round = data.last_round
  const stale = scope.filter(g => g.stale).length
  $("#sync").innerHTML = `· ${new Date(data.observed_at * 1000).toLocaleTimeString("en-GB")}
    ${stale ? `<span class="warn">· ${stale} stale</span>` : ""}`
  $("#context").innerHTML = round
    ? `Dispatch #${round.id} · ${esc(round.status)} · ${since(data.observed_at, round.created)} ago · Worker slots ${data.active_workers}/${data.limits.total} · ${all.reduce((total, r) => total + (r.review.open || 0), 0)} open findings`
    : `${shown.reduce((n, g) => n + g.rows.length, 0)} shown · ${shown.length} project${shown.length === 1 ? "" : "s"}`
  const issues = data.projects.flatMap(g => g.errors.map(e => g.name + " · " + e.replace("use --refresh", "click Refresh")))
  if (state.following) {
    if (!followed) issues.unshift(`${state.following} is missing from this view · Try Refresh`)
    else {
      const hint = state.project && state.project !== followed.name ? "Select All projects"
        : filtering ? "Clear filters" : "Expand the project"
      issues.unshift(`${state.following} is hidden · ${hint}`)
    }
  }
  $("#alerts").textContent = [state.error, ...issues].filter(Boolean).join("\n")
}

// Never combine a newer list of revisions with older review decisions.
function sameInventory(prior, data) {
  return prior && !prior.inventory_only && prior.projects.length === data.projects.length
    && data.projects.every((group, i) => {
      const old = prior.projects[i]
      return group.inventory_error === old.inventory_error && group.name === old.name
        && group.account === old.account && group.updated_at === old.updated_at
    })
}

let timer, pending
async function read(refresh = false) {
  if (workspacePage(state.mode)) return
  clearTimeout(timer)
  let delay = 5000
  const request = new AbortController()
  pending?.abort()
  pending = request
  $("#refresh").disabled = refresh
  document.body.classList.toggle("refreshing", refresh)
  try {
    const response = await fetch("/" + state.mode, {
      method: refresh ? "POST" : "GET",
      headers: { "X-ORI-View": "1" },
      signal: request.signal,
    })
    const data = await response.json()
    if (request !== pending) return
    if (response.status === 401) {
      // Unload previously authorized rows if the workstation revoked this browser.
      if (state.data) location.reload()
      else requestCode()
      return
    }
    access(data.access)
    if (!response.ok) throw new Error(data.error || response.statusText)
    const initial = !state.data
    const previous = state.data
    state.error = ""
    if (data.inventory_only) {
      delay = 800
      if (sameInventory(previous, data)) {
        const time = new Date(previous.observed_at * 1000).toLocaleTimeString("en-GB")
        state.error = `Updates delayed · Showing status from ${time}`
        render()
        return
      }
      state.error = "Review status delayed · Showing saved requests"
      state.stage = ""
    }
    state.data = data
    const revealSelection = initial || state.following || previous.inventory_only && !data.inventory_only
    if (revealSelection && state.selected) {
      // Following the same request back into a collapsed stack reveals its root.
      for (const group of data.projects) {
        const row = requests(group).find(r => r.key === state.selected)
        if (row?.child) state.expanded.add(row.child)
      }
    }
    render()
    if (revealSelection && !phone.matches) reveal()
  } catch (error) {
    if (request !== pending) return
    state.error = `Status unavailable · ${error.message}`
    $("#alerts").textContent = state.error
    $("#sync").textContent = state.data ? "Showing previous snapshot" : "Disconnected"
    if (!state.data) {
      list.innerHTML = `<div class="empty">Can’t load requests
        <button data-retry>Try again</button></div>`
    } else {
      const notice = panel.querySelector(".detail-notice")
      if (notice) notice.textContent = state.error
    }
  } finally {
    if (request === pending) {
      pending = null
      $("#refresh").disabled = false
      document.body.classList.remove("refreshing")
      if (state.watch && !document.hidden && $("#login").hidden) timer = setTimeout(read, delay)
    }
  }
}

function clearFilters() {
  state.filter = state.stage = search.value = ""
  document.body.classList.remove("searching")
  state.collapsed.clear()
  list.scrollTop = 0
}

function switchView(target) {
  const [name, params] = location.hash.slice(1).split("?")
  const query = new URLSearchParams(params)
  const workspace = workspacePage(name)
  const mode = workspace || name === "reviews" ? name : "changes"
  if (state.mode === mode && name === "phone") return access()
  clearTimeout(timer)
  pending?.abort()
  pending = null
  resetPull()
  setMenu(false)
  document.body.classList.remove("refreshing")
  $("#scope").textContent = $("#capacity").textContent = ""
  document.body.classList.toggle("exploring", workspace)
  state.mode = document.body.dataset.mode = mode
  clearFilters()
  state.data = null
  state.error = ""
  state.selected = target?.key
  state.following = target ? `${target.group.name} ${target.reference}` : ""
  state.visible = []
  state.project = query.get("project") || ""
  if (narrow.matches && !state.selected) state.open = false
  const primary = document.querySelector(`#sidebar [data-view="${mode}"]`)
  for (const button of document.querySelectorAll("[data-view]")) {
    const extra = workspace && (!primary || mode === "runs" && button.closest("#tabs"))
    button.setAttribute("aria-pressed", button.dataset.view === (extra ? "more" : mode))
  }
  for (const id of ["summary", "projects", "filters", "alerts", "columns", "context", "sync"]) {
    $("#" + id).replaceChildren()
  }
  $("#fold").hidden = true
  list.replaceChildren()
  renderPanel(true)
  openWorkspace(workspace ? mode : null, query)
  if (workspace) return
  $("h1").textContent = modes[mode]
  document.title = "ORI · " + modes[mode]
  search.placeholder = "Search " + mode
  list.innerHTML = '<div class="empty">Reading local status…</div>'
  read()
}

function reveal() {
  const row = $(".row.selected")
  if (!row) return
  const group = row.parentElement.querySelector(".group")
  if (row.getBoundingClientRect().top < list.getBoundingClientRect().top) {
    row.scrollIntoView({ block: "start" })
  } else row.scrollIntoView({ block: "nearest" })
  if (group.nextElementSibling === row) group.scrollIntoView({ block: "nearest" })
}

function select(key, open) {
  if (phone.matches && open && key) {
    if (!history.state?.detail) history.pushState({ detail: key }, "")
    else history.replaceState({ detail: key }, "")
  }
  const changed = state.selected !== key
  state.selected = key
  state.open = open
  if (changed && state.following) render()
  for (const el of list.querySelectorAll(".row")) {
    const selected = el.dataset.key === key
    el.classList.toggle("selected", selected)
    el.querySelector(".title").setAttribute("aria-current", selected)
  }
  renderPanel(changed)
  if (!phone.matches) reveal()
  else if (open) panel.querySelector("[data-close]")?.focus({ preventScroll: true })
  else if (!open) {
    const item = [...list.querySelectorAll(".ticket")].find(el => el.dataset.key === key)
    item?.querySelector(".title").focus({ preventScroll: true })
    item?.scrollIntoView({ block: "nearest" })
  }
}

function toggle(set, value) {
  if (!set.delete(value)) set.add(value)
}

let notice
async function copy(value) {
  try {
    await navigator.clipboard.writeText(value)
    $("#notice").textContent = "Copied"
  } catch {
    $("#notice").textContent = "Clipboard unavailable"
  }
  clearTimeout(notice)
  notice = setTimeout(() => $("#notice").replaceChildren(), 1400)
}

document.addEventListener("click", event => {
  const target = event.target
  if (target.closest("a")) return
  const button = target.closest("button")
  const data = button?.dataset || {}
  if ("retry" in data) return read()
  if ("reload" in data) return $("#refresh").click()
  if (data.step) {
    const next = state.visible[state.visible.indexOf(selected()) + Number(data.step)]
    if (next) select(next.key, true)
    return
  }
  if (data.follow) {
    const row = selected()
    if (phone.matches) {
      history.replaceState(null, "", "#" + data.follow)
      history.pushState({ detail: row.key }, "")
    } else {
      history.pushState(null, "", "#" + data.follow)
    }
    return switchView(row)
  }
  if (data.view) {
    if (data.view === state.mode && history.state?.record) return history.back()
    if (phone.matches && data.view === state.mode && !workspacePage(state.mode)) {
      clearFilters()
      render()
    }
    location.hash = data.view
    document.body.classList.remove("menu")
    return
  }
  if (data.copy) return copy(data.copy)
  if ("close" in data) {
    if (shortcutHelp.open) return shortcutHelp.close()
    if (phone.matches && history.state?.detail) return history.back()
    return select(state.selected, false)
  }
  if ("project" in data) {
    clearFilters()
    state.project = data.project
    dismissMenu()
  } else if ("filter" in data || data.stage) {
    state.stage = data.stage && data.stage !== state.stage ? data.stage : ""
    state.filter = data.filter || ""
    state.collapsed.clear()
    list.scrollTop = 0
    dismissMenu()
  } else if (data.group) toggle(state.collapsed, data.group)
  else if (data.stack) toggle(state.expanded, data.stack)
  else if ("reset" in data) clearFilters()
  else {
    const row = target.closest(".row, .ticket")
    if (row) {
      search.blur()
      select(row.dataset.key, true)
    }
    return
  }
  render()
})

function setMenu(open) {
  const sidebar = $("#sidebar")
  document.body.classList.toggle("menu", open)
  $("main").inert = open && phone.matches
  $("#refine").setAttribute("aria-expanded", open && phone.matches)
  if (open && phone.matches) {
    sidebar.setAttribute("role", "dialog")
    sidebar.setAttribute("aria-modal", "true")
    sidebar.setAttribute("aria-labelledby", "sheet-title")
    sidebar.scrollTop = 0
    $("#dismiss").focus({ preventScroll: true })
  } else if (sidebar.hasAttribute("aria-modal")) {
    for (const attr of ["role", "aria-modal", "aria-labelledby"]) sidebar.removeAttribute(attr)
    $("#refine").focus({ preventScroll: true })
  }
}

function dismissMenu() {
  setMenu(false)
  if (history.state?.menu) history.back()
}

$("#refine").onclick = () => {
  setMenu(true)
  history.pushState({ menu: true }, "")
}
$("#scrim").onclick = $("#dismiss").onclick = dismissMenu
dragToDismiss($("#sheet-head"), $("#sidebar"), dismissMenu)

window.addEventListener("popstate", () => {
  if (!phone.matches || workspacePage(state.mode)) return
  setMenu(Boolean(history.state?.menu))
  if (state.open && !history.state?.detail) select(state.selected, false)
  if (history.state?.detail && state.visible.some(r => r.key === history.state.detail)) {
    select(history.state.detail, true)
  }
})

function showSearch() {
  document.body.classList.add("searching")
  search.focus()
  search.select()
}

$("#find").onclick = showSearch
$("#cancel-search").onclick = () => {
  document.body.classList.remove("searching")
  search.value = ""
  search.blur()
  search.oninput()
}
phone.onchange = () => {
  setMenu(false)
  document.body.classList.remove("searching")
  state.open = !narrow.matches
  render()
}

$("#help").onclick = () => shortcutHelp.showModal()
$("#toggle-nav").onclick = () => document.body.classList.toggle("menu")
$("#toggle-details").onclick = () => select(state.selected, !state.open)
$("#refresh").onclick = () => read(true)
$("#watch").onclick = () => {
  state.watch = !state.watch
  clearTimeout(timer)
  const btn = $("#watch")
  btn.title = state.watch ? "Pause automatic local updates" : "Resume automatic local updates"
  btn.innerHTML = state.watch ? icon("pulse") + "Watching locally" : icon("pause") + "Paused"
  btn.classList.toggle("paused", !state.watch)
  $("#phone-watch").innerHTML = icon(state.watch ? "pulse" : "pause", 19)
    + (state.watch ? "Watching locally" : "Paused")
  $("#phone-watch").setAttribute("aria-label", btn.title)
  $("#phone-watch").classList.toggle("paused", !state.watch)
  if (state.watch && !pending) read()
}
$("#phone-watch").onclick = () => $("#watch").click()
search.oninput = () => {
  state.collapsed.clear()
  list.scrollTop = 0
  render()
}

document.addEventListener("keydown", event => {
  if ($("dialog[open]") || event.altKey || event.metaKey) return
  const key = event.key.toLowerCase()
  if (phone.matches && document.body.classList.contains("menu")) {
    if (key === "escape") dismissMenu()
    return
  }
  if (event.ctrlKey && key !== "k") return
  if (event.target.tagName !== "INPUT" && /^[1-5]$/.test(key)) {
    location.hash = ["changes", "reviews", "projects", "hosts", "runs"][Number(key) - 1]
    return event.preventDefault()
  }
  if (workspacePage(state.mode)) return workspaceKey(event)
  if (key === "escape") {
    if (phone.matches && history.state?.detail) history.back()
    else if (search.value || event.target === search) $("#cancel-search").click()
    else if (document.body.classList.contains("menu")) dismissMenu()
    else select(state.selected, false)
  } else if (event.target === search && key !== "enter") return
  else if (key === "/" || event.ctrlKey) {
    showSearch()
  }
  else if (key === "?") shortcutHelp.showModal()
  else if (key === "r") $("#refresh").click()
  else if (key === "o") $(".row.selected .meta a")?.click()
  else if (key === "enter") {
    if (event.target.closest("button, a")) return
    if (!selected()) return event.preventDefault()
    search.blur()
    select(state.selected, event.target === search || !state.open)
  } else if (["arrowdown", "arrowup", "j", "k"].includes(key)) {
    const index = state.visible.indexOf(selected())
    const row = state.visible[index + (key === "j" || key === "arrowdown" ? 1 : -1)]
    if (row) {
      document.activeElement.blur()
      select(row.key, state.open)
    }
  } else return
  event.preventDefault()
})

document.addEventListener("visibilitychange", () => {
  clearTimeout(timer)
  if (!document.hidden && state.watch && !pending && $("#login").hidden) read()
})
const resetPull = pullToRefresh(list, $("#pull"),
  () => phone.matches && !$("#refresh").disabled, () => $("#refresh").click())

window.addEventListener("hashchange", () => switchView())
switchView()
