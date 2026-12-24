"""Downloads, page imports and screenshots connect only to validated public addresses.

DNS and the public network are simulated. A table answers every lookup, connections to
the listed public addresses go to servers on loopback, and any other address is
unreachable, so no test contacts an external host. A server on loopback also plays the
private service that must stay out of reach.
"""
import errno
import http.server
import os
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import threading
import time

import httpx
from PIL import Image
import pytest

from research.literature import browser, sources

PUBLIC = "93.184.216.34"
SECOND_PUBLIC = "93.184.216.35"
PDF = b"%PDF-1.4 public paper"
PRIVATE_TARGET = "Private/network-local literature URLs are not allowed"


class Site(http.server.ThreadingHTTPServer):
    """Loopback server that records its requests; a page given as a string is a redirect."""

    daemon_threads = True

    def __init__(self, pages):
        super().__init__(("127.0.0.1", 0), SiteHandler)
        self.pages = pages
        self.requests = []
        self.port = self.server_address[1]

    def handle_error(self, request, client_address):
        pass


class SiteHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.requests.append(self.path)
        page = self.server.pages.get(self.path, b"<title>Default</title>")
        if callable(page):
            page = page()
        redirect = isinstance(page, str)
        self.send_response(302 if redirect else 200)
        if redirect:
            self.send_header("Location", page)
        body = b"" if redirect else page
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def serve():
    sites = []

    def start(pages=None, tls=None):
        site = Site(pages or {})
        if tls:
            site.socket = tls.wrap_socket(site.socket, server_side=True)
        threading.Thread(target=site.serve_forever, args=(0.02,), daemon=True).start()
        sites.append(site)
        return site

    yield start
    for site in sites:
        site.shutdown()
        site.server_close()


@pytest.fixture
def network(monkeypatch):
    """Return (names, routes): DNS answers by hostname, and loopback ports by public address.

    A hostname has a list of successive answers; the last one repeats.
    """
    names, routes = {}, {}
    resolve, connect = socket.getaddrinfo, socket.socket.connect

    def fake_resolve(host, port, *args, **kwargs):
        if host not in names:
            try:
                return resolve(host, port, *args, **{**kwargs, "flags": socket.AI_NUMERICHOST})
            except socket.gaierror:
                raise socket.gaierror(socket.EAI_NONAME, "Name or service not known") from None
        answers = names[host]
        addresses = answers.pop(0) if len(answers) > 1 else answers[0]
        return [item for address in addresses
                for item in resolve(address, port, type=socket.SOCK_STREAM)]

    def fake_connect(self, address):
        if self.family not in (socket.AF_INET, socket.AF_INET6):
            return connect(self, address)
        host, port = address[:2]
        if host in routes:
            host, port = "127.0.0.1", routes[host]
        if host != "127.0.0.1":
            raise ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused")
        return connect(self, (host, port) if self.family == socket.AF_INET else (f"::ffff:{host}", port))

    for name in list(os.environ):
        if name.lower().endswith("_proxy"):
            monkeypatch.delenv(name)
    monkeypatch.setattr(socket, "getaddrinfo", fake_resolve)
    monkeypatch.setattr(socket.socket, "connect", fake_connect)
    return names, routes


@pytest.fixture(params=["read_page", "download_pdf"])
def fetch(request, tmp_path):
    """Both importers, each returning the content that it saved."""
    if request.param == "read_page":
        return lambda url: Path(browser.read_page(url, tmp_path)["text_path"]).read_bytes()
    return lambda url: Path(sources.download_pdf(url, tmp_path / "paper.pdf")).read_bytes()


@pytest.mark.parametrize("answer", [
    ["127.0.0.1"],
    [SECOND_PUBLIC, "127.0.0.1"],  # The public address refuses the connection.
], ids=["private", "mixed"])
def test_rebinding_on_the_first_request_is_refused(network, serve, fetch, answer):
    names, _ = network
    private = serve({"/paper": PDF})
    names["rebind.example"] = [[PUBLIC], answer]

    with pytest.raises(ValueError, match=PRIVATE_TARGET):
        fetch(f"http://rebind.example:{private.port}/paper")

    assert private.requests == []


def test_connection_uses_the_answer_that_was_validated(network, serve, fetch):
    names, routes = network
    private, public = serve({"/paper": b"private"}), serve({"/paper": PDF})
    names["rebind.example"] = [[PUBLIC], [PUBLIC], ["127.0.0.1"]]
    routes[PUBLIC] = public.port

    assert fetch(f"http://rebind.example:{private.port}/paper") == PDF
    assert private.requests == []


def test_rebinding_on_a_redirect_target_is_refused(network, serve, fetch):
    names, routes = network
    private = serve({"/paper": PDF})
    public = serve({"/start": f"http://rebind.example:{private.port}/paper"})
    names.update({"paper.example": [[PUBLIC]], "rebind.example": [[PUBLIC], ["127.0.0.1"]]})
    routes[PUBLIC] = public.port

    with pytest.raises(ValueError, match=PRIVATE_TARGET):
        fetch("http://paper.example/start")

    assert (public.requests, private.requests) == (["/start"], [])


