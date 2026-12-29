# Review ori-harness pull requests

ORI Harness coordinates development, validation, publication and review
across Git repositories. Developers rely on it to preserve decisions
across agent handoffs and track which revisions were checked and published.

## Engineering considerations

Trace the affected command or skill from the user's request to its
observable result. Check which checkout, branch and revision it uses,
which writes it authorizes and what evidence supports reported success.
For changes to shared workflows, consider both bundled and external adapters.

Distinguish regressions from existing defects in the touched code.
Keep unrelated findings private.
