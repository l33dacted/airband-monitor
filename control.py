"""Keys and signals, for telling a running monitor to do something.

The monitor reads IQ on stdin or through a FIFO, so stdin is not available for
anything else: a key has to come from the controlling terminal directly. That
works, but only sometimes, and the cases where it does not are not errors worth
stopping for. A background process group reading the terminal is sent SIGTTIN
and stops, which would freeze the run; a redirected or absent terminal has no
keys at all.

So both exist. The key is tried and falls back silently, and a signal does the
same job for anything with no terminal: cron, a script, another machine.
"""
from __future__ import annotations

import os
import signal
import sys
import threading

try:
    import termios
    import tty
except ImportError:                                   # not a POSIX terminal
    termios = tty = None


class Keys:
    """Single keystrokes from /dev/tty, on a thread.

    enabled is false whenever that cannot be done, and then nothing here does
    anything, so callers need no branches of their own.
    """

    def __init__(self):
        self.enabled = False
        self.reason = ""
        self._binds = {}
        self._fd = None
        self._saved = None
        self._stop = threading.Event()
        self._t = None
        if termios is None:
            self.reason = "no termios on this platform"
            return
        # SIGTTIN would stop the whole process the first time a background
        # process group touched the terminal. Ignoring it turns that into a
        # failed read, which this can handle.
        try:
            signal.signal(signal.SIGTTIN, signal.SIG_IGN)
        except (ValueError, OSError):
            pass
        try:
            self._fd = os.open("/dev/tty", os.O_RDONLY | os.O_NONBLOCK)
            self._saved = termios.tcgetattr(self._fd)
            tty.setcbreak(self._fd)
        except (OSError, termios.error) as exc:
            self.reason = str(exc)
            self._close()
            return
        self.enabled = True
        self._t = threading.Thread(target=self._run, name="keys", daemon=True)
        self._t.start()

    def bind(self, key, fn):
        self._binds[key] = fn

    def _run(self):
        import select
        while not self._stop.is_set():
            try:
                r, _, _ = select.select([self._fd], [], [], 0.2)
            except (OSError, ValueError):
                break
            if not r:
                continue
            try:
                data = os.read(self._fd, 16)
            except BlockingIOError:
                continue
            except OSError:
                break
            if not data:
                continue
            for ch in data.decode("utf8", "ignore"):
                fn = self._binds.get(ch.lower())
                if fn:
                    try:
                        fn()
                    except Exception:                 # noqa: BLE001
                        pass                          # a key must not end a run

    def _close(self):
        if self._fd is not None:
            if self._saved is not None:
                try:
                    termios.tcsetattr(self._fd, termios.TCSADRAIN, self._saved)
                except (OSError, termios.error):
                    pass
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None

    def stop(self):
        """Put the terminal back. Leaving cbreak set makes the shell unusable."""
        self._stop.set()
        if self._t is not None:
            self._t.join(timeout=1.0)
        self._close()
        self.enabled = False


def on_signal(fn, sig=signal.SIGUSR1):
    """Run fn on a signal, for when there is no terminal to press a key on."""
    def handler(_signum, _frame):
        try:
            fn()
        except Exception:                             # noqa: BLE001
            pass
    try:
        signal.signal(sig, handler)
        return True
    except (ValueError, OSError):
        return False                                  # not the main thread
