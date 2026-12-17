"""Exercise the local CLI over HTTP and HTTPS without third-party packages."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.client import HTTPConnection, HTTPSConnection
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import ssl
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep
import unittest
import warnings


ROOT = Path(__file__).resolve().parents[1]
HOST = "127.0.0.1"
PATIENT = {"resourceType": "Patient", "name": [{"family": "Integration-Synthetic"}]}
OPENSSL = shutil.which("openssl")


@contextmanager
def run_server(*args, entrypoint=ROOT / "main.py"):
    with TemporaryDirectory() as directory:
        log_path = Path(directory) / "server.log"
        command = [sys.executable]
        if sys.platform == "win32":
            # Deliver Python's Ctrl+C interrupt even in runners without a console.
            command += ["-c", "import _thread, runpy, sys, threading; sys.argv = sys.argv[1:]; "
                        "threading.Thread(target=lambda: (sys.stdin.readline(), _thread.interrupt_main()), "
                        "daemon=True).start(); runpy.run_path(sys.argv[0], run_name='__main__')"]
        command += [str(entrypoint), "--port", "0", "--https-port", "0", *args]
        with log_path.open("w", encoding="utf-8") as output:
            with subprocess.Popen(command, cwd=directory, stdin=subprocess.PIPE, stdout=output,
                                  stderr=subprocess.STDOUT, env=dict(os.environ, PYTHONIOENCODING="utf-8")) as process:
                try:
                    deadline = monotonic() + 10
                    while True:
                        startup = log_path.read_text(encoding="utf-8")
                        if "Press Ctrl+C to stop" in startup:
                            break
                        if process.poll() is not None or monotonic() >= deadline:
                            raise AssertionError(f"Server did not start:\n{startup}")
                        sleep(0.02)
                    ports = {scheme: int(port) for scheme, port in re.findall(
                        r"(https?)://127\.0\.0\.1:(\d+)", startup
                    )}
                    yield ports, log_path
                finally:
                    if process.poll() is None:
                        if sys.platform == "win32":
                            process.stdin.write(b"\n")
                            process.stdin.flush()
                        else:
                            process.send_signal(signal.SIGINT)
                        try:
                            process.wait(timeout=15)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            raise
                    messages = log_path.read_text(encoding="utf-8")
                    if process.returncode != 0 or "Server stopped." not in messages:
                        raise AssertionError(f"Server did not shut down cleanly:\n{messages}")


def exchange(port, method, path, body=None, *, tls=None):
    if tls is None:
        connection = HTTPConnection(HOST, port, timeout=5)
    else:
        connection = HTTPSConnection(HOST, port, timeout=5, context=tls)
    try:
        headers = {} if body is None else {"Content-Type": "application/fhir+json"}
        connection.request(method, path, None if body is None else json.dumps(body), headers)
        response = connection.getresponse()
        payload = response.read()
        return response.status, response.headers, json.loads(payload) if payload else None
    finally:
        connection.close()


class HTTPTests(unittest.TestCase):
    def test_http_and_reset_on_restart(self):
        with run_server("--no-https") as (ports, _):
            self.assertEqual(set(ports), {"http"})
            port = ports["http"]
            status, headers, bundle = exchange(port, "GET", "/fhir/Patient")
            self.assertEqual(status, 200)
            self.assertEqual(headers.get_content_type(), "application/fhir+json")
            self.assertEqual(bundle["total"], 3)
            self.assertEqual(exchange(port, "GET", "/fhir/Observation")[2]["total"], 2)
            status, headers, created = exchange(port, "POST", "/fhir/Patient", PATIENT)
            self.assertEqual(status, 201)
            location = headers["Location"]
            self.assertEqual(exchange(port, "GET", location)[2], created)
            status, headers, _ = exchange(port, "POST", location, PATIENT)
            self.assertEqual((status, headers["Allow"]), (405, "GET"))

        with run_server("--no-https") as (ports, _):
            self.assertEqual(exchange(ports["http"], "GET", "/fhir/Patient")[2]["total"], 3)
            status, _, error = exchange(ports["http"], "GET", location)
            self.assertEqual((status, error["resourceType"]), (404, "OperationOutcome"))

    def test_http_survives_tls_configuration_errors(self):
        with TemporaryDirectory() as directory:
            cert, key = Path(directory) / "missing.crt", Path(directory) / "missing.key"
            for failure in ("missing certificate", "missing key", "invalid PEM"):
                with self.subTest(failure=failure):
                    if failure != "missing certificate":
                        cert.write_text("invalid classroom certificate", encoding="utf-8")
                    if failure == "invalid PEM":
                        key.write_text("invalid classroom key", encoding="utf-8")
                    with run_server("--cert", str(cert), "--key", str(key)) as (ports, log):
                        self.assertEqual(set(ports), {"http"})
                        self.assertEqual(exchange(ports["http"], "GET", "/fhir/Patient")[0], 200)
                        messages = log.read_text(encoding="utf-8")
                        self.assertIn("HTTPS unavailable", messages)
                        self.assertNotIn("invalid classroom", messages)


@unittest.skipUnless(OPENSSL, "The OpenSSL CLI is required to generate temporary TLS certificates")
class HTTPSTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        directory = TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        # Test the default certs/ paths against a temporary copy of the project,
        # leaving any student certificate in the real project alone.
        root = Path(directory.name).resolve()
        cls.entrypoint = root / "main.py"
        shutil.copyfile(ROOT / "main.py", cls.entrypoint)
        shutil.copytree(ROOT / "examples", root / "examples")
        cert_dir = root / "certs"
        cert_dir.mkdir()
        cls.cert, key = cert_dir / "server.crt", cert_dir / "server.key"
        subprocess.run([
            OPENSSL, "req", "-x509", "-newkey", "rsa:2048", "-sha256", "-nodes", "-days", "1",
            "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1",
            "-out", str(cls.cert), "-keyout", str(key),
        ], check=True, capture_output=True, timeout=15)

    def test_shared_data_and_tls_12_logs(self):
        context = ssl.create_default_context(cafile=str(self.cert))
        context.maximum_version = ssl.TLSVersion.TLSv1_2
        with run_server(entrypoint=self.entrypoint) as (ports, log):
            http, https = ports["http"], ports["https"]
            status, _, bundle = exchange(https, "GET", "/fhir/Patient", tls=context)
            self.assertEqual((status, bundle["total"]), (200, 3))
            status, headers, patient = exchange(http, "POST", "/fhir/Patient", PATIENT)
            self.assertEqual(status, 201)
            self.assertEqual(exchange(https, "GET", headers["Location"], tls=context)[2], patient)

            observation = {"resourceType": "Observation", "subject": {"reference": "Patient/missing"}}
            self.assertEqual(exchange(https, "POST", "/fhir/Observation", observation, tls=context)[0], 422)
            observation["subject"]["reference"] = "Patient/" + patient["id"]
            status, headers, created = exchange(https, "POST", "/fhir/Observation", observation, tls=context)
            self.assertEqual(status, 201)
            self.assertEqual(exchange(http, "GET", headers["Location"] + "?secret=hidden-value")[2], created)

            messages = log.read_text(encoding="utf-8")
            self.assertIn(str(self.cert), messages)
            self.assertIn("minimum TLS 1.2", messages)
            self.assertIn("HTTP method='GET' status=200", messages)
            self.assertRegex(messages, r"HTTPS tls=TLSv1\.2 cipher=\S+ method='POST' status=201")
            self.assertNotIn("Integration-Synthetic", messages)
            self.assertNotIn("hidden-value", messages)

    def test_rejects_untrusted_self_signed_certificate(self):
        with run_server(entrypoint=self.entrypoint) as (ports, _):
            with self.assertRaises(ssl.SSLCertVerificationError):
                exchange(ports["https"], "GET", "/fhir/Patient", tls=ssl.create_default_context())

    @unittest.skipUnless(ssl.HAS_TLSv1_3, "Python's TLS library does not support TLS 1.3")
    def test_tls_13(self):
        context = ssl.create_default_context(cafile=str(self.cert))
        context.minimum_version = ssl.TLSVersion.TLSv1_3
        with run_server("--no-http", entrypoint=self.entrypoint) as (ports, log):
            self.assertEqual(set(ports), {"https"})
            self.assertEqual(exchange(ports["https"], "GET", "/fhir/Patient", tls=context)[0], 200)
            self.assertIn("HTTPS tls=TLSv1.3", log.read_text(encoding="utf-8"))

    def test_rejects_tls_below_12(self):
        with run_server(entrypoint=self.entrypoint) as (ports, _):
            for version in (ssl.TLSVersion.TLSv1, ssl.TLSVersion.TLSv1_1):
                with self.subTest(version=version):
                    context = ssl.create_default_context(cafile=str(self.cert))
                    with warnings.catch_warnings():
                        warnings.simplefilter("ignore", DeprecationWarning)
                        context.minimum_version = context.maximum_version = version
                    try:
                        context.set_ciphers("DEFAULT:@SECLEVEL=0")
                    except ssl.SSLError:
                        context.set_ciphers("DEFAULT")
                    with self.assertRaisesRegex(ssl.SSLError, "ALERT_PROTOCOL_VERSION"):
                        exchange(ports["https"], "GET", "/fhir/Patient", tls=context)

    def test_concurrent_requests_and_shutdown(self):
        context = ssl.create_default_context(cafile=str(self.cert))
        with run_server(entrypoint=self.entrypoint) as (ports, _):
            def create(index):
                if index % 2:
                    return exchange(ports["https"], "POST", "/fhir/Patient", PATIENT, tls=context)
                return exchange(ports["http"], "POST", "/fhir/Patient", PATIENT)

            # A TCP client that has not begun TLS must not block other requests.
            with socket.create_connection((HOST, ports["https"]), timeout=5):
                with ThreadPoolExecutor(max_workers=4) as pool:
                    results = list(pool.map(create, range(12)))
            self.assertTrue(all(status == 201 for status, _, _ in results))
            self.assertEqual(len({patient["id"] for _, _, patient in results}), 12)
            self.assertEqual(exchange(ports["http"], "GET", "/fhir/Patient")[2]["total"], 15)

        for port in ports.values():
            with self.assertRaises(ConnectionRefusedError):
                socket.create_connection((HOST, port), timeout=5)
