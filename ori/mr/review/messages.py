"""Render one review format in the bound project's public language."""

from html import escape

import ori.mr.review.passes as mr_passes
from ori.agents.codex import REVIEW_SIGNATURE, has_review_signature
from ori.mr.model import model_ids
from ori.mr.review.plan import THREAD_LIMIT

PRIORITIES = {
    "high": ("Высокий приоритет", "High priority"),
    "medium": ("Средний приоритет", "Medium priority"),
    "low": ("Низкий приоритет", "Low priority"),
}
ATTRIBUTIONS = {
    "introduced": ("Проблема появилась в серии", "Issue introduced by the series"),
    "worsened": ("Серия усугубила существующую проблему", "Existing issue worsened by the series"),
    "preexisting": (
        "Проблема была в затронутом коде до серии", "Pre-existing issue in touched code",
    ),
    "unrelated": ("Проблема не связана с серией", "Issue unrelated to the series"),
}
LIKELIHOODS = {
    "high": ("Высокая вероятность", "High likelihood"),
    "medium": ("Средняя вероятность", "Medium likelihood"),
    "low": ("Низкая вероятность", "Low likelihood"),
    "unknown": ("Вероятность не оценена", "Likelihood not assessed"),
}


def signature(models):
    return REVIEW_SIGNATURE + "".join(f" · `{model}`" for model in model_ids(models))


def signed_finding(body):
    """Recognize a standalone Codex footer, including findings outside the journal."""
    for line in body.splitlines():
        if line.startswith("<!-- ori-mr-finding:") and line.endswith(" -->"):
            return True
        if has_review_signature(line):
            return True
    return False


def validate_body(body, kind):
    if (not isinstance(body, str) or not body.strip() or "<!-- ori-mr-" in body
            or REVIEW_SIGNATURE in body):
        raise ValueError(f"supply nonempty unsigned {kind} text without journal markers")


