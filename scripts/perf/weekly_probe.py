"""Count Python PTY executor threads inside the private weekly server."""
import os
import socket
import threading
from pathlib import Path

from backend.server import app as app


def serve_readers():
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(Path(os.environ["HOME"]) / "readers.sock"))
        listener.listen(2)
        while True:
            conn, _ = listener.accept()
            with conn:
                readers = sum(t.name.startswith("pty_") for t in threading.enumerate())
                try:
                    conn.sendall(f"{os.getpid()} {readers}\n".encode())
                except OSError:
                    continue


threading.Thread(target=serve_readers, name="weekly-reader-probe", daemon=True).start()
