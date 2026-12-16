#!/usr/bin/env python3
"""Inspect an IQ capture the monitor wrote.

Five views of the same file, because deciding whether a detection is real takes
more than one. The order they were useful in: timeline to see whether a carrier
is there at all, carrier for its offset and modulation, tones to rule out
signalling, voice to decide whether a person is speaking, wav to listen.
"""
from __future__ import annotations

import argparse
import os
import sys

import numpy as np
from scipy.signal import firwin, lfilter, resample_poly

import iqlib

# Tone pairs used by SELCAL, the system a ground station uses to ring one
# aircraft. A tone that sits on one of these for a full second is signalling,
# not speech; a tone that moves every frame is a vowel formant.
SELCAL = {
    "A": 312.6, "B": 346.7, "C": 384.6, "D": 426.6, "E": 473.2, "F": 524.8,
    "G": 582.1, "H": 645.7, "J": 716.1, "K": 794.3, "L": 881.0, "M": 977.2,
    "P": 1083.9, "Q": 1202.3, "R": 1333.5, "S": 1479.1,
}


def open_capture(path, channel=None, center=None, rate=None, out_rate=100_000):
    meta = iqlib.read_meta(path)
    channel_hz = channel * 1e6 if channel else meta.get("channel_hz")
    center_hz = center if center else meta.get("center_hz")
    sample_rate = int(rate) if rate else meta.get("sample_rate")
    missing = [n for n, v in (("channel", channel_hz), ("center", center_hz),
                              ("sample rate", sample_rate)) if not v]
    if missing:
        raise SystemExit(
            "%s: no sidecar and no %s given on the command line"
            % (os.path.basename(path), ", ".join(missing)))
    z = iqlib.load_channel(path, channel_hz, center_hz, sample_rate, out_rate)
    return z, out_rate, channel_hz


def cmd_timeline(args):
    """Is there a carrier, and when."""
    z, rate, _ = open_capture(args.capture, args.channel, args.center, args.rate)
    nfft, hop = 4096, int(rate * 0.1)
    freqs = np.fft.fftshift(np.fft.fftfreq(nfft, 1.0 / rate))
    sel = np.abs(freqs) <= 6000
    rows = (len(z) - nfft) // hop
    win = np.hanning(nfft)
    mat = np.empty((rows, int(sel.sum())))
    for i in range(rows):
        seg = z[i * hop:i * hop + nfft] * win
        mat[i] = 10 * np.log10(np.maximum(
            np.abs(np.fft.fftshift(np.fft.fft(seg)))[sel] ** 2, 1e-12))
    floor = np.median(mat)
    print("%s  %.1f s  floor %.1f dB" % (os.path.basename(args.capture), len(z) / rate, floor))
    print("   time   peak bin     above floor")
    for i in range(rows):
        peak = mat[i].max()
        mark = "  <--" if peak - floor > 20 else ""
        print("  %5.1fs  %+8.0f Hz  %7.1f dB%s"
              % (i * hop / rate, freqs[sel][mat[i].argmax()], peak - floor, mark))


