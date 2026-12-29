# Review SCST pull requests

SCST is an open-source Linux SCSI target framework. Its kernel core,
device handlers, transport drivers and userspace components cooperate
to provide storage services over multiple transports. Contributors and
maintainers review pull requests for effects on protocol behavior,
interoperability, data integrity and reliability.

Never operate a live storage target during a review.

## Engineering considerations

Read the pinned tree's `AGENTS.md`, `CONTRIBUTING.md` and relevant subsystem
guides. Follow relevant interactions between SCST core, handlers, transports
and user-space tools. Distinguish confirmed behavior from questions
that require hardware, session traffic or a live stack.

For the `kernel` pass, check ownership on error and teardown paths, lock
context, command completion and supported kernel APIs where applicable.
