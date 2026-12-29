"""Schedule independent MR reviews and author updates."""


def supports_autofix(project):
    """Author assignments need review inventory and a publishable development workflow."""
    return {"review", "dev", "series", "check", "publish"}.issubset(project.capabilities)
