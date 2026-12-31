import { icon } from "./icons.js"

export const esc = value => String(value ?? "").replaceAll("&", "&amp;").replaceAll("<", "&lt;")
  .replaceAll(">", "&gt;").replaceAll('"', "&quot;").replaceAll("'", "&#39;")

export function label(value) {
  if (!value) return "—"
  const words = String(value).replaceAll("_", " ")
  return esc(words[0].toUpperCase() + words.slice(1))
}

function link(url, content, title, chat = false) {
  const valid = chat ? /^codex:\/\/threads\/[a-f0-9-]+$/ : /^https?:\/\//i
  if (!url || !valid.test(url)) return content
  return `<a href="${esc(url)}" target="_blank" rel="noopener noreferrer"
    title="${esc(title)}">${content}</a>`
}

function copy(value, title) {
  return `<button data-copy="${esc(value)}" title="Copy ${title}" aria-label="Copy ${title}">
    ${icon("copy", 14)}</button>`
}

export function age(seconds) {
  seconds = Math.max(0, Math.floor(seconds))
  if (seconds < 60) return seconds + "s"
  if (seconds < 3600) return Math.floor(seconds / 60) + "m"
  if (seconds < 86400) return Math.floor(seconds / 3600) + "h"
  return Math.floor(seconds / 86400) + "d"
}

function date(seconds) {
  return new Date(seconds * 1000).toLocaleString()
}

export function since(now, start) {
  return start ? `<time title="${esc(date(start))}">${age(now - start)}</time>` : ""
}

export function projectIcon(name) {
  let n = 0
  for (const c of name) n = (n * 31 + c.charCodeAt(0)) % 9
  return `<span class="project-icon p${n}" aria-hidden="true"></span>`
}

export function projectName(group) {
  return projectIcon(group.name) + `<span class="project-name">${esc(group.name)}</span>`
}

export function author(row) {
  return row.author.username || row.author.id
}

const symbols = {
  passed: "complete", published: "complete", completed: "complete", failed: "error",
  no_changes: "complete", interrupted: "error", prepared: "partial", pending: "clock", starting: "running",
  skipped: "idle", cancelled: "idle", unknown: "partial",
}

export function mark(state, title = "") {
  const symbol = symbols[state] || state || "idle"
  return `<span class="mark ${esc(state)}" title="${esc(title)}">${icon(symbol, 15)}</span>`
}

function autofixMode(fix) {
  return fix.enabled ? "On" : fix.selected ? "Paused" : "Off"
}

function phase(job, now) {
  if (!job?.state) return '<span class="muted">—</span>'
  const step = job.waiting_for || job.step
  const hint = job.last_error || job.reason || job.state
  const retry = job.state === "pending" && job.last_error
  return `<span class="phase ${esc(job.state)}" title="${esc(hint)}">
      ${mark(job.state)}${label(job.state)}${retry ? icon("refresh", 12) : ""}</span>
    <small>${step ? label(step) : ""} ${since(now, job.since)}</small>`
}

function findings(count, name = "agent findings") {
  return count ? `<span class="findings" aria-label="${count} open ${name}" title="${count} open ${name}">${icon("chat", 13)}${count}</span>` : ""
}

function ci(row, merge = false, full = false) {
  const checks = merge ? row.synthetic_ci : row.ci
  const pending = !merge && (row.published_head || !row.version)
  if (!checks && !pending) return full ? "—" : ""
  const unverified = pending || (!merge && !checks.current)
  const state = unverified ? "unknown" : checks.state
  const note = unverified && checks?.url ? " · revision unverified" : ""
  const title = (merge ? "Merge CI" : "Head CI") + " · " + state + note
  return link(checks?.url, `<span class="ci" aria-label="${esc(title)}" title="${esc(title)}">${full ? "" : merge ? "M" : "CI"}
    ${mark(state)}${full ? label(state) + note : ""}</span>`, title)
}

function approval(row, full = false) {
  if (row.draft) return full ? "Draft" : ""
  const value = row.approval.approved
  const name = value == null ? "Unknown" : value ? "Approved" : "Pending"
  return `<span class="approval" aria-label="Approval · ${name}" title="Approval · ${name}">${full ? "" : icon("user", 13)}
    ${mark(value == null ? "unknown" : value ? "complete" : "pending")}${full ? name : ""}</span>`
}

const roleName = slot => slot.replace(/[0-9]+$/, "")

function fileInterruptions(review, data) {
  if (!review.file_interruptions && !review.roles.some(r => roleName(r.role) !== "threads")) return ""
  return esc(review.file_interruptions) + "/" + esc(data.file_interruption_limit)
}

