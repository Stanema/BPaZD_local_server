"""Local HTTP and HTTPS lab with synthetic Patient and Observation resources."""

import argparse
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import ssl
import sys
from threading import Lock, Thread
from urllib.parse import urlsplit
from uuid import uuid4


HOST = "127.0.0.1"
PROJECT_ROOT = Path(__file__).resolve().parent


class ResourceStore:
    def __init__(self):
        self.lock = Lock()
        self.resources = {}
        for kind in ("Patient", "Observation"):
            path = PROJECT_ROOT / "examples" / f"{kind.lower()}s.json"
            self.resources[kind] = {item["id"]: item for item in json.loads(path.read_text(encoding="utf-8"))}

    def insert(self, kind, body):
        with self.lock:
            if kind == "Observation":
                subject = body.get("subject")
                reference = subject.get("reference") if isinstance(subject, dict) else None
                if (not isinstance(reference, str) or not reference.startswith("Patient/")
                        or reference[len("Patient/"):] not in self.resources["Patient"]):
                    return False
            body["id"] = str(uuid4())
            self.resources[kind][body["id"]] = body
            return True


class LabServer(ThreadingHTTPServer):
    daemon_threads = False  # Finish active requests before closing.
    allow_reuse_address = sys.platform != "win32"

    def __init__(self, address, store=None, tls_context=None):
        self.store = ResourceStore() if store is None else store
        super().__init__(address, LabHandler)
        if tls_context is not None:
            try:
                # Defer the handshake to the request thread, where it has a timeout.
                self.socket = tls_context.wrap_socket(
                    self.socket, server_side=True, do_handshake_on_connect=False
                )
            except BaseException:
                self.server_close()
                raise


