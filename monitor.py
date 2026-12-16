#!/usr/bin/env python3
"""Watch every VHF airband channel at once and record what transmits.

A conventional scanner visits one channel at a time. Dwelling a few hundred
milliseconds on each, a pass over 800 channels takes minutes, while an airband
transmission lasts two to five seconds. The arithmetic does not work.

This reads the whole band in one go instead. Each 105 ms frame is turned into a
power spectrum, the spectrum is split along the 25 kHz channel grid, and every
channel is compared against its own rolling baseline. When one rises above that
baseline and stays up, the raw IQ around the event is written to disk.

Feed it SC16Q11 samples on stdin or through a FIFO; see airband-monitor.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import queue
import sys
import threading
import time
from collections import deque

import numpy as np

import iqlib

NFFT = 8192              # 2441 Hz bins at 20 MSPS
WINDOWS = 24             # FFTs averaged per frame
CHUNK = 2_097_152        # samples per frame: 8 MiB, 105 ms at 20 MSPS
CLIP = 2040              # SC16Q11 is 12 bit signed, so this is near full scale
START_WAIT = 30.0        # seconds to wait for the radio's first sample
STALL_WAIT = 2.0         # seconds of mid-stream silence that means the stream died


def grid_offset_centre(lo, hi, step):
    """Mid-range, moved half a channel off the grid, so the receiver's own DC
    spike falls between two channels instead of inside one."""
    mid = (lo + hi) / 2
    return lo + round((mid - lo) / step) * step + step / 2


def build_channels(center, sample_rate, lo, hi, step, halfbw, exclude=()):
    """Map each channel onto the FFT bins that fall inside it.

    exclude drops channels outright. A local interferer transmits whenever it
    is powered rather than when an aircraft talks, so it is detected again and
    again: one carrier 6.6 kHz off the 25 kHz grid produced 90 percent of a
    run's events and took captures that belonged to real traffic. No measure
    in the detector separates it from a signal, because by those measures it
    is one. Naming it is the way past it.
    """
    freqs = np.fft.fftshift(np.fft.fftfreq(NFFT, 1.0 / sample_rate)) + center
    wanted = np.arange(lo, hi + 1, step)
    for bad in exclude:
        wanted = wanted[np.abs(wanted - bad) > step / 2]
    if not len(wanted):
        raise SystemExit("every channel of the requested range was excluded")
    spans = [np.where(np.abs(freqs - f) <= halfbw)[0] for f in wanted]
    keep = [i for i, s in enumerate(spans) if len(s)]
    if not keep:
        raise SystemExit("no channel of the requested range falls inside the tuned band")
    chans = wanted[keep]
    spans = [spans[i] for i in keep]
    starts = np.array([s[0] for s in spans])
    ends = np.array([s[-1] + 1 for s in spans])
    return chans, starts, ends


def inject(raw, spec, frame, center, sample_rate):
    """Add a synthetic AM signal of known strength, to test the detector.

    Zero events only mean something if the detector can be shown to work. This
    is how the detection floor in the README was measured.
    """
    freq_hz, level_db, period_s, on_s = spec
    now = frame * CHUNK / sample_rate
    if (now % period_s) >= on_s:
        return raw
    k = np.arange(CHUNK, dtype=np.float64)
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
    p.add_argument("source", help="FIFO or file of interleaved int16 IQ, or - for stdin")
    p.add_argument("--seconds", type=float, default=3600.0, help="how long to run")
    p.add_argument("--events", default="events.jsonl", help="where to append detections")

    rf = p.add_argument_group("radio")
    rf.add_argument("--center", type=float, default=0,
                    help="tuned centre in Hz; 0 derives it from the channel range, "
                         "offset from the grid so the DC spike lands between two "
                         "channels rather than inside one")
    rf.add_argument("--sample-rate", type=float, default=20e6, help="sample rate in Hz")
    rf.add_argument("--low", type=float, default=118e6, help="first channel in Hz")
    rf.add_argument("--high", type=float, default=137.975e6, help="last channel in Hz")
    rf.add_argument("--step", type=float, default=25e3, help="channel spacing in Hz")
    rf.add_argument("--halfbw", type=float, default=3.5e3,
                    help="half width integrated per channel, in Hz")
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

    p.add_argument("--inject", metavar="MHZ:dBFS:PERIOD:ON",
                   help="add a synthetic AM signal to test the detector, "
                        "for example xxx.xxx:-55:25:4")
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
    p.add_argument("--quiet", action="store_true", help="suppress progress lines")
    args = p.parse_args(argv)

    rate = int(args.sample_rate)
    center = args.center or grid_offset_centre(args.low, args.high, args.step)
    excluded = [float(x) * 1e6 for x in args.exclude.split(",") if x.strip()]
    chans, starts, ends = build_channels(
        center, rate, args.low, args.high, args.step, args.halfbw, excluded)
    nch = len(chans)
    if excluded and not args.quiet:
        print("ignoring %s MHz" % ", ".join("%.4f" % (x / 1e6) for x in excluded),
              flush=True)

    win = np.hanning(NFFT)
    offs = (np.linspace(0, CHUNK - NFFT, WINDOWS).astype(np.int64)) * 2
    hist = np.zeros((args.baseline_frames, nch), dtype=np.float32)
    hp = nfilled = 0
    active, events = {}, []
    injector = parse_inject(args.inject) if args.inject else None
    if injector and not args.quiet:
        print("injecting %.4f MHz at %.1f dBFS, %.0f s on every %.0f"
              % (injector[0] / 1e6, injector[1], injector[3], injector[2]), flush=True)

    ring = deque(maxlen=args.pre_frames)
    writer = CaptureWriter(args.capture_queue
                           or args.pre_frames + args.post_frames + 8)
    capturing, cap_left, cap_name, ncap = False, 0, None, 0
    if not args.no_capture:
        os.makedirs(args.capture_dir, exist_ok=True)

    nbytes = CHUNK * 4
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
    mark_frame = mark_wall = 0.0
    t0 = wall0 = time.time()
    clipped = impulses = empties = 0
    started = False
    buf = bytearray(nbytes)
    mv = memoryview(buf)
    src = sys.stdin.buffer if args.source == "-" else open_source(args.source)
    fo = open(args.events, "a")

    def close_capture():
        nonlocal capturing
        if capturing:
            writer.finish()
            capturing = False
            if not args.quiet:
                print("   capture written: %s" % cap_name, flush=True)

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
            got = 0
            while got < nbytes:
                n = src.readinto(mv[got:])
                if not n:
                    # Before the first sample this is the radio still starting
                    # up; after it, the stream has died and the run should end
                    # so that the launcher can restart it.
                    empties += 1
                    if empties * 0.02 > (STALL_WAIT if started else START_WAIT):
                        raise EOFError(
                            "source stopped producing samples" if started else
                            "radio produced no samples within %.0f s; did it start?"
                            % START_WAIT)
                    time.sleep(0.02)
                    continue
                started = True
                empties = 0
                got += n

            raw = np.frombuffer(buf, dtype="<i2")
            if injector:
                raw = inject(raw, injector, frame, center, rate)
                # Put the injected samples back into the buffer before it is
                # copied, so a capture carries what the detector saw. Injecting
                # after the copy is why injected captures came out empty, which
                # left the capture path with no self-test of its own: a bug in
                # it could only be found by writing a separate one.
                buf[:] = raw.astype("<i2").tobytes()

            block = bytes(buf)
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
            saturated = peak >= CLIP
            if saturated:
                clipped += 1

            cum = np.concatenate(([0.0], np.cumsum(acc)))
            power_db = (10 * np.log10(np.maximum(cum[ends] - cum[starts], 1e-12))).astype(np.float32)

            if nfilled >= 60:
                base = np.median(hist[:nfilled], axis=0)
                snr = power_db - base
                cand = np.where(snr > args.threshold)[0]
                if len(cand) > args.max_hot:
                    impulses += 1          # broadband click, not an 8 kHz channel
                    cand = cand[:0]
                if saturated:
                    cand = cand[:0]
                hot = set()
                for c in cand:
                    a = max(0, c - args.contrast_span)
                    b = min(nch, c + args.contrast_span + 1)
                    local = np.median(np.delete(power_db[a:b], c - a))
                    if power_db[c] - local > args.contrast:
                        hot.add(int(c))

                for c in list(active):
                    if c not in hot:
                        start, best, held = active.pop(c)
                        if held >= args.min_frames:
                            ev = {
                                "clock": time.strftime("%H:%M:%S", time.localtime(wall0 + start * CHUNK / rate)),
                                "t": round(start * CHUNK / rate, 2),
                                "dur": round(held * CHUNK / rate, 2),
                                "mhz": round(float(chans[c]) / 1e6, 4),
                                "snr": round(best, 1),
                            }
                            events.append(ev)
                            fo.write(json.dumps(ev) + "\n")
                            fo.flush()

                ripe = [c for c in hot if c in active and active[c][2] + 1 == hold_for]
                if ripe and not capturing and not args.no_capture and ncap < args.max_captures:
                    c0 = ripe[0]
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
                        print("   capture started: %.4f MHz at t=%.1f s"
                              % (float(chans[c0]) / 1e6, frame * CHUNK / rate), flush=True)

                for c in hot:
                    if c in active:
                        active[c][1] = max(active[c][1], float(snr[c]))
                        active[c][2] += 1
                    else:
                        active[c] = [frame, float(snr[c]), 1]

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
                    print("  %5.0fs received / %5.0fs elapsed (%.2fx now, %.2fx avg)  "
                          "events %d  impulse frames %d  clipped %d"
                          % (received, elapsed, now_x, received / elapsed,
                             len(events), impulses, clipped), flush=True)
                if frame > 285 and now_x < 0.5:
                    print("  warning: %.2fx realtime over the last %.0f s, so the "
                          "band went unwatched for most of it" % (now_x, span),
                          flush=True)
    except (EOFError, KeyboardInterrupt) as exc:
        if not args.quiet:
            print("stopped: %s" % exc, flush=True)
    finally:
        for c, (start, best, held) in active.items():
            if held >= args.min_frames:
                ev = {
                    "clock": time.strftime("%H:%M:%S", time.localtime(wall0 + start * CHUNK / rate)),
                    "t": round(start * CHUNK / rate, 2),
                    "dur": round(held * CHUNK / rate, 2),
                    "mhz": round(float(chans[c]) / 1e6, 4),
                    "snr": round(best, 1),
                }
                events.append(ev)
                fo.write(json.dumps(ev) + "\n")
        close_capture()
        writer.stop()
        fo.close()
        if args.source != "-":
            src.close()
        elapsed = max(time.time() - t0, 1e-3)
        if writer.failed:
            print("capture writing failed: %s" % writer.failed, flush=True)
        if writer.dropped:
            print("  warning: the disk could not keep up: dropped %d capture "
                  "blocks and deleted %d incomplete recording(s)"
                  % (writer.dropped, writer.discarded), flush=True)
        print("done. %d frames (%.0fs received in %.0fs, %.2fx), %d events, "
              "%d impulse frames, %d clipped"
              % (frame, frame * CHUNK / rate, elapsed, frame * CHUNK / rate / elapsed,
                 len(events), impulses, clipped), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
