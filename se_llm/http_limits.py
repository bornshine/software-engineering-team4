"""Bound buffered HTTP bodies and local gateway queue time."""
from contextlib import contextmanager
from http.client import IncompleteRead
import socket
import threading
import time

# JSON/SSE buffers, including base64 images. Execution bridges may carry archives.
MAX_BODY_BYTES = 32 * 1024 * 1024
MAX_BRIDGE_BYTES = 128 * 1024 * 1024


def read_body(response, timeout, limit=MAX_BODY_BYTES):
    deadline = time.monotonic() + timeout
    # read1 returns after one buffered read. A chunk header/trailer can itself
    # trickle indefinitely, so interrupt the underlying HTTP socket at deadline.
    stream = getattr(response, "fp", None)
    if hasattr(stream, "fp"):  # HTTPError wraps HTTPResponse
        stream = stream.fp
    sock = getattr(getattr(stream, "raw", None), "_sock", None)
    timer = None
    if isinstance(sock, socket.socket):
        def interrupt():
            try:
                sock.shutdown(socket.SHUT_RD)
            except OSError:
                pass

        timer = threading.Timer(timeout, interrupt)
        timer.daemon = True
        timer.start()
    data = bytearray()
    read = response.read1 if hasattr(type(response), "read1") else response.read
    try:
        while time.monotonic() < deadline:
            try:
                chunk = read(min(65536, limit + 1 - len(data)))
            except IncompleteRead as exc:
                if time.monotonic() >= deadline:
                    break
                if len(data) + len(exc.partial) > limit:
                    raise ConnectionError("HTTP response exceeds byte limit") from exc
                raise IncompleteRead(bytes(data) + exc.partial, exc.expected) from exc
            if time.monotonic() >= deadline:
                break
            if not chunk:
                if isinstance(getattr(response, "length", None), int) and response.length > 0:
                    raise IncompleteRead(bytes(data), response.length)
                return bytes(data)
            data.extend(chunk)
            if len(data) > limit:
                raise ConnectionError("HTTP response exceeds byte limit")
        raise TimeoutError("HTTP response deadline exceeded")
    finally:
        if timer:
            timer.cancel()


@contextmanager
def gateway_slot(get_semaphore, timeout):
    deadline = time.monotonic() + timeout
    while True:
        sem = get_semaphore()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("local gateway queue deadline exceeded")
        if sem.acquire(timeout=min(remaining, 0.25)):
            if sem is get_semaphore():
                break
            sem.release()
    try:
        yield
    finally:
        sem.release()