class LabHandler(BaseHTTPRequestHandler):
    timeout = 10
    server_version = "BPaZDLocal/1.0"

    def handle(self):
        try:
            super().handle()
        except (ssl.SSLError, ConnectionError):
            self.log_error("Connection closed")

    def log_request(self, code="-", size="-"):
        if isinstance(self.connection, ssl.SSLSocket):
            cipher = self.connection.cipher()
            transport = f"HTTPS tls={self.connection.version()} cipher={cipher[0] if cipher else '-'}"
        else:
            transport = "HTTP"
        self.log_message("%s method=%r status=%s", transport, self.command, code)

    def log_error(self, format, *args):
        # Parser errors can contain the raw request line.
        transport = "HTTPS" if isinstance(self.connection, ssl.SSLSocket) else "HTTP"
        self.log_message("%s connection or request error", transport)

    def respond(self, status, body, location=None):
        payload = (json.dumps(body, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/fhir+json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        if location:
            self.send_header("Location", location)
        self.end_headers()
        self.wfile.write(payload)

    def error(self, status, message):
        self.respond(status, {"resourceType": "OperationOutcome", "issue": [
            {"severity": "error", "code": "processing", "diagnostics": message}
        ]})

    def route(self):
        parts = urlsplit(self.path).path.strip("/").split("/")
        if len(parts) in (2, 3) and parts[0] == "fhir" and parts[1] in ("Patient", "Observation"):
            return parts[1], parts[2] if len(parts) == 3 else None
        return None, None

    def do_GET(self):
        if urlsplit(self.path).path == "/":
            self.respond(200, {"message": "Local synthetic-data HTTP lab",
                               "endpoints": ["/fhir/Patient", "/fhir/Observation"]})
            return
        kind, resource_id = self.route()
        if kind is None:
            self.error(404, "Unknown endpoint")
            return
        store = self.server.store
        if resource_id is not None:
            with store.lock:
                resource = store.resources[kind].get(resource_id)
            if resource is None:
                self.error(404, "Resource not found")
            else:
                self.respond(200, resource)
        else:
            with store.lock:
                resources = list(store.resources[kind].values())
            self.respond(200, {"resourceType": "Bundle", "type": "collection",
                               "total": len(resources),
                               "entry": [{"resource": item} for item in resources]})

    def do_POST(self):
        kind, resource_id = self.route()
        if kind is None:
            self.error(404, "Unknown endpoint")
            return
        if resource_id is not None:
            self.send_response(405)
            self.send_header("Allow", "GET")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.headers.get("Transfer-Encoding"):
            self.error(400, "Chunked requests are unsupported; send Content-Length")
            return
        if self.headers.get_content_type() not in ("application/json", "application/fhir+json"):
            self.error(415, "Use application/json or application/fhir+json")
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self.error(400, "Invalid Content-Length")
            return
        if not 0 < length <= 1024 * 1024:
            self.error(413 if length > 1024 * 1024 else 400, "Body must be between 1 byte and 1 MiB")
            return
        try:
            raw = self.rfile.read(length)
            if len(raw) != length:
                self.error(400, "Incomplete request body")
                return
            body = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeError):
            self.error(400, "Body must be valid UTF-8 JSON")
            return
        if not isinstance(body, dict) or body.get("resourceType") != kind or "id" in body:
            self.error(400, "Supply matching resourceType and omit id")
            return
        if kind == "Patient":
            names = body.get("name")
            if not isinstance(names, list) or not names or any(
                not isinstance(name, dict) or not isinstance(name.get("family"), str)
                or not name["family"].strip() for name in names
            ):
                self.error(400, "Patient requires name entries with non-empty family strings")
                return
        if not self.server.store.insert(kind, body):
            self.error(422, "Observation must reference an existing Patient")
            return
        self.respond(201, body, "/fhir/" + kind + "/" + body["id"])


def load_tls_context(cert, key):
    for label, path in (("Certificate", cert), ("Private key", key)):
        if not path.is_file():
            raise FileNotFoundError(f"{label} file not found: {path}")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    # Supplying a callback prevents OpenSSL from prompting for a passphrase.
    context.load_cert_chain(cert, key, password=lambda: "")
    return context


def start_listener(stack, store, port, tls_context=None):
    scheme = "https" if tls_context is not None else "http"
    try:
        server = stack.enter_context(LabServer((HOST, port), store, tls_context))
    except OSError as error:
        print(f"{scheme.upper()} unavailable on {HOST}:{port} ({error})", file=sys.stderr, flush=True)
        return None
    print(f"{scheme.upper()} listening on {scheme}://{HOST}:{server.server_port}", flush=True)
    return server


def port_number(value):
    port = int(value)
    if not 0 <= port <= 65535:
        raise argparse.ArgumentTypeError("port must be between 0 and 65535")
    return port


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", "--http-port", type=port_number, default=8080, help="HTTP port (default: 8080)")
    parser.add_argument("--https-port", type=port_number, default=8443, help="HTTPS port (default: 8443)")
    parser.add_argument("--cert", type=Path, default=Path("certs/server.crt"), help="PEM server certificate")
    parser.add_argument("--key", type=Path, default=Path("certs/server.key"), help="PEM private key")
    parser.add_argument("--no-https", action="store_true", help="Disable HTTPS")
    parser.add_argument("--no-http", action="store_true", help="Disable HTTP")
    args = parser.parse_args()
    if args.no_http and args.no_https:
        parser.error("enable at least one of HTTP or HTTPS")

    store = ResourceStore()
    try:
        with ExitStack() as stack:
            http = https = None
            if args.no_http:
                print("HTTP disabled", flush=True)
            else:
                http = start_listener(stack, store, args.port)

            if args.no_https:
                print("HTTPS disabled", flush=True)
            else:
                cert, key = PROJECT_ROOT / args.cert, PROJECT_ROOT / args.key
                print(f"HTTPS configuration on {HOST}:{args.https_port} with certificate {cert} "
                      "and minimum TLS 1.2", flush=True)
                try:
                    context = load_tls_context(cert, key)
                except (OSError, ValueError, AttributeError, NotImplementedError) as error:
                    print(f"HTTPS unavailable. Check the TLS library, PEM certificate and matching "
                          f"unencrypted key {key} ({error})", file=sys.stderr, flush=True)
                else:
                    https = start_listener(stack, store, args.https_port, context)

            if http is None and https is None:
                print("No server could be started", file=sys.stderr, flush=True)
                return 1
            if http is not None and https is not None:
                worker = Thread(target=https.serve_forever, kwargs={"poll_interval": 0.1})
                worker.start()
                stack.callback(worker.join)
                stack.callback(https.shutdown)
            print("Press Ctrl+C to stop", flush=True)
            (http or https).serve_forever(poll_interval=0.1)
    except KeyboardInterrupt:
        print("\nServer stopped.", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