function failedRounds(review, data) {
  const rounds = fileInterruptions(review, data)
  if (!rounds) return ""
  if (review.waiting_for === "dispatcher") return "…"
  const count = review.file_interruptions
  const style = count >= data.file_interruption_limit ? "failed" : count ? "warn" : "complete"
  return `<span class="${style}" title="Interrupted Code, Tests or Kernel rounds">${rounds}</span>`
}

function threadProgress(review) {
  const checks = review.thread_checks
  return review.current !== false && checks?.total
    ? esc(checks.verified) + "/" + esc(checks.total) : ""
}

function slots(review, name) {
  const names = review.roles.map(item => item.role).filter(slot => roleName(slot) === name)
  return names.length ? names : [name]
}

function assigned(review, roles) {
  return roles.flatMap(name => slots(review, name)).filter(slot => roleStatus(review, slot)[0])
}

function roleStatus(review, name) {
  if (review.current === false) return ["", "Superseded"]
  const role = review.roles.find(item => item.role === name)
  if (!role) return ["", "Not assigned"]
  if (role.partial) return ["partial", "Partial"]
  if (role.complete) return ["complete", "Complete"]
  if (role.running) return ["running", "Running"]
  if (role.waived) return ["failed", "Waived"]
  if (role.interrupted) return ["interrupted", "Interrupted"]
  return ["pending", role.issued_at ? "Issued" : "Pending"]
}

function roleCell(review, name, full = false) {
  const [state, desc] = roleStatus(review, name)
  const count = review.interruptions[name] || 0
  const hint = name + " · " + desc + (count ? " · interruptions " + count : "")
  const glyph = state ? mark(state) : "·"
  return `<span class="role ${state || "unassigned"}" aria-label="${esc(hint)}" title="${esc(hint)}">${glyph}${full ? desc : ""}
    ${count ? `<sup>${count}</sup>` : ""}</span>`
}

function checkCells(review, name, phone = false) {
  if (name === "threads") {
    const state = review.thread_checks?.state
    if (phone && !state) return ""
    const desc = state === "failed" ? "Automatic retries exhausted" : state ? label(state) : "Not assigned"
    const symbol = !state ? "—" : state === "pending" ? "·" : mark(state)
    const cell = `<span class="role ${esc(state || "unassigned")}" aria-label="Threads · ${desc}"
      title="Threads · ${desc}">${symbol}</span>`
    return phone ? `<span>${cell}Threads</span>` : cell
  }
  return slots(review, name).map(slot => {
    if (!phone) return roleCell(review, slot)
    return roleStatus(review, slot)[0] ? `<span>${roleCell(review, slot)}${label(slot)}</span>` : ""
  }).join("")
}

export function columns(view, roles) {
  if (view === "reviews") {
    return `<span>Request / Author</span><span>Review</span>
      <span class="roles"><span>Failed</span>${roles.map(name => `<span>${label(name)}</span>`).join("")}</span><span>Open</span>`
  }
  return "<span>Request</span><span>Review</span><span>Autofix</span>"
}

function rebase(row, full = false) {
  const { state, ancestor } = row.rebase
  if (state === "inherited") {
    const ref = esc(row.reference[0]) + esc(ancestor)
    return `<span class="warn">${full ? "After" : "↑"} ${ref}</span>`
  }
  if (state === "direct") return `<span class="warn">${full ? "Required" : "↑ Rebase"}</span>`
  if (state === "unknown") return full ? "Unknown" : '<span class="muted">Rebase ?</span>'
  return full ? "Up to date" : ""
}

function meta(row, now) {
  const age = since(now, row.created_at)
  const draft = row.draft ? '<span class="draft">Draft</span>' : ""
  if (!row.autofix) return `<span>${esc(author(row))}</span>${age}${draft}`
  const chat = row.chat_url ? link(row.chat_url, icon("chat", 14), "Open development chat", true) : ""
  return `${age} ${draft}
    ${ci(row)}${ci(row, true)}${approval(row)}
    ${findings(row.approval.open, "human discussions")}
    ${rebase(row)}
    ${chat}`
}

function phoneRow(row, data, title, stack, action) {
  const { reference, review, autofix, parent, key, draft } = row
  const now = data.observed_at
  const authorName = data.reviews ? `<span class="by">${esc(author(row))}</span>` : ""
  const parentRef = parent ? `<span>← ${esc(reference[0])}${esc(parent)}</span>` : ""
  const rounds = data.reviews && review && failedRounds(review, data)
  const progress = !review ? "" : data.reviews
    ? [
        rounds && `<span>Failed ${rounds}</span>`,
        ...data.roles.map(name => checkCells(review, name, true)),
      ].filter(Boolean).join("")
    : [
        ci(row), ci(row, true),
        !draft && approval(row), findings(row.approval.open, "human discussions"),
        rebase(row),
      ].filter(Boolean).join("")
  const activity = (name, job) => job?.state
    ? `<span class="job"><span>${name}</span>${phase(job, now)}</span>` : ""
  const jobs = activity("Review", review) + activity("Autofix", autofix)
  return `<article class="ticket ${row.child ? "linked" : ""}" data-key="${esc(key)}">
    <div class="identity">
      <b>${esc(reference)}</b>${stack}${authorName}${since(now, row.created_at)}
      <span class="edge">${findings(review?.open)}${icon("right")}</span>
    </div>
    <button class="title" data-select="${esc(key)}">${esc(title)}</button>
    ${jobs ? `<div class="activity">${jobs}</div>` : ""}
    ${progress || draft || action || parentRef ? `<div class="signals">
      ${draft ? '<span class="draft">Draft</span>' : ""}${action}${parentRef}${progress}</div>` : ""}
  </article>`
}

