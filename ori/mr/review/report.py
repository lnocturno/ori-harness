"""Public review facts, independent of forge markup and private reviewer details."""

from html import escape

from ori.mr.review import passes as mr_passes
from ori.mr.review.plan import attempt_limit, batch, exhausted, outcome, role_of


def link_threads(label, urls):
    if len(urls) == 1:
        return f"[{label}]({next(iter(urls))})"
    links = " ".join(f"[{i}]({url})" for i, url in enumerate(urls, 1))
    return f"{label} · {links}"


class Report:
    def __init__(self, tr, passes, published, threads, pending, automatic):
        mr_passes.require_inventory(passes)
        self.tr = tr
        self.passes = passes
        self.gaps = mr_passes.incomplete_roles(passes)
        self.published = published
        self.threads = threads
        self.opened = {tid: url for tid, url in sorted(threads.items()) if url}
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
        first = [self.check(role) for role in required
                 if role_of(role) in ("code", "tests", "kernel")]
        if first:
            yield tr("Первый проход", "First pass"), " · ".join(first)
        for role in required:
            if role_of(role) in ("threads", "series"):
                yield role.title(), self.check(role)
        if not required:
            if reviewed_from:
                summary = tr("Изменений с предыдущей ревизии нет",
                             "No changes since the last revision")
            else:
                summary = tr("Изменений для проверки нет", "No changes to review")
            yield tr("Итог", "Outcome"), summary
        if self.published or self.opened:
            yield tr("Замечания", "Findings"), self.findings()
        elif required and not self.gaps and not self.passes.get("series_base"):
            yield tr("Итог", "Outcome"), tr("Замечаний нет", "No findings")
        if self.pending or self.gaps:
            yield tr("Далее", "Next"), self.next_action()

    def check(self, role):
        tr = self.tr
        compact = role_of(role) in ("code", "tests", "kernel")
        name = role.title()
        if role in self.passes["results"]:
            if role_of(role) == "threads":
                icon = "⚠️" if role in self.gaps else "✅"
                return f"{icon} {self.thread_summary()}"
            if role in self.gaps:
                if compact:
                    return f"⚠️ {name} " + tr("(пропущены файлы)", "(files skipped)")
                return tr("⚠️ Часть файлов пропущена", "⚠️ Files skipped")
            if compact:
                return f"✅ {name}"
            if not self.passes.get("series_base"):
                return tr("✅ Серия проверена", "✅ Series reviewed")
            if self.published or self.pending:
                return tr("✅ Изменения проверены", "✅ Changes reviewed")
            return tr("✅ Новых замечаний нет", "✅ No new findings")

        phase = self.pending.get(role)
        if phase == "running":
            return f"🔵 {name}" if compact else tr("🔵 Выполняется", "🔵 Running")
        if phase == "awaiting":
            return f"⏳ {name}" if compact else tr("⏳ Ожидается отчёт", "⏳ Awaiting report")
        count = self.passes.get("interruptions", {}).get(role, 0)
        if not count:
            if phase:
                return f"⏳ {name}" if compact else tr("⏳ Не начата", "⏳ Not started")
            return tr("⚠️ Нет отчёта", "⚠️ No report")
        limit = attempt_limit(role, self.passes)
        if compact:
            message = f"❌ {name}"
        elif role_of(role) == "threads" and not phase and count >= limit:
            message = tr("❌ Исправления не подтверждены", "❌ Fixes not verified")
        else:
            message = tr("❌ Проверка прервана", "❌ Check interrupted")
        if role_of(role) == "threads" and (count > limit or (phase and count == limit)):
            return message + tr(f" · попыток {count}", f" · attempts {count}")
        if phase or count >= limit:
            return f"{message} ({count}/{limit})"
        if compact and self.pending:
            return message + tr(" (без повтора)", " (no retry)")
        return message

    def thread_summary(self):
        tr = self.tr
        assigned = self.passes["thread_ids"]
        closed = sum(tid in self.threads and self.threads[tid] is None for tid in assigned)
        unverified = len(mr_passes.unverified_threads(self.passes))
        verified = len(assigned) - unverified
        parts = []
        if closed == len(assigned):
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
            current = batch(self.pending)
            # A sibling's result may waive a stopped check before the next dispatch.
            active = [r for r in current if self.pending[r] in ("running", "awaiting")]
            if active:
                roles = ", ".join(r.title() for r in active)
                return tr("Ожидается результат", "Awaiting result") + " · " + roles
            retries = [role.title() for role in current if self.pending[role] == "retry"]
            if retries:
                label = (tr("🔄 Автоповтор", "🔄 Automatic retry") if self.automatic
                         else tr("🔄 Требуется повтор", "🔄 Retry needed"))
                return label + " · " + ", ".join(retries)
            roles = ", ".join(role.title() for role in current)
            return tr("Ожидается запуск", "Awaiting start") + " · " + roles

        if any(exhausted(self.passes, r) for r in self.gaps):
            reason = tr("Лимит попыток исчерпан.", "Attempt limit reached.")
        else:
            reason = tr("Автоповтора не будет.", "No automatic retry.")
        roles_with_gaps = {role_of(slot) for slot in self.gaps}
        if roles_with_gaps == {"series"}:
            action = tr("Проверьте серию вручную.", "Review the series manually.")
        elif roles_with_gaps == {"threads"}:
            action = tr("Проверьте исправления вручную.", "Verify the fixes manually.")
        elif roles_with_gaps == {"threads", "series"}:
            action = tr("Проверьте исправления и изменения вручную.",
                        "Verify the fixes and changes manually.")
        else:
            roles = ", ".join(role.title() for role in self.passes["required"] if role in self.gaps)
            action = tr(f"Нужна ручная проверка ({roles}).", f"Review manually ({roles}).")
        return f"{reason} {action}"
