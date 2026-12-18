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

    Arrow and page keys arrive as escape sequences, not as characters, and are
    delivered under the names below. Feeding them through character by
    character was worse than ignoring them: an up arrow is ESC [ A, so it fired
    whatever was bound to "[" and then dropped the "A", which meant pressing up
    to scroll back scrolled forward instead and looked like nothing happening.
    """

    # The final byte decides; both the normal and the application-cursor form
    # of each arrow are here because a terminal may send either.
    SEQS = {
        "[A": "up", "OA": "up", "[B": "down", "OB": "down",
        "[C": "right", "OC": "right", "[D": "left", "OD": "left",
        "[5~": "pgup", "[6~": "pgdn",
        "[H": "home", "OH": "home", "[1~": "home",
        "[F": "end", "OF": "end", "[4~": "end",
    }
    SEQ_MAX = 6

    def __init__(self):
        self.enabled = False
        self.reason = ""
        self._binds = {}
        self._fd = None
        self._saved = None
        self._stop = threading.Event()
        self._t = None
        self._pending = ""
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
            self._pending += data.decode("utf8", "ignore")
            for name in self._drain():
                # Exact first, then case-folded: shift is how a pair of keys
                # moves a setting both ways, and folding everything down meant
                # an upper-case bind could never fire.
                fn = self._binds.get(name) or self._binds.get(name.lower())
                if fn:
                    try:
                        fn()
                    except Exception:                 # noqa: BLE001
                        pass                          # a key must not end a run

    def _drain(self):
        """Names for everything complete in the buffer, longest match first.

        A read can split an escape sequence, so an incomplete one is left in
        the buffer for the next read rather than guessed at. Anything that
        cannot become a sequence is dropped on the spot, because otherwise one
        stray escape would swallow every key typed after it.
        """
        out = []
        while self._pending:
            ch = self._pending[0]
            if ch != "\x1b":
                out.append(ch)
                self._pending = self._pending[1:]
                continue
            rest = self._pending[1:]
            if not rest:
                return out                       # wait: it may still arrive
            hit = None
            for seq, name in self.SEQS.items():
                if rest.startswith(seq):
                    hit = (seq, name)
                    break
            if hit:
                out.append(hit[1])
                self._pending = rest[len(hit[0]):]
                continue
            if rest[0] not in "[O":
                self._pending = rest             # a bare escape: drop it
                continue
            if len(rest) < self.SEQ_MAX and not rest[-1].isalpha() and rest[-1] != "~":
                return out                       # still coming
            # A sequence this does not know. Swallow it whole rather than
            # letting its bracket and letter arrive as two keystrokes.
            end = 1
            while end < len(rest) and rest[end] not in "~" and not rest[end].isalpha():
                end += 1
            self._pending = rest[min(end + 1, len(rest)):]
        return out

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


class RadioControl:
    """Commands for a bladeRF that is already running, down a FIFO.

    bladeRF-cli goes on reading its stdin while rx runs, so a line written
    there changes the live stream: the gain and the analogue filter can be
    moved without stopping and restarting the radio, which costs five seconds
    and a hole in the recording. Anything else it cannot do -- the sample rate
    and the frame size are fixed once the pipeline is built.

    enabled is false when there is no FIFO to write to, so callers need no
    branches of their own, and a write that fails is dropped rather than
    raised: a key must not end a run.
    """

    GAINS = (-16, 60)           # the bladeRF 2.0's own range, in dB
    FILTERS = (200e3, 400e3, 600e3, 1e6, 1.5e6, 2e6, 3e6, 5e6, 8e6,
               12e6, 18e6, 20e6, 28e6, 40e6, 56e6)

    def __init__(self, path, gain, bandwidth):
        self.path = path
        self.gain = gain
        self.bandwidth = bandwidth
        # Not "and os.path.exists(path)": the launcher starts the monitor
        # before it starts the radio, so the FIFO is not there yet when this
        # is built. Whether it can be written to is settled at the first
        # write, by which time the radio has been running for seconds.
        self.enabled = bool(path)
        self.failed = ""
        self._fd = None

    def _send(self, line):
        # The fd is kept open, not reopened a command at a time: closing it
        # gives the reader EOF, and the reader is bladeRF-cli, which would
        # take that as the end of the session and stop the radio.
        if not self.enabled:
            return False
        if self._fd is None:
            try:
                self._fd = os.open(self.path, os.O_WRONLY | os.O_NONBLOCK)
            except OSError as exc:
                self.failed = str(exc)
                return False
        try:
            os.write(self._fd, (line + "\n").encode())
            return True
        except OSError as exc:
            self.failed = str(exc)
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None
            return False

    def close(self):
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None

    def set_gain(self, db):
        db = max(self.GAINS[0], min(self.GAINS[1], db))
        if self._send("set gain rx1 %d" % round(db)):
            self.gain = float(round(db))
        return self.gain

    def step_gain(self, by):
        base = 30.0 if self.gain != self.gain else self.gain
        return self.set_gain(base + by)

    def set_bandwidth(self, hz):
        if self._send("set bandwidth rx1 %d" % round(hz)):
            self.bandwidth = float(round(hz))
        return self.bandwidth

    def step_bandwidth(self, up):
        """The next filter along, from the widths the part actually offers."""
        cur = self.bandwidth
        if cur != cur:                                    # nan: nothing known
            return cur
        if up:
            nxt = [w for w in self.FILTERS if w > cur * 1.01]
            return self.set_bandwidth(nxt[0]) if nxt else cur
        nxt = [w for w in self.FILTERS if w < cur * 0.99]
        return self.set_bandwidth(nxt[-1]) if nxt else cur
