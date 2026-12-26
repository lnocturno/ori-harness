"""Render one review format in the bound project's public language."""

from html import escape

import ori.mr.review.passes as mr_passes
from ori.agents.codex import REVIEW_SIGNATURE, has_review_signature
from ori.mr.model import model_ids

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

    def gaps(self, report):
        unknown = self.phrase("нет подтверждения проверки", "review unconfirmed")
        return "\n".join(
            f"- <code>{escape(path)}</code> — {escape(reason or unknown)}"
            for path, reason in report["unreviewed"].items()
        ) + "\n\n"

    def coverage(self, passes, reviewed_from, head):
        files = mr_passes.coverage_for(passes)
        text = ""
        if reviewed_from:
            start = reviewed_from[:12]
            text = self.phrase(
                f"Проверены изменения от `{start}` до `{head}`. ",
                f"Reviewed changes from `{start}` to `{head}`. ",
            )
        if files and files["unreviewed"]:
            count, total = files["reviewed"], files["total"]
            text += self.phrase(
                f"Проверено файлов: {count} из {total}. Без подтверждённой проверки:\n\n",
                f"Reviewed {count} of {total} files. Files without confirmed coverage\n\n",
            ) + self.gaps(files)
        elif not reviewed_from:
            text = self.phrase("Проверена вся серия. ", "Reviewed the entire series. ")
        if "series" not in passes["required"]:
            return text
        for label, which, en, report in (
            ("Первый", "первого", "first", mr_passes.first_round_coverage(passes)),
            ("Второй", "второго", "second", mr_passes.coverage_for(passes, role="series")),
        ):
            count, total = report["reviewed"], report["total"]
            text += self.phrase(
                f"{label} проход: {count} из {total} файлов. ",
                f"The {en} pass covered {count} of {total} files. ",
            )
            if report["unreviewed"] and report["unreviewed"] != files["unreviewed"]:
                text += self.phrase(
                    f"Пропуски {which} прохода:\n\n", f"Files skipped in the {en} pass\n\n"
                ) + self.gaps(report)
        covered = mr_passes.first_round_covered_skips(passes)
        if covered:
            text += self.phrase(
                "Явные пропуски независимых проверок первого прохода:\n\n",
                "Files skipped by individual first-pass reviewers\n\n",
            )
            text += "\n".join(
                f"- {escape(row['role'])}: <code>{escape(row['path'])}</code> — "
                f"{escape(row['reason'])}" for row in covered
            ) + "\n\n"
        return text

    def completion_note(self, version, reviewed_from=None, *, passes):
        head, base = version["head"][:12], version["base"][:12]
        target = escape(version["target_branch"])
        intro = self.phrase(
            f"Агентское ревью завершено для коммита `{head}` "
            f"(база `{base}`, целевая ветка <code>{target}</code>). ",
            f"Agent review completed for commit `{head}` "
            f"(base `{base}`, target branch <code>{target}</code>). ",
        )
        status = self.phrase(
            "На момент проверки открытых агентских замечаний нет.",
            "No agent findings remain open as of this review.",
        )
        mr_passes.require_inventory(passes)
        models = mr_passes.reviewer_models(passes)
        body = intro + self.coverage(passes, reviewed_from, head) + status
        return body + "\n\n" + signature(models)