class Messages:
    def __init__(self, language, *, allowed_attributions=None):
        self.language = language
        self.allowed_attributions = allowed_attributions

    def phrase(self, ru, en):
        return {"ru": ru, "en": en}[self.language]

    def format_reply(self, body, *, model=None):
        validate_body(body, "reply")
        return body.rstrip() + "\n\n" + signature([] if model is None else [model])

    def format_finding(self, finding, *, location=None):
        fields = {"priority", "attribution", "test", "blocker", "likelihood", "body", "models"}
        if not isinstance(finding, dict) or set(finding) - fields:
            raise ValueError("unexpected finding fields")
        priority = finding.get("priority")
        if not isinstance(priority, str) or priority not in PRIORITIES:
            raise ValueError("expected high, medium or low priority")
        for key in ("blocker", "test"):
            if not isinstance(finding.get(key, False), bool):
                raise ValueError(f"{key} must be a boolean")
        labels = []
        if finding.get("blocker"):
            labels.append(self.phrase("Блокер", "Blocker"))
        labels.append(self.phrase(*PRIORITIES[priority]))
        attribution = finding.get("attribution")
        if self.allowed_attributions is not None and attribution not in self.allowed_attributions:
            raise ValueError("expected a public attribution from "
                             + " or ".join(self.allowed_attributions))
        if attribution is not None:
            if not isinstance(attribution, str) or attribution not in ATTRIBUTIONS:
                raise ValueError("unknown attribution")
            labels.append(self.phrase(*ATTRIBUTIONS[attribution]))
        if finding.get("test"):
            labels.append(self.phrase("Ошибка в самом тесте", "Defect in the test itself"))
        likelihood = finding.get("likelihood", "unknown")
        if not isinstance(likelihood, str) or likelihood not in LIKELIHOODS:
            raise ValueError("expected high, medium, low or unknown likelihood")
        labels.append(self.phrase(*LIKELIHOODS[likelihood]))
        body = finding.get("body")
        validate_body(body, "finding")
        paragraphs = ["**" + " · ".join(labels) + "**", body.strip()]
        if location:
            place = f"<code>{escape(location['path'])}</code>"
            if symbol := location.get("symbol"):
                place += f" · <code>{escape(symbol)}</code>"
            paragraphs.append(self.phrase("Место в коде", "Location") + f" — {place}.")
        return "\n\n".join([*paragraphs, signature(finding.get("models", []))])

    def review_note(self, version, reviewed_from, *, passes, published, threads, pending=()):
        """Summarize this revision and the next action using current thread state."""
        mr_passes.require_inventory(passes)
        tr = self.phrase
        title = tr("Основное ревью", "Review")
        revision = f"`{version['head'][:9]}`"
        if reviewed_from:
            title = tr("Повторное ревью", "Follow-up review")
            revision = f"`{reviewed_from[:9]}` → {revision}"
        target = escape(version["target_branch"]).replace("|", "&#124;").replace("`", "&#96;")
        revision += f" · {tr('база', 'base')} <code>{target}</code> (`{version['base'][:9]}`)"

        gaps = mr_passes.incomplete_roles(passes)
        if pending:
            status = tr("🟡 Продолжается", "🟡 In progress")
        elif gaps:
            status = tr("🟠 Завершено частично", "🟠 Partially completed")
        else:
            status = tr("🟢 Завершено", "🟢 Completed")

        opened = {tid: url for tid, url in sorted(threads.items()) if url}
        rows = [(title, status), (tr("Ревизия", "Revision"), revision)]
        rows.extend(self.check_rows(passes, pending, gaps, threads, published))
        # Threads already lists outstanding discussions from the previous revision.
        covered = "threads" in passes["results"] and opened.keys() <= set(passes["thread_ids"])
        if published or (opened and not covered):
            parts = []
            if published:
                new = ru_form(published, "новое", "новых", "новых")
                parts.append(tr(f"{published} {new}", f"{published} new"))
            if opened and not covered:
                n = len(opened)
                parts.append(link_threads(tr(f"Открыто {n}", f"{n} open"), opened.values()))
            rows.append((tr("Замечания", "Findings"), " · ".join(parts)))
        if not pending and gaps:
            rows.append((tr("Итог", "Outcome"), self.partial_outcome(passes, gaps)))
        elif not pending and not published and not opened and "delta" not in passes["required"]:
            rows.append((tr("Итог", "Outcome"), tr("Замечаний нет", "No findings")))

        lines = [f"| {label} | {value} |" for label, value in rows]
        lines.insert(1, "|---|---|")
        return "\n".join([*lines, "", signature(mr_passes.reviewer_models(passes))])

    def partial_outcome(self, passes, gaps):
        tr = self.phrase
        if passes.get("interruptions", {}).get("threads", 0) >= THREAD_LIMIT:
            if "delta" in gaps:
                return tr("Повторы исчерпаны. Проверьте исправления и изменения вручную.",
                          "Retry limit reached. Verify the fixes and changes manually.")
            return tr("Повторы исчерпаны. Проверьте исправления вручную.",
                      "Retry limit reached. Verify the fixes manually.")
        if gaps == {"delta"}:
            return tr("Автоповтора не будет. Проверьте изменения вручную.",
                      "No automatic retry. Review the changes manually.")
        if gaps == {"threads"}:
            return tr("Автоповтора не будет. Проверьте исправления вручную.",
                      "No automatic retry. Verify the fixes manually.")
        checks = ", ".join(role.title() for role in passes["required"] if role in gaps)
        return tr(f"Автоматическое ревью завершено. Нужна ручная проверка ({checks}).",
                  f"Automated review has ended. Review the remaining scope manually ({checks}).")

    def check_rows(self, passes, pending, gaps, threads, published):
        tr = self.phrase
        required, results = passes["required"], passes["results"]
        failures = passes.get("interruptions", {})

        def icon(role):
            if role in pending:
                return "🔄" if role in failures else "⏳"
            if role not in results:
                return "❌"
            return "⚠️" if role in gaps else "✅"

        if "series" in required:
            first = [f"{icon(role)} {role.title()}" for role in required if role != "series"]
            if (gaps & results.keys()) - {"series"}:
                first.append(tr("Есть пропущенные файлы", "Files skipped"))
            if (set(pending) & failures.keys()) - {"series"}:
                first.append(tr("Запланирован автоповтор", "Automatic retry scheduled"))
            yield tr("Первый проход", "First pass"), " · ".join(first)

        for role in required:
            if role not in ("threads", "delta", "series"):
                continue
            if role not in results:
                if role not in pending:
                    detail = tr("Проверка прервана", "Check interrupted")
                elif role in failures:
                    detail = tr("Запланирован автоповтор", "Automatic retry scheduled")
                else:
                    detail = tr("Ожидает отчёта", "Awaiting report")
                if role == "threads" and (count := failures.get(role)):
                    if count >= THREAD_LIMIT:
                        detail = tr("Исправления не подтверждены", "Fixes not verified")
                    detail += f" ({count}/{THREAD_LIMIT})"
            elif role == "threads":
                detail = self.thread_summary(passes, threads)
            elif role in gaps:
                detail = tr("Часть файлов пропущена", "Files skipped")
            elif role == "series":
                detail = tr("Серия проверена", "Series reviewed")
            elif published or pending:
                detail = tr("Изменения проверены", "Changes reviewed")
            else:
                detail = tr("Новых замечаний нет", "No new findings")
            yield role.title(), f"{icon(role)} {detail}"

    def thread_summary(self, passes, threads):
        tr = self.phrase
        assigned = passes["thread_ids"]
        closed = sum(tid in threads and threads[tid] is None for tid in assigned)
        opened = [threads[tid] for tid in assigned if threads.get(tid)]
        if closed == len(assigned):
            return tr("Все прежние треды ревьюера закрыты", "All previous reviewer threads closed")
        parts = []
        if closed:
            parts.append(tr(f"Закрыто {closed}", f"{closed} closed"))
        if opened:
            n = len(opened)
            parts.append(link_threads(tr(f"Осталось {n}", f"{n} remaining"), opened))
        if n := len(mr_passes.unverified_threads(passes)):
            parts.append(tr(f"Не проверено {n}", f"{n} unverified"))
        return " · ".join(parts)


def link_threads(label, urls):
    if len(urls) == 1:
        return f"[{label}]({next(iter(urls))})"
    links = " ".join(f"[{i}]({url})" for i, url in enumerate(urls, 1))
    return f"{label} · {links}"


def ru_form(count, one, few, many):
    if 11 <= count % 100 <= 14:
        return many
    if count % 10 == 1:
        return one
    return few if 2 <= count % 10 <= 4 else many
