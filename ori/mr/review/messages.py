"""Render one review format in the bound project's public language."""

from collections import Counter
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

    def review_note(self, version, reviewed_from, *, passes, published, outstanding, pending=()):
        """Keep one table per revision. Detailed coverage stays in the journal."""
        mr_passes.require_inventory(passes)
        tr = self.phrase
        title = tr("Основное ревью", "Review")
        revision = f"`{version['head'][:9]}`"
        if reviewed_from:
            title = tr("Повторное ревью", "Follow-up review")
            revision = f"`{reviewed_from[:9]}` → {revision}"
        target = escape(version["target_branch"]).replace("|", "&#124;").replace("`", "&#96;")
        revision += f" · {tr('база', 'base')} <code>{target}</code> (`{version['base'][:9]}`)"

        missing = [role.title() for role in passes["required"] if role not in passes["results"]]
        if pending:
            status = tr("🟡 Продолжается", "🟡 In progress")
        elif missing:
            status = tr("🟠 Завершено без ", "🟠 Completed without ") + ", ".join(missing)
        else:
            status = tr("🟢 Завершено", "🟢 Completed")

        new = ru_form(published, "новое", "новых", "новых")
        opened = ru_form(outstanding, "открыто", "открытых", "открытых")
        findings = tr(f"{published} {new} · {outstanding} {opened}",
                      f"{published} new · {outstanding} open")
        rows = [
            (title, status),
            (tr("Ревизия", "Revision"), revision),
            *self.check_rows(passes, pending),
            (tr("Замечания", "Findings"), findings),
        ]
        lines = [f"| {label} | {value} |" for label, value in rows]
        lines.insert(1, "|---|---|")
        return "\n".join([*lines, "", signature(mr_passes.reviewer_models(passes))])

    def check_rows(self, passes, pending):
        tr = self.phrase
        required, results = passes["required"], passes["results"]
        failures = passes.get("interruptions", {})

        def outcome(role):
            if role in results:
                return "✅", ""
            if role not in pending:
                return "❌", tr("Прервана", "Interrupted")
            if role in failures:
                return "🔄", tr("Ожидает повтора", "Retry pending")
            return "⏳", tr("Ожидает отчёта", "Awaiting report")

        if "series" in required:
            first = [f"{outcome(role)[0]} {role.title()}" for role in required if role != "series"]
            first.append(self.file_count(mr_passes.first_round_coverage(passes)))
            yield tr("Первый проход", "First pass"), " · ".join(first)

        for role in required:
            if role not in ("threads", "delta", "series"):
                continue
            icon, status = outcome(role)
            if role == "threads":
                if role not in results and (count := failures.get(role)):
                    if count >= THREAD_LIMIT:
                        status = tr("Лимит попыток исчерпан", "Attempt limit reached")
                    status += f" ({count}/{THREAD_LIMIT})"
                detail = self.thread_summary(passes)
            elif role in results:
                detail = self.file_count(mr_passes.coverage_for(passes, role), completed=True)
            elif role == "delta":
                detail = self.file_count(mr_passes.coverage_for(passes))
            else:
                detail = ""
            text = " · ".join(part for part in (status, detail) if part)
            yield role.title(), f"{icon} {text}"

    def file_count(self, report, *, completed=False):
        reviewed, total = report["reviewed"], report["total"]
        if not total:
            return self.phrase("Нет изменений", "No changes")
        en = "file" if total == 1 else "files"
        if completed:
            files = ru_form(total, "файла", "файлов", "файлов")
            return self.phrase(f"Проверено {reviewed} из {total} {files}",
                               f"Reviewed {reviewed} of {total} {en}")
        files = "файл" if total == 1 else "файлов"
        return self.phrase(f"{reviewed}/{total} {files}", f"{reviewed}/{total} {en}")

    def thread_summary(self, passes):
        receipt = passes["results"].get("threads", {}).get("thread_verdicts", {})
        verdicts = {tid: row["status"] for tid, row in receipt.items()}
        verdicts.update(passes.get("rechecked", {}))
        counts = Counter(verdicts.get(tid, "unverified") for tid in passes["thread_ids"])
        parts = []
        if n := counts["fixed"]:
            fixes = ru_form(n, "исправление", "исправления", "исправлений")
            parts.append(self.phrase(f"Подтверждено {n} {fixes}", f"{n} fixed"))
        if n := counts["partial"] + counts["unchanged"]:
            text = ru_form(n, "замечание актуально", "замечания актуальны", "замечаний актуальны")
            parts.append(self.phrase(f"{n} {text}", f"{n} still valid"))
        if n := counts["withdrawn"]:
            parts.append(self.phrase(f"Отозвано {n}", f"{n} withdrawn"))
        if n := counts["unverified"]:
            text = ru_form(n, "тред не проверен", "треда не проверены", "тредов не проверено")
            parts.append(self.phrase(f"{n} {text}", f"{n} unverified"))
        return " · ".join(parts)


def ru_form(count, one, few, many):
    if 11 <= count % 100 <= 14:
        return many
    if count % 10 == 1:
        return one
    return few if 2 <= count % 10 <= 4 else many
