"""Fixed harness resources required by installation and instruction validation."""

HARNESS_ENTRY_POINTS = {
    "ori-audit": False,
    "ori-audit-fix": False,
    "ori-audit-triage": True,
    "ori-delegate": True,
    "ori-publish": False,
    "ori-mr-review": False,
    "ori-dev": True,
    "ori-series": True,
    "ori-series-finish": False,
    "ori-series-osak": False,
}

HARNESS_ROLES = ("ori_personal_reviewer",)
