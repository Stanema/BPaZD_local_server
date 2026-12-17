# Local HTTP and HTTPS traffic lab

A small standard-library server for Python 3.9 or newer. Both listeners serve the
same FHIR Patient and Observation endpoints and share one in-memory store. Each
restart reloads the synthetic examples from `examples/`. Use this application
exclusively for local teaching with synthetic data.

## Create a local certificate

From the project directory, run the following command using OpenSSL. It works
in PowerShell and common macOS and Linux shells when `openssl` is on `PATH`.

```sh
openssl req -x509 -newkey rsa:2048 -sha256 -nodes -days 30 -subj "/CN=localhost" -addext "subjectAltName=DNS:localhost,IP:127.0.0.1" -keyout certs/server.key -out certs/server.crt
```

```text
certs/
  .gitkeep    keeps the directory in Git
  server.crt  locally generated PEM server certificate
  server.key  locally generated PEM private key
```

The Subject Alternative Name (SAN) entries cover `localhost` as a DNS name and
`127.0.0.1` as an IP address. Keep the unencrypted lab key private. Git ignores
the generated files. [OpenSSL req documentation](https://docs.openssl.org/master/man1/openssl-req/)

## Run

Run `main.py` in PyCharm using a Python 3.9+ interpreter, or run the following
from the project directory. The server uses the Python standard library.

**macOS and Linux**

```sh
python3 main.py
```

**Windows PowerShell**

```powershell
py -3 main.py
```

| Listener | Default URL | Behavior |
| --- | --- | --- |
| HTTP | `http://127.0.0.1:8080` | Plaintext HTTP for traffic comparison |
| HTTPS | `https://127.0.0.1:8443` | TLS 1.2 or newer. TLS 1.3 is available when supported by Python's TLS library. |

Both listeners bind to IPv4 loopback. HTTP stays on HTTP and can run by itself
if the certificate or key is missing or cannot be loaded. Stop the listeners
with **Ctrl+C**. Startup logs show the addresses, certificate path, and TLS
minimum. HTTPS request logs show the negotiated TLS version and cipher suite.

Use `--port 8081` (or `--http-port 8081`) to change the HTTP port and
`--https-port 9443` to change the HTTPS port. `--cert PATH` and `--key PATH`
select other PEM files. Relative paths resolve from the project directory.
Use `--no-https` for HTTP only or `--no-http` for HTTPS only.

## Capture in Wireshark

1. Select the loopback interface (`lo0` on macOS, `lo` on Linux, or the Npcap
   loopback adapter on Windows).
2. Set the **capture filter** to `tcp port 8080 or tcp port 8443` and start capturing.
3. Send the example requests below from another terminal.
4. Stop capturing. Compare `tcp.port == 8080` and `tcp.port == 8443` using
   Wireshark's display filter. If needed, use Analyze → Decode As to identify
   the application protocol on each port.
5. Right-click a packet → Follow → TCP Stream. The HTTP stream shows headers
   and JSON bodies. The HTTPS stream shows handshake and encrypted records.

The server uses HTTP/1.0 with a new connection per request, making the TCP
handshake and connection close easy to distinguish. Wireshark performs the
capture; the server logs requests to the terminal.

## Generate traffic

Run curl from the project directory. On Windows PowerShell, use `curl.exe` for
the single-line commands.

```sh
curl --noproxy "*" -i http://127.0.0.1:8080/fhir/Patient
curl --noproxy "*" -i https://127.0.0.1:8443/fhir/Patient
curl --noproxy "*" -i --cacert certs/server.crt https://127.0.0.1:8443/fhir/Patient
```

The second request fails with the default trust store because a freshly created
self-signed certificate has no chain to a trusted CA. `--cacert` explicitly
trusts the local certificate for this request and still verifies the address
in the URL. [curl certificate verification](https://curl.se/docs/sslcerts.html)

These examples use macOS and Linux shell syntax:

```sh
curl --noproxy '*' -i http://127.0.0.1:8080/fhir/Patient/synthetic-001
curl --noproxy '*' -i http://127.0.0.1:8080/fhir/Observation
curl --noproxy '*' -i http://127.0.0.1:8080/fhir/Patient/missing

curl --noproxy '*' -i http://127.0.0.1:8080/fhir/Patient \
  -H 'Content-Type: application/fhir+json' \
  -d '{"resourceType":"Patient","name":[{"family":"Example-Demo","given":["Jana"]}]}'

curl --noproxy '*' -i --cacert certs/server.crt https://127.0.0.1:8443/fhir/Observation \
  -H 'Content-Type: application/json' \
  -d '{"resourceType":"Observation","status":"final","subject":{"reference":"Patient/synthetic-001"},"code":{"text":"Heart rate"},"valueQuantity":{"value":74,"unit":"beats/minute"}}'
```

GET supports collections and individual resources. POST to either collection
returns 201, an assigned UUID, and a Location header. GET that Location to read
the created resource. Unknown paths and missing resources return 404.

Validation is minimal: POST requires an object with matching resourceType and no
id; Patients require names with non-empty family strings; Observations require
a reference to an existing Patient. JSON bodies are limited to 1 MiB. A record
created on either listener is immediately readable on both. The lab implements
a small FHIR subset with GET and POST.

## Integration tests

```sh
python3 -m unittest discover -s tests -v
```

On Windows PowerShell, use `py -3 -m unittest discover -s tests -v`. The suite
uses temporary loopback ports and generates test certificates in a temporary
directory using `openssl`. With OpenSSL unavailable, the certificate-dependent
tests are skipped. The TLS 1.3 test runs when Python's TLS library supports it.
