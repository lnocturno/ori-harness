"""Pair one browser with a short-lived invite and a revocable device cookie."""

import base64
import hashlib
import secrets
import subprocess
import threading
import time
from http.cookies import CookieError, SimpleCookie
from pathlib import Path
from tempfile import NamedTemporaryFile

from ori.storage import paths

COOKIE = "__Host-ori"
LIFETIME = 90 * 24 * 3600
RENEW_AFTER = 3600


def cookie(token, lifetime=LIFETIME):
    return f"{COOKIE}={token}; Path=/; Secure; HttpOnly; SameSite=Strict; Max-Age={lifetime}"


class Pairing:
    """The two HTTP listeners share a lock. Only the device grant survives a restart."""

    def __init__(self, url, fingerprint):
        self.url = url
        self.fingerprint = fingerprint
        self.lock = threading.Lock()
        self.code = ""
        self.expires = self.tries = 0
        self.path = paths.state() / "gui" / hashlib.sha256(url.encode()).hexdigest()

    def invite(self):
        with self.lock:
            self.code = code = f"{secrets.randbelow(100_000_000):08d}"
            self.expires = time.monotonic() + 300
            self.tries = 5
        result = dict(url=self.url, code=code, fingerprint=self.fingerprint)
        try:
            image = subprocess.check_output(
                ["qrencode", "-t", "PNG", "-o", "-", "-s", "7"],
                input=f"{self.url}/#pair={code}".encode(), timeout=3,
            )
        except (OSError, subprocess.SubprocessError):
            return result
        return dict(result, qr=base64.b64encode(image).decode())

    def digest(self, token):
        return hashlib.sha256(f"{self.url}\n{self.fingerprint}\n{token}".encode()).hexdigest()

    def save(self, token, now):
        # Replace the verifier and expiry together. Never persist the cookie or invite.
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with NamedTemporaryFile("w", dir=self.path.parent, delete=False) as temp:
            path = Path(temp.name)
            try:
                temp.write(f"{self.digest(token)} {now + LIFETIME}\n")
                temp.flush()
                path.replace(self.path)
            finally:
                path.unlink(missing_ok=True)
        return cookie(token)

    def redeem(self, value):
        with self.lock:
            if not self.tries or time.monotonic() >= self.expires:
                return None
            self.tries -= 1
            if not secrets.compare_digest(value.encode(), self.code.encode()):
                return None
            self.tries = 0
            self.code = ""
            return self.save(secrets.token_urlsafe(32), int(time.time()))

    def disconnect(self):
        """Revoke both the paired device and any pending desktop invitation."""
        with self.lock:
            self.path.unlink(missing_ok=True)
            self.code = ""
            self.tries = 0

    def authorize(self, header, *, disconnect=False):
        """Return (authorized, optional Set-Cookie) for a phone request."""
        try:
            token = SimpleCookie(header)[COOKIE].value
        except (CookieError, KeyError):
            return False, None
        with self.lock:
            try:
                digest, expiry = self.path.read_bytes().split()
                until = int(expiry)
            except (FileNotFoundError, ValueError):
                return False, None
            now = int(time.time())
            if now >= until or not secrets.compare_digest(digest, self.digest(token).encode()):
                return False, None
            if disconnect:
                # A stale phone must never revoke a replacement paired in the meantime.
                self.path.unlink()
                return True, cookie("", 0)
            # Watching polls every five seconds. Renew both ends at most once an hour.
            if now + LIFETIME - until >= RENEW_AFTER:
                return True, self.save(token, now)
            return True, None
