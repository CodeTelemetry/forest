"""Connections that reach a host only at an address that was validated as public.

Validating a hostname and then connecting to it by name lets a second DNS answer
replace the validated one. Here each connection resolves its host once, validates
that answer, and dials an address from it. The URL keeps its hostname, so the Host
header, SNI and certificate verification do not change.
"""
from __future__ import annotations

from contextlib import contextmanager
import ipaddress
import selectors
import socket
import socketserver
import threading
from urllib.parse import urlsplit
from urllib.request import getproxies, proxy_bypass

import httpcore
import httpx

# is_global accepts both ranges although they can lead to private hosts. A NAT64 network forwards
# the first to the IPv4 address in its last 32 bits; the second is the former site-local range.
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_SITE_LOCAL = ipaddress.ip_network("fec0::/10")


def _is_public(address):
    address = ipaddress.ip_address(address)
    if address in _NAT64:
        address = ipaddress.IPv4Address(address.packed[-4:])
    return address.is_global and address not in _SITE_LOCAL


def public_addresses(host, port):
    """Resolve a host once and return its addresses; refuse it if any is not public."""
    addresses = [item[4][0] for item in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)]
    if not all(map(_is_public, addresses)):
        raise ValueError("Private/network-local literature URLs are not allowed")
    return addresses


class _PublicBackend(httpcore.SyncBackend):
    """Opens every direct connection, for the HTTP client and for the browser relay."""

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        try:
            addresses = public_addresses(host, port)
        except OSError as exc:
            raise httpcore.ConnectError(str(exc)) from exc
        failure = httpcore.ConnectError("The host has no address")
        for address in addresses:
            try:
                return super().connect_tcp(address, port, timeout, local_address, socket_options)
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                failure = exc
        raise failure


@contextmanager
def _httpx_errors():
    """Raise the httpx exception of the same name, as httpx's own transport does."""
    try:
        yield
    except (httpcore.NetworkError, httpcore.TimeoutException, httpcore.ProtocolError) as exc:
        raise getattr(httpx, type(exc).__name__)(str(exc)) from exc


class _ResponseStream(httpx.SyncByteStream):
    def __init__(self, stream):
        self._stream = stream

    def __iter__(self):
        with _httpx_errors():
            yield from self._stream

    def close(self):
        self._stream.close()


class _PublicTransport(httpx.BaseTransport):
    """httpx.HTTPTransport accepts no network backend, so this uses the httpcore pool directly."""

    def __init__(self):
        self._pool = httpcore.ConnectionPool(ssl_context=httpx.create_ssl_context(),
                                             network_backend=_PublicBackend())

    def handle_request(self, request):
        url = request.url
        with _httpx_errors():
            response = self._pool.handle_request(httpcore.Request(
                method=request.method,
                url=httpcore.URL(scheme=url.raw_scheme, host=url.raw_host, port=url.port, target=url.raw_path),
                headers=request.headers.raw,
                content=request.stream,
                extensions=request.extensions,
            ))
        return httpx.Response(response.status, headers=response.headers,
                              stream=_ResponseStream(response.stream), extensions=response.extensions)

    def close(self):
        self._pool.close()


def _environment_proxy(url):
    """Return the proxy the environment sets for this URL, or None for a direct connection."""
    target = urlsplit(url)
    proxies = getproxies()
    proxy = proxies.get(target.scheme) or proxies.get("all")
    exempt = [name.strip() for name in proxies.get("no", "").split(",")]
    if not proxy or "*" in exempt or proxy_bypass(target.netloc):
        return None
    return proxy if "://" in proxy else f"http://{proxy}"


def public_client(url):
    """Return an HTTP client for one public URL.

    A proxy from the environment still applies. It resolves the hostname and opens
    the connection itself, so only the proxy can enforce which address is used.
    """
    proxy = _environment_proxy(url)
    return httpx.Client(proxy=proxy) if proxy else httpx.Client(transport=_PublicTransport())


class _Relay(socketserver.ThreadingTCPServer):
    daemon_threads = True
    request_queue_size = 128  # Chrome opens many connections at once; a full queue delays them by a second.

    def handle_error(self, request, client_address):
        """Only drop the connection; the default also prints a traceback to standard error."""


class _RelayConnection(socketserver.BaseRequestHandler):
    """One SOCKS5 connection from Chrome, which sends the hostname instead of resolving it."""

    def _read(self, size):
        data = b""
        while len(data) < size:
            part = self.request.recv(size - len(data))
            if not part:
                raise EOFError
            data += part
        return data

    def handle(self):
        self.request.settimeout(30)
        if self._read(3) != b"\x05\x01\x00":  # Version 5, one method: no authentication.
            return
        self.request.sendall(b"\x05\x00")
        if self._read(4) != b"\x05\x01\x00\x03":  # Connect to a hostname.
            return
        host = self._read(self._read(1)[0]).decode("ascii")
        port = int.from_bytes(self._read(2), "big")
        try:
            remote = _PublicBackend().connect_tcp(host, port, timeout=10).get_extra_info("socket")
        except (ValueError, httpcore.ConnectError, httpcore.ConnectTimeout):
            self.request.sendall(b"\x05\x02\x00\x01" + bytes(6))  # Refused.
            return
        with remote:
            self.request.sendall(b"\x05\x00\x00\x01" + bytes(6))  # Connected.
            self._forward(remote)

    def _forward(self, remote):
        """Copy both directions until Chrome closes the connection or it is idle for 30 seconds."""
        with selectors.DefaultSelector() as selector:
            selector.register(self.request, selectors.EVENT_READ, remote)
            selector.register(remote, selectors.EVENT_READ, self.request)
            while ready := selector.select(30):
                for key, _ in ready:
                    if data := key.fileobj.recv(65536):
                        key.data.sendall(data)
                    elif key.fileobj is remote:  # The server is done; Chrome may still be reading.
                        selector.unregister(remote)
                        self.request.shutdown(socket.SHUT_WR)
                    else:
                        return


@contextmanager
def browser_proxy(url):
    """Yield Playwright proxy settings under which Chrome opens no TCP connection of its own.

    The environment's proxy for this URL carries the whole page; without one, a relay
    on loopback applies the address rule to every connection.
    """
    if proxy := _environment_proxy(url):
        proxy = httpx.Proxy(proxy)
        username, password = proxy.auth or ("", "")
        yield {"server": str(proxy.url), "bypass": "<-loopback>", "username": username, "password": password}
        return
    with _Relay(("127.0.0.1", 0), _RelayConnection) as relay:
        threading.Thread(target=relay.serve_forever, args=(0.05,), daemon=True).start()
        try:
            yield {"server": f"socks5://127.0.0.1:{relay.server_address[1]}", "bypass": "<-loopback>"}
        finally:
            relay.shutdown()
