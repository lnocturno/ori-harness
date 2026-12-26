# Write a title and description

For publication, use the final plan's `base..head`. For text only, use
the requested range or the named branch (default HEAD) and its merge base
with the local target. Clarify an ambiguous base and stop on an empty diff.
Leave the checkout and forge untouched when drafting.

Read the project's `guide` for language, conventions and audience. Honor
user-supplied wording. Read the commit messages for motivation and the
combined diff for behavior. Check surrounding code where needed.

For a refresh, read the current title and description. Keep relevant
context and reuse the title verbatim if it still fits the whole series.
Leave GitLab's draft marker out of the title. The CLI handles it.

Write one title and one description. Explain the problem, its impact and
how the change addresses it. Aim for two or three focused paragraphs.
Group related changes by effect and give complex trade-offs enough space.
Omit greetings, review requests, per-commit summaries, template headings
and lists of checks. Keep validation results in the chat report.

For text only, return the title and description in separate copyable
blocks with the labels outside.
