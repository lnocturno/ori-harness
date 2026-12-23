# Developing a project with agents

A project's harness is the guidance, tools and feedback that help people
and agents change it safely. Start with a real development task. A contributor
should be able to pick it up without the original chat.

- Keep important decisions, contracts and their rationale in the repository.
  Give each rule one source. Use the README to map shared documentation and
  AGENTS.md for agent instructions and pointers where they help.
- Automate repeatable steps with testable outcomes. Leave trade-offs and
  implementation choices to the contributor.
- Protect meaningful behavior with tests and checks. Make failures explain
  what went wrong and what to inspect next. Make gaps in validation visible.
- When a mistake recurs, look for the earliest place a clearer explanation,
  better default or focused check could prevent it.
- Weigh the mistakes prevented against maintenance, waiting and context cost.
  Simplifying or removing a step can be the best improvement.

Judge the effect on the task. A missing file, tool or coverage target alone
does not establish a problem.
