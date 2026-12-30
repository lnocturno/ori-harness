// Workspace sections share list navigation. Each one owns its summary and inspector.
import { icon } from "./icons.js"
import { esc, label, projectIcon } from "./views.js"

const count = n => Number(n || 0).toLocaleString("en-US")
const total = (rows, key) => rows.reduce((n, r) => n + (r[key] || 0), 0)
const short = sha => sha?.slice(0, 9) || "—"
const time = seconds => new Date(seconds * 1000).toLocaleString([], {
  month: "short", day: "numeric", hour: "2-digit", minute: "2-digit",
})

function duration(s) {
  if (s == null) return "—"
  s = Math.round(s)
  if (s < 60) return s + "s"
  if (s < 3600) return Math.floor(s / 60) + "m " + s % 60 + "s"
  return Math.floor(s / 3600) + "h " + Math.floor(s % 3600 / 60) + "m"
}

function size(n) {
  if (n == null) return "—"
  const units = ["B", "KiB", "MiB", "GiB", "TiB"]
  let i = 0
  while (n >= 1024 && i < units.length - 1) { n /= 1024; i++ }
  return Number(n.toFixed(1)) + " " + units[i]
}

const tones = {
  ready: "good", online: "good", pass: "good", installed: "good", completed: "good",
  blocked: "bad", offline: "bad", fail: "bad", error: "bad", invalid: "bad",
  missing: "warn", incomplete: "warn", timeout: "warn", unknown: "warn", high: "bad",
  controller_missing: "warn",
}

export function badge(value) {
  if (!value) return ""
  const key = String(value).toLowerCase()
  return `<span class="stamp ${tones[key] || ""}">${label(key)}</span>`
}

function pair(key, value) {
  return `<div class="fact"><span>${esc(key)}</span><strong>${value || "—"}</strong></div>`
}

const facts = rows => rows.map(([k, v]) => pair(k, esc(v))).join("")
const group = (title, body) => body ? `<section><h3>${esc(title)}</h3>${body}</section>` : ""
const tags = items => (items || []).map(x => `<span class="tag">${esc(x)}</span>`).join("")
const note = text => text ? `<p>${esc(text)}</p>` : ""
const states = obj => Object.entries(obj || {}).map(([k, v]) => pair(k, badge(v))).join("")
const command = (name, value, display = value) => pair(name,
  `<button data-copy="${esc(value)}" title="Copy ${esc(name)}"><code>${esc(display)}</code>${icon("copy", 14)}</button>`)
function jump(view, key, value, title, project) {
  const params = new URLSearchParams({ [key]: value })
  if (project) params.set("project", project)
  return `<a class="jump" href="#${view}?${esc(params)}">${esc(title)}${icon("right")}</a>`
}

function issues(items) {
  return group("Diagnostics", (items || []).map(item =>
    pair(item.project || item.component || item.stage, esc(item.requirement)) + note(item.detail)).join(""))
}

function meter(title, used, max) {
  if (!(max > 0) || used == null) return ""
  const percent = Math.max(0, Math.min(100, Math.round(100 * used / max)))
  return `<span class="meter"><span>${esc(title)}</span><progress max="100" value="${percent}"
    aria-label="${esc(title)}"></progress><b>${percent}%</b></span>`
}

function project(r, data) {
  const review = r.capabilities?.includes("review")
  return note(r.error) + group("Explore", (review ? jump("changes", "project", r.name, "My changes") : "")
      + (review && r.review && r.review !== "off" ? jump("reviews", "project", r.name, "Review queue") : "")
      + jump("runs", "project", r.name, "Check history")
      + jump("journal", "project", r.name, "Open findings"))
    + group("Checkout",
      facts([["Forge", r.forge], ["Base branch", r.ref], ["Adapter", r.adapter]])
      + (r.revision ? command("Revision", r.revision, short(r.revision)) : "")
      + (r.origin ? facts([["Origin", r.origin]]) : "")
      + (r.repository ? command("Path", r.repository) : ""))
    + group("Automation", facts([["Review", r.review], ["Review existing", r.review_existing ? "On" : "Off"],
      ["Autofix", r.autofix ? "On" : "Off"], ["OSA-K", r.osak ? "On" : "Off"],
      ["Review language", r.review_language],
      ["Report language", r.report_language]]))
    + group("Readiness", states(r.readiness) || tags(r.capabilities)) + issues(r.issues)
    + group("Check plan", r.checks.map(step =>
      pair(step.name, esc([step.component, step.executor].filter(Boolean).join(" · ")))
      + (step.after ? note("After " + step.after) : "")).join(""))
    + group("Lint", tags(r.lint)) + group("Skills", tags(r.skills))
    + group("Workstation", states(data.installation))
}