@pytest.mark.parametrize("address", ["64:ff9b::7f00:1", "fec0::1"], ids=["nat64", "site-local"])
def test_ipv6_address_that_leads_to_a_private_host_is_refused(network, serve, fetch, address):
    names, routes = network
    private = serve({"/paper": PDF})
    names["paper.example"] = [[address]]
    routes[address] = private.port

    with pytest.raises(ValueError, match=PRIVATE_TARGET):
        fetch("http://paper.example/paper")

    assert private.requests == []


def test_nat64_address_of_a_public_host_is_accepted(network):
    names, _ = network
    names["paper.example"] = [["64:ff9b::5db8:d822"]]

    sources._public_url("http://paper.example/")


def test_next_validated_address_is_used_when_a_connection_fails(network, serve, fetch):
    names, routes = network
    public = serve({"/paper": PDF})
    names["paper.example"] = [[SECOND_PUBLIC, PUBLIC]]
    routes[PUBLIC] = public.port

    assert fetch("http://paper.example/paper") == PDF
    assert public.requests == ["/paper"]


@pytest.mark.skipif(not shutil.which("openssl"), reason="OpenSSL is required to create a test certificate")
def test_https_verifies_the_certificate_for_the_hostname(network, serve, tmp_path, monkeypatch):
    names, routes = network
    key, certificate = tmp_path / "key.pem", tmp_path / "certificate.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-subj", "/CN=paper.example", "-addext", "subjectAltName=DNS:paper.example",
                    "-keyout", str(key), "-out", str(certificate)], check=True, capture_output=True)
    requested = []
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(certificate, key)
    tls.sni_callback = lambda connection, name, context: requested.append(name)
    public = serve({"/paper": PDF}, tls)
    names.update({"paper.example": [[PUBLIC]], "other.example": [[PUBLIC]]})
    routes[PUBLIC] = public.port
    monkeypatch.setenv("SSL_CERT_FILE", str(certificate))

    saved = sources.download_pdf("https://paper.example/paper", tmp_path / "paper.pdf")
    with pytest.raises(httpx.ConnectError, match="certificate"):
        sources.download_pdf("https://other.example/paper", tmp_path / "other.pdf")

    assert Path(saved).read_bytes() == PDF
    assert requested == ["paper.example", "other.example"]
    assert public.requests == ["/paper"]


@pytest.mark.parametrize("variable,no_proxy,proxied", [
    ("HTTP_PROXY", "", True),
    ("http_proxy", "", True),
    ("ALL_PROXY", "", True),
    ("HTTPS_PROXY", "", False),
    ("HTTP_PROXY", "other.example, 10.0.0.0/8", True),
    ("HTTP_PROXY", "www.paper.example", True),
    ("HTTP_PROXY", "paper.example:8443", True),
    ("HTTP_PROXY", "*", False),
    ("HTTP_PROXY", "localhost, *", False),
    ("HTTP_PROXY", "example", False),
    ("HTTP_PROXY", "PAPER.example", False),
    ("ALL_PROXY", "other.example, paper.example:8080", False),
])
def test_environment_proxy_is_used_unless_the_host_is_exempt(
        network, serve, tmp_path, monkeypatch, variable, no_proxy, proxied):
    names, routes = network
    proxy, public = serve(), serve()
    names["paper.example"] = [[PUBLIC]]
    routes[PUBLIC] = public.port
    monkeypatch.setenv(variable, f"http://127.0.0.1:{proxy.port}")
    monkeypatch.setenv("NO_PROXY", no_proxy)

    browser.read_page("http://paper.example:8080/page", tmp_path)

    expected = (["http://paper.example:8080/page"], []) if proxied else ([], ["/page"])
    assert (proxy.requests, public.requests) == expected


def test_rebinding_is_refused_for_a_host_exempt_from_the_proxy(network, serve, fetch, monkeypatch):
    names, _ = network
    proxy, private = serve(), serve({"/paper": PDF})
    names["rebind.example"] = [[PUBLIC], ["127.0.0.1"]]
    monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{proxy.port}")
    monkeypatch.setenv("NO_PROXY", "rebind.example")

    with pytest.raises(ValueError, match=PRIVATE_TARGET):
        fetch(f"http://rebind.example:{private.port}/paper")

    assert (proxy.requests, private.requests) == ([], [])


def test_browser_uses_the_environment_proxy_with_its_credentials(network, monkeypatch):
    from research.literature.public_network import browser_proxy

    monkeypatch.setenv("HTTPS_PROXY", "http://reader:p%40ss@proxy.example:3128")

    with browser_proxy("https://paper.example/") as settings:
        assert settings == {"server": "http://proxy.example:3128", "bypass": "<-loopback>",
                            "username": "reader", "password": "p@ss"}


def open_through_relay(relay, host, port):
    """Ask the browser relay for a connection; return its reply code and the socket."""
    connection = socket.create_connection(("127.0.0.1", int(relay["server"].rpartition(":")[2])), 5)
    connection.sendall(b"\x05\x01\x00")
    assert connection.recv(2) == b"\x05\x00"
    connection.sendall(b"\x05\x01\x00\x03" + bytes([len(host)]) + host.encode() + port.to_bytes(2, "big"))
    return connection.recv(10)[1], connection


