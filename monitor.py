#!/usr/bin/env python3
"""Watch every VHF airband channel at once and record what transmits.

A conventional scanner visits one channel at a time. Dwelling a few hundred
milliseconds on each, a pass over 800 channels takes minutes, while an airband
transmission lasts two to five seconds. The arithmetic does not work.

This reads the whole band in one go instead. Each 105 ms frame is turned into a
power spectrum, the spectrum is split along the 25 kHz channel grid, and every
channel is compared against its own rolling baseline. When one rises above that
baseline and stays up, the raw IQ around the event is written to disk.

Feed it samples on stdin or through a FIFO; see airband-monitor. Two sample
formats are read, because the two radios this runs on do not agree: a bladeRF
writes 16-bit SC16Q11, a HackRF writes 8-bit. Eight-bit input is widened on
the way in, so everything past the read, captures included, is one format and
`analyse.py` does not need to know which radio produced a file.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import queue
import signal
import sys
import threading
import time
from collections import deque

import numpy as np

import control
import dashboard
import iqlib

def clusters(hot, gap):
    """The live channels, as runs of neighbours. A run is one emission.

    gap is how many silent channels may sit inside a run: a wide signal dips
    below the threshold here and there across its own skirts, and a gap of one
    bridges that without joining two transmitters that merely sit close.
    """
    if not hot:
        return []
    cs = sorted(hot)
    out = []
    lo = prev = cs[0]
    for c in cs[1:]:
        if c - prev <= gap + 1:
            prev = c
        else:
            out.append((lo, prev))
            lo = prev = c
    out.append((lo, prev))
    return out


MODE_DEFAULTS = {
    #        channel    integrated   audio out   demodulated
    "am":  {"step": 25e3,  "halfbw": 3.5e3, "audio_rate": 16000, "audio_bw": 7000.0},
    "nfm": {"step": 12.5e3, "halfbw": 6.25e3, "audio_rate": 25000, "audio_bw": 12500.0},
    # 40 kHz, not 48: the audio rate has to divide the sample rate, and the
    # rates this radio runs at are powers of ten. 15 kHz of audio fits under
    # a 20 kHz Nyquist with room to spare.
    "wbfm": {"step": 200e3, "halfbw": 100e3, "audio_rate": 40000, "audio_bw": 200000.0},
}

NFFT = 8192              # 2441 Hz bins at 20 MSPS
WINDOWS = 24             # FFTs averaged per frame
FRAME_MS = 105.0         # a frame of this length, whatever the sample rate
FRAME_UNIT = 2048        # frames are a whole number of these, to keep them tidy
CLIP = 2040              # SC16Q11 is 12 bit signed, so this is near full scale
S8_SCALE = 16            # 8 bit to the 12 bit domain: +-127 becomes +-2032
S8_CLIP = 126 * S8_SCALE # one count below full scale, the same guard as CLIP
FORMATS = {"s16": ("<i2", 4, CLIP), "s8": ("<i1", 2, S8_CLIP)}
START_WAIT = 30.0        # seconds to wait for the radio's first sample
STALL_WAIT = 2.0         # seconds of mid-stream silence that means the stream died


def grid_offset_centre(lo, hi, step):
    """Mid-range, moved half a channel off the grid, so the receiver's own DC
    spike falls between two channels instead of inside one."""
    mid = (lo + hi) / 2
    return lo + round((mid - lo) / step) * step + step / 2


def _toggle(speaker, directory):
    """Start or stop a recording, and say which on the log."""
    now = speaker.record_toggle(directory)
    dash.log(dashboard.line("rec", "recording %s" % ("started" if now else "stopped")))


def frame_samples(rate, frame_ms):
    """Samples per frame, so that a frame lasts the same time at any rate.

    Holding the sample count fixed instead made a frame 1.05 s at 2 MSPS,
    which is a tenth of the shortest transmission worth hearing: the squelch
    opened a second late and the first word of every call was gone. The
    detector's constants are all counted in frames, so pinning the frame to
    a duration keeps the baseline, the hold and the capture window at the
    same number of seconds whatever the radio is doing.
    """
    n = int(round(rate * frame_ms / 1000.0 / FRAME_UNIT)) * FRAME_UNIT
    return max(n, NFFT * 2)


def _keyhelp(speaker, radio):
    bits = []
    if radio.enabled:
        bits += ["gG gain", "bB filter"]
    bits += ["tT squelch", "c cap", "n group", "\u2191\u2193 scroll"]
    if speaker is not None:
        bits += ["vV vol", "r rec"]
    return "  ".join(bits)


def _bump(args, name, by, lo, hi):
    setattr(args, name, max(lo, min(hi, getattr(args, name) + by)))


def _flip(args, name):
    setattr(args, name, not getattr(args, name))


def _scale(speaker, by):
    speaker.gain = max(0.1, min(50.0, speaker.gain * by))


warn_dropped = [None]


def build_channels(center, sample_rate, lo, hi, step, halfbw, exclude=(), only=()):
    """Map each channel onto the FFT bins that fall inside it.

    exclude drops channels outright. A local interferer transmits whenever it
    is powered rather than when someone talks, so it is detected over and
    over, and it can take most of a run's events and most of its captures. No
    measure in the detector separates it from a signal, because by every
    measure the detector has, it is one. Naming it is the way past it.
    """
    freqs = np.fft.fftshift(np.fft.fftfreq(NFFT, 1.0 / sample_rate)) + center
    wanted = np.arange(lo, hi + 1, step)
    for bad in exclude:
        wanted = wanted[np.abs(wanted - bad) > step / 2]
    if only:
        # Snap to the grid rather than demand an exact match, so a channel can
        # be named the way it is written on a chart. Snapping only makes sense
        # within a channel of the grid, though: asked for one that is nowhere
        # near it, the nearest is not what was meant, and saying so here is
        # the difference between an answer and a puzzle two screens later.
        far = [f for f in only if np.min(np.abs(wanted - f)) > step]
        if far:
            raise SystemExit(
                "--only %s is outside the band being watched, %.4f to %.4f MHz.\n"
                "Either name a channel inside it, or move the band with "
                "--low and --high." % (
                    ", ".join("%.4f MHz" % (f / 1e6) for f in far),
                    lo / 1e6, hi / 1e6))
        wanted = wanted[sorted({int(np.argmin(np.abs(wanted - f))) for f in only})]
    if not len(wanted):
        raise SystemExit("every channel of the requested range was excluded")
    spans = [np.where(np.abs(freqs - f) <= halfbw)[0] for f in wanted]
    keep = [i for i, s in enumerate(spans) if len(s)]
    if not keep:
        raise SystemExit("no channel of the requested range falls inside the tuned band")
    if len(keep) < len(wanted):
        # Channels outside the tuned window used to be dropped without a word,
        # so asking for a band wider than the radio sees at once watched a
        # slice of it and reported nothing about the rest. Whoever asked for
        # 70 MHz should hear that they are getting 18.
        warn_dropped[0] = (len(wanted) - len(keep), len(wanted),
                           float(wanted[keep[0]]), float(wanted[keep[-1]]))
    chans = wanted[keep]
    spans = [spans[i] for i in keep]
    starts = np.array([s[0] for s in spans])
    ends = np.array([s[-1] + 1 for s in spans])
    return chans, starts, ends


def inject(raw, spec, frame, center, sample_rate, chunk):
    """Add a synthetic AM signal of known strength, to test the detector.

    Zero events only mean something if the detector can be shown to work. This
    is how the detection floor in the README was measured.
    """
    freq_hz, level_db, period_s, on_s = spec
    now = frame * chunk / sample_rate
    if (now % period_s) >= on_s:
        return raw
    k = np.arange(chunk, dtype=np.float64)
    phase = 2 * np.pi * (freq_hz - center) / sample_rate * k + frame * 0.7
    amp = (10 ** (level_db / 20.0)) * 2048.0
    mod = 1.0 + 0.6 * np.sin(2 * np.pi * 1000.0 / sample_rate * k)
    out = raw.copy()
    out[0::2] = np.clip(out[0::2] + amp * mod * np.cos(phase), -2048, 2047).astype("<i2")
    out[1::2] = np.clip(out[1::2] + amp * mod * np.sin(phase), -2048, 2047).astype("<i2")
    return out


class CaptureWriter:
    """Write IQ captures from a thread of their own.

    Writing a frame inside the read loop stalls reception whenever the disk is
    slow, and the volume here was 94 percent full: opening four captures, each
    of which begins by flushing a 192 MiB ring buffer, stopped the stream for
    267 s, and for those four and a half minutes no channel was being watched.
    Blocks go to a bounded queue instead. When the queue fills, the capture is
    abandoned and counted; losing one recording beats going deaf.

    A capture that lost a block is deleted rather than left on disk. The frames
    after the hole carry on as if nothing were missing, so every time measured
    from such a file is wrong by the length of the hole, and nothing in the file
    says so. An absent recording is honest; a truncated one is not.
    """

    def __init__(self, depth):
        self.q = queue.Queue(maxsize=depth)
        self.dropped = 0
        self.discarded = 0
        self.failed = None
        self._holed = False
        self._t = threading.Thread(target=self._run, name="capture", daemon=True)
        self._t.start()

    def _run(self):
        fh = name = None
        try:
            while True:
                item = self.q.get()
                if item is None:
                    break
                kind, payload = item
                if kind == "open":
                    if fh is not None:
                        fh.close()
                    name = payload
                    fh = open(name, "wb")
                elif kind == "data":
                    if fh is not None:
                        fh.write(payload)
                elif kind == "close":
                    if fh is not None:
                        fh.close()
                        fh = None
                        if payload == "holed":
                            try:
                                os.remove(name)
                                self.discarded += 1
                            except OSError:
                                pass
        except OSError as exc:
            self.failed = str(exc)
        finally:
            if fh is not None:
                try:
                    fh.close()
                except OSError:
                    pass

    def send(self, kind, payload=None):
        """Queue one instruction. False means the queue was full."""
        try:
            self.q.put_nowait((kind, payload))
            return True
        except queue.Full:
            self.dropped += 1
            self._holed = True
            return False

    def finish(self):
        """Close the capture in progress, deleting it if it lost a block."""
        holed, self._holed = self._holed, False
        # "close" must land even when the queue is full, or a holed capture
        # would stay on disk: block for it rather than drop it.
        self.q.put(("close", "holed" if holed else None))

    def stop(self):
        self.finish()
        try:
            self.q.put(None, timeout=5.0)
        except queue.Full:
            return
        self._t.join(timeout=30.0)


class Reader:
    """Fills frames on a thread, so processing a frame cannot stall the read.

    A pipe on macOS holds 64 KiB. At 10 MSPS that is 1.6 ms of slack, so any
    hesitation longer than that -- a redraw, a garbage collection, a disk
    write -- fills the pipe, blocks the radio's writer, and overruns its USB
    buffers; the stream then dies and the whole run restarts. At 2 MSPS the
    same 64 KiB is 8 ms and the same hesitation goes unnoticed, which is why
    this only showed up on the wider bands.

    Reading on its own thread puts whole frames between the radio and the work,
    turning milliseconds of slack into most of a second.
    """

    def __init__(self, src, nbytes, depth=8):
        self.src = src
        self.nbytes = nbytes
        self.started = False
        self.dropped = 0
        self.deepest = 0
        self._q = queue.Queue(maxsize=depth)
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._run, name="reader", daemon=True)
        self._t.start()

    def _run(self):
        empties = 0
        while not self._stop.is_set():
            buf = bytearray(self.nbytes)
            mv = memoryview(buf)
            got = 0
            while got < self.nbytes and not self._stop.is_set():
                try:
                    n = self.src.readinto(mv[got:])
                except (OSError, ValueError):
                    n = 0
                if not n:
                    empties += 1
                    wait = STALL_WAIT if self.started else START_WAIT
                    if empties * 0.02 > wait:
                        self._q.put(None)
                        return
                    time.sleep(0.02)
                    continue
                empties = 0
                got += n
            if got < self.nbytes:
                return
            self.started = True
            try:
                self._q.put_nowait(bytes(buf))
            except queue.Full:
                # The work is behind by a whole buffer's worth. Dropping the
                # oldest frame keeps the radio running: a gap in the audio is
                # better than a stream that dies and takes the run with it.
                self.dropped += 1
                try:
                    self._q.get_nowait()
                    self._q.put_nowait(bytes(buf))
                except (queue.Empty, queue.Full):
                    pass
            self.deepest = max(self.deepest, self._q.qsize())

    def get(self):
        return self._q.get()

    def stop(self):
        self._stop.set()


def open_source(path):
    """Open a FIFO without hanging forever if nothing ever writes to it.

    A plain open() on a FIFO blocks until a writer appears, and when the radio
    fails to start that is forever. Opening non-blocking returns at once even
    with no writer, so the fd is put straight back into blocking mode and the
    wait for the radio happens in the read loop instead: until the first
    sample arrives a read returns EOF rather than blocking, and the loop
    tolerates that for START_WAIT seconds.
    """
    if not os.path.exists(path):
        return open(path, "rb", buffering=0)
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    flags = fcntl.fcntl(fd, fcntl.F_GETFL)
    fcntl.fcntl(fd, fcntl.F_SETFL, flags & ~os.O_NONBLOCK)
    return os.fdopen(fd, "rb", buffering=0)


def parse_inject(text):
    try:
        mhz, level, period, on = (float(x) for x in text.split(":"))
    except ValueError:
        raise SystemExit("--inject takes MHZ:dBFS:PERIOD:ON, with a real channel "
                         "in place of xxx.xxx")
    return mhz * 1e6, level, period, on


def main(argv=None):
    p = argparse.ArgumentParser(
        description="Detect transmissions across the whole VHF airband at once.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("source", nargs="?",
                   help="FIFO or file of interleaved IQ, or - for stdin. Only "
                        "--list-audio-devices runs without one")
    p.add_argument("--format", choices=sorted(FORMATS), default="s16",
                   help="sample format on the source: s16 is SC16Q11 as a "
                        "bladeRF writes it, s8 is 8-bit as a HackRF writes it")
    p.add_argument("--seconds", type=float, default=3600.0, help="how long to run")
    p.add_argument("--events", default="events.jsonl", help="where to append detections")

    rf = p.add_argument_group("radio")
    rf.add_argument("--center", type=float, default=0,
                    help="tuned centre in Hz; 0 derives it from the channel range, "
                         "offset from the grid so the DC spike lands between two "
                         "channels rather than inside one")
    rf.add_argument("--sample-rate", type=float, default=20e6, help="sample rate in Hz")
    rf.add_argument("--mode", choices=("am", "nfm", "wbfm"), default="am",
                    help="how the channel is modulated. am for the airband, "
                         "nfm for the amateur, marine and business bands above "
                         "it. The detector is the same either way: it measures "
                         "power against each channel's own baseline, which a "
                         "carrier raises whatever rides on it")
    rf.add_argument("--gain", type=float, default=float("nan"),
                    help="the gain the radio was started at, in dB. Shown on "
                         "the panel, and the point the keys adjust from")
    rf.add_argument("--bandwidth", type=float, default=float("nan"),
                    help="the analogue filter the radio was started at, in Hz. "
                         "Shown on the panel, and adjustable with the keys")
    rf.add_argument("--radio-control", metavar="FIFO",
                    help="where to write commands for a running bladeRF, so "
                         "gain and filter can be changed without restarting it")
    rf.add_argument("--low", type=float, default=118e6, help="first channel in Hz")
    rf.add_argument("--high", type=float, default=137.975e6, help="last channel in Hz")
    rf.add_argument("--step", type=float, help="channel spacing in Hz")
    rf.add_argument("--halfbw", type=float,
                    help="half width integrated per channel, in Hz")
    rf.add_argument("--only", default="", metavar="MHZ[,MHZ...]",
                    help="watch only these channels, snapped to the grid. One "
                         "channel makes this a receiver rather than a monitor")
    rf.add_argument("--exclude", default="", metavar="MHZ[,MHZ...]",
                    help="channels to ignore, for a local interferer that would "
                         "otherwise be detected whenever it is powered")

    det = p.add_argument_group("detector")
    det.add_argument("--threshold", type=float, default=3.0,
                     help="dB above a channel's own baseline")
    det.add_argument("--min-frames", type=int, default=10,
                     help="consecutive frames a detection must hold (10 is about 1.05 s)")
    det.add_argument("--baseline-frames", type=int, default=285,
                     help="frames in the rolling median baseline (285 is about 30 s)")
    det.add_argument("--max-hot", type=int, default=20,
                     help="channels hot in one frame above which the frame is "
                          "discarded as a broadband impulse")
    det.add_argument("--contrast", type=float, default=2.5,
                     help="dB a channel must exceed the median of its neighbours")
    det.add_argument("--contrast-span", type=int, default=12,
                     help="neighbouring channels either side used for contrast")

    cap = p.add_argument_group("capture")
    cap.add_argument("--capture-dir", default="caps", help="where IQ captures are written")
    cap.add_argument("--no-capture", action="store_true", help="detect only, write no IQ")
    cap.add_argument("--pre-frames", type=int, default=24,
                     help="frames of ring buffer kept before a detection")
    cap.add_argument("--post-frames", type=int, default=29,
                     help="frames written after a detection")
    cap.add_argument("--max-captures", type=int, default=12,
                     help="captures per run, as a disk guard")

    aud = p.add_argument_group("audio")
    aud.add_argument("--audio", action="store_true",
                     help="play the channel that is transmitting, silent otherwise")
    aud.add_argument("--audio-rate", type=int,
                     help="audio sample rate in Hz; must divide the sample rate")
    aud.add_argument("--audio-hang", type=float, default=0.8, metavar="SECONDS",
                     help="how long the squelch stays open after a transmission "
                          "ends, so that a pause mid-sentence does not cut it off")
    aud.add_argument("--audio-bw", type=float, metavar="HZ",
                     help="width of the AM channel to demodulate, counted the "
                          "way a receiver counts it: the whole channel, not the "
                          "distance from its centre. An airband voice channel "
                          "carries almost nothing above 2 kHz of audio, so "
                          "narrowing this throws away hiss and not speech")
    aud.add_argument("--deviation", type=float, default=None, metavar="HZ",
                     help="nfm only: the deviation a full-scale signal has. "
                          "2500 for 12.5 kHz channels, 5000 for 25 kHz")
    aud.add_argument("--no-squelch", action="store_true",
                     help="keep the audio gate open whatever the detector "
                          "says. For a carrier that is always on, such as a "
                          "broadcast station, which raises its own baseline "
                          "until it looks like an empty channel")
    aud.add_argument("--squelch", type=float, default=None, metavar="FRAC",
                     help="nfm only: how much hiss above the speech is still "
                          "a signal, 0 to 1. An FM discriminator with no "
                          "carrier under it plays full scale noise, so this "
                          "mutes on the hiss rather than on the carrier. "
                          "A carrier typically reads under 0.15 and an empty "
                          "channel around 0.6")
    aud.add_argument("--no-deemphasis", action="store_true",
                     help="nfm only: do not undo the 750 us pre-emphasis")
    aud.add_argument("--audio-threshold", type=float, default=None, metavar="DB",
                     help="the speaker's own threshold, if it should be "
                          "stricter than the detector's. The log still gets "
                          "every detection; only what you hear is held back")
    aud.add_argument("--audio-frames", type=int, default=3, metavar="N",
                     help="frames a channel must stay hot in a row before the "
                          "gate opens. 1 opens on the first, which lets "
                          "through noise spikes too short to be logged as "
                          "events. Each frame above 1 holds the audio back by "
                          "one frame so the start is not clipped")
    aud.add_argument("--denoise", action="store_true",
                     help="measure the noise while the squelch is shut and "
                          "subtract it from what comes through while it is open")
    aud.add_argument("--audio-gain", type=float, default=1.0,
                     help="multiplies the level after the automatic gain")
    aud.add_argument("--audio-cmd", metavar="CMD",
                     help="command that plays raw mono s16 on stdin; "
                          "ffplay is used when this is not given")
    aud.add_argument("--audio-wav", metavar="FILE",
                     help="also write everything played to this wav")
    aud.add_argument("--audio-device", metavar="N|NAME",
                     help="play to this device instead of the system "
                          "default: the number --list-audio-devices gives "
                          "it, or any part of its name. The numbering counts "
                          "only the devices that can be played to, so it is "
                          "not CoreAudio's own, which also counts microphones")
    aud.add_argument("--list-audio-devices", action="store_true",
                     help="print the audio devices and exit")
    aud.add_argument("--record-dir", default="recordings", metavar="DIR",
                     help="where r writes a recording")
    aud.add_argument("--record-preroll", type=float, default=10.0, metavar="SECONDS",
                     help="audio held in memory so that starting a recording "
                          "also keeps what has just been heard")
    p.add_argument("--group-gap", type=int, default=1, metavar="N",
                   help="how many channels below the threshold may sit inside "
                        "one emission. 1 bridges the dips in a wide signal's "
                        "skirts without joining two close transmitters")
    p.add_argument("--no-group", action="store_true",
                   help="report every channel separately, as before. A signal "
                        "wider than the channel step then appears once per "
                        "channel it covers")
    p.add_argument("--read-depth", type=int, default=8, metavar="N",
                   help="frames held between the radio and the work. Each one "
                        "is a frame's worth of memory and a frame's worth of "
                        "slack; eight is most of a second at any rate")
    p.add_argument("--runs", metavar="FILE",
                   help="where to record one line a run: what was watched, "
                        "for how long, and how much it heard. Defaults to "
                        "the events file with -runs before the extension")
    p.add_argument("--inject", metavar="MHZ:dBFS:PERIOD:ON", action="append",
                   help="add a synthetic signal to test the detector, for "
                        "example xxx.xxx:-55:25:4. Repeat it to put several "
                        "on the air at once, which is how to see whether the "
                        "detector picks the right channels out of the whole "
                        "band on its own")
    cap.add_argument("--capture-after", type=int, default=0, metavar="FRAMES",
                     help="frames a detection must hold before it claims a capture, "
                          "so that long transmissions outrank short artefacts; 0 "
                          "means twice --min-frames, and it is capped at "
                          "--pre-frames minus one so the ring still holds the start")
    cap.add_argument("--capture-queue", type=int, default=0, metavar="BLOCKS",
                     help="frames the capture writer may hold, each 8 MiB; 0 means "
                          "a whole capture plus eight, so that a disk which stops "
                          "entirely still costs no recording. A full queue abandons "
                          "the capture, never the stream")
    p.add_argument("--wall-limit", type=float, default=0.0, metavar="SECONDS",
                   help="give up after this much wall time even if fewer frames "
                        "than --seconds have arrived; 0 means 1.25 x --seconds "
                        "plus 30 s")
    p.add_argument("--frame-ms", type=float, default=FRAME_MS, metavar="MS",
                   help="length of one analysis frame; every frame count in "
                        "the detector is measured in these")
    p.add_argument("--radio-name", default="", metavar="NAME",
                   help="what to call the radio on the panel; the launcher "
                        "fills this in")
    p.add_argument("--no-dashboard", action="store_true",
                   help="do not draw the live panel; log lines only, which is "
                        "what a pipe or a log file wants")
    p.add_argument("--quiet", action="store_true", help="suppress progress lines")
    args = p.parse_args(argv)

    # What each mode wants, where the command line did not say. NFM is wider
    # at every stage: 12.5 kHz of channel against 25, an audio rate whose
    # Nyquist leaves room above the speech for the squelch to hear the hiss,
    # and an IF wide enough to pass the whole signal, which is wider than
    # what modulates it.
    for name, value in MODE_DEFAULTS[args.mode].items():
        if getattr(args, name) is None:
            setattr(args, name, value)
    # A broadcast run with a working squelch is a silent run, so wbfm brings
    # the open gate with it. --squelch is still there to argue with.
    if args.mode == "wbfm":
        args.no_squelch = True

    # Before anything is printed: a log file should stay a log file.
    dashboard.use_colour(sys.stdout.isatty())

    if args.list_audio_devices:
        import audiolib
        all_devs = audiolib.output_devices()
        if not all_devs:
            print("no devices found; is ffmpeg installed?")
            return 1
        devs = audiolib.playable_devices()
        if not devs:
            print("%d devices found, none of which would play. Is anything "
                  "connected?" % len(all_devs))
            return 1
        print("Audio devices you can play to:")
        for pos, _, name in devs:
            print("  %2d  %s" % (pos, audiolib.short_name(name)))
        rest = len(all_devs) - len(devs)
        if rest:
            print("\n%d other CoreAudio device%s %s a microphone or would "
                  "not open, and %s not numbered."
                  % (rest, "" if rest == 1 else "s",
                     "is" if rest == 1 else "are",
                     "is" if rest == 1 else "are"))
        print("\nPass the number to --audio-device, or any part of the name.")
        return 0
    if not args.source:
        p.error("a source is required")

    rate = int(args.sample_rate)
    CHUNK = frame_samples(rate, args.frame_ms)
    in_dtype, in_bytes, clip_at = FORMATS[args.format]
    center = args.center or grid_offset_centre(args.low, args.high, args.step)
    excluded = [float(x) * 1e6 for x in args.exclude.split(",") if x.strip()]
    only = [float(x) * 1e6 for x in args.only.split(",") if x.strip()]
    # The panel is made before anything is logged, not after the radio is set
    # up, because it owns the log buffer now: a line printed before it existed
    # would be wiped by the screen it clears when it starts.
    dash = dashboard.Dashboard(enabled=not (args.no_dashboard or args.quiet))

    chans, starts, ends = build_channels(
        center, rate, args.low, args.high, args.step, args.halfbw, excluded, only)
    nch = len(chans)
    if warn_dropped[0] and not args.quiet:
        n, total, got_lo, got_hi = warn_dropped[0]
        dash.log(dashboard.line("warn",
              "%d of %d channels asked for are outside the %.0f MHz the radio "
              "sees at this tuning and are NOT being watched. Watching "
              "%.4f to %.4f MHz. Use a band this wide with the launcher, which "
              "sweeps across it, or tune to one slice at a time"
              % (n, total, rate / 1e6, got_lo / 1e6, got_hi / 1e6)))
    if excluded and not args.quiet:
        dash.log(dashboard.line("info", "ignoring %s MHz"
                            % ", ".join("%.4f" % (x / 1e6) for x in excluded)))
    # The contrast test asks whether a channel stands above its neighbours. On
    # a handful of channels there are no neighbours to speak of, the median of
    # an empty slice is nan, and every comparison against it is false, so the
    # detector would report nothing at all. Drop the test instead, and say so:
    # the rolling baseline still rejects anything that is steady.
    use_contrast = nch >= 5
    if only and not args.quiet:
        dash.log(dashboard.line("info", "watching only %s MHz"
                             % ", ".join("%.4f" % (c / 1e6) for c in chans)))
        if not use_contrast:
            dash.log(dashboard.line("info", "%d channel%s, so the neighbour-"
                                 "contrast test is off"
                                 % (nch, "" if nch == 1 else "s"), cont=True))

    if not args.quiet:
        dash.log(dashboard.line("info", "frame %d samples, %.0f ms, %.1f MiB"
                             % (CHUNK, CHUNK * 1000.0 / rate,
                                CHUNK * in_bytes / 1048576.0)))

    win = np.hanning(NFFT)
    offs = (np.linspace(0, CHUNK - NFFT, WINDOWS).astype(np.int64)) * 2
    hist = np.zeros((args.baseline_frames, nch), dtype=np.float32)
    hp = nfilled = 0
    active, events = {}, []
    injectors = [parse_inject(t) for t in (args.inject or ())]
    if injectors and not args.quiet:
        for one in injectors:
            dash.log(dashboard.line("info", "injecting %.4f MHz at %.1f dBFS, %.0f s "
                                 "on every %.0f"
                                 % (one[0] / 1e6, one[1], one[3], one[2])))

    ring = deque(maxlen=args.pre_frames)
    writer = CaptureWriter(args.capture_queue
                           or args.pre_frames + args.post_frames + 8)
    capturing, cap_left, cap_name, ncap = False, 0, None, 0
    last_snr = None
    if not args.no_capture:
        os.makedirs(args.capture_dir, exist_ok=True)

    nbytes = CHUNK * in_bytes
    frame, target = 0, int(args.seconds * rate / CHUNK)
    wall_limit = args.wall_limit or (1.25 * args.seconds + 30.0)
    # How long a detection must hold before it is worth a capture. Starting at
    # --min-frames spends the budget on whatever transmits first, and what
    # transmits first is usually a one second artefact: in one run a 1.05 s
    # event and two others took all three captures, and the 11.9 s and 15.2 s
    # transmissions that followed got none. Waiting costs nothing as long as
    # the ring buffer still holds the start of the event, so it is capped
    # there.
    hold_for = max(args.min_frames,
                   min(args.capture_after or 2 * args.min_frames,
                       args.pre_frames - 1))
    # The audio follows the detector rather than a threshold of its own, so
    # what is heard and what is logged can never disagree. On a single channel
    # it never retunes, which makes the whole thing a receiver with a squelch.
    speaker, sel = None, 0
    if args.audio:
        import audiolib
        try:
            # The detector does not care what modulation it is listening
            # to: it measures power per channel against that channel's own
            # baseline, which a carrier raises whatever is riding on it. Only
            # the audio differs, so only this is chosen by mode.
            if args.mode in ("nfm", "wbfm"):
                import fmlib
                maker = (fmlib.WBFMSpeaker if args.mode == "wbfm"
                         else fmlib.FMSpeaker)
                # Only override what was actually asked for: the broadcast
                # defaults are twenty times the narrowband ones, and writing
                # the narrowband default over them is how wbfm would quietly
                # become nfm with a wider channel.
                if args.deviation is not None:
                    maker.DEVIATION = args.deviation
                if args.squelch is not None:
                    maker.SQUELCH = args.squelch
                maker.DEEMPHASIS = not args.no_deemphasis
            else:
                maker = audiolib.Speaker
            maker.DENOISE = args.denoise
            maker.OPEN_FRAMES = max(1, args.audio_frames)
            speaker = maker(
                float(chans[sel]) - center, rate, args.audio_rate,
                hang_s=args.audio_hang, gain=args.audio_gain,
                cmd=args.audio_cmd, wav_path=args.audio_wav,
                device=args.audio_device, preroll_s=args.record_preroll,
                center_hz=center, passband=args.audio_bw / 2.0)
        except ValueError as exc:
            raise SystemExit("--audio-rate %d: %s" % (args.audio_rate, exc))
        if not args.quiet:
            dash.log(dashboard.line("info", "audio on: %s, squelch opens on a "
                                 "detection and hangs %.1f s"
                                 % ("%.4f MHz" % (float(chans[sel]) / 1e6)
                                    if nch == 1 else
                                    "following whichever channel transmits",
                                    args.audio_hang)))

    device_name = ""
    if args.audio and args.audio_device is not None and not args.audio_cmd:
        # Resolved against the devices that answered when asked to play, not
        # against CoreAudio's own numbering: see audiolib.playable_devices.
        want = args.audio_device
        devs = audiolib.playable_devices()
        chosen = None
        listing = ", ".join("%d %s" % (pos, audiolib.short_name(n))
                            for pos, _, n in devs)
        if not devs:
            print(dashboard.line("warn", "no audio device would play; "
                  "carrying on without sound, so the log is still written"),
                  flush=True)
            args.audio = False
        else:
            try:
                pos = int(want)
            except ValueError:
                pos = None
            if pos is not None:
                hit = [d for d in devs if d[0] == pos]
                if hit:
                    chosen = hit[0]
                else:
                    print(dashboard.line("warn",
                          "--audio-device %d: there %s only %d to play to "
                          "(%s)" % (pos, "is" if len(devs) == 1 else "are",
                                    len(devs), listing)), flush=True)
            else:
                low = want.lower()
                hit = [d for d in devs
                       if low in d[2].lower()
                       or low in audiolib.short_name(d[2]).lower()]
                if len(hit) == 1:
                    chosen = hit[0]
                elif not hit:
                    print(dashboard.line("warn",
                          "no audio device matches %r (%s)" % (want, listing)),
                          flush=True)
                else:
                    chosen = hit[0]
                    print(dashboard.line("warn",
                          "%r matches %d devices (%s); using the first"
                          % (want, len(hit), listing)), flush=True)
            if chosen is not None:
                args.audio_device = chosen[1]
                device_name = audiolib.short_name(chosen[2])
            elif len(devs) == 1:
                chosen = devs[0]
                args.audio_device = chosen[1]
                device_name = audiolib.short_name(chosen[2])
                print(dashboard.line("info", "using the only one there "
                                     "is: 1 %s" % device_name), flush=True)
            else:
                # The system default, not silence. The run is still worth
                # having without the device that was asked for, and an hour
                # of detections was once thrown away because a pair of
                # headphones had been unplugged and the numbering moved.
                args.audio_device = None
                print(dashboard.line("info", "falling back to the system "
                                     "default output"), flush=True)

    # Recording is started by hand, so there has to be a hand to start it.
    # A key is read from /dev/tty rather than stdin, because stdin may be the
    # IQ itself; a signal does the same job for anything without a terminal.
    radio = control.RadioControl(args.radio_control, args.gain, args.bandwidth)

    # Keys exist whether or not anything is being listened to: the gain, the
    # filter and the threshold are worth reaching for on a watching run too,
    # and before this the only way to change any of them was to stop the run
    # and start it again with different flags.
    keys = control.Keys()
    if keys.enabled:
        if speaker is not None:
            keys.bind("r", lambda: _toggle(speaker, args.record_dir))
        def _gain(by):
            before = radio.gain
            now = radio.step_gain(by)
            dash.log(dashboard.line(
                "info", "gain %.0f dB" % now if now != before
                else "gain stays %.0f dB%s" % (now, "" if radio.enabled
                                               else " (no control fifo)")))

        def _filt(up):
            before = radio.bandwidth
            now = radio.step_bandwidth(up)
            dash.log(dashboard.line(
                "info", "filter %s" % dashboard._hz(now) if now != before
                else "filter stays %s" % dashboard._hz(now)))

        keys.bind("g", lambda: _gain(-3))
        keys.bind("G", lambda: _gain(+3))
        keys.bind("b", lambda: _filt(False))
        keys.bind("B", lambda: _filt(True))
        keys.bind("t", lambda: _bump(args, "threshold", -0.5, 0.0, 60.0))
        keys.bind("T", lambda: _bump(args, "threshold", +0.5, 0.0, 60.0))
        # The arrows are what a person reaches for, and before they were
        # parsed an up arrow arrived as its own escape sequence taken apart:
        # the "[" fired, which scrolls the other way. The brackets stay bound
        # because they work over a connection that eats escape sequences.
        keys.bind("up", lambda: dash.scroll(+3))
        keys.bind("down", lambda: dash.scroll(-3))
        keys.bind("pgup", lambda: dash.scroll_page(+1))
        keys.bind("pgdn", lambda: dash.scroll_page(-1))
        keys.bind("home", lambda: dash.scroll(+10 ** 9))
        keys.bind("end", dash.scroll_end)
        keys.bind("]", lambda: dash.scroll(+5))
        keys.bind("[", lambda: dash.scroll(-5))
        keys.bind("=", dash.scroll_end)
        keys.bind("c", lambda: _flip(args, "no_capture"))
        keys.bind("n", lambda: _flip(args, "no_group"))
        if speaker is not None:
            keys.bind("v", lambda: _scale(speaker, 0.8))
            keys.bind("V", lambda: _scale(speaker, 1.25))
    if speaker is not None:
        control.on_signal(lambda: _toggle(speaker, args.record_dir))

    # SIGTERM is how the launcher ends a segment and how cleanup stops this.
    # Python's default is to stop the process where it stands, which skips the
    # cleanup below and leaves the terminal's scrolling region set, so every
    # later command is squeezed into the bottom few lines of the window. Turned
    # into an exception it takes the same path as ctrl-c.
    def _term(_signum, _frame):
        raise KeyboardInterrupt
    try:
        signal.signal(signal.SIGTERM, _term)
    except (ValueError, OSError):
        pass

    # Built further up, before the first log line: see there.
    if not args.quiet and not args.no_dashboard and not dash.enabled and dash.why:
        # Falling back to plain logging is reasonable; doing it without a word
        # is not, because the panel simply appears to be broken.
        dash.log(dashboard.line("info", "no panel: %s, so this is the log" % dash.why))
    tuned = ("%.4f MHz" % (float(chans[0]) / 1e6) if nch == 1
             else "%d channels, %.3f-%.3f MHz"
                  % (nch, float(chans[0]) / 1e6, float(chans[-1]) / 1e6))
    state = {
        "radio": args.radio_name, "tuned": tuned, "rate": rate,
        "mode": args.mode,
        "format": args.format, "total": args.seconds,
        "frame_ms": 1000.0 * CHUNK / rate, "threshold": args.threshold,
        "audio": bool(speaker), "max_captures": args.max_captures,
        "snr": float("nan"), "last": None,
        "frame_mib": CHUNK * in_bytes / 1048576.0,
        "band": (float(chans[0]), float(chans[-1])), "nch": nch,
        "device": device_name,
        "step": args.step,
        "deemph": bool(getattr(speaker, "deemphasis", False)) if speaker else False,
        "keys": (_keyhelp(speaker, radio) if keys and keys.enabled
                 else ("kill -USR1 %d to record" % os.getpid() if speaker
                       else "[ctrl-c] stop")),
    }
    snr_hist = deque(maxlen=300)
    # How many transmissions each channel has carried this run. Over a band
    # this is the summary that matters: eight hundred channels, and the few
    # that are ever used are what someone would want to tune to next.
    tally = {}

    next_id = 0
    mark_frame = mark_wall = 0.0
    t0 = wall0 = time.time()
    clipped = impulses = empties = 0
    started = False
    src = sys.stdin.buffer if args.source == "-" else open_source(args.source)
    reader = Reader(src, nbytes, depth=args.read_depth)
    fo = open(args.events, "a")
    # Beside the events, not inside them: one is a list of detections and the
    # other a list of runs, and a reader of either should not have to filter
    # out the other.
    runs_path = args.runs or (os.path.splitext(args.events)[0] + "-runs.jsonl")

    def close_capture():
        nonlocal capturing
        if capturing:
            writer.finish()
            capturing = False
            if not args.quiet:
                dash.log(dashboard.line("capture", "written  %s" % cap_name))

    try:
        while frame < target:
            # target counts frames, so a stream delivering at a fraction of
            # realtime would otherwise run far past the time asked for: one
            # 600 s segment took 5876 s. Ending on the clock hands the run
            # back to the launcher, which restarts the stream.
            if time.time() - t0 > wall_limit:
                raise EOFError(
                    "reached the %.0f s wall limit with %.0f s of %.0f s received"
                    % (wall_limit, frame * CHUNK / rate, args.seconds))
            buf = reader.get()
            if buf is None:
                raise EOFError(
                    "source stopped producing samples" if reader.started else
                    "radio produced no samples within %.0f s; did it start?"
                    % START_WAIT)
            started = True

            raw = np.frombuffer(buf, dtype=in_dtype)
            if args.format == "s8":
                # Widen rather than carry the format downstream. The injector,
                # the capture files, analyse.py and the audio all speak the
                # 12-bit domain, and one conversion here is cheaper than four
                # code paths. What it cannot put back is resolution: a capture
                # from 8-bit input is 16-bit wide and 8 bits deep.
                raw = raw.astype(np.int16) * S8_SCALE
            if injectors:
                # The injected samples must reach the capture as well, or the
                # capture path has no self-test of its own: a bug in it could
                # then only be found by writing a separate one.
                for one in injectors:
                    raw = inject(raw, one, frame, center, rate, CHUNK)

            block = raw.tobytes()
            if capturing:
                if not writer.send("data", block):
                    # The queue is full, so the disk is not keeping up. Give up
                    # on this capture rather than wait for it.
                    close_capture()
                else:
                    cap_left -= 1
                    if cap_left <= 0:
                        close_capture()
            ring.append(block)

            acc = np.zeros(NFFT)
            peak = 0
            for o in offs:
                seg = raw[o:o + 2 * NFFT]
                peak = max(peak, int(np.abs(seg).max()))
                z = seg[0::2].astype(np.float64) + 1j * seg[1::2].astype(np.float64)
                acc += np.abs(np.fft.fftshift(np.fft.fft(z * win))) ** 2
            acc /= WINDOWS
            # A frame that reached full scale is intermodulation across the
            # whole band rather than a signal in any one channel, so it is
            # neither searched for detections nor folded into the baseline.
            # Counting it and using it anyway is how a run at 40 dB of gain,
            # saturated in every frame, still reported seven events.
            saturated = peak >= clip_at
            if saturated:
                clipped += 1

            cum = np.concatenate(([0.0], np.cumsum(acc)))
            power_db = (10 * np.log10(np.maximum(cum[ends] - cum[starts], 1e-12))).astype(np.float32)

            hot = set()
            if nfilled >= 60:
                base = np.median(hist[:nfilled], axis=0)
                snr = power_db - base
                last_snr = snr
                cand = np.where(snr > args.threshold)[0]
                if len(cand) > args.max_hot:
                    impulses += 1          # broadband click, not an 8 kHz channel
                    cand = cand[:0]
                if saturated:
                    cand = cand[:0]
                hot = set()
                for c in cand:
                    if not use_contrast:
                        hot.add(int(c))
                        continue
                    a = max(0, c - args.contrast_span)
                    b = min(nch, c + args.contrast_span + 1)
                    local = np.median(np.delete(power_db[a:b], c - a))
                    if power_db[c] - local > args.contrast:
                        hot.add(int(c))

                # One transmitter wider than the channel step lights up every
                # channel it covers, and the grid has no idea they are the same
                # thing: a 125 kHz emission on a 12.5 kHz plan was reported as
                # ten channels, each with its own event, which is the opposite
                # of naming the frequency something is on. Group the channels
                # that are live at once and carry the group, not its parts.
                group_on = not args.no_group
                groups = clusters(hot, args.group_gap) if group_on else [
                    (c, c) for c in sorted(hot)]
                # Bridging neighbours belongs to the grouping, not to the
                # matching: with a gap here as well, --no-group still welded
                # single channels together frame to frame.
                mgap = args.group_gap if group_on else 0

                # An emission drifts a channel or two between frames, so match
                # on overlap rather than on the peak. A group may overlap more
                # than one emission that was being tracked separately, and then
                # they were one all along: merge them, or the ones that lose
                # the race close out as events of their own and a single
                # transmission is reported several times.
                seen = set()
                for lo, hi in groups:
                    over = [k for k, a in active.items()
                            if lo <= a["hi"] + mgap and hi >= a["lo"] - mgap]
                    pk = max(range(lo, hi + 1), key=lambda i: float(snr[i]))
                    if not over:
                        active[next_id] = {"start": frame, "held": 1,
                                           "lo": lo, "hi": hi,
                                           "wlo": lo, "whi": hi,
                                           "peak": pk, "best": float(snr[pk])}
                        seen.add(next_id)
                        next_id += 1
                        continue
                    k = over[0]
                    a = active[k]
                    for other in over[1:]:
                        b = active.pop(other)
                        seen.discard(other)
                        a["start"] = min(a["start"], b["start"])
                        a["held"] = max(a["held"], b["held"])
                        a["wlo"] = min(a["wlo"], b["wlo"])
                        a["whi"] = max(a["whi"], b["whi"])
                        if b["best"] > a["best"]:
                            a["best"], a["peak"] = b["best"], b["peak"]
                    if k not in seen:
                        a["held"] += 1
                        seen.add(k)
                    # lo/hi are this frame's extent, so a brief wide moment
                    # does not leave the match window wide for good; wlo/whi
                    # keep the widest seen, which is what gets reported.
                    a["lo"], a["hi"] = lo, hi
                    a["wlo"] = min(a["wlo"], lo)
                    a["whi"] = max(a["whi"], hi)
                    if float(snr[pk]) > a["best"]:
                        a["best"] = float(snr[pk])
                        a["peak"] = pk

                for k in [k for k in active if k not in seen]:
                    a = active.pop(k)
                    if a["held"] >= args.min_frames:
                        span = (a["whi"] - a["wlo"] + 1) * args.step
                        ev = {
                            "clock": time.strftime("%H:%M:%S", time.localtime(wall0 + a["start"] * CHUNK / rate)),
                            "t": round(a["start"] * CHUNK / rate, 2),
                            "dur": round(a["held"] * CHUNK / rate, 2),
                            "mhz": round(float(chans[a["peak"]]) / 1e6, 4),
                            "snr": round(a["best"], 1),
                            "width_khz": round(span / 1e3, 1),
                            "channels": a["whi"] - a["wlo"] + 1,
                        }
                        events.append(ev)
                        fo.write(json.dumps(ev) + "\n")
                        fo.flush()
                        tally[ev["mhz"]] = tally.get(ev["mhz"], 0) + 1
                        wide = ("  %.0f kHz" % ev["width_khz"]) if ev["channels"] > 1 else ""
                        state["last"] = ("%s  %.4f MHz%s  %.2f s  %.1f dB"
                                         % (ev["clock"], ev["mhz"], wide,
                                            ev["dur"], ev["snr"]))
                        if not args.quiet:
                            dash.log(dashboard.line("event", state["last"]))

                ripe = [k for k, a in active.items() if a["held"] == hold_for]
                if ripe and not capturing and not args.no_capture and ncap < args.max_captures:
                    c0 = active[ripe[0]]["peak"]
                    cap_name = os.path.join(
                        args.capture_dir,
                        "cap_%.4fMHz_t%07.1f.cs16" % (float(chans[c0]) / 1e6, frame * CHUNK / rate))
                    writer.send("open", cap_name)
                    for pre in ring:
                        writer.send("data", pre)
                    capturing = True
                    cap_left = args.post_frames
                    ncap += 1
                    iqlib.write_sidecar(
                        cap_name, channel_hz=float(chans[c0]), center_hz=center,
                        sample_rate=rate, started_at=time.time(), tool="airband monitor")
                    if not args.quiet:
                        # c0, not c: c is whatever the detection loop above
                        # happened to leave behind, which is a different
                        # channel from the one being captured whenever more
                        # than one was live, and is not bound at all on a
                        # frame where that loop did not run.
                        dash.log(dashboard.line("capture", "started  %.4f MHz "
                                             "at t=%.1f s"
                                             % (float(chans[c0]) / 1e6,
                                                frame * CHUNK / rate)))

            if speaker is not None:
                # Every frame is fed, open or shut: the filters carry state
                # between blocks and skipping one puts a step in the middle of
                # the audio. Only the gate decides what is heard.
                retune = None
                # A broadcast station never stops, so the baseline it is
                # measured against rises to meet it and the detector sees a
                # flat channel: nothing to open the gate, and silence. The
                # detector is right -- there is no event -- so the gate is
                # told to stay open rather than the detector made to lie.
                if args.no_squelch:
                    live = True
                elif args.audio_threshold is None:
                    live = sel in hot
                else:
                    # The detector's own list still drives the log. The speaker
                    # asks a harder question of the same measurement, so a weak
                    # hit is recorded without being played.
                    live = (sel in hot
                            and float(snr[sel]) >= args.audio_threshold)
                if not live and hot and nch > 1 and not speaker.gate.open:
                    # The loudest of them, not the lowest-numbered. sorted()[0]
                    # followed whichever channel came first in the grid, so a
                    # quiet one below a busy one won every time simply for
                    # being lower in frequency.
                    best = max(hot, key=lambda c: float(snr[c]))
                    # And it must clear the speaker's own threshold too. Setting
                    # live here unconditionally let every weak hit through by
                    # the back door, which is the whole thing --audio-threshold
                    # exists to stop.
                    if (args.audio_threshold is None
                            or float(snr[best]) >= args.audio_threshold):
                        sel = best
                        retune = float(chans[sel]) - center
                        live = True
                speaker.send(block, live, retune)

            if dash.enabled:
                now = time.time()
                recv = (frame + 1) * CHUNK / rate
                # With audio the bar follows what is being listened to. With
                # no audio there is no "current" channel, so it follows the
                # loudest, which is the only number worth a bar.
                if last_snr is None:
                    live = float("nan")
                elif speaker is not None:
                    live = float(last_snr[sel])
                else:
                    live = float(last_snr.max())
                snr_hist.append(live)
                state.update(
                    busy=sorted(tally.items(), key=lambda kv: (-kv[1], kv[0])),
                    live=[round(float(chans[i]) / 1e6, 4) for i in sorted(hot)],
                    spectrum=(last_snr if nch > 1 else None),
                    snr_hist=(None if nch > 1 else snr_hist),
                    hist_seconds=len(snr_hist) * CHUNK / rate,
                    levels=(speaker.levels if speaker else None),
                    level_peak=(speaker.level_peak if speaker else 1e-9),
                    recording=bool(speaker and speaker.recording),
                    rec_seconds=(speaker.rec_samples / args.audio_rate
                                 if speaker else 0.0),
                    rec_name=(os.path.basename(speaker.rec_path)
                              if speaker and speaker.rec_path else ""),
                    preroll=(speaker.preroll_seconds if speaker else 0.0),
                    # Read fresh every frame, because the keys move them:
                    # a panel showing what the run was started with would be
                    # wrong the moment anything was turned.
                    gain=radio.gain, bandwidth=radio.bandwidth,
                    threshold=args.threshold,
                    capture_on=not args.no_capture,
                    group_on=not args.no_group,
                    contrast_on=use_contrast,
                    volume=(speaker.gain if speaker else 0.0),
                    elapsed=recv, realtime=recv / max(now - t0, 1e-6),
                    open=bool(speaker and speaker.gate.open),
                    listening=("%.4f MHz" % (float(chans[sel]) / 1e6)) if speaker else "",
                    snr=live, events=len(events), captures=ncap,
                    impulses=impulses, clipped=clipped,
                    cap_drops=writer.dropped,
                    audio_drops=speaker.dropped if speaker else 0,
                    audio_failed=(speaker.failed if speaker else None),
                    )
                dash.draw(state)

            if not saturated:
                hist[hp] = power_db
                hp = (hp + 1) % args.baseline_frames
                nfilled = min(nfilled + 1, args.baseline_frames)
            frame += 1

            if frame % 285 == 0:
                elapsed = time.time() - t0
                received = frame * CHUNK / rate
                # The ratio over this interval, not only the average: a stall
                # that stops reception for forty minutes barely moves the
                # average, which is how ninety minutes of one run went unseen.
                span = elapsed - mark_wall
                now_x = (received - mark_frame) / span if span > 0 else 0.0
                mark_frame, mark_wall = received, elapsed
                if not args.quiet:
                    dash.log(dashboard.line("info",
                          "%.0fs in %.0fs \u00b7 %.2fx now, %.2fx avg \u00b7 "
                          "%d event%s \u00b7 %d impulse \u00b7 %d clipped"
                          % (received, elapsed, now_x, received / elapsed,
                             len(events), "" if len(events) == 1 else "s",
                             impulses, clipped)))
                if frame > 285 and now_x < 0.5:
                    dash.log(dashboard.line("warn", "%.2fx realtime over the last "
                          "%.0f s, so the band went unwatched for most of it"
                          % (now_x, span)))
    except (EOFError, KeyboardInterrupt) as exc:
        if not args.quiet:
            dash.log(dashboard.line("info", "stopped: %s" % exc))
    finally:
        for a in active.values():
            if a["held"] >= args.min_frames:
                ev = {
                    "clock": time.strftime("%H:%M:%S", time.localtime(wall0 + a["start"] * CHUNK / rate)),
                    "t": round(a["start"] * CHUNK / rate, 2),
                    "dur": round(a["held"] * CHUNK / rate, 2),
                    "mhz": round(float(chans[a["peak"]]) / 1e6, 4),
                    "snr": round(a["best"], 1),
                    "width_khz": round((a["whi"] - a["wlo"] + 1) * args.step / 1e3, 1),
                    "channels": a["whi"] - a["wlo"] + 1,
                }
                events.append(ev)
                fo.write(json.dumps(ev) + "\n")
        reader.stop()
        if reader.dropped:
            print(dashboard.line("warn", "the detector fell behind the radio: "
                  "dropped %d frame%s. Raise --read-depth, or lower the rate"
                  % (reader.dropped, "" if reader.dropped == 1 else "s")),
                  flush=True)
        if keys is not None:
            keys.stop()
        dash.close()
        close_capture()
        writer.stop()
        if speaker is not None:
            speaker.stop()
            if speaker.failed:
                dash.log(dashboard.line("error", "audio stopped: %s" % speaker.failed))
            if speaker.dropped:
                dash.log(dashboard.line("warn", "dropped %d audio block%s; the "
                      "player could not keep up"
                      % (speaker.dropped, "" if speaker.dropped == 1 else "s")))
        fo.close()
        if args.source != "-":
            src.close()
        elapsed = max(time.time() - t0, 1e-3)
        if writer.failed:
            dash.log(dashboard.line("error", "capture writing failed: %s" % writer.failed))
        if writer.dropped:
            dash.log(dashboard.line("warn", "the disk could not keep up: dropped %d "
                  "capture blocks and deleted %d incomplete recording%s"
                  % (writer.dropped, writer.discarded,
                     "" if writer.discarded == 1 else "s")))
        print(dashboard.rule("%d event%s in %.0fs \u00b7 %.2fx \u00b7 "
                             "%d impulse \u00b7 %d clipped"
                             % (len(events), "" if len(events) == 1 else "s",
                                frame * CHUNK / rate,
                                frame * CHUNK / rate / max(elapsed, 1e-9),
                                impulses, clipped)), flush=True)

        # A run that found nothing used to leave no trace at all, which is the
        # one case where the trace matters most: an hour of quiet and an hour
        # that never started look the same afterwards. One line a run says
        # what was watched, for how long, and that nothing was heard.
        try:
            with open(runs_path, "a") as rf:
                rf.write(json.dumps({
                    "started": time.strftime("%Y-%m-%dT%H:%M:%S",
                                             time.localtime(wall0)),
                    "seconds": round(frame * CHUNK / rate, 1),
                    "mode": args.mode,
                    "low_mhz": round(args.low / 1e6, 4),
                    "high_mhz": round(args.high / 1e6, 4),
                    "step_khz": round(args.step / 1e3, 3),
                    "channels": int(nch),
                    "centre_mhz": round(center / 1e6, 4),
                    "rate_msps": round(rate / 1e6, 3),
                    "threshold_db": args.threshold,
                    "events": len(events),
                    "impulse": impulses,
                    "clipped": clipped,
                    "realtime": round(frame * CHUNK / rate / max(elapsed, 1e-9), 3),
                }) + "\n")
        except OSError as exc:
            dash.log(dashboard.line("warn", "could not write the run log: %s" % exc))
    return 0


if __name__ == "__main__":
    sys.exit(main())