export function rowView(row, selected, data, phone) {
  const { review, autofix, stack, key, reference } = row
  const now = data.observed_at
  const action = row.action && row.action !== "rebase"
    ? `<span class="action">${label(row.action)}</span>` : ""
  const stackToggle = stack ? `<button data-stack="${esc(key)}" aria-expanded="${!stack.closed}"
    title="${stack.closed ? "Expand" : "Collapse"} stack of ${stack.size}">
    ${icon(stack.closed ? "right" : "down", 13)}${icon("layers", 13)} ${stack.size}
    ${stack.closed && stack.active ? mark("running", `${stack.active} active in this stack`) : ""}</button>` : ""
  const title = row.draft ? row.title.replace(/^(?:draft:|\[draft\]|\(draft\))\s*/i, "") : row.title
  if (phone) return phoneRow(row, data, title, stackToggle, action)
  const tail = !review ? "" : data.reviews
    ? `<div class="roles"><span>${failedRounds(review, data) || "—"}</span>${data.roles.map(name =>
         `<span class="slots">${checkCells(review, name)}</span>`).join("")}</div>
       <span class="open ${review.open ? "warn" : ""}">${review.open ?? "—"}</span>`
    : `<div class="phase-cell">${link(autofix.chat_url,
      autofix.state ? phase(autofix, now) : autofixMode(autofix), "Open Autofix chat", true)}</div>`
  return `<div class="row ${selected ? "selected" : ""} ${row.child ? "child" : ""}" data-key="${esc(key)}">
    <div class="subject">
      <div class="line">${stackToggle}<button class="title" data-select="${esc(key)}"
        title="${esc(row.title)}" aria-current="${selected}">${esc(title)}</button>${action}</div>
      <div class="meta">${link(row.web_url, `<b>${esc(reference)}</b>`, "Open on the forge")}
        ${row.parent ? `<span class="parent">← ${esc(reference[0])}${esc(row.parent)}</span>` : ""}
        ${meta(row, now)}</div>
    </div>
    <div class="phase-cell">${phase(review, now)}${autofix ? findings(review.open) : ""}</div>
    ${tail}</div>`
}

function pair(name, value) {
  return `<div class="pair"><span>${name}</span><div>${value}</div></div>`
}

function revision(row) {
  const v = row.version
  if (!v?.head || !v.base) return '<p class="warn">Revision unavailable</p>'
  const head = (name, sha) => pair(name, `<code title="${esc(sha)}">${esc(sha.slice(0, 10))}</code>${copy(sha, name)}`)
  return `<div class="branches">${icon("branch")}<code>${esc(v.source_branch)}</code>
      <span>→</span><code>${esc(v.target_branch)}</code></div>
    ${row.published_head ? head("Published HEAD", row.published_head) : ""}
    ${head(row.published_head ? "Observed HEAD" : "HEAD", v.head)}
    ${head("Base", v.base)}`
}

function reviewDetails(row, data) {
  const r = row.review
  const roles = assigned(r, data.roles)
  const rounds = fileInterruptions(r, data)
  const verified = threadProgress(r)
  return `<section><h3>Review ${findings(r.open)}</h3>
    ${pair("Status", phase(r, data.observed_at))}
    ${r.outcome ? pair("Outcome", label(r.outcome)) : ""}
    ${pair("Reason", label(r.reason))}
    ${r.action ? pair("Mode", label(r.action)) : ""}
    ${pair("Reviewed revisions", row.rounds)}
    ${rounds ? pair("File interruptions", rounds) : ""}
    ${verified ? pair("Threads verified", verified) : ""}
    ${verified ? Object.entries(r.thread_checks.failures).map(([id, count]) =>
      pair(esc(id), esc(count) + " interruptions" +
        (r.thread_checks.exhausted.includes(id) ? " · no standalone retry" : ""))).join("") : ""}
    ${r.last_error ? pair("Last interruption", `<span class="warn">${label(r.last_error)}</span>`) : ""}
    ${r.error_detail ? `<p>${esc(r.error_detail)}</p>` : ""}
    ${roles.map(name => {
      const role = r.roles.find(item => item.role === name)
      const end = role?.recorded_at || (role?.running ? data.observed_at : null)
      const elapsed = role?.issued_at && end ? `<small>${age(end - role.issued_at)}</small>` : ""
      return pair(label(name), elapsed + roleCell(r, name, true))
    }).join("")}
    ${row.autofix && !row.draft && row.group.review !== "off"
      ? `<button data-follow="reviews">View in review queue ${icon("right", 14)}</button>` : ""}
    ${!row.autofix && row.mine
      ? `<button data-follow="changes">View in my changes ${icon("right", 14)}</button>` : ""}
  </section>`
}