def test_relay_reaches_public_hosts_only_and_leaves_nothing_behind(network, serve, capfd):
    from research.literature.public_network import browser_proxy

    names, routes = network
    private, public = serve(), serve()
    names.update({"paper.example": [[PUBLIC]], "rebind.example": [["127.0.0.1"]],
                  "mixed.example": [[PUBLIC, "127.0.0.1"]], "refused.example": [[SECOND_PUBLIC]]})
    routes[PUBLIC] = public.port
    running = set(threading.enumerate())

    with browser_proxy("http://paper.example/") as relay:
        for host in ("127.0.0.1", "::1", "rebind.example", "mixed.example", "refused.example", "unknown.example"):
            code, connection = open_through_relay(relay, host, private.port)
            with connection:
                assert (host, code != 0, connection.recv(1)) == (host, True, b"")
        for dropped in (b"", b"\x05", b"\x04\x01\x00", b"\x05\x01\x00\x05\x01\x00\x03\x20short"):
            with socket.create_connection(("127.0.0.1", int(relay["server"].rpartition(":")[2])), 5) as connection:
                connection.sendall(dropped)
        # Still open when the relay stops, as when the browser is killed.
        code, abandoned = open_through_relay(relay, "paper.example", 80)

    assert code == 0
    abandoned.close()
    with pytest.raises(ConnectionRefusedError):
        open_through_relay(relay, "paper.example", 80)
    deadline = time.monotonic() + 5
    while set(threading.enumerate()) - running and time.monotonic() < deadline:
        time.sleep(0.02)
    assert set(threading.enumerate()) - running == set()
    assert private.requests == []
    assert capfd.readouterr().err == ""


def test_relay_keeps_the_connection_after_the_server_has_finished_sending(network):
    from research.literature.public_network import browser_proxy

    names, routes = network
    names["paper.example"] = [[PUBLIC]]
    body, late = b"x" * 3_000_000, []

    def answer_and_finish(server):
        peer, _ = server.accept()
        with peer:
            peer.sendall(body)
            peer.shutdown(socket.SHUT_WR)
            late.append(peer.recv(100))

    with socket.create_server(("127.0.0.1", 0)) as server, browser_proxy("http://paper.example/") as relay:
        routes[PUBLIC] = server.getsockname()[1]
        thread = threading.Thread(target=answer_and_finish, args=(server,), daemon=True)
        thread.start()
        code, connection = open_through_relay(relay, "paper.example", 80)
        with connection:
            received = b"".join(iter(lambda: connection.recv(65536), b""))
            connection.sendall(b"still open")
            thread.join(5)

    assert (code, received == body, late) == (0, True, [b"still open"])


@pytest.mark.skipif(not shutil.which("google-chrome"), reason="Google Chrome is required for screenshots")
def test_screenshot_page_cannot_reach_a_private_service(network, serve, tmp_path):
    names, routes = network
    private = serve()
    attempts = threading.Semaphore(0)

    def wait_for_attempts():
        for _ in range(4):
            attempts.acquire(timeout=10)
        return b""

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as private_udp:
        private_udp.bind(("127.0.0.1", 0))
        stun = f"stun:127.0.0.1:{private_udp.getsockname()[1]}"
        page = f"""<title>Public page</title><body style="background: lime">
            <script>const done = name => fetch('/done/' + name)</script>
            <img src="/image" onload="done('image')" onerror="done('image')">
            <iframe src="/frame" onload="done('frame')"></iframe>
            <script>
                const web = new WebSocket('ws://127.0.0.1:{private.port}/socket')
                web.onopen = web.onerror = () => done('socket')
                const peer = new RTCPeerConnection({{iceServers: [{{urls: '{stun}'}}]}})
                peer.onicegatheringstatechange = () => peer.iceGatheringState == 'complete' && done('peer')
                peer.createDataChannel('x')
                peer.setLocalDescription()
            </script>
            <script src="/wait"></script>"""
        public = serve({
            "/": page.encode(),
            "/image": f"http://127.0.0.1:{private.port}/image",
            "/frame": f"http://127.0.0.1:{private.port}/frame",
            "/wait": wait_for_attempts,
            **{f"/done/{name}": lambda: attempts.release() or b"" for name in ("image", "frame", "socket", "peer")},
        })
        # Chrome resolves this name to loopback itself, so it also finds the page without the relay.
        names["page.localhost"] = [[PUBLIC]]
        routes[PUBLIC] = public.port

        result = browser.read_page(f"http://page.localhost:{public.port}/", tmp_path, screenshot=True)

        private_udp.setblocking(False)
        with pytest.raises(BlockingIOError):
            private_udp.recv(2048)
    assert private.requests == []
    assert {"/image", "/frame", "/done/image", "/done/frame", "/done/socket", "/done/peer"} <= set(public.requests)
    with Image.open(result["screenshot_path"]) as image:
        assert image.convert("RGB").getpixel((1400, 900)) == (0, 255, 0)
