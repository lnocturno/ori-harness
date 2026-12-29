"""Local browser views of the ORI workstation."""

import hmac
import json
import secrets

_revision_key = secrets.token_bytes(32)


def revision(value):
    """Compare local snapshots across requests without exposing their private fields."""
    data = json.dumps(value, sort_keys=True).encode()
    return hmac.digest(_revision_key, data, "sha256").hex()
