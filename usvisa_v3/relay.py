"""实例专用本机 HTTP 代理转发，带单调时钟租约。"""
from __future__ import annotations

import base64
import socket
import threading
from contextlib import suppress
from select import select
from time import monotonic

BUFFER_SIZE = 65536
NETWORK_TIMEOUT = 30
IDLE_TIMEOUT = 600


def read_exact(connection, length):
    data = bytearray()
    while len(data) < length:
        chunk = connection.recv(length - len(data))
        if not chunk:
            raise OSError("连接提前结束")
        data.extend(chunk)
    return bytes(data)


def open_socks_tunnel(connection, host, port):
    connection.sendall(b"\x05\x01\x00")
    if read_exact(connection, 2) != b"\x05\x00":
        raise OSError("SOCKS5 中转未接受无认证连接")
    name = host.encode("idna")
    if len(name) > 255:
        raise OSError("上游代理域名超出 SOCKS5 长度")
    connection.sendall(b"\x05\x01\x00\x03" + bytes([len(name)]) + name + port.to_bytes(2, "big"))
    version, status, _, address_type = read_exact(connection, 4)
    if version != 5 or status:
        raise OSError("SOCKS5 中转无法连接代理网关")
    if address_type == 3:
        address_length = read_exact(connection, 1)[0]
    else:
        address_length = {1: 4, 4: 16}.get(address_type)
    if address_length is None:
        raise OSError("SOCKS5 返回了未知地址类型")
    read_exact(connection, address_length + 2)


def read_headers(connection):
    data = bytearray()
    while b"\r\n\r\n" not in data:
        chunk = connection.recv(4096)
        if not chunk:
            raise OSError("响应头不完整")
        data.extend(chunk)
        if len(data) > BUFFER_SIZE:
            raise OSError("HTTP 头过长")
    head, _, remaining = bytes(data).partition(b"\r\n\r\n")
    return head, remaining


class Relay:
    def __init__(self, host, port, user, password, via_socks=None):
        self._gateway = (host, int(port))
        self._socks = via_socks
        self._auth = b"Proxy-Authorization: Basic " + base64.b64encode(f"{user}:{password}".encode())
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._lease_mono: float | None = None
        self._lease_expired = False
        self._closed = threading.Event()
        self._listener = None
        self._connections: set[socket.socket] = set()
        self.port = 0
        self.bytes_total = 0
        self._threads: list[threading.Thread] = []

    def __repr__(self) -> str:
        return f"Relay(port={self.port}, alive={self.alive()})"

    def start(self, port: int = 0) -> int:
        with self._lock:
            if self._listener is not None:
                return self.port
            if self._closed.is_set():
                raise RuntimeError("Relay 已停止，不能重新启动")
            listener = socket.socket()
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind(("127.0.0.1", port))
            listener.listen(32)
            listener.settimeout(0.5)
            self._listener = listener
            self.port = listener.getsockname()[1]
        expire_thread = threading.Thread(target=self._expire, daemon=True)
        accept_thread = threading.Thread(target=self._accept_loop, args=(listener,), daemon=True)
        self._threads = [expire_thread, accept_thread]
        for thread in self._threads:
            thread.start()
        return self.port

    def set_lease(self, deadline_mono: float) -> None:
        with self._cond:
            self._lease_mono = float(deadline_mono)
            self._cond.notify_all()

    def _expire(self) -> None:
        while True:
            with self._cond:
                if self._closed.is_set():
                    return
                deadline = self._lease_mono
                if deadline is None:
                    self._cond.wait(0.5)
                    continue
                remaining = deadline - monotonic()
                if remaining > 0:
                    self._cond.wait(min(30.0, remaining))
                    continue
                self._lease_expired = True
            self.stop()
            return

    @property
    def lease_expired(self) -> bool:
        with self._lock:
            return self._lease_expired

    def alive(self) -> bool:
        with self._lock:
            return (self._listener is not None and not self._closed.is_set()
                    and not self._lease_expired
                    and (self._lease_mono is None or monotonic() < self._lease_mono))

    def stop(self) -> None:
        with self._cond:
            if self._closed.is_set():
                return
            self._closed.set()
            listener = self._listener
            self._listener = None
            connections = list(self._connections)
            self._connections.clear()
            self._cond.notify_all()
        if listener is not None:
            with suppress(OSError):
                listener.close()
        for connection in connections:
            with suppress(OSError):
                connection.shutdown(socket.SHUT_RDWR)
            with suppress(OSError):
                connection.close()

    def _track(self, connection) -> None:
        with self._lock:
            if (self._closed.is_set() or self._lease_expired
                    or (self._lease_mono is not None and monotonic() >= self._lease_mono)):
                raise OSError("本地代理已停止")
            self._connections.add(connection)

    def _accept_loop(self, listener) -> None:
        while not self._closed.is_set():
            try:
                client, _ = listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            threading.Thread(target=self._serve, args=(client,), daemon=True).start()

    def _serve(self, client) -> None:
        upstream = None
        connected = False
        try:
            self._track(client)
            client.settimeout(NETWORK_TIMEOUT)
            head, body = read_headers(client)
            request_line, *headers = head.split(b"\r\n")
            method, target, _ = request_line.split(b" ")
            upstream = socket.create_connection(self._socks or self._gateway, timeout=NETWORK_TIMEOUT)
            self._track(upstream)
            if self._socks:
                open_socks_tunnel(upstream, *self._gateway)
            if method == b"CONNECT":
                request = [request_line, b"Host: " + target, self._auth, b"", b""]
                upstream.sendall(b"\r\n".join(request))
                response, received = read_headers(upstream)
                status = response.split(b"\r\n", 1)[0].split(b" ")
                if len(status) < 2 or status[1] != b"200":
                    raise OSError("代理网关未建立隧道")
                client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                connected = True
                self._forward(client, received)
                self._forward(upstream, body)
            else:
                ignored = {b"connection", b"proxy-authorization", b"proxy-connection"}
                kept = [h for h in headers if h.partition(b":")[0].strip().lower() not in ignored]
                request = [request_line, *kept, self._auth, b"Connection: close", b"Proxy-Connection: close", b"", body]
                self._forward(upstream, b"\r\n".join(request))
                connected = True
            self._pipe(client, upstream)
        except (OSError, ValueError):
            if not connected:
                with suppress(OSError):
                    client.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        finally:
            with self._lock:
                self._connections.discard(client)
                self._connections.discard(upstream)
            with suppress(OSError):
                client.close()
            if upstream is not None:
                with suppress(OSError):
                    upstream.close()

    def _forward(self, destination, data) -> None:
        if data:
            destination.sendall(data)
            with self._lock:
                self.bytes_total += len(data)

    def _pipe(self, client, upstream) -> None:
        destinations = {client: upstream, upstream: client}
        while destinations and not self._closed.is_set():
            readers, _, _ = select(tuple(destinations), [], [], IDLE_TIMEOUT)
            if not readers:
                return
            for reader in readers:
                destination = destinations[reader]
                data = reader.recv(BUFFER_SIZE)
                if data:
                    self._forward(destination, data)
                else:
                    destinations.pop(reader)
                    with suppress(OSError):
                        destination.shutdown(socket.SHUT_WR)
