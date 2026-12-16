"""Shared IQ handling for the airband tools.

Captures are interleaved signed 16-bit IQ (SC16Q11, as bladeRF-cli writes it).
Every capture carries a sidecar JSON describing the centre frequency and the
sample rate, so the analysis tools never have to guess what a file contains.
"""
from __future__ import annotations

import json
import os
import re
import wave

import numpy as np
from scipy.signal import firwin, lfilter, resample_poly

BLOCK = 1 << 23          # samples read at a time
OVERLAP = 4000           # samples carried between blocks, to hide filter edges


def sidecar_path(cs16_path: str) -> str:
    return os.path.splitext(cs16_path)[0] + ".json"


def write_sidecar(cs16_path: str, **meta) -> str:
    path = sidecar_path(cs16_path)
    with open(path, "w") as fh:
        json.dump(meta, fh, indent=1)
    return path


def read_meta(cs16_path: str) -> dict:
    """Capture metadata, from the sidecar if present, else from the file name.

    Falling back to the name keeps older captures usable, but only the sidecar
    carries the centre frequency and sample rate, so a bare name is not enough
    to extract a channel.
    """
    path = sidecar_path(cs16_path)
    if os.path.exists(path):
        with open(path) as fh:
            return json.load(fh)
    m = re.search(r"cap_([\d.]+)MHz", os.path.basename(cs16_path))
    meta = {}
    if m:
        meta["channel_hz"] = float(m.group(1)) * 1e6
    return meta


def load_channel(path, channel_hz, center_hz, sample_rate, out_rate=100_000):
    """Mix one channel down to baseband and decimate to out_rate.

    Returns complex64 samples at out_rate. The decimation factor has to divide
    sample_rate exactly; 20 MHz to 100 kHz is the pairing the monitor produces.
    """
    decim = sample_rate // out_rate
    if decim * out_rate != sample_rate:
        raise ValueError(
            "sample rate %d is not an integer multiple of %d" % (sample_rate, out_rate)
        )
    offset = channel_hz - center_hz
    parts, consumed, tail = [], 0, None
    with open(path, "rb") as fh:
        while True:
            raw = fh.read(BLOCK * 4)
            if len(raw) < 8 * OVERLAP:
                break
            iq = np.frombuffer(raw, dtype="<i2")
            x = iq[0::2].astype(np.float32) + 1j * iq[1::2].astype(np.float32)
            k = np.arange(consumed, consumed + len(x), dtype=np.float64)
            consumed += len(x)
            x *= np.exp(-2j * np.pi * (offset / sample_rate) * k).astype(np.complex64)
            if tail is not None:
                x = np.concatenate([tail, x])
            tail = x[-OVERLAP:].copy()
            y = resample_poly(x, 1, decim, window=("kaiser", 8.0))
            parts.append(y[OVERLAP // decim if parts else 0:])
    if not parts:
        raise ValueError("%s holds no usable samples" % path)
    return np.concatenate(parts)


def am_envelope(z, in_rate, out_rate=16_000, band=(300.0, 3400.0)):
    """AM envelope detection, band limited to speech.

    An AM carrier is recovered by taking the magnitude of the complex baseband,
    which is why a constant frequency offset does not matter here.
    """
    zz = resample_poly(z, out_rate, in_rate)
    env = np.abs(zz).astype(np.float64)
    env -= env.mean()
    taps = firwin(255, [band[0] / (out_rate / 2), band[1] / (out_rate / 2)], pass_zero=False)
    return lfilter(taps, [1.0], env), out_rate


def carrier_span(z, rate, margin_db=14.0, nfft=2048):
    """(start, stop) sample indices of the carrier, or None if there is none.

    Each frame is judged against its own spectrum rather than against the other
    frames: a frame holding a carrier has a sharp peak standing above its own
    noise, whatever fraction of the capture the carrier occupies.

    Referring a frame to a percentile over the capture's frames fails exactly
    when the carrier fills the capture, because then the percentile sits inside
    the carrier and nothing clears it. That is the case for every transmission
    longer than the capture window, which is to say the ones worth measuring: a
    capture of an injected signal known to be present reported no carrier.
    """
    frames = len(z) // nfft
    if frames < 4:
        return None
    win = np.hanning(nfft)
    contrast = np.empty(frames)
    for i in range(frames):
        sp = np.abs(np.fft.fft(z[i * nfft:(i + 1) * nfft] * win))
        sp_db = 20 * np.log10(np.maximum(sp, 1e-9))
        contrast[i] = sp_db.max() - np.median(sp_db)
    hot = np.nonzero(contrast > margin_db)[0]
    if not len(hot):
        return None
    return hot[0] * nfft, (hot[-1] + 1) * nfft


def carrier_offset(z, rate, nfft=1 << 17):
    """Carrier offset from the channel centre, in Hz."""
    n = min(len(z), nfft)
    spec = np.fft.fftshift(np.fft.fft(z[:n] * np.hanning(n)))
    freqs = np.fft.fftshift(np.fft.fftfreq(n, 1.0 / rate))
    return float(freqs[np.argmax(np.abs(spec))])


def write_wav(path, samples, rate, normalise=True):
    a = np.asarray(samples, dtype=np.float64)
    if normalise:
        peak = np.abs(a).max()
        if peak > 0:
            a = a / peak * 0.9
    with wave.open(path, "w") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(np.clip(a * 32767, -32767, 32767).astype("<i2").tobytes())
    return path
