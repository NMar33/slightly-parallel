"""Give each pywinpty instance a process lifetime, including its native handles."""

from __future__ import annotations

import multiprocessing as mp
import threading
from multiprocessing.connection import Connection

import psutil

from . import conpty
from .termlib import InputWrite, foreground_of_pid


def _serve(control: Connection, output: Connection, argv: list[str], cwd: str,
           cols: int, rows: int, env: dict[str, str]) -> None:
    with control, output:
        try:
            terminal = conpty.ConPty(argv, cwd, cols, rows, env)
        except Exception as exc:
            control.send((0, str(exc)))
            return

        def pump() -> None:
            try:
                while data := terminal.read(batch_bytes=conpty.PTY_READ_BATCH_BYTES):
                    output.send_bytes(data)
            except (EOFError, OSError):
                pass
            finally:
                output.close()

        try:
            control.send((terminal.pid, ""))
            threading.Thread(target=pump, name="sp-conpty-pump", daemon=True).start()
            while True:
                command, arg = control.recv()
                if command == "write":
                    control.send(terminal.write(arg))
                elif command == "resize":
                    terminal.resize(*arg)
        except (EOFError, OSError):
            pass
        finally:
            terminal.kill()


class HostedConPty:
    def __init__(self, argv: list[str], cwd: str, cols: int, rows: int, env: dict[str, str]):
        ctx = mp.get_context("spawn")
        self.control, child_control = ctx.Pipe()
        self.output, child_output = ctx.Pipe(duplex=False)
        self._lock = threading.Lock()
        self._lifecycle = threading.Lock()
        self._closed = False
        self._released = False
        self._proc = ctx.Process(target=_serve, daemon=True,
                                 args=(child_control, child_output, argv, cwd, cols, rows, env))
        try:
            try:
                self._proc.start()
            finally:
                child_control.close()
                child_output.close()
            self.pid, error = self.control.recv()
            if error:
                raise OSError(error)
            try:
                self._shell = psutil.Process(self.pid)
            except psutil.NoSuchProcess:
                self._shell = None
        except BaseException:
            self.kill()
            self.release()
            raise

    def read(self) -> bytes:
        try:
            return self.output.recv_bytes()
        except (EOFError, OSError):
            # This reader owns the last output byte. Retire the host here
            # even when no client makes another request after shell exit.
            self.release()
            return b""

    def write(self, data: bytes) -> InputWrite:
        with self._lock:
            if self._closed:
                return "failed"
            try:
                self.control.send(("write", data))
                return self.control.recv()
            except (EOFError, OSError):
                return "uncertain"

    def resize(self, cols: int, rows: int) -> None:
        with self._lock:
            if not self._closed:
                try:
                    self.control.send(("resize", (cols, rows)))
                except OSError:
                    pass

    def alive(self) -> bool:
        return not self._closed and self._shell is not None and self._shell.is_running()

    def foreground(self, children: dict[int, list[int]] | None = None) -> str:
        return foreground_of_pid(self.pid, children)

    def kill(self) -> None:
        with self._lifecycle:
            self._kill_locked()

    def _kill_locked(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._proc.pid and self._proc.is_alive():
            conpty.kill_tree(self._proc.pid)
            if self._proc.is_alive():
                self._proc.terminate()

    def release(self) -> None:
        with self._lifecycle:
            if self._released:
                return
            self._kill_locked()
            self.output.close()
            # Killing first wakes a writer waiting for the host's reply.
            with self._lock:
                self.control.close()
            if self._proc.pid:
                self._proc.join()
            self._proc.close()
            self._released = True