function load(row) {
  if (row.state !== "ONLINE") return ""
  return meter("CPU", row.busy_cpus, row.cpus)
    + (row.available_bytes == null ? "" : meter("RAM", row.memory_bytes - row.available_bytes, row.memory_bytes))
    + (row.disk_free_bytes == null ? "" : meter("Disk", row.disk_total_bytes - row.disk_free_bytes, row.disk_total_bytes))
}

function hostProblems(r) {
  return Object.entries(r.projects || {}).filter(([, state]) => state !== "READY").map(([name]) => name)
}

function running(rows, suffix = "") {
  const observed = rows.reduce((n, r) => n + r.runs.length, 0)
  const missing = total(rows, "missing")
  return observed + suffix + (missing ? " + " + missing + " unknown" : "")
}

function host(r) {
  return group("Live status", r.liveAt ? facts([["Observed", time(r.liveAt)]]) + load(r)
    + (r.state === "ONLINE" ? facts([["CPU threads", r.cpus], ["Available memory", size(r.available_bytes)],
      ["Free disk", r.disk_free_bytes === null ? "Disk reading failed" : size(r.disk_free_bytes)],
      ["Missing samples", r.missing]]) : note(r.error || r.state))
    : note("Use Live status to read current load and active checks."))
    + group("Running now", (r.runs || []).map(run =>
      pair(run.project + " · " + run.kind, esc(duration(run.seconds)))
      + note(short(run.snapshot) + " · " + run.finished + "/" + run.total + " finished")
      + tags(run.stages)).join(""))
    + group("Configuration", (r.target ? facts([["Target", r.target]]) : "")
      + facts([["Default host", r.default ? "Yes" : "No"], ["KUnit CPUs", r.kunit.cpus],
        ["KUnit memory", r.kunit.memory_gib + " GiB"], ...Object.entries(r.limits)]))
    + group("Host doctor", r.doctorAt ? facts([["Inspected", time(r.doctorAt)]])
      + pair("Access", badge(r.access)) + pair("Runtime", badge(r.runtime)) + states(r.projects)
      : note("Run Doctor to check project requirements on configured hosts."))
    + issues(r.issues)
    + group("Recent checks", r.recent.map(item =>
      pair(item.project + " · " + short(item.snapshot), badge(item.state))
      + note(time(item.finished_at) + " · " + duration(item.seconds))).join("")
      + jump("runs", "host_id", r.host_id, "All runs on this host")
      + jump("usage", "host_id", r.host_id, "Host stats"))
}

function usage(r) {
  return group("Last 7 days", facts([["Active", duration(r.active_seconds)],
    ["Overlapping runs", duration(r.concurrent_seconds)], ["Peak parallel runs", r.peak_runs],
    ["Samples", count(r.samples)], ["Min free memory", size(r.minimum_available_bytes)],
    ["Min free disk", size(r.minimum_disk_free_bytes)]])
    + jump("runs", "host_id", r.host_id, "Browse runs"))
    + r.groups.map(g => group(g.project + " · " + g.scope,
      facts([["Stages", g.plan.join(", ")], ["CPU limit", g.cpu_percent ? g.cpu_percent + "%" : "—"],
        ["CPU weight", g.cpu_percent ? g.cpu_weight : "—"],
        ["Memory limit", g.cpu_percent ? size(g.memory_bytes) : "—"],
        ["KUnit guest", g.kunit ? g.kunit.cpus + " CPUs · " + g.kunit.memory_gib + " GiB" : "None"],
        ["Passed", g.passed + " / " + g.count],
        ["Failed", g.failed], ["Median", duration(g.p50)], ["95th percentile", duration(g.p95)],
        ["Peak memory", size(g.peak_memory_bytes)]])
      + jump("runs", "host_id", r.host_id, g.project + " runs", g.project))).join("")
}

function run(r) {
  return group("Report", pair("Result", badge(r.state)) + facts([["Scope", r.scope], ["Host", r.host],
    ["Finished", time(r.finished_at)], ["Duration", duration(r.seconds)]])
    + command("Snapshot", r.snapshot, short(r.snapshot)) + (r.report ? command("Folder", r.report) : ""))
    + group("Stages", r.stages.map(s => pair(s.name, badge(s.state))
      + note([duration(s.run_seconds), s.jobs && s.jobs + " jobs",
        s.peak_memory_bytes && size(s.peak_memory_bytes) + " peak"].filter(Boolean).join(" · "))).join(""))
    + group("Explore", jump("runs", "project", r.project, "More from " + r.project)
      + jump("runs", "host_id", r.host_id, "More on " + r.host))
}

