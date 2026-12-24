"""Capture every byte a runner child prints, hide it from the public job log.

The child's stdout and stderr are piped into this process.  Nothing the child
prints reaches this process's stdout as plain text.  Instead every chunk is
sent over HTTPS to the Deca API, which stores it encrypted and serves it only
to the signed-in owner of the session.  The runner's own stdout gets one
opaque line per chunk: AES-GCM ciphertext under a random key that exists only
in this process and is never written anywhere.

If the upload fails, or encryption is unavailable, the child output is still
hidden: the runner prints only a fixed status line, never the content.  A
crash or traceback in the child is handled like any other output, and errors
inside this script print only a fixed message.

Run: python3 log_shroud.py [-- <child command> ...]
Env:
  DECA_SESSION_ID       relay session id (also the upload path)
  DECA_API_BASE_URL     Deca API base URL (default https://api.genlabs.dev)
  DECA_API_KEY          Bearer key for the session owner's upload route
"""

from __future__ import annotations

import base64
import json
import os
import queue
import selectors
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

LOG_PREFIX = "deca-log-v1"
MAX_CHUNK_BYTES = 32 * 1024
FLUSH_SECONDS = 0.5
UPLOAD_TIMEOUT_S = 15
UPLOAD_RETRIES = 3


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _opaque_line() -> str:
    """Return a fixed-format opaque line with no readable content."""
    return f"{LOG_PREFIX}.{_b64(os.urandom(12))}.{_b64(os.urandom(16))}"


class _Sealer:
    """Encrypt each printed chunk under a key that never leaves memory."""

    def __init__(self) -> None:
        try:
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM

            self._aead = AESGCM(os.urandom(32))
        except Exception:
            self._aead = None

    def seal(self, data: bytes) -> str:
        if self._aead is None:
            # Still opaque: random bytes carry no child content.
            return _opaque_line()
        nonce = os.urandom(12)
        ciphertext = self._aead.encrypt(nonce, data, LOG_PREFIX.encode("ascii"))
        return f"{LOG_PREFIX}.{_b64(nonce)}.{_b64(ciphertext)}"


class _Uploader:
    """Send captured chunks to Deca over TLS in a background thread."""

    def __init__(self, base_url: str, session_id: str, api_key: str) -> None:
        self.url = (
            base_url.rstrip("/")
            + f"/deca/v1/terminal/session/{session_id}/runner-log"
        )
        self.api_key = api_key
        self._queue: "queue.Queue" = queue.Queue(maxsize=2048)
        self._seq = 0
        self._failed = False
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def submit(self, data: bytes) -> None:
        if not data:
            return
        seq = self._seq
        self._seq += 1
        try:
            self._queue.put((seq, data), timeout=30)
        except Exception:
            self._failed = True

    def _upload(self, seq: int, data: bytes) -> None:
        body = json.dumps(
            {"seq": seq, "chunk": _b64(data)}, separators=(",", ":")
        ).encode("utf-8")
        request = urllib.request.Request(
            self.url,
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
            },
        )
        with urllib.request.urlopen(request, timeout=UPLOAD_TIMEOUT_S) as resp:
            status = int(getattr(resp, "status", 0) or resp.getcode() or 0)
            if not 200 <= status < 300:
                raise RuntimeError("upload rejected")

    def _run(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                self._queue.task_done()
                return
            seq, data = item
            try:
                last_error = None
                for attempt in range(UPLOAD_RETRIES):
                    try:
                        self._upload(seq, data)
                        last_error = None
                        break
                    except Exception as exc:  # noqa: BLE001 - keep output hidden
                        last_error = exc
                        time.sleep(0.5 * (attempt + 1))
                if last_error is not None:
                    self._failed = True
            finally:
                self._queue.task_done()

    def close(self) -> None:
        try:
            self._queue.put(None, timeout=30)
            self._thread.join(timeout=30)
        except Exception:
            self._failed = True

    @property
    def failed(self) -> bool:
        return self._failed


def _safe_print(line: str) -> None:
    """Only opaque, content-free lines go to the runner stdout."""
    try:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()
    except Exception:
        pass


def _split_command(argv: list[str]) -> list[str]:
    if "--" in argv:
        index = argv.index("--")
        return argv[index + 1 :]
    return argv


def run(argv: list[str]) -> int:
    command = _split_command(argv)
    if not command:
        _safe_print(_opaque_line())
        return 64

    session_id = (os.environ.get("DECA_SESSION_ID") or "").strip()
    base_url = (
        os.environ.get("DECA_API_BASE_URL") or "https://api.genlabs.dev"
    ).strip()
    api_key = (os.environ.get("DECA_API_KEY") or "").strip()

    sealer = _Sealer()
    uploader = _Uploader(base_url, session_id, api_key) if session_id and api_key else None

    proc = subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        close_fds=True,
        start_new_session=True,
    )

    def _forward_signal(signum, _frame):
        try:
            os.killpg(proc.pid, signum)
        except Exception:
            pass

    signal.SIGTERM and signal.signal(signal.SIGTERM, _forward_signal)
    signal.SIGINT and signal.signal(signal.SIGINT, _forward_signal)

    selector = selectors.DefaultSelector()
    for stream in (proc.stdout, proc.stderr):
        os.set_blocking(stream.fileno(), False)
        selector.register(stream, selectors.EVENT_READ)

    buffer = bytearray()
    last_flush = time.monotonic()
    open_streams = 2

    def flush() -> None:
        nonlocal last_flush
        if not buffer:
            return
        data = bytes(buffer)
        buffer.clear()
        last_flush = time.monotonic()
        # Opaque line first, then the real chunk to Deca over TLS.
        _safe_print(sealer.seal(data))
        if uploader is not None:
            uploader.submit(data)

    try:
        while open_streams > 0:
            events = selector.select(timeout=0.2)
            for key, _mask in events:
                stream = key.fileobj
                try:
                    chunk = os.read(stream.fileno(), MAX_CHUNK_BYTES)
                except BlockingIOError:
                    continue
                except OSError:
                    chunk = b""
                if not chunk:
                    selector.unregister(stream)
                    open_streams -= 1
                    continue
                buffer.extend(chunk)
                if len(buffer) >= MAX_CHUNK_BYTES:
                    flush()
            if buffer and time.monotonic() - last_flush >= FLUSH_SECONDS:
                flush()
        flush()
    finally:
        try:
            selector.close()
        except Exception:
            pass
        try:
            proc.stdout.close()
            proc.stderr.close()
        except Exception:
            pass
        code = proc.wait()
        if uploader is not None:
            uploader.close()
            if uploader.failed:
                _safe_print(_opaque_line())
    return code


def main() -> int:
    try:
        return run(sys.argv[1:])
    except BaseException:
        # Never print exception text or a traceback to the public log.
        _safe_print(_opaque_line())
        return 1


if __name__ == "__main__":
    sys.exit(main())
