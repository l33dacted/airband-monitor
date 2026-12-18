"""A fixed panel at the top of the terminal, with the log scrolling below it.

A run prints a line whenever something happens, which is the right record to
keep and the wrong thing to watch: the state you want while listening is not
in any one line but spread over the last twenty, and by the time a long run has
scrolled you cannot see whether the squelch is open, whether the radio is
keeping up, or how loud the channel is.

So the state goes in a panel that is rewritten in place, and the log keeps
scrolling underneath it. This is done with the terminal's own scrolling region:
rows 1..h are left alone and everything else scrolls, so an ordinary print
lands below the panel without the panel having to redraw.

Nothing here is required. Without a terminal, in a window too short to split,
or with --no-dashboard, every call is a no-op and the log is all there is,
which is what a pipe or a log file wants anyway.
"""
from __future__ import annotations

import math
import re
import collections
import shutil
import sys
import time

CSI = "\033["
OFF, DIM, BOLD = CSI + "0m", CSI + "2m", CSI + "1m"
GREEN, YELLOW, RED, CYAN, WHITE = (CSI + c + "m" for c in
                                   ("32", "33", "31", "36", "37"))
# The bright half of the palette, for the few things that should be read
# before anything else on the panel, and a blue for the rules so the frame
# stops competing with what is inside it.
BGREEN, BYELLOW, BCYAN, BBLUE, BMAG = (CSI + c + "m" for c in
                                       ("92", "93", "96", "94", "95"))
LABEL = CSI + "38;5;245m"      # field names: present, not loud
RULE = CSI + "38;5;240m"       # the box itself, quieter than the text
ANSI = re.compile(r"\033\[[0-9;?]*[a-zA-Z]")
BLOCKS = " \u2581\u2582\u2583\u2584\u2585\u2586\u2587\u2588"

TL, TR, BL, BR = "\u256d", "\u256e", "\u2570", "\u256f"
H, V = "─", "│"
LT, RT, TT, BT, X = "├", "┤", "┬", "┴", "┼"


_KEEP = (set(BLOCKS)
         | set("\u250c\u2510\u2514\u2518\u2500\u2502\u251c\u2524\u252c\u2534\u253c")
         | set("\u256d\u256e\u2570\u256f\u2574\u2575\u2576\u2577\u00b7\u25ac\u2026")
         | {chr(0x2800 + i) for i in range(256)})


def _safe(s, limit=64):
    """Text from outside, made fit to put in a cell.

    A panel laid out by counting characters is broken by any character that is
    not one column wide, and the strings that come from elsewhere are exactly
    the ones that might be: an audio device named by its maker, a path the
    user chose. Anything outside printable ASCII and the drawing characters is
    replaced rather than measured.
    """
    s = str(s)
    out = []
    for c in s[:limit]:
        if c in _KEEP or (32 <= ord(c) < 127):
            out.append(c)
        else:
            out.append("?")
    return "".join(out)


def _vis(s):
    """Length on screen, which is not len() once there are colours in it."""
    return len(ANSI.sub("", s))


def _fit(s, n):
    """Pad or cut to n visible columns, keeping the colours intact."""
    v = _vis(s)
    if v <= n:
        return s + " " * (n - v)
    # Cutting has to walk the string, because a slice can land inside an
    # escape and emit half a sequence.
    out, seen = [], 0
    i = 0
    while i < len(s) and seen < n:
        m = ANSI.match(s, i)
        if m:
            out.append(m.group(0))
            i = m.end()
            continue
        out.append(s[i])
        seen += 1
        i += 1
    return "".join(out) + OFF


# -- the log below the panel -------------------------------------------------
#
# The panel and the log are one object on the screen, so they are drawn in one
# alphabet. Every line carries a two-column gutter saying what kind of line it
# is, which lets the eye find the detections in a scroll of progress reports
# without reading any of them.

COLOUR = True

KINDS = {
    "info":    (DIM, "\u00b7"),      # setup, and anything said once
    "event":   (GREEN, "\u25b8"),    # a detection
    "capture": (CYAN, "\u25c6"),     # something written to disk
    "rec":     (RED, "\u25cf"),      # recording started or stopped
    "warn":    (YELLOW, "!"),
    "error":   (RED, "\u2715"),
    "head":    (BOLD, "\u2500"),     # a segment, or the end of one
}


def use_colour(on):
    """Colour belongs on a terminal. A log file should stay a log file."""
    global COLOUR
    COLOUR = bool(on)


def line(kind, text, cont=False):
    """One log line: gutter, then the text.

    `cont` marks a line that continues the one above, so a wrapped sentence or
    a sub-point is indented under its parent instead of claiming a mark of its
    own.
    """
    colour, mark = KINDS.get(kind, KINDS["info"])
    if cont:
        mark = " "
    if not COLOUR:
        return " %s %s" % (mark, text)
    body = text if kind not in ("warn", "error") else colour + text + OFF
    return " %s%s%s %s" % (colour, mark, OFF, body)