def cmd_carrier(args):
    """Carrier offset, sideband shape and modulation depth."""
    z, rate, channel_hz = open_capture(args.capture, args.channel, args.center, args.rate)
    span = iqlib.carrier_span(z, rate)
    if span is None:
        print("%s: no carrier" % os.path.basename(args.capture))
        return
    a, b = span
    seg = z[a:b]
    offset = iqlib.carrier_offset(seg, rate)
    print("%s  carrier %.2f to %.2f s (%.2f s)"
          % (os.path.basename(args.capture), a / rate, b / rate, (b - a) / rate))
    print("  offset %+.1f Hz  ->  %.6f MHz" % (offset, channel_hz / 1e6 + offset / 1e6))

    nfft = 8192
    frames = max(len(seg) // nfft, 1)
    spec = np.zeros(nfft)
    for i in range(frames):
        block = seg[i * nfft:(i + 1) * nfft]
        if len(block) < nfft:
            break
        spec += np.abs(np.fft.fftshift(np.fft.fft(block * np.hanning(nfft)))) ** 2
    spec /= frames
    freqs = np.fft.fftshift(np.fft.fftfreq(nfft, 1.0 / rate))
    floor = np.median(spec[np.abs(freqs) > 8000])
    rel = 10 * np.log10(np.maximum(spec, 1e-12) / floor)
    print("  carrier peak %+.1f dB" % rel[np.argmax(spec)])
    print("  sidebands, dB above floor:")
    for d in (100, 300, 500, 800, 1000, 2000, 3000, 5000):
        hi = np.argmin(np.abs(freqs - (offset + d)))
        lo = np.argmin(np.abs(freqs - (offset - d)))
        print("    +-%5d Hz   upper %+6.1f   lower %+6.1f" % (d, rel[hi], rel[lo]))

    env, _ = iqlib.am_envelope(seg, rate, out_rate=16000, band=(20.0, 7000.0))
    dc = np.abs(resample_poly(seg, 16000, rate)).mean()
    print("  modulation depth about %.0f%%" % (100 * env.std() * np.sqrt(2) / max(dc, 1e-9)))


def cmd_tones(args):
    """Track the strongest modulation tone every 100 ms."""
    z, rate, _ = open_capture(args.capture, args.channel, args.center, args.rate)
    span = iqlib.carrier_span(z, rate)
    if span is None:
        print("%s: no carrier" % os.path.basename(args.capture))
        return
    a, b = span
    env = np.abs(z[a:b]).astype(np.float64)
    width = int(rate * 0.1)
    print("%s  carrier %.2f to %.2f s" % (os.path.basename(args.capture), a / rate, b / rate))
    print("   time   strongest tones          nearest SELCAL")
    for i in range(len(env) // width):
        block = env[i * width:(i + 1) * width].copy()
        block -= block.mean()
        spec = np.abs(np.fft.rfft(block * np.hanning(len(block)))) ** 2
        freqs = np.fft.rfftfreq(len(block), 1.0 / rate)
        keep = (freqs > 250) & (freqs < 1600)
        f, s = freqs[keep], spec[keep]
        top = np.argsort(-s)[:3]
        hits = []
        for t in sorted(f[top]):
            name, val = min(SELCAL.items(), key=lambda kv: abs(kv[1] - t))
            if abs(val - t) < 8:
                hits.append("%s(%.1f)" % (name, val))
        print("  %5.2fs  %-24s %s"
              % (a / rate + i * 0.1,
                 " ".join("%.0f" % f[t] for t in sorted(top)),
                 ",".join(hits) if hits else "-"))
    print("  SELCAL holds a pair for a full second; a tone that moves every "
          "frame is a vowel formant.")


def cmd_voice(args):
    """Autocorrelation pitch tracking over the carrier."""
    z, rate, _ = open_capture(args.capture, args.channel, args.center, args.rate)
    span = iqlib.carrier_span(z, rate)
    if span is None:
        print("%s: no carrier" % os.path.basename(args.capture))
        return
    a, b = span
    out_rate = 8000
    zz = resample_poly(z[a:b], out_rate, rate)
    env = np.abs(zz).astype(np.float64)
    env -= env.mean()
    env = lfilter(firwin(201, 80.0 / (out_rate / 2), pass_zero=False), [1.0], env)

    width, hop = int(out_rate * 0.03), int(out_rate * 0.015)
    lo, hi = int(out_rate / 400), int(out_rate / 70)      # 70 to 400 Hz
    f0, clarity = [], []
    for i in range((len(env) - width) // hop):
        w = env[i * hop:i * hop + width] * np.hanning(width)
        if np.sum(w * w) < 1e-12:
            f0.append(0.0); clarity.append(0.0); continue
        ac = np.correlate(w, w, "full")[width - 1:]
        ac /= ac[0] + 1e-12
        j = int(np.argmax(ac[lo:hi]))
        f0.append(out_rate / (lo + j)); clarity.append(float(ac[lo:hi][j]))
    f0, clarity = np.array(f0), np.array(clarity)
    voiced = clarity > 0.30
    print("%s  carrier %.2f s" % (os.path.basename(args.capture), (b - a) / rate))
    print("  voiced frames %d of %d (%.0f%%)" % (voiced.sum(), len(voiced), 100 * voiced.mean()))
    if voiced.any():
        print("  F0 median %.0f Hz, 10th to 90th %.0f to %.0f Hz"
              % (np.median(f0[voiced]), np.percentile(f0[voiced], 10), np.percentile(f0[voiced], 90)))
        track = " ".join("%.0f" % x if v else "-" for x, v in zip(f0[:60], voiced[:60]))
        print("  pitch, 15 ms steps: %s" % track)
        print("  Noise does not hold one pitch across consecutive frames.")


def cmd_wav(args):
    """AM demodulate to a listenable wav."""
    z, rate, _ = open_capture(args.capture, args.channel, args.center, args.rate)
    span = iqlib.carrier_span(z, rate)
    if span is not None and not args.whole:
        z = z[span[0]:span[1]]
    audio, out_rate = iqlib.am_envelope(z, rate, out_rate=16000)
    if args.agc:
        step = int(out_rate * 0.05)
        for i in range(len(audio) // step):
            block = audio[i * step:(i + 1) * step]
            peak = np.abs(block).max()
            if peak > 1e-9:
                audio[i * step:(i + 1) * step] = block / peak * 0.8
    out = args.out or os.path.splitext(args.capture)[0] + ".wav"
    iqlib.write_wav(out, audio, out_rate, normalise=not args.agc)
    print("%s  %.2f s  ->  %s" % (os.path.basename(args.capture), len(audio) / out_rate, out))


def main(argv=None):
    p = argparse.ArgumentParser(description="Inspect an airband IQ capture.")
    sub = p.add_subparsers(dest="cmd", required=True)
    for name, fn, help_ in (
        ("timeline", cmd_timeline, "is a carrier present, and when"),
        ("carrier", cmd_carrier, "carrier offset, sidebands, modulation depth"),
        ("tones", cmd_tones, "modulation tone every 100 ms, against the SELCAL table"),
        ("voice", cmd_voice, "pitch tracking, to decide whether this is speech"),
        ("wav", cmd_wav, "AM demodulate to wav"),
    ):
        s = sub.add_parser(name, help=help_, description=fn.__doc__)
        s.add_argument("capture", help=".cs16 capture")
        s.add_argument("--channel", type=float, help="channel in MHz, if there is no sidecar")
        s.add_argument("--center", type=float, help="capture centre in Hz, if there is no sidecar")
        s.add_argument("--rate", type=float, help="capture sample rate in Hz, if there is no sidecar")
        if name == "wav":
            s.add_argument("--out", help="output path")
            s.add_argument("--whole", action="store_true", help="demodulate the whole file")
            s.add_argument("--agc", action="store_true", help="block normalise, easier to hear")
        s.set_defaults(fn=fn)
    args = p.parse_args(argv)
    return args.fn(args) or 0


if __name__ == "__main__":
    sys.exit(main())