const storageTitle = r => r.project || r.name
const storageSize = r => r.bytes ?? -1
export const sections = {
  projects: {
    title: "Projects", icon: "folder", description: "Checkouts and automation",
    stats: rows => [["Registered", rows.length], ["Ready", rows.filter(r => r.state === "READY").length],
      ["Autofix", rows.filter(r => r.autofix).length]],
    filters: { Monitored: r => r.review && r.review !== "off", Autofix: r => r.autofix,
      Issues: r => r.state !== "READY" },
    titleOf: r => r.name, meta: r => [r.forge, r.ref, short(r.revision)],
    hint: r => [r.checks.length === 1 ? "1 stage" : r.checks.length + " stages", "Review " + (r.review || "off"), r.autofix && "Autofix"],
    detail: project,
  },
  hosts: {
    title: "Hosts", icon: "server", description: "Workers and capacity",
    stats: rows => {
      const online = rows.filter(r => r.state === "ONLINE")
      return [["Configured", rows.length], ["Online", rows.some(r => r.liveAt) ? online.length : "—"],
        ["Running", online.length ? running(online) : "—"]]
    },
    filters: { Online: r => r.state === "ONLINE",
      Active: r => r.state === "ONLINE" && (r.runs.length || r.missing),
      Issues: r => r.issues?.length || hostProblems(r).length
        || r.liveAt && (r.state !== "ONLINE" || r.missing || r.disk_free_bytes === null) },
    titleOf: r => r.name, meta: r => [r.default && "Default", r.target, !r.target && "Worker"],
    hint: r => r.liveAt ? [time(r.liveAt), r.state === "ONLINE" && running([r], " running")]
      : r.recent.length ? ["Last check", r.recent[0].project, time(r.recent[0].finished_at)] : ["No checks in the last 30 runs"],
    extra: r => {
      const problems = hostProblems(r)
      const status = Object.values(r.projects || {}).includes("BLOCKED") ? "blocked" : "unknown"
      const diagnosis = problems.length
        ? `<span class="diagnosis">${badge(status)} ${esc(problems.join(", "))}</span>`
        : r.runtime ? `<span class="diagnosis">Runtime ${badge(r.runtime)}</span>` : ""
      const disk = r.liveAt && r.state === "ONLINE" && r.disk_free_bytes === null
        ? '<span class="warn">Disk reading failed</span>' : ""
      const meters = load(r)
      return diagnosis + disk + (meters ? `<span class="capacity">${meters}</span>` : "")
    },
    detail: host,
  },
  runs: {
    title: "Runs", icon: "clock", description: "Checks and OSA-K · Last 7 days",
    stats: rows => [["Runs", count(rows.length)], ["Passed", rows.filter(r => r.state === "PASS").length],
      ["Failed", rows.filter(r => r.state === "FAIL").length]],
    filters: { Failed: r => r.state === "FAIL", Incomplete: r => r.state === "INCOMPLETE",
      Checks: r => r.scope === "check", "OSA-K": r => r.scope !== "check" },
    titleOf: r => r.project + " · " + short(r.snapshot), meta: r => [r.host, r.scope === "check" ? "Check run" : "OSA-K", duration(r.seconds)],
    hint: r => [time(r.finished_at), ...r.failed_stages], detail: run,
  },
  usage: {
    title: "Host stats", icon: "server", description: "Utilization and timings · Last 7 days",
    stats: rows => [["Hosts", rows.length], ["Runs", total(rows.flatMap(r => r.groups), "count")],
      ["Failed", total(rows.flatMap(r => r.groups), "failed")]],
    titleOf: r => r.name, meta: r => [duration(r.active_seconds) + " active", total(r.groups, "count") + " runs"],
    hint: r => [...new Set(r.groups.map(g => g.project))],
    extra: r => meter("CPU", r.busy_percent, 100), detail: usage,
  },
  skills: {
    title: "Skills", icon: "book", description: "Installed workflows and project skills",
    stats: rows => [["Skills", rows.length], ["Installed", rows.filter(r => r.state === "installed").length],
      ["Groups", new Set(rows.map(r => r.group)).size]],
    filters: { Installed: r => r.state === "installed", "Needs attention": r => r.state !== "installed" },
    titleOf: r => r.name, meta: r => [r.group], hint: r => [r.description],
    detail: r => note(r.description) + group("Installation", pair("Status", badge(r.state))
      + facts([["Group", r.group]]) + command("Invoke", "$" + r.name)),
  },
  storage: {
    title: "Storage", icon: "disk", description: "Local databases and saved reports",
    order: (a, b) => storageSize(b) - storageSize(a),
    stats: (rows, data) => [["Allocated", size(data.total)], ["Projects", rows.filter(r => r.project).length],
      ["Shared", size(rows.find(r => !r.project)?.bytes)]],
    filters: { Projects: r => r.project, Shared: r => !r.project },
    titleOf: storageTitle, meta: r => [size(r.bytes), r.project && size(r.check) + " checks"],
    hint: r => r.paths?.map(item => item.kind), extra: (r, data) => meter("Share", r.bytes, data.total),
    detail: r => group("Allocation", facts([["Disk usage", size(r.bytes)]])
      + (r.project ? facts([["Journal", size(r.journal)], ["Runs", size(r.runs)], ["Check", size(r.check)],
        ["OSA-K", size(r.osak)], ["Cache", size(r.cache)]])
        + jump("runs", "project", r.project, "Recent runs") : ""))
      + group("Paths", r.paths?.map(item => command(item.kind, item.path)).join("")),
  },
  metrics: {
    title: "Review stats", icon: "chart", description: "Review history and worker outcomes",
    stats: (_, data) => [["Finished", count(data.reviews.finished)], ["Findings", count(data.reviews.published)],
      ["Blockers", count(data.reviews.blockers)]],
    filters: { Findings: r => r.published > 0, Interrupted: r => r.interrupted_attempts > 0 },
    titleOf: r => r.name, meta: r => [count(r.attempts) + " attempts", count(r.published) + " published"],
    hint: r => [count(r.blockers) + " blockers", duration(r.elapsed_seconds)],
    detail: (r, data) => group("Role outcomes", facts([["Assignments", r.assignments], ["Completed", r.completed],
      ["Attempts", r.attempts], ["Interrupted attempts", r.interrupted_attempts], ["Observations", r.observations],
      ["Confirmed causes", r.confirmed], ["Published", r.published], ["Blockers", r.blockers],
      ["Rejected", r.rejected], ["Total time", duration(r.elapsed_seconds)]]))
      + group("Metered usage", facts([["Attempts", count(r.metered)],
        ...Object.entries(r.tokens).map(([k, v]) => [k, count(v)])]))
      + group("All dispatches", facts(Object.entries(data.dispatch))),
  },
  journal: {
    title: "Journal", icon: "journal", description: "Open findings and pending observations",
    stats: rows => [["Open", rows.filter(r => r.state === "open").length],
      ["Pending", rows.filter(r => r.state === "pending").length], ["High", rows.filter(r => r.priority === "high").length]],
    filters: { Open: r => r.state === "open", Pending: r => r.state === "pending", High: r => r.priority === "high" },
    titleOf: r => r.title, meta: r => [r.id, r.project, r.priority],
    detail: r => group(r.state === "open" ? "Finding" : "Observation", facts([["Project", r.project],
      ["Source", r.source], ["Priority", r.priority], ["Status", r.state]]) + command("ID", r.id)
      + jump("projects", "name", r.project, "Project overview")),
  },
  jobs: {
    title: "Jobs", icon: "layers", description: "Recent audits, fixes and open delegations",
    stats: rows => [["Jobs", rows.length], ["Audits", rows.filter(r => r.kind === "Audit").length],
      ["Delegated", rows.filter(r => r.kind === "Delegate").length]],
    filters: { Audit: r => r.kind === "Audit", Triage: r => r.kind === "Triage", Fix: r => r.kind === "Fix",
      Delegate: r => r.kind === "Delegate" },
    titleOf: r => r.project || r.kind, meta: r => [r.kind, r.id],
    tag: r => r.controller === "missing" ? "controller_missing" : r.status,
    detail: r => group("Job", command("ID", r.id) + facts([["Workflow", r.kind], ["Status", r.status],
      ["Controller", r.controller],
      ["Base", r.base], ["Ref", r.ref], ["Mode", r.mode], ["Executor", r.executor],
      ["Model", r.model], ["Updated", r.updated]].filter(([, v]) => v != null))
      + (r.controller === "missing"
        ? note("The external executor may still be running. Check it before resuming.") : "")),
  },
}

export function card(section, row, data, index) {
  const name = section.titleOf(row)
  const text = items => items.filter(Boolean).map(esc).join(" · ")
  const hint = text(section.hint?.(row) || [])
  return `<button class="record" data-item="${index}">
    <span class="record-top">${row.project || section === sections.projects
      ? projectIcon(row.project || String(name)) : icon(section.icon, 17)}<b>${esc(name)}</b>
      ${badge(section.tag ? section.tag(row) : row.state)}${icon("right", 15)}</span>
    <span class="record-meta">${text(section.meta(row))}</span>
    ${hint ? `<span class="record-hint">${hint}</span>` : ""}
    ${section.extra?.(row, data) || ""}</button>`
}