def rule(text, width=None):
    """A segment marker: the text, then a rule to the edge of the panel."""
    width = width or min(max(shutil.get_terminal_size((80, 24)).columns, 40), 112)
    pad = max(width - len(text) - 4, 0)
    if not COLOUR:
        return " %s %s %s" % (KINDS["head"][1], text, H * pad)
    return (" %s%s%s %s%s %s%s" % (DIM, H, OFF, BOLD, text, OFF,
                                   DIM + H * pad + OFF))


def _field(label, value, width, lw=13):
    return _fit("%s%s%s : %s" % (DIM, label.rjust(lw), OFF, value), width)


def _hz(v):
    """A frequency as something short enough for a three-column field."""
    try:
        v = float(v)
    except (TypeError, ValueError):
        return "?"
    if v != v or v <= 0:
        return "?"
    if v >= 1e6:
        return ("%.4g MHz" % (v / 1e6))
    if v >= 1e3:
        return ("%.4g kHz" % (v / 1e3))
    return "%.0f Hz" % v


def _hms(seconds):
    """Hours only when there are any: a run of four minutes should not spend
    three columns saying it is not four hours."""
    seconds = int(max(seconds, 0))
    h, m, sec = seconds // 3600, seconds % 3600 // 60, seconds % 60
    return "%d:%02d:%02d" % (h, m, sec) if h else "%02d:%02d" % (m, sec)


