"""Local OpenAI Chat Completions adapter for the PLE Neon development entry."""

import argparse
import hmac
import http.client
import json
import re
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

NEON = ("gemini-4-neon", "google-cloud/gemini-4-neon")
HOSTS = ("127.0.0.1", "0.0.0.0")
MAX_BODY = 32 * 1024 * 1024


@dataclass(frozen=True)
class Settings:
    proxy_key: bytes = field(repr=False)
    api_key: str = field(repr=False)
    model: str
    endpoint: str
    path: str
    tls: bool
    send_effort: bool


def load_settings(env_file: Path) -> Settings:
    """Read literal assignments without sourcing a shell or expanding variables."""
    values = {}
    for line in env_file.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        name, sep, value = line.partition("=")
        name, value = name.strip(), value.strip()
        if (
            not sep
            or not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", name)
            or name in values
        ):
            raise ValueError("Expected one assignment per variable")
        if value.startswith(("'", '"')):
            if len(value) < 2 or value[-1] != value[0]:
                raise ValueError("Unclosed quote")
            value = value[1:-1]
        values[name] = value

    for name in ("MODEL_PROXY_KEY", "DEV_API_KEY", "DEV_MODEL", "DEV_BASE_URL"):
        if not re.fullmatch(r"[!-~]+", values.get(name, "")):
            raise ValueError(f"Missing or invalid {name}")
    if values["DEV_API_KEY"] == values["MODEL_PROXY_KEY"]:
        raise ValueError("Use separate proxy and provider keys")
    flag = values.get("SEND_REASONING_EFFORT", "0")
    if flag not in ("0", "1"):
        raise ValueError("Invalid SEND_REASONING_EFFORT")

    try:
        url = urlsplit(values["DEV_BASE_URL"])
        valid = (
            url.hostname
            and url.port != 0
            and url.username is None
            and not url.query
            and not url.fragment
            and not url.path.rstrip("/").endswith("/chat/completions")
            and (
                url.scheme == "https"
                or url.scheme == "http"
                and url.hostname in ("127.0.0.1", "localhost", "::1")
            )
        )
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("Invalid DEV_BASE_URL, use HTTPS or loopback HTTP")
    return Settings(
        values["MODEL_PROXY_KEY"].encode("ascii"),
        values["DEV_API_KEY"],
        values["DEV_MODEL"],
        url.netloc,
        (url.path.rstrip("/") or "/v1") + "/chat/completions",
        url.scheme == "https",
        flag == "1",
    )


class Proxy(ThreadingHTTPServer):
    def __init__(self, address, settings: Settings):
        self.settings = settings
        super().__init__(address, Handler)

    def handle_error(self, request, client_address):
        # Never include request data or provider exceptions in tracebacks.
        print("Local proxy request failed.", flush=True)


class Handler(BaseHTTPRequestHandler):
    server: Proxy
    timeout = 30

    def log_message(self, *args):
        # Even the request target or a malformed request line may contain a key.
        pass

    def error(self, status, message, retry_after=None):
        body = json.dumps({"error": {"message": message}}).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        if status == 401:
            self.send_header("WWW-Authenticate", "Bearer")
        if retry_after and re.fullmatch(r"[0-9]{1,10}", retry_after):
            self.send_header("Retry-After", retry_after)
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if self.path != "/v1/chat/completions":
            return self.error(404, "Unknown route")
        cfg = self.server.settings
        auth = self.headers.get_all("Authorization", [])
        scheme, _, key = self.headers.get("Authorization", "").partition(" ")
        if (
            len(auth) != 1
            or scheme.lower() != "bearer"
            or not hmac.compare_digest(key.encode("latin-1"), cfg.proxy_key)
        ):
            return self.error(401, "Invalid proxy credentials")

        lengths = self.headers.get_all("Content-Length", [])
        if (
            "Transfer-Encoding" in self.headers
            or len(lengths) != 1
            or not re.fullmatch(r"[0-9]{1,10}", lengths[0])
        ):
            return self.error(400, "Expected a Content-Length framed request")
        length = int(lengths[0])
        if length > MAX_BODY:
            return self.error(413, "Request too large")
        try:
            body = self.rfile.read(length)
            if len(body) != length:
                return self.error(400, "Incomplete request")
            payload = json.loads(body)
        except (ValueError, RecursionError):
            return self.error(400, "Invalid JSON")
        if not isinstance(payload, dict):
            return self.error(400, "Expected a JSON object")
        if payload.get("model") not in NEON:
            return self.error(403, "Unsupported model")
        payload["model"] = cfg.model
        for name in (
            "reasoning",
            "thinking",
            "thinkingBudget",
            "thinking_budget",
            "reasoningEffort",
        ):
            payload.pop(name, None)
        if not cfg.send_effort:
            payload.pop("reasoning_effort", None)
        try:
            outgoing = json.dumps(payload, allow_nan=False).encode()
        except (ValueError, RecursionError):
            return self.error(400, "Invalid JSON")
        self.forward(cfg, outgoing)

    def forward(self, cfg: Settings, body: bytes):
        connection = (
            http.client.HTTPSConnection if cfg.tls else http.client.HTTPConnection
        )
        upstream = connection(cfg.endpoint, timeout=1800)
        started = False
        try:
            # Fixed destination and fresh headers. Never follow redirects.
            upstream.request(
                "POST",
                cfg.path,
                body,
                {
                    "Authorization": f"Bearer {cfg.api_key}",
                    "Content-Type": "application/json",
                },
            )
            with upstream.getresponse() as response:
                if not 200 <= response.status < 300:
                    message = "Provider rejected request"
                    # Preserve just the signal needed for kit.check.PROBE's fallback.
                    if (
                        response.status == 400
                        and b"max_completion_tokens" in response.read(65536)
                    ):
                        message = "Provider rejected max_completion_tokens"
                    started = True
                    return self.error(
                        response.status, message, response.getheader("Retry-After")
                    )
                started = True
                self.send_response(response.status)
                self.send_header("Content-Type", response.headers.get_content_type())
                self.send_header("Connection", "close")
                self.end_headers()
                # read1 returns available bytes without waiting for the stream to end.
                while chunk := response.read1(65536):
                    self.wfile.write(chunk)
        except (http.client.HTTPException, OSError, ValueError):
            if not started:
                self.error(502, "Provider connection failed")
        finally:
            upstream.close()


def create_server(env_file: Path, *, host="127.0.0.1", port=4000) -> Proxy:
    if host not in HOSTS:
        raise ValueError("Unsupported bind address")
    return Proxy((host, port), load_settings(env_file))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", type=Path, default=Path("local.env"))
    parser.add_argument(
        "--host",
        choices=HOSTS,
        default=HOSTS[0],
        help="Use 0.0.0.0 only for trusted Docker networks",
    )
    parser.add_argument("--port", type=int, default=4000)
    args = parser.parse_args()
    try:
        server = create_server(args.env_file, host=args.host, port=args.port)
    except (OSError, UnicodeError, OverflowError):
        parser.error("Check the env file and listen address")
    except ValueError as exc:
        parser.error(str(exc))
    with server:
        print(
            f"Local Neon proxy listening on {args.host}:{server.server_port}",
            flush=True,
        )
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
