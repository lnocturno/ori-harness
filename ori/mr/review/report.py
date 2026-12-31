"""Public review facts, independent of forge markup and private reviewer details."""

from html import escape

from ori.mr.review import passes as mr_passes
from ori.mr.review.plan import (
    FILE_INTERRUPTION_LIMIT,
    file_limit_reached,
    outcome,
    role_of,
)


def link_threads(label, urls):
    if len(urls) == 1:
        return f"[{label}]({next(iter(urls))})"
    links = " ".join(f"[{i}]({url})" for i, url in enumerate(urls, 1))
    return f"{label} · {links}"


class Report:
    def __init__(self, tr, passes, published, threads, pending, automatic, budget):
        mr_passes.require_inventory(passes)
        self.tr = tr
        closed = {tid for tid, url in threads.items() if url is None}
        self.passes = passes = mr_passes.exclude_closed(passes, closed)
        self.gaps = mr_passes.incomplete_roles(passes)
        self.late_threads = "threads" in self.gaps and "threads" not in passes["required"]
        self.published = published
        self.threads = threads
        self.opened = {tid: url for tid, url in sorted(threads.items()) if url}
        self.budget = budget
        self.checks = mr_passes.thread_checks(passes, self.opened, budget)
        self.outcome = outcome(partial=bool(self.gaps), opened=bool(self.opened))
        self.pending = pending
        self.automatic = automatic

    def visible(self):
        if self.pending:
            return bool(self.published)
        return self.outcome != "findings"

    def status(self):
        tr = self.tr
        if self.pending:
            return tr("🟡 Продолжается", "🟡 In progress")
        if self.outcome == "partial":
            return tr("🟠 Завершено частично", "🟠 Partially completed")
        return tr("🟢 Завершено", "🟢 Completed")

    def rows(self, version, reviewed_from):
        tr = self.tr
        title = tr("Основное ревью", "Review")
        revision = f"`{version['head'][:9]}`"
        if reviewed_from:
            title = tr("Повторное ревью", "Follow-up review")
            revision = f"`{reviewed_from[:9]}` → {revision}"
        target = escape(version["target_branch"]).replace("|", "&#124;").replace("`", "&#96;")
        revision += f" · {tr('база', 'base')} <code>{target}</code> (`{version['base'][:9]}`)"
        yield title, self.status()
        yield tr("Ревизия", "Revision"), revision

        required = self.passes["required"]
        files = [self.check(slot) for slot in required if role_of(slot) != "threads"]
        if files:
            rounds = self.budget.get("files", 0)
            if rounds and any(role_of(s) != "threads" for s in self.gaps):
                label = tr("Прерывания", "Interruptions")
                files.append(f"{label} {rounds}/{FILE_INTERRUPTION_LIMIT}")
            yield tr("Файлы", "Files"), " · ".join(files)
        for slot in required:
            if role_of(slot) == "threads":
                yield slot.title(), self.check(slot)
        if self.late_threads:
            yield "Threads", f"⚠️ {self.thread_summary()}"
        if not required:
            if reviewed_from:
                summary = tr("Изменений с предыдущей ревизии нет",
                             "No changes since the last revision")
            else:
                summary = tr("Изменений для проверки нет", "No changes to review")
            yield tr("Итог", "Outcome"), summary
        if self.published or self.opened:
            yield tr("Замечания", "Findings"), self.findings()
        elif required and not self.gaps:
            yield tr("Итог", "Outcome"), tr("Замечаний нет", "No findings")
        if self.pending or self.gaps:
            yield tr("Далее", "Next"), self.next_action()

    def check(self, role):
        tr = self.tr
        compact = role_of(role) in ("code", "tests", "kernel")
        name = role.title()
        if role in self.passes["results"] or (not compact and role not in self.gaps):
            if role_of(role) == "threads":
                icon = "⚠️" if role in self.gaps else "✅"
                return f"{icon} {self.thread_summary()}"
            if role in self.gaps:
                return f"⚠️ {name} " + tr("(пропущены файлы)", "(files skipped)")
            return f"✅ {name}"

        phase = self.pending.get(role)
        if phase == "running":
            return f"🔵 {name}" if compact else tr("🔵 Выполняется", "🔵 Running")
        if phase == "awaiting":
            return f"⏳ {name}" if compact else tr("⏳ Ожидается отчёт", "⏳ Awaiting report")
        if compact:
            if self.passes.get("interruptions", {}).get(role):
                return f"❌ {name}"
            return f"⏳ {name}" if phase else f"⚠️ {name} " + tr("(нет отчёта)", "(no report)")
        count = f"{self.checks['verified']}/{self.checks['total']}"
        if self.checks["failures"]:
            return "⚠️ " + tr(f"Проверено {count}", f"{count} verified")
        return tr("⏳ Не начата", "⏳ Not started") if phase else self.thread_summary()

    def thread_summary(self):
        tr = self.tr
        assigned = mr_passes.assigned_threads(self.passes)
        closed = len(self.passes.get("closed_threads", []))
        unverified = len(mr_passes.unverified_threads(self.passes))
        verified = len(assigned) - unverified
        parts = []
        if not assigned:
            parts.append(tr("Все прежние треды ревьюера закрыты",
                            "All previous reviewer threads closed"))
        else:
            if verified:
                parts.append(tr(f"Проверено {verified}", f"{verified} verified"))
            if closed:
                parts.append(tr(f"Закрыто {closed}", f"{closed} closed"))
        if unverified:
            parts.append(tr(f"Не проверено {unverified}", f"{unverified} unverified"))
        return " · ".join(parts)

    def findings(self):
        tr = self.tr
        parts = []
        if self.published and self.published != self.opened.keys():
            n = len(self.published)
            parts.append(tr(f"Опубликовано за ревизию {n}", f"{n} published this revision"))
        if self.opened:
            n = len(self.opened)
            parts.append(link_threads(tr(f"Открыто {n}", f"{n} open"), self.opened.values()))
        if missing := len(self.published - self.threads.keys()):
            parts.append(tr(f"Недоступно {missing}", f"{missing} unavailable"))
        elif not self.opened:
            parts.append(tr("Все закрыты", "All closed"))
        return " · ".join(parts)

    def next_action(self):
        tr = self.tr
        if self.pending:
            active = [r for r, state in self.pending.items() if state in ("running", "awaiting")]
            if active:
                roles = ", ".join(r.title() for r in active)
                return tr("Ожидается результат", "Awaiting result") + " · " + roles
            retries = [role.title() for role in self.pending if self.pending[role] == "retry"]
            if retries:
                label = (tr("🔄 Автоповтор", "🔄 Automatic retry") if self.automatic
                         else tr("🔄 Требуется повтор", "🔄 Retry needed"))
                return label + " · " + ", ".join(retries)
            roles = ", ".join(role.title() for role in self.pending)
            return tr("Ожидается запуск", "Awaiting start") + " · " + roles

        missing = self.gaps - self.passes["results"].keys()
        if self.checks["exhausted"] or (
            file_limit_reached(self.budget) and any(role_of(r) != "threads" for r in missing)
        ):
            reason = tr("Лимит попыток исчерпан.", "Attempt limit reached.")
        else:
            reason = tr("Автоповтора не будет.", "No automatic retry.")
        roles_with_gaps = {role_of(slot) for slot in self.gaps}
        if roles_with_gaps == {"threads"}:
            action = tr("Проверьте исправления вручную.", "Verify the fixes manually.")
        else:
            gaps = [role.title() for role in self.passes["required"] if role in self.gaps]
            if self.late_threads:
                gaps.append("Threads")
            roles = ", ".join(gaps)
            action = tr(f"Нужна ручная проверка ({roles}).", f"Review manually ({roles}).")
        return f"{reason} {action}"