def _ms(seconds):
    return "%02d:%04.1f" % (int(seconds) // 60, seconds % 60)


def _bar(frac, width):
    """A meter drawn in the same alphabet as the traces beneath it.

    The eighth-blocks give the bar a fractional last cell, so a slow change
    moves something instead of waiting to cross a whole column.
    """
    frac = 0.0 if frac != frac else max(0.0, min(1.0, frac))
    exact = frac * width
    whole = int(exact)
    part = int((exact - whole) * 8)
    out = "\u2588" * whole
    if whole < width and part:
        out += BLOCKS[part]
        whole += 1
    return out + DIM + "\u2591" * (width - whole) + OFF


def _spark(values, width, lo, hi, colour=None, mark=None):
    """One row of block characters, each column the largest value under it.

    The largest rather than the mean: a single channel carrying a signal is one
    column in eighty, and averaging it with its neighbours is exactly how it
    would stop being visible.
    """
    if not len(values) or width <= 0:
        return " " * max(width, 0)
    out = []
    n = len(values)
    span = max(hi - lo, 1e-9)
    for i in range(width):
        a = i * n // width
        b = max((i + 1) * n // width, a + 1)
        # max() over a slice holding a NaN returns whichever it met first, so
        # they are dropped rather than compared.
        chunk = [x for x in values[a:b] if x == x]
        v = max(chunk) if chunk else lo
        k = int(round((v - lo) / span * (len(BLOCKS) - 1)))
        k = max(0, min(len(BLOCKS) - 1, k))
        ch = BLOCKS[k]
        if colour and mark is not None and v >= mark:
            out.append(colour + ch + OFF)
        else:
            out.append(ch)
    return "".join(out)


def _tally(items, width, live=(), more=0):
    """The busiest channels as one line: "xxx.xxx0 x14".

    Watching 800 channels, the question is which of them carry anything, and
    that is a short list however long the run. The ones transmitting right now
    come first and are marked, because they are the only ones that could still
    be listened to.

    Returns (text, consumed). The caller needs the count: slicing the list by
    a guess at how many fit drops whichever entries fell between the guess and
    the width, and they disappear from the summary without trace.
    """
    if not items and not more:
        return DIM + "nothing yet" + OFF, 0
    live = set(live)
    parts, used, took = [], 0, 0
    for mhz, count in items:
        txt = "%.4f x%d" % (mhz, count)
        if parts and used + 2 + len(txt) > width:
            break
        used += (2 if parts else 0) + len(txt)
        parts.append((GREEN + BOLD + txt + OFF) if mhz in live else txt)
        took += 1
    # Only what the caller says is left over, never what did not fit here:
    # the caller is laying out several rows and decides which one carries the
    # count. Adding it here put a tag on every row.
    left = more
    if left > 0:
        tag = "+%d" % left
        while parts and used + 2 + len(tag) > width:
            # Drop a whole entry rather than let the count overrun the row,
            # and count what was dropped so the number stays true.
            dropped = parts.pop()
            used -= len(ANSI.sub("", dropped)) + (2 if parts else 0)
            took -= 1
            left += 1
            tag = "+%d" % left
        if used + 2 + len(tag) <= width:
            parts.append(DIM + tag + OFF)
    return "  ".join(parts), took


def _spark_rows(values, width, rows, lo, hi, colour=None, mark=None,
                gutter=0, label_hi="", label_lo="", grid=0):
    """A trace `rows` cells tall: `rows * 8` steps instead of 8.

    One row of blocks has eight levels, which over a 25 dB scale is a step of
    about 3 dB: the whole detection threshold fits inside one block, so a
    signal either shows or does not. Stacking rows multiplies the resolution
    without changing the data, and the shape of a transmission becomes
    readable rather than merely present.

    Returned top row first. `gutter` reserves columns on the left for the
    scale, which is what makes the extra height mean anything.
    """
    rows = max(1, rows)
    plot = max(width - gutter, 1)
    per = len(BLOCKS) - 1
    steps = rows * per
    span = max(hi - lo, 1e-9)
    n = len(values)
    cols = []
    for i in range(plot):
        if not n:
            cols.append(0)
            continue
        a = i * n // plot
        b = max((i + 1) * n // plot, a + 1)
        chunk = [x for x in values[a:b] if x == x]
        v = max(chunk) if chunk else lo
        cols.append(max(0, min(steps, int(round((v - lo) / span * steps)))))
    mk = None
    if mark is not None:
        mk = max(0, min(steps, int(round((mark - lo) / span * steps))))
    out = []
    for r in range(rows):                        # r = 0 is the top row
        floor = (rows - 1 - r) * per
        cells = [BLOCKS[max(0, min(per, k - floor))] for k in cols]
        if grid:
            # Verticals to read the trace against, drawn only where the trace
            # itself is not: a gridline over the data would be read as data.
            body = "".join(
                (DIM + "\u00b7" + OFF + (colour or "")
                 if (c == " " and i % grid == 0) else c)
                for i, c in enumerate(cells))
            body = (colour or "") + body + OFF
        else:
            body = "".join(cells)
            if colour:
                body = colour + body + OFF
        if gutter:
            tag = label_hi if r == 0 else (label_lo if r == rows - 1 else "")
            # A tick where the threshold falls, so the height can be read
            # against the one number that decides whether audio is let out.
            edge = "\u2524" if (mk is not None and floor < mk <= floor + per) else "\u00b7"
            out.append(DIM + ("%*s" % (max(gutter - 2, 0), tag))[:max(gutter - 2, 0)]
                       + edge + OFF + " " + body)
        else:
            out.append(body)
    return out


def _grid(width, every=10, start=0):
    """The dotted verticals a chart is read against."""
    row = [" "] * max(width, 0)
    for i in range(start, width, max(every, 1)):
        row[i] = "\u00b7"
    return "".join(row)


# Braille gives a cell four dots tall and two across, so a trace drawn with it
# has eight times the vertical resolution of a block character and twice the
# horizontal. That is the difference between a bar chart and a line: the shape
# of a transmission becomes something you read rather than something you infer.
#
#   dot 1 4
#       2 5
#       3 6
#       7 8
BRAILLE_DOT = ((0x01, 0x02, 0x04, 0x40), (0x08, 0x10, 0x20, 0x80))


def _line_rows(values, width, rows, lo, hi, colour=None, mark=None,
               gutter=0, label_hi="", label_lo="", grid=0):
    """A trace as a thin line, `rows` cells tall. Returned top row first."""
    rows = max(1, rows)
    plot = max(width - gutter, 1)
    dx, dy = plot * 2, rows * 4
    span = max(hi - lo, 1e-9)
    vals = [v for v in values if v == v]

    cell = [[0] * plot for _ in range(rows)]
    prev = None
    for i in range(dx):
        if not vals:
            break
        a = i * len(vals) // dx
        b = max((i + 1) * len(vals) // dx, a + 1)
        chunk = vals[a:b]
        v = sum(chunk) / len(chunk)
        y = int(round((v - lo) / span * (dy - 1)))
        y = max(0, min(dy - 1, y))
        # Draw from the last point to this one, so the line stays joined
        # where it climbs or falls faster than one dot a column.
        lo_y, hi_y = (y, y) if prev is None else (min(prev, y), max(prev, y))
        prev = y
        for yy in range(lo_y, hi_y + 1):
            r = rows - 1 - (yy // 4)
            cell[r][i // 2] |= BRAILLE_DOT[i % 2][3 - (yy % 4)]

    mk = None
    if mark is not None:
        mk = max(0, min(dy - 1, int(round((mark - lo) / span * (dy - 1)))))
    out = []
    for r in range(rows):
        body = "".join(chr(0x2800 + c) if c else " " for c in cell[r])
        if grid:
            body = "".join(
                (DIM + "\u00b7" + OFF + (colour or "")
                 if (ch == " " and i % grid == 0) else ch)
                for i, ch in enumerate(body))
        if colour:
            body = colour + body + OFF
        if gutter:
            tag = label_hi if r == 0 else (label_lo if r == rows - 1 else "")
            top = (rows - 1 - r) * 4
            edge = "\u2524" if (mk is not None and top <= mk < top + 4) else "\u00b7"
            out.append(DIM + ("%*s" % (max(gutter - 2, 0), tag))[:max(gutter - 2, 0)]
                       + edge + OFF + " " + body)
        else:
            out.append(body)
    return out


def _time_axis(span_s, width, every=13):
    """A tick row counting back from now, in seconds."""
    row = [" "] * width
    if width <= 0 or span_s <= 0:
        return "".join(row)
    # Short spans put several ticks on the same second, which reads as a
    # stutter. Spread them until each one is a different number.
    while every < width and span_s * every / max(width - 1, 1) < 1.0:
        every *= 2
    for i in range(0, width, every):
        back = span_s * (width - 1 - i) / max(width - 1, 1)
        lab = "\u2514-%ds" % round(back) if back else "\u2514now"
        for j, c in enumerate(lab):
            if i + j < width:
                row[i + j] = c
    return "".join(row)


def _axis(lo_hz, hi_hz, width, every=11):
    """A tick row under the spectrum, labelled in MHz.

    How many decimals depends on the span: whole MHz across the airband, but
    across two megahertz of a single amateur band every tick would read the
    same number, which is worse than no axis at all.
    """
    row = [" "] * width
    if hi_hz <= lo_hz or width <= 0:
        return "".join(row)
    span_mhz = (hi_hz - lo_hz) / 1e6
    while True:
        step = span_mhz * every / max(width - 1, 1)
        places = 0 if step >= 1 else (1 if step >= 0.1 else
                                      (2 if step >= 0.01 else 3))
        # Widen the spacing until the labels fit beside each other.
        if every >= len("\u2514%.*f" % (places, hi_hz / 1e6)) + 2 or every >= width:
            break
        every *= 2
    for i in range(0, width, every):
        f = lo_hz + (hi_hz - lo_hz) * i / max(width - 1, 1)
        lab = "\u2514%.*f" % (places, f / 1e6)
        for j, c in enumerate(lab):
            if i + j < width:
                row[i + j] = c
    return "".join(row)


class Dashboard:
    """Rewrites a panel in place above a scrolling log."""

    # (rows, trace_rows, traces): the panel in each size it will draw itself,
    # tallest first. Only the traces grow, because everything else is one line
    # of text that gains nothing from a second.
    # Four rows taller than before, for the SET block. The shortest tiers drop
    # it rather than grow: on a twelve-row panel the readings are the panel.
    TIERS = ((25, 3, 2), (23, 2, 2), (21, 1, 2), (19, 1, 1), (12, 1, 0))
    HEIGHT = 25
    SET_ROWS = 19          # at or above this tier the settings are shown
    MIN_COLS = 78
    RIGHT = 40

    def __init__(self, enabled=True, stream=None, min_interval=0.1):
        self._log = collections.deque(maxlen=self.LOG_KEEP)
        self._scroll = 0
        self._body = 10
        self.stream = stream or sys.stdout
        self.enabled = bool(enabled) and self.stream.isatty()
        self.min_interval = min_interval
        self._last = 0.0
        self._fails = 0
        self.last_error = None
        self._rows = self._cols = 0
        self.why = None
        if enabled and not self.enabled:
            self.why = "output is not a terminal"
        self.traces = 2
        self.trace_rows = 1
        self.W = self.MIN_COLS
        self.R = self.RIGHT
        self.L = self.W - 3 - self.R
        if self.enabled:
            self._measure()
        if self.enabled:
            self._install()

    # -- terminal plumbing ---------------------------------------------------

    def _measure(self):
        """Pick a panel that leaves at least four lines of log visible.

        A panel that fills the window hides the thing it is annotating, so
        rather than one fixed height there are three, and the traces are what
        goes first: they are the most pleasant part and the least load-bearing.
        """
        cols, rows = shutil.get_terminal_size((80, 24))
        if cols < self.MIN_COLS:
            self.enabled = False
            self.why = ("the window is %d columns and the panel needs %d"
                        % (cols, self.MIN_COLS))
            return False
        for height, trace_rows, traces in self.TIERS:
            if rows >= height + 4:
                self.HEIGHT, self.trace_rows, self.traces = height, trace_rows, traces
                break
        else:
            self.enabled = False
            self.why = ("the window is %d rows and the smallest panel needs %d"
                        % (rows, self.TIERS[-1][0] + 4))
            return False
        self._rows, self._cols = rows, cols
        self.W = max(self.MIN_COLS, min(cols, 112))
        self.R = self.RIGHT
        self.L = self.W - 3 - self.R
        return True

    _shown = []
    LOG_KEEP = 4000

    def log(self, text):
        """One log line, into the panel's own scrollback.

        The log used to be written straight to the terminal underneath a
        scrolling region, which meant the lines that went off the top were
        gone: a terminal does not keep what scrolls out of a region. Holding
        them here instead is what makes scrolling back possible at all.
        """
        if not self.enabled:
            print(text, flush=True)
            return
        self._log.append(text)
        if self._scroll:
            # Reading back: hold the view where it was put rather than
            # dragging it along with every new line.
            self._scroll = min(self._scroll + 1, max(0, len(self._log) - 1))

    def scroll(self, by):
        """Move the log window. Positive is back into the past."""
        if not self.enabled:
            return
        self._scroll = max(0, min(len(self._log), self._scroll + by))

    def scroll_end(self):
        self._scroll = 0

    def scroll_page(self, sign):
        """A screenful of the log, whatever that is in this window.

        The panel picks its own height from the window, so a page is not a
        fixed number of rows: the last drawn log height is used.
        """
        self.scroll(sign * max(1, self._body))

    def _install(self):
        w = self.stream.write
        w(CSI + "2J")                      # a clean screen to own
        w(CSI + "?25l")
        self.stream.flush()

    def close(self):
        if not self.enabled:
            return
        self.enabled = False
        w = self.stream.write
        w(CSI + "r")
        w(CSI + "?25h")
        w(CSI + "2J" + CSI + "1;1H")
        # The panel owns the screen while it runs, so the log it was holding
        # would go with it. Put it back on the terminal on the way out, where
        # it can be scrolled and copied like any other command's output.
        for ln in self._log:
            w(ln + "\n")
        self.stream.flush()

    # -- box pieces ----------------------------------------------------------

    def _top(self, left, right):
        return RULE + (TL + self._cap(left, self.L) + TT
                      + self._cap(right, self.R) + TR) + OFF

    def _mid(self, left, right):
        return RULE + (LT + self._cap(left, self.L) + (X if right else BT)
                      + self._cap(right, self.R) + RT) + OFF

    def _joinwide(self, title, note=""):
        """A full-width header that closes the two columns above it."""
        left = self._cap(title, self.L, "")
        return RULE + (LT + left + BT + self._cap("", self.R, note) + RT) + OFF

    def _wide(self, title, note=""):
        return RULE + (LT + self._cap(title, self.W - 2, note) + RT) + OFF

    def _open(self, title, note=""):
        """The panel's first rule, which has nothing above it to close."""
        return RULE + (TL + self._cap(title, self.W - 2, note) + TR) + OFF

    def _bot(self, note=""):
        inner = self.W - 2
        if note and len(note) + 6 <= inner:
            # 1 corner + fill + space + note + space + 3 rule + 1 corner
            fill = inner - len(note) - 5
            return DIM + BL + H * fill + OFF + " " + note + " " + DIM + H * 3 + BR + OFF
        return DIM + BL + H * inner + BR + OFF

    @staticmethod
    def _cap(title, width, note=""):
        """A section rule exactly `width` columns wide.

        Exactly is the whole point. A rule one column over wraps, and every row
        below it is then drawn one column across, which is how the panel comes
        apart. So the note is dropped before the title is cut, and the result is
        sliced to length whatever happened.
        """
        if width <= 0:
            return ""
        if not title and not note:
            return H * width
        left = (H + " %s " % title) if title else H
        right = (" %s " % note + H) if note else ""
        # Visible width, not len(): a title with colour in it is shorter on
        # screen than in memory, and a rule measured the wrong way leaves the
        # panel's right edge in a different column on every row.
        if _vis(left) + _vis(right) > width:
            right = ""
            if _vis(left) > width:
                left = _fit(left, width)
        fill = max(width - _vis(left) - _vis(right), 0)
        return _fit(left + H * fill + right, width)

    def _short_name(self, name):
        """A recording's name, cut to the column it has to sit in.

        The name carries the channel and the time, and the time is what
        distinguishes one file from the next, so when it will not fit it is
        the front that goes: cutting the tail leaves every row identical.
        """
        out = _safe(name, 64)
        if out.startswith("rec-"):
            out = out[4:]
        if out.endswith(".wav"):
            out = out[:-4]
        # Today's date in a file written minutes ago says nothing and costs
        # eight columns the time needs. The name on disk still carries it.
        today = time.strftime("-%Y%m%d-")
        if today in out:
            out = out.replace(today, "  ", 1)
        room = self.R - 16
        if len(out) > room > 1:
            out = "\u2026" + out[-(room - 1):]
        return out


    def _fields(self, items, width):
        """Label/value pairs across a row, each in its own share of the width.

        Every share is the same size, so the labels line up down the panel and
        a long value crowds nothing but itself.
        """
        n = max(len(items), 1)
        gap = 1
        share = max((width - gap * (n - 1)) // n, 8)
        out = []
        for i, (label, value) in enumerate(items):
            w = share if i < n - 1 else width - (share + gap) * (n - 1)
            out.append(_fit("%s%s%s %s" % (LABEL, label.ljust(8), OFF, value), w))
        return (" " * gap).join(out)

    def _pair(self, a, b, width):
        """Two label/value pairs sharing a width, k9s style.

        Each half is cut to its own share, so a long value crowds nothing but
        itself: the second label starts in the same column on every row.
        """
        width = max(width, 10)
        gap = 2
        half = (width - gap) // 2
        return (_fit("%s%s%s %s" % (LABEL, a[0].ljust(8), OFF, a[1]), half)
                + " " * gap
                + _fit("%s%s%s %s" % (DIM, b[0].ljust(8), OFF, b[1]),
                       width - half - gap))

    def _statusbar(self, left, right):
        """The bottom rule, with the keys on the right where sampler puts them."""
        inner = self.W - 2
        l = _safe(left, 40)
        r = _safe(right, 48)
        if len(l) + len(r) + 8 <= inner:
            fill = inner - len(l) - len(r) - 6
            return (DIM + BL + H + OFF + " " + l + " " + DIM + H * fill + OFF
                    + " " + r + " " + DIM + H + BR + OFF)
        return self._bot(r if len(r) + 6 <= inner else "")

    EDGE = DIM + V + OFF

    def _row(self, left, right):
        return (self.EDGE + _field(*left, width=self.L) + self.EDGE
                + _field(*right, width=self.R) + self.EDGE)

    def _full(self, text):
        return self.EDGE + _fit(" " + text, self.W - 2) + self.EDGE

    # -- drawing -------------------------------------------------------------

    def draw(self, st, force=False):
        """Redraw, and never raise: a panel is not worth a run.

        Two failures in a row turn it off for good and leave the log, which
        carries everything the panel was showing anyway.
        """
        if not self.enabled:
            return
        try:
            self._draw(st, force)
            self._fails = 0
        except Exception as exc:                      # noqa: BLE001
            self._fails = getattr(self, "_fails", 0) + 1
            if self._fails >= 2:
                self.last_error = "%s: %s" % (type(exc).__name__, exc)
                self.close()

    def _draw(self, st, force=False):
        now = time.time()
        if not force and now - self._last < self.min_interval:
            return
        self._last = now
        cols, rows = shutil.get_terminal_size((80, 24))
        if (rows, cols) != (self._rows, self._cols):
            if not self._measure():
                self.close()
                return
            self._shown = []                    # the size changed: repaint all

        lines = self._lines(st)[:self.HEIGHT]
        # The log is drawn too, from this panel's own buffer, so the rows that
        # went past can be scrolled back to. A terminal scrolling region
        # cannot do that: what leaves a region is not kept anywhere.
        lines += self._logrows(self._rows - len(lines))
        shown = getattr(self, "_shown", [])
        # Only the rows that changed. Most of the panel is still whatever it
        # was a tenth of a second ago, and rewriting all of it is what makes a
        # terminal panel flicker: the eye catches the erase, not the draw.
        out = []
        for i, line in enumerate(lines):
            if i < len(shown) and shown[i] == line:
                continue
            # Erase after writing rather than before, so there is never a
            # moment where the row is blank, and only to the right of the
            # text, so a window wider than the panel is left alone.
            out.append(CSI + "%d;1H" % (i + 1) + line + CSI + "0K")
        self._shown = lines
        if not out:
            return
        # One write, with the cursor parked and hidden: the whole panel
        # changes between two screen refreshes instead of row by row.
        self.stream.write("\0337" + CSI + "?25l" + "".join(out)
                          + "\0338" + CSI + "?25h")
        self.stream.flush()

    def _logrows(self, height):
        """The log window: a divider, then as much of the buffer as fits."""
        if height <= 1:
            return []
        body = height - 1
        self._body = body
        n = len(self._log)
        # _scroll counts rows back from the newest; 0 is live at the bottom.
        end = max(0, n - self._scroll)
        start = max(0, end - body)
        rows = list(self._log)[start:end]
        if self._scroll and n:
            note = "%s%d back of %d  \u2191\u2193 move  end = live%s" % (
                YELLOW, self._scroll, n, OFF)
        else:
            note = "%s%d line%s  \u2191 to scroll back%s" % (
                DIM, n, "" if n == 1 else "s", OFF)
        out = [self._logdiv(note)]
        for r in rows:
            out.append(_fit(r, self.W))
        while len(out) < height:
            out.append(" " * self.W)
        return out[:height]

    def _logdiv(self, note):
        inner = self.W - 2
        vis = _vis(note)
        if vis + 6 <= inner:
            fill = inner - vis - 5
            return (RULE + LT + H * 3 + OFF + " " + note + " "
                    + RULE + H * fill + RT + OFF)
        return RULE + LT + H * inner + RT + OFF

    def _lines(self, st):

        x = st.get("realtime", 0.0)
        xc = GREEN if x >= 0.95 else (YELLOW if x >= 0.5 else RED)
        clipped = st.get("clipped", 0)
        cc = RED if clipped else OFF
        thr = st.get("threshold", 3.0)

        failed = st.get("audio_failed")
        if st.get("audio") and failed:
            # The player exiting is otherwise silent in both senses: the audio
            # thread stops, the queue fills, and the only sign is a drop count
            # climbing in a corner. Say it where the eye already is.
            squelch = BOLD + RED + "PLAYER STOPPED" + OFF
        elif not st.get("audio"):
            squelch = DIM + "off" + OFF
        elif st.get("open"):
            squelch = BOLD + GREEN + "OPEN" + OFF + "   " + st.get("listening", "")
        else:
            squelch = DIM + "shut   " + st.get("listening", "") + OFF

        snr = st.get("snr", float("nan"))
        shown = 0.0 if snr != snr else snr
        bc = GREEN if shown >= thr else DIM
        bars = max(self.L - 17 - 11, 8)
        level = "%s[%s]%s %+5.1f dB" % (bc, _bar(shown / 25.0, bars), OFF, shown)

        if st.get("recording"):
            rstate = BOLD + RED + "REC " + _ms(st.get("rec_seconds", 0)) + OFF
            rfile = self._short_name(st.get("rec_name", ""))
        else:
            rstate = DIM + "idle" + OFF
            rfile = DIM + "-" + OFF

        inner = self.W - 3
        lo, hi = st.get("band", (0, 0))
        spec = st.get("spectrum")
        hist = st.get("snr_hist")
        # Which panel is decided by how many channels are watched, not by
        # whether any measurement has arrived: before the baseline fills there
        # is no spectrum yet, and switching panels when it appears would label
        # a whole band as one channel for the first few seconds.
        tr = self.trace_rows
        gut = 7 if inner > 50 else 0
        band_mode = st.get("nch", 0) > 1
        if band_mode:
            spec = spec if spec is not None else []
            nch = st.get("nch", 0)
            bandhdr = self._joinwide("band  %.3f - %.3f MHz  (%d ch)"
                                     % (lo / 1e6, hi / 1e6, nch),
                                     "%g dB opens the squelch" % thr)
            if len(spec):
                bandrows = [self._full(r) for r in _line_rows(
                    spec, inner, tr, 0.0, 25.0, GREEN, thr, gut, "25dB", "0",
                    grid=12)]
            else:
                bandrows = [self._full(DIM + "building baseline" + OFF)] * tr
            bandaxis = self._full(" " * gut + DIM + _axis(lo, hi, inner - gut) + OFF)
        else:
            span = st.get("hist_seconds", 0.0)
            bandhdr = self._joinwide("signal  %s" % _safe(st.get("tuned", ""), 32),
                                     "%g dB opens the squelch" % thr)
            bandrows = [self._full(r) for r in _line_rows(
                list(hist or []), inner, tr, 0.0, 25.0, GREEN, thr, gut,
                "25dB", "0", grid=12)]
            bandaxis = self._full(" " * gut + DIM
                                  + _time_axis(span, inner - gut) + OFF)

        lv = list(st.get("levels") or [])
        peak = max(st.get("level_peak", 1e-9), 1e-9)
        # Decibels below the loudest block of the run, over a 40 dB window:
        # a linear bar spends nine tenths of its height on the loudest tenth
        # of the speech and shows the rest as nothing.
        db = [(20.0 * math.log10(max(v, 1e-12) / peak)) if v > 0 else -40.0 for v in lv]
        audiohdr = self._wide("audio level", "last %.0f s, -40 .. 0 dB below peak" % (
            len(lv) * st.get("frame_ms", 0) / 1000.0))
        if db:
            audiorows = [self._full(r) for r in _line_rows(
                db, inner, tr, -40.0, 0.0, CYAN, -18.0, gut, "0dB", "-40",
                grid=12)]
        else:
            audiorows = [self._full(DIM + "silent" + OFF)] * tr

        # Across a whole band the audio trace describes one channel out of
        # eight hundred, which is the least useful thing on the screen. What
        # is wanted instead is which channels have carried anything at all.
        if band_mode:
            busy = list(st.get("busy") or [])
            audiohdr = self._wide("busiest channels",
                                  "%d of %d have carried anything"
                                  % (len(busy), st.get("nch", 0)))
            per = max(self.W - 4, 10)
            live = st.get("live") or ()
            # Fill row by row, and only the last row that has anything on it
            # carries the overflow count: putting "+3" on the first row while
            # the second lists those three is how a summary starts lying.
            audiorows = []
            rest = busy
            for r in range(tr):
                if not rest:
                    # Blank, except the first row, which says so in words.
                    audiorows.append(self._full(
                        _tally([], per, live)[0] if r == 0 else ""))
                    continue
                if r == tr - 1:
                    # The last row carries the count of whatever is left over.
                    # Putting it on an earlier row while a later one lists those
                    # same entries is how a summary starts lying, so it is only
                    # ever written here.
                    _, fits = _tally(rest, per, live)
                    text, took = _tally(rest[:fits], per, live,
                                        more=len(rest) - fits)
                else:
                    text, took = _tally(rest, per, live)
                audiorows.append(self._full(text))
                rest = rest[took:]

        last = _safe(st.get("last") or "", 100) or (DIM + "no detection yet" + OFF)

        # --- the panel, top to bottom ---------------------------------
        mode = st.get("mode", "am")
        ident = "%s \u00b7 %s" % (mode, ("%d channels" % st["nch"])
                                  if st.get("nch", 0) > 1 else
                                  _safe(st.get("tuned", ""), 24))

        inner_w = self.W - 3
        snr_colour = GREEN if shown >= thr else (YELLOW if shown > 0 else DIM)
        readbox = [
            self._open("RUN", ident),
            self._full(self._fields([
                ("elapsed", "%s / %s" % (_hms(st.get("elapsed", 0)),
                                         _hms(st.get("total", 0)))),
                ("events", "%d" % st.get("events", 0)),
                ("clipped", "%s%d%s %s\u00b7 imp %d%s"
                 % (cc, clipped, OFF, DIM, st.get("impulses", 0), OFF)),
            ], inner_w)),
            self._full(self._fields([
                ("realtime", "%s%.2fx%s %s\u00b7 %.0f ms%s"
                 % (xc, x, OFF, DIM, st.get("frame_ms", 0), OFF)),
                ("captures", "%d / %d" % (st.get("captures", 0),
                                          st.get("max_captures", 0))),
                ("lost", "%d cap %d aud" % (st.get("cap_drops", 0),
                                            st.get("audio_drops", 0))),
            ], inner_w)),
        ]

        # --- what the radio is actually set to -------------------------
        # Every one of these used to live only in the command that started the
        # run, so a panel watched for an hour could not say what gain it was
        # watching at. They are also what the keys move, and a control with no
        # reading is a control you turn and hope.
        def _onoff(on, name):
            return (GREEN + name + OFF) if on else (DIM + name + OFF)

        g = st.get("gain", float("nan"))
        show_set = self.HEIGHT >= self.SET_ROWS
        bw = st.get("bandwidth", float("nan"))
        readbox += [] if not show_set else [
            self._wide("SET"),
            self._full(self._fields([
                ("gain", "%s%s dB%s" % (
                    RED if g == g and g >= 55 else
                    (BYELLOW if g == g and g >= 45 else BCYAN),
                    "%.0f" % g if g == g else "?", OFF)),
                ("filter", "%s%s%s" % (BCYAN, _hz(bw), OFF)),
                ("rate", _hz(st.get("rate", 0))),
            ], inner_w)),
            self._full(self._fields([
                ("squelch", "%s%.1f dB%s" % (BYELLOW, st.get("threshold", 0.0), OFF)),
                ("step", _hz(st.get("step", 0))),
                ("volume", ("%s%.1fx%s" % (BGREEN, st["volume"], OFF))
                 if st.get("volume") else DIM + "no audio" + OFF),
            ], inner_w)),
            self._full(" " + " ".join([
                _onoff(st.get("capture_on"), "capture"),
                _onoff(st.get("group_on"), "group"),
                _onoff(st.get("audio"), "audio"),
                _onoff(st.get("deemph"), "de-emph"),
                _onoff(st.get("contrast_on"), "contrast"),
            ])),
        ]

        # --- the two traces -------------------------------------------
        cur = "cur %s%+.1f%s" % (snr_colour, shown, OFF)
        sigleg = "%s\u25ac%s snr \u00b7 dB   %s" % (GREEN, OFF, cur)
        if band_mode:
            bandhdr = self._wide("SPECTRUM  " + sigleg,
                                 "%.3f - %.3f MHz" % (lo / 1e6, hi / 1e6))
        else:
            bandhdr = self._wide("SIGNAL  " + sigleg,
                                 "%g dB opens the squelch" % thr)

        audiohdr = self._wide("AUDIO  %s\u25ac%s level \u00b7 dBFS   %s"
                              % (CYAN, OFF, squelch),
                              "-40 .. 0 dB below peak")
        if band_mode:
            audiohdr = self._wide("BUSIEST  %s\u25ac%s channels" % (YELLOW, OFF),
                                  "%d of %d have carried anything"
                                  % (len(list(st.get("busy") or [])),
                                     st.get("nch", 0)))

        # --- what is being written, and what was last heard ------------
        reclines = [self._wide("RECORDING")] if self.traces >= 2 else []
        if reclines:
            reclines.append(self._full(self._pair(
                ("state", rstate), ("file", rfile), self.W - 4)))
            reclines.append(self._full(self._pair(
                ("device", (RED + _safe(failed, 24) + OFF) if failed
                 else _safe(st.get("device", ""), 24)
                 or DIM + "system default" + OFF),
                ("preroll", "%.1f s" % st.get("preroll", 0.0)), self.W - 4)))

        return readbox \
          + ([bandhdr] + bandrows + [bandaxis] if self.traces >= 1 else []) \
          + ([audiohdr] + audiorows if self.traces >= 2 else []) \
          + reclines + [
            self._wide("LAST DETECTION"),
            self._full(last),
            self._statusbar("airband-monitor", _safe(st.get("keys", ""), 48)),
        ]

