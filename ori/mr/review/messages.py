"""Render one review format in the bound project's public language."""

from html import escape

import ori.mr.review.passes as mr_passes
from ori.agents.codex import REVIEW_SIGNATURE, has_review_signature
from ori.mr.model import model_ids
from ori.mr.review.report import Report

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
    if "<!-- ori-mr-report:" in body or "<!-- ori-mr-archived -->" in body:
        return False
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

    def verification_notice(self, exhausted):
        reason = self.phrase(
            "Не удалось завершить автоматическую проверку этого замечания. "
            "Лимит прерываний исчерпан.",
            "Automatic verification of this finding stopped at the interruption limit.",
        ) if exhausted else self.phrase(
            "Недостаточно данных, чтобы подтвердить исправление.",
            "There is insufficient evidence to verify this fix.",
        )
        return self.format_reply(reason + " " + self.phrase(
            "Оставляю обсуждение открытым. Проверку можно повторить вручную.",
            "I’m leaving this discussion open. You can retry verification manually.",
        ))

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

    def review_note(self, version, reviewed_from, *, passes, published, threads,
                    pending=None, automatic=False, budget=None):
        report = Report(self.phrase, passes, published, threads, pending or {}, automatic,
                        budget or {})
        if not report.visible():
            return None
        lines = [f"| {label} | {value} |" for label, value in report.rows(version, reviewed_from)]
        lines.insert(1, "|---|---|")
        return "\n".join([*lines, "", signature(mr_passes.reviewer_models(passes))])

    def superseded(self, body):
        """Preserve the discussion and original revision without an active status."""
        lines = body.splitlines()
        status = self.phrase("⚪ Устарело", "⚪ Superseded")
        title = lines[0].split("|")[1].strip()
        return "\n".join([f"| {title} | {status} |", *lines[1:3], *lines[-2:]])
