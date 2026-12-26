"""Identify the calling chat independently of the executor assigned to a task."""

from collections import defaultdict
from typing import NamedTuple

from ori.agents.codex import threads as codex

PROVIDERS = {"codex": codex}


class ChatRef(NamedTuple):
    provider: str
    thread_id: str

    @property
    def url(self):
        adapter = PROVIDERS.get(self.provider)
        return adapter.url(self.thread_id) if adapter else None


def current():
    for provider, adapter in PROVIDERS.items():
        if thread_id := adapter.current_thread():
            return ChatRef(provider, thread_id)
    return None


def names(refs):
    """Batch visible threads by owner, even when a different agent runs status."""
    grouped = defaultdict(set)
    for ref in refs:
        if ref.url:
            grouped[ref.provider].add(ref.thread_id)
    result = {}
    for provider, ids in grouped.items():
        for thread_id, name in PROVIDERS[provider].names(ids).items():
            result[ChatRef(provider, thread_id)] = name
    return result