function checks(row, now) {
  const fix = row.autofix
  if (!fix) return ""
  return `<section><h3>Merge status</h3>
    ${row.action ? pair("Action", `<span class="action">${label(row.action)}</span>`) : ""}
    ${pair("Head CI", ci(row, false, true))}
    ${row.synthetic_ci ? pair("Merge CI", ci(row, true, true)) : ""}
    ${pair("Approval", approval(row, true) + findings(row.approval.open, "human discussions"))}
    ${pair("Rebase", rebase(row, true))}
    ${pair("Autofix", autofixMode(fix) + (fix.state ? " · " + phase(fix, now) : ""))}
    ${fix.result && !fix.state ? pair("Result", label(fix.result)) : ""}
    ${fix.reason && fix.reason !== fix.last_error ? `<p>${esc(fix.reason)}</p>` : ""}
    ${fix.last_error ? pair("Last interruption", `<span class="warn">${label(fix.last_error)}</span>`) : ""}
  </section>`
}

function attempts(row, now) {
  const items = row.history.slice().reverse().map(attempt => {
    const start = attempt.started || attempt.created
    const end = attempt.ended || (["running", "starting"].includes(attempt.result) ? now : null)
    const result = mark(attempt.result) + label(attempt.result)
    return `<div class="attempt" data-attempt="${esc(attempt.id)}">
      <div class="line">${link(attempt.chat_url, result, "Open worker chat", true)}
        <code title="${esc(attempt.head)}">${esc(attempt.head?.slice(0, 8))}</code>${end ? age(end - start) : ""}</div>
      <small>${esc(date(start))}</small>
      ${attempt.sha ? `<code>${esc(attempt.sha)}</code>` : ""}
      ${attempt.reason ? `<p>${esc(attempt.reason)} ${esc(attempt.detail)}</p>` : ""}
    </div>`
  })
  return `<section><h3>${row.autofix ? "Autofix" : "Review"} attempts <b>${items.length}</b></h3>
     ${!row.autofix ? pair("Interrupted", row.review.failed) : ""}
     ${items.join("") || "<p>No recorded attempts</p>"}</section>`
}

export function details(row, data, position, total, notice) {
  const { group, autofix } = row
  const forge = group.forge === "github" ? "GitHub" : "GitLab"
  const chat = (url, title) => url ? link(url, icon("chat", 15) + title, title, true) : ""
  const links = link(row.web_url, `Open ${forge} ${icon("arrow", 14)}`, "Open on " + forge)
    + chat(row.chat_url, "Dev chat") + chat(autofix?.chat_url, "Autofix")
  return `<div class="detail-title line">
      <button class="handheld" data-close="back" aria-label="Back to requests">${icon("back", 21)}</button>
      ${projectName(group)} <b>${esc(row.reference)}</b>
      <button class="handheld" data-reload aria-label="Refresh">${icon("refresh", 19)}</button>
      <button class="desktop-close" data-close="details" title="Close details (Esc)" aria-label="Close details">${icon("close", 18)}</button>
    </div>
    <div class="detail-notice">${esc(notice)}</div>
    <div id="detail-body">
      <h2>${esc(row.title)}</h2>
      <div class="byline">${icon("user", 14)} <span>${esc(author(row))}</span> ${since(data.observed_at, row.created_at)}</div>
      <div class="links">${links}</div>
      ${group.stale ? '<p class="warn">Saved status · Refresh to check for changes</p>' : ""}
      ${row.published_head ? '<p class="warn">Published · waiting for a fresh observation</p>' : ""}
      ${checks(row, data.observed_at)}
      ${row.review ? reviewDetails(row, data) : ""}
      <section><h3>Revision</h3>${revision(row)}</section>
      ${row.history ? attempts(row, data.observed_at) : ""}
    </div>
    <div class="handheld" id="stepper">
      <button data-step="-1" ${position === 1 ? "disabled" : ""}>${icon("up")}Previous</button>
      <span>${position} / ${total}</span>
      <button data-step="1" ${position === total ? "disabled" : ""}>Next${icon("down")}</button>
    </div>`
}
