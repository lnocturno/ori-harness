"""Serve the ORI workspace locally and optionally pair one phone over HTTPS."""

import json
import sys
import threading
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from ori.gui import lan, revision, workspace
from ori.mr import inventory, status
from ori.mr.dispatcher.jobs import REASONS
from ori.mr.review.plan import FILE_INTERRUPTION_LIMIT
from ori.mr.review.tasks import ROLES

ASSETS = {
    "/": ("index.html", "text/html"),
    "/app.css": ("app.css", "text/css"),
    "/mobile.css": ("mobile.css", "text/css"),
    "/workspace.css": ("workspace.css", "text/css"),
    "/workspace.js": ("workspace.js", "text/javascript"),
    "/catalog.js": ("catalog.js", "text/javascript"),
    "/gestures.js": ("gestures.js", "text/javascript"),
    "/app.js": ("app.js", "text/javascript"),
    "/access.js": ("access.js", "text/javascript"),
    "/views.js": ("views.js", "text/javascript"),
    "/icons.js": ("icons.js", "text/javascript"),
    "/ori.svg": ("ori.svg", "image/svg+xml"),
}
VIEWS = {
    "/changes": status.View(reviews=False, history=True),
    "/reviews": status.View(reviews=True, history=True),
}


def phone_status(result):
    """Keep local paths, free-form diagnostics and chat links on the workstation."""
    for project in result["projects"]:
        if error := project.get("inventory_error"):
            # The browser compares this value during journal contention.
            project["inventory_error"] = revision(error)
        if project.get("errors"):
            project["errors"] = ["Inventory unavailable · try Refresh" if error
                                 else "Some request details are unavailable"]
        for row in project["merge_requests"]:
            row.pop("chat_url", None)
            review = row.get("review", {})
            if review.get("reason") == "error":
                review["last_error"] = "Request details unavailable"
            for job in (row.get("autofix", {}), *row.get("history", ())):
                job.pop("chat_url", None)
                job.pop("detail", None)
                for field in ("reason", "last_error"):
                    if job.get(field) and job[field] not in REASONS:
                        job[field] = "See desktop for details"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        # Polls are routine and URLs do not belong in the terminal.
        pass

    def send(self, body, content_type, code=200, cookie=None):
        self.send_response(code)
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.send_header("Content-Type", content_type + "; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Security-Policy", "default-src 'self'; frame-ancestors 'none'; "
                         "object-src 'none'; base-uri 'none'; form-action 'none'; "
                         "img-src 'self' data:")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def json(self, result, code=200, cookie=None):
        self.send(json.dumps(result).encode(), "application/json", code, cookie)

    def serve(self, *, post):
        phone = isinstance(self.server, lan.PhoneServer)
        scheme = "https" if phone else "http"
        address, port = self.server.server_address
        host = address if port == (443 if phone else 80) else f"{address}:{port}"
        origin = self.headers.get("Origin")
        if self.headers.get("Host") != host or origin not in (None, f"{scheme}://{host}"):
            return self.send_error(403)
        if not post and self.path in ASSETS:
            name, mime = ASSETS[self.path]
            return self.send(Path(__file__).with_name(name).read_bytes(), mime)

        pairing = getattr(self.server, "pairing", None)
        device = pairing and post and self.path in ("/pair", "/disconnect")
        section = self.path in (workspace.PROBES if post else workspace.VIEWS)
        if self.path not in VIEWS and not device and not section:
            return self.send_error(404)
        # Cross-origin scripts cannot add this header without a CORS preflight.
        if self.headers.get("X-ORI-View") != "1":
            return self.send_error(403)
        disconnect = self.path == "/disconnect"
        cookie = None
        try:
            if self.path == "/pair":
                if not phone:
                    return self.json(pairing.invite())
                cookie = pairing.redeem(self.headers.get("X-ORI-Code", ""))
                if not cookie:
                    return self.json({"error": "Invalid or expired code"}, 401)
                return self.json({"paired": True}, cookie=cookie)
            if phone:
                allowed, cookie = pairing.authorize(self.headers.get("Cookie", ""),
                                                     disconnect=disconnect)
                if not allowed:
                    return self.json({"error": "Pair this phone first"}, 401)
            elif disconnect:
                pairing.disconnect()
        except OSError:
            return self.json({"error": "Cannot access phone pairing on the workstation"}, 503)
        if disconnect:
            return self.json({"paired": False}, cookie=cookie)
        access = "phone" if phone else "desktop" if pairing else "local"
        if section:
            try:
                result = workspace.read(self.path, phone)
            except inventory.ERRORS as exc:
                message = "Workstation data unavailable" if phone else str(exc)
                return self.json({"error": message, "access": access}, 503, cookie=cookie)
            return self.json(dict(result, access=access), cookie=cookie)
        try:
            result = status.query(VIEWS[self.path], watch=True, refresh=post,
                                  allow_inventory_only=True)
        except inventory.ERRORS as exc:
            message = "Request status unavailable" if phone else str(exc)
            return self.json({"error": message, "access": access}, 503, cookie=cookie)
        if phone:
            phone_status(result)
        result["access"] = access
        result["roles"] = list(ROLES)
        result["file_interruption_limit"] = FILE_INTERRUPTION_LIMIT
        self.json(result, cookie=cookie)

    def do_GET(self):
        self.serve(post=False)

    def do_POST(self):
        self.serve(post=True)


def add_commands(group):
    group.add_argument("--port", type=int, default=8765,
                       help="local port (default 8765, 0 for any)")
    group.add_argument("--lan", type=lan.interface, metavar="IP/PREFIX",
                       help="also accept a paired browser on this private IPv4 subnet")
    group.add_argument("--cert", type=Path, help="PEM certificate for the LAN address")
    group.add_argument("--key", type=Path, help="private key for the LAN certificate")
    group.set_defaults(entrypoint=run)


def run(args):
    options = (args.lan, args.cert, args.key)
    if any(options) and not all(options):
        print("Specify --lan, --cert and --key together", file=sys.stderr)
        return 1
    try:
        with ExitStack() as stack:
            local = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", args.port), Handler))
            if args.lan:
                phone = stack.enter_context(lan.PhoneServer(
                    args.lan, local.server_port, args.cert, args.key, Handler
                ))
                local.pairing = phone.pairing
                thread = threading.Thread(target=phone.serve_forever, daemon=True)
                thread.start()
                stack.callback(phone.shutdown)
                print(f"Phone   {phone.pairing.url}   Select Pair phone on the workstation")
            print(f"ORI   http://127.0.0.1:{local.server_port}   Ctrl+C to stop", flush=True)
            local.serve_forever()
    except (OSError, OverflowError, ValueError) as exc:
        print(f"Cannot serve ORI on port {args.port}: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 0
