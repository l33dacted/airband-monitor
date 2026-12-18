"""Live audio for the monitor: one channel demodulated as the stream arrives.

The monitor reads the whole band, so hearing a channel means pulling it out of
a 20 MHz stream in real time. That is done the way a radio does it, and in the
same order: mix the channel to zero, decimate to an audio rate, detect the AM
envelope, then gate the result.

The gate is the point. A receiver left open on a quiet channel plays nothing
but noise, and a channel is quiet almost all the time. The detector already
decides when a channel is transmitting, so the gate is driven from that rather
than from a second threshold of its own: the audio opens on the same evidence
that writes an event, and closes a moment after it goes.

Two things have to survive a frame boundary or the audio clicks at 9.5 Hz:
the mixer's phase, which is carried as a running sample count, and the first
filter's memory, which is carried as a tail of input samples prepended to the
next block.

The mix is folded into the first filter's taps rather than applied to the
samples. Mixing 2.1 million samples a frame means building the same number of
complex exponentials, which measured 25 ms, more than the filtering it feeds;
modulating the thousand taps instead costs nothing, and leaves the channel at a
known offset in the intermediate band which one short exponential undoes after
the decimation has thrown away 99.2 percent of the samples.
"""
from __future__ import annotations

import collections
import concurrent.futures
import os
import queue
import re
import shutil
import struct
import subprocess
import threading
import time

import numpy as np
from scipy.signal import firwin, lfilter, upfirdn


def _factor_pair(total):
    """Split a decimation into (coarse, fine), coarse as large as is tidy.

    Decimating 20 MHz to 16 kHz in one 1250-tap-per-output step costs more than
    doing it in two, because the first step throws most of the samples away
    before the expensive narrow filter ever sees them.
    """
    best = None
    for fine in range(2, 41):
        if total % fine:
            continue
        coarse = total // fine
        if coarse < 2:
            continue
        if best is None or abs(fine - 10) < abs(best[1] - 10):
            best = (coarse, fine)
    if best is None:
        return total, 1
    return best


class ChannelDemod:
    """AM demodulation of one channel, fed block by block.

    in_rate must be an integer multiple of out_rate. Feeding is stateful: the
    blocks must arrive in order and none may be skipped, or the mixer phase and
    the filter memory no longer match the samples.
    """

    def __init__(self, offset_hz, in_rate, out_rate=16000, passband=3500.0):
        total = int(round(in_rate / out_rate))
        if total * out_rate != int(in_rate):
            raise ValueError("%g Hz is not an integer multiple of %g Hz"
                             % (in_rate, out_rate))
        self.in_rate = int(in_rate)
        self.out_rate = int(out_rate)
        self.coarse, self.fine = _factor_pair(total)
        self.mid_rate = self.in_rate / self.coarse

        # Both filters are one tap longer than a multiple of the rate they
        # decimate by. That is what keeps consecutive blocks on the same
        # decimation grid: with any other length the grid walks a sample per
        # block, and the phase correction below, which counts output samples,
        # slowly stops describing the samples it is applied to.
        self._lead = 8
        self._proto = firwin(self._lead * self.coarse + 1,
                             0.8 / self.coarse).astype(np.float32)
        # Fine stage: the channel itself. 3.5 kHz matches the half bandwidth the
        # detector integrates, so what is heard is what was measured.
        self.h2 = firwin(16 * self.fine + 1,
                         passband / (self.mid_rate / 2)).astype(np.float64)
        self.set_offset(offset_hz)

    def set_offset(self, offset_hz):
        """Point the demodulator at another channel, dropping filter memory."""
        self.offset_hz = float(offset_hz)
        # Modulating the prototype up to the channel turns it into a bandpass
        # that selects the channel where it sits, so the samples themselves are
        # never mixed.
        n = np.arange(len(self._proto))
        self.h1 = (self._proto
                   * np.exp(2j * np.pi * (self.offset_hz / self.in_rate) * n)
                   ).astype(np.complex64)
        # What the decimation leaves of the offset, folded into the
        # intermediate band and wrapped to the half rate either side.
        res = self.offset_hz % self.mid_rate
        if res > self.mid_rate / 2:
            res -= self.mid_rate
        self.residual_hz = res
        self._buf = np.zeros(0, dtype=np.complex64)
        self._m = 0                                    # coarse outputs emitted
        self._n2 = 0                                   # fine inputs consumed
        self._zi2 = np.zeros(len(self.h2) - 1, dtype=np.complex128)

    def feed(self, iq):
        """One block of interleaved int16 IQ in, float32 audio out.

        Blocks must arrive in order with none skipped. What is returned is the
        audio that this block completed, which is not exactly its own length.
        """
        x = iq[0::2].astype(np.float32) + 1j * iq[1::2].astype(np.float32)
        buf = np.concatenate([self._buf, x]) if len(self._buf) else x

        D, lead = self.coarse, self._lead
        m_last = (len(buf) - 1) // D
        nvalid = m_last - lead + 1
        if nvalid <= 0:
            self._buf = buf
            return np.zeros(0, dtype=np.float32)
        y = upfirdn(self.h1, buf, 1, D)[lead:m_last + 1]
        # Keep the history the next block's first output needs, and whatever
        # samples did not reach a grid point this time.
        self._buf = buf[max(D * (m_last + 1) - lead * D, 0):].copy()

        m = np.arange(self._m, self._m + nvalid, dtype=np.float64)
        self._m += nvalid
        y = y * np.exp(-2j * np.pi * (self.residual_hz / self.mid_rate) * m
                       ).astype(np.complex64)

        if self.fine > 1:
            # Carried filter state rather than a per-block overlap: this stage
            # is short enough for a direct form, and state is exact where an
            # overlap only hides the transient.
            y, self._zi2 = lfilter(self.h2, [1.0], y, zi=self._zi2)
            first = (-self._n2) % self.fine
            self._n2 += len(y)
            y = y[first::self.fine]
        return self._detect(y)

    def _detect(self, y):
        """The channel, demodulated. Overridden for other modes.

        Everything above this point is mode-independent: selecting a channel
        out of a wide stream and carrying the mixer phase and filter memory
        across block boundaries is the same work whatever is riding on the
        carrier. Only this last step knows what modulation it is looking at.
        """
        # AM: the envelope is the magnitude, so a residual carrier offset of a
        # few hundred Hz does not matter and no carrier recovery is needed.
        return np.abs(y).astype(np.float32)


class Gate:
    """Squelch. Opens when told, closes after a hang, fades at both edges.

    The fade is 5 ms. Cutting the envelope dead produces a click that is louder
    than the speech it introduces, which on a channel that opens and shuts all
    day is the thing you end up hearing.
    """

    def __init__(self, out_rate, hang_s=0.8, fade_s=0.005):
        self.hang = int(hang_s * out_rate)
        self.fade = max(int(fade_s * out_rate), 1)
        self._left = 0
        self._gain = 0.0

    def hold(self):
        self._left = self.hang

    def apply(self, audio):
        n = len(audio)
        want = 1.0 if self._left > 0 else 0.0
        self._left = max(self._left - n, 0)
        step = 1.0 / self.fade
        if self._gain == want:
            if self._gain == 0.0:
                return np.zeros(n, dtype=np.float32)
            return audio
        ramp = np.clip(self._gain + np.arange(1, n + 1) * (step if want else -step),
                       0.0, 1.0).astype(np.float32)
        self._gain = float(ramp[-1])
        return audio * ramp

    @property
    def open(self):
        return self._left > 0 or self._gain > 0.0


class Wav:
    """A wav that several runs can add to.

    The launcher cuts a long run into segments and starts the monitor afresh
    for each, so a recording opened for writing is truncated every ten
    minutes and only the last segment survives. This appends instead: it
    checks that an existing file has the same format, finds its data chunk,
    and rewrites the two lengths on the way out.
    """

    def __init__(self, path, rate):
        self.rate = rate
        self._fh = None
        self._data = 44
        if os.path.exists(path):
            off = self._match(path, rate)
            if off is not None:
                self._fh = open(path, "r+b")
                self._fh.seek(0, os.SEEK_END)
                self._data = off
        if self._fh is None:
            self._fh = open(path, "wb")
            self._fh.write(
                b"RIFF" + struct.pack("<I", 36) + b"WAVEfmt "
                + struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16)
                + b"data" + struct.pack("<I", 0))
            self._data = 44

    @staticmethod
    def _match(path, rate):
        """Offset of the data chunk's first byte, if the file fits; else None."""
        try:
            with open(path, "rb") as fh:
                head = fh.read(12)
                if len(head) < 12 or head[:4] != b"RIFF" or head[8:12] != b"WAVE":
                    return None
                pos, fmt_ok = 12, False
                while True:
                    fh.seek(pos)
                    hdr = fh.read(8)
                    if len(hdr) < 8:
                        return None
                    cid, size = hdr[:4], struct.unpack("<I", hdr[4:])[0]
                    if cid == b"fmt ":
                        f = struct.unpack("<HHIIHH", fh.read(16))
                        fmt_ok = (f[0] == 1 and f[1] == 1 and f[2] == rate and f[5] == 16)
                    elif cid == b"data":
                        return pos + 8 if fmt_ok else None
                    pos += 8 + size + (size & 1)
        except (OSError, struct.error):
            return None

    def write(self, pcm_bytes):
        self._fh.write(pcm_bytes)

    def close(self):
        try:
            size = self._fh.tell()
            self._fh.seek(4)
            self._fh.write(struct.pack("<I", max(size - 8, 0)))
            self._fh.seek(self._data - 4)
            self._fh.write(struct.pack("<I", max(size - self._data, 0)))
        except OSError:
            pass
        finally:
            self._fh.close()


def output_devices():
    """(index, name) for every CoreAudio device ffmpeg will play to.

    ffmpeg prints the list while opening an output, so a tenth of a second of
    silence is pushed at it and the log is read back. Inputs are listed too and
    are kept: the index space is shared, and an index that is not an output
    fails loudly rather than silently playing nowhere.
    """
    ff = shutil.which("ffmpeg")
    if not ff:
        return []
    try:
        # Silence, not a tone. The muxer has to be opened for it to print the
        # list, and opening it plays whatever it was given: asking which
        # devices exist should not make a noise on one of them.
        out = subprocess.run([ff, "-hide_banner", "-f", "lavfi",
                       "-i", "anullsrc=r=16000:cl=mono", "-t", "0.1",
                       "-f", "audiotoolbox", "-list_devices", "true", "-"],
                      capture_output=True, text=True, timeout=20).stderr
    except (OSError, subprocess.SubprocessError):
        return []
    found = []
    for line in out.splitlines():
        m = re.search(r"\[(\d+)\]\s+(.*?)\s*$", line)
        if m and "AudioToolbox" in line:
            name = m.group(2)
            # CoreAudio leaves the friendly name empty on some devices and
            # ffmpeg prints "(null)" for it. The engine string after the comma
            # still says what the thing is, so fall back to that rather than
            # offer the user a row that names nothing.
            if name.startswith("(null)"):
                rest = name.split(",", 1)
                name = rest[1].strip() if len(rest) > 1 and rest[1].strip() else "unnamed device"
            found.append((int(m.group(1)), name))
    return found


def playable(index, timeout=12):
    """Can ffmpeg actually play to this device? Returns None, or the reason.

    The device list is one numbering for inputs and outputs together, so half
    the rows it offers cannot be played to. Finding that out by starting the
    run means a panel that says PLAYER STOPPED a second later; finding it out
    here costs about a second and can name the ones that do work.
    """
    ff = shutil.which("ffmpeg")
    if not ff:
        return "ffmpeg is not installed"
    try:
        r = subprocess.run([ff, "-hide_banner", "-loglevel", "error",
                            "-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono",
                            "-t", "0.05", "-f", "audiotoolbox",
                            "-audio_device_index", str(index), "-"],
                           capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        return str(exc)
    if r.returncode == 0 and not r.stderr.strip():
        return None
    first = (r.stderr.strip().splitlines() or ["it could not be opened"])[0]
    return re.sub(r"^\[[^\]]*\]\s*", "", first)


def playable_devices():
    """Every device that can actually be heard, numbered from 1.

    CoreAudio hands ffmpeg one numbering for inputs and outputs together, and
    that numbering moves whenever anything is plugged in or taken out: the two
    rows a pair of headphones adds are a speaker and a microphone, and they
    push every later row down by two. An index picked off that list was
    therefore right until the next time the desk changed, which is how a run
    came to spend an hour writing to a device that had become a microphone.

    So the list the user is given is only the devices that answered when asked
    to play, in their own numbering, and the real index is kept beside it. The
    asking is what makes it trustworthy and it is also what makes it slow, so
    all of them are asked at once: five devices measured 0.28 s together
    against about a second each in turn.

    Returns [(position, index, name), ...], position counting from 1.
    """
    devs = output_devices()
    if not devs:
        return []
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        why = list(pool.map(lambda d: playable(d[0]), devs))
    out = []
    for (index, name), bad in zip(devs, why):
        if bad is None:
            out.append((len(out) + 1, index, name))
    return out


def short_name(name):
    """The part of a device name a person would recognise, serial left out.

    ffmpeg prints the friendly name, a comma, then the CoreAudio engine
    string, and only the first part belongs on screen. Some devices have no
    friendly name at all and arrive as the engine string alone, which for a
    USB device carries the hardware serial number: that must not reach a log
    or a screenshot, so the engine class and anything serial-shaped are
    dropped and what names the product is kept.
    """
    head = name.split(",", 1)[0].strip()
    if ":" not in head:
        return head or name
    keep = []
    for field in name.split(":")[1:]:
        field = field.strip()
        if not field or field.isdigit():
            continue
        # A serial is long, has no spaces, and mixes letters with digits.
        if (len(field) >= 6 and " " not in field
                and any(c.isdigit() for c in field)
                and any(c.isalpha() for c in field)):
            continue
        keep.append(field)
    return " ".join(keep) or "unnamed device"


def find_player(out_rate, explicit=None, device=None):
    """A command that plays raw mono s16 on stdin, or None.

    ffplay is the default because it is the shortest path to the speakers, but
    it offers no way to choose between them. Naming a device switches to
    ffmpeg, whose audiotoolbox output takes an index.
    """
    if explicit:
        return explicit.split()
    if device is not None:
        ff = shutil.which("ffmpeg")
        if ff:
            return [ff, "-hide_banner", "-loglevel", "error",
                    "-f", "s16le", "-ar", str(out_rate), "-ch_layout", "mono",
                    "-i", "-", "-f", "audiotoolbox",
                    "-audio_device_index", str(device), "-"]
        return None
    ff = shutil.which("ffplay")
    if ff:
        return [ff, "-f", "s16le", "-ar", str(out_rate), "-ch_layout", "mono",
                "-nodisp", "-autoexit", "-loglevel", "quiet", "-i", "-"]
    return None


class Speaker:
    AGC_RANGE = 8.0            # 18 dB
    # How fast the gain comes down, and how fast it goes back up. Down is
    # quick so a transmission that starts loud does not spend its first
    # syllable against the limiter. Up used to be very slow, because a gain
    # that climbed freely would chase the noise under an open gate; now that
    # it may only climb while the detector says the channel is live, it can
    # afford to be four times quicker, which is worth 4 dB on a signal weak
    # enough that the detector flickers.
    # A broadcast signal is levelled at the transmitter, so riding it again
    # here only squashes what is left: the quiet tail of a note comes up to
    # meet the note, and the result rings. Subclasses that expect a levelled
    # input turn this off.
    AGC = True
    # The speech band for AM. A subclass that shapes its own audio, as the FM
    # ones do inside their demodulator, sets VOICE_HI to None.
    VOICE_LO = 300.0
    VOICE_HI = 3400.0
    # Spectral subtraction. The noise is measured while the gate is shut, when
    # what arrives is noise by definition, and taken off what comes through
    # while it is open. Subtracting all of it leaves holes that warble, so a
    # floor is kept: NR_FLOOR of the original bin survives however much noise
    # was estimated there.
    # Frames a channel must stay hot, in a row, before the gate opens. The
    # detector writes an event only after --min-frames of them, about a
    # second; the gate used to open on one. So a noise spike too short to be
    # logged still played 0.9 s of hiss, and spikes arriving every half second
    # each renewed the hang and held the gate open for a run of seconds while
    # the log stayed empty. Measured over one hour on a quiet channel: six
    # events written, fifty-nine bursts played, 172 s of noise in the
    # recording.
    #
    # Requiring a few in a row answers it without raising the threshold,
    # because isolated spikes never accumulate however often they recur.
    # Three costs 315 ms of latency, since the audio has to be held back that
    # far to play the frames that proved the case rather than clip them.
    OPEN_FRAMES = 3
    DENOISE = False
    NR_FFT = 512
    # Subtracting harder concentrates more of what is left into the speech
    # band, but every bin driven to the floor and back warbles, and warbling
    # is worse to listen to than the flat hiss it replaced. Measured on a real
    # transmission: 1.6 and 0.12 put 73.5 per cent of the power in 300-1000 Hz
    # with 5.7 dB of block-to-block jitter, these put 67.5 per cent there with
    # 4.6 dB. The quieter artefact is worth the three points.
    NR_OVER = 1.3
    NR_FLOOR = 0.20
    NR_ADAPT = 0.15
    AGC_FALL = 0.7
    AGC_RISE = 0.2

    """Demodulate and play on a thread of its own.

    The read loop must never wait on audio. Blocks go to a short queue and a
    full queue drops the oldest, because audio that arrives late is worse than
    audio that is missing: the stream would drift further behind every frame it
    waited, and the monitor would stop watching the band to play sound.
    """

    def __init__(self, offset_hz, in_rate, out_rate=16000, hang_s=0.8,
                 gain=1.0, cmd=None, depth=6, wav_path=None, device=None,
                 preroll_s=10.0, center_hz=0.0, passband=3500.0):
        self.demod = ChannelDemod(offset_hz, in_rate, out_rate,
                                  passband=passband)
        # Only the offset from the tuned centre is needed to demodulate, but a
        # recording has to be filed under the frequency a person would look it
        # up by, so the centre is kept to turn one into the other.
        self.center_hz = float(center_hz)
        self.gate = Gate(out_rate, hang_s)
        self.out_rate = out_rate
        self.gain = gain
        # How far the gain may rise above the least it has needed in this
        # transmission: 18 dB, enough to lift a quiet station and not enough to
        # bring the noise floor with it.
        self._agc_floor = 1e9
        self.dropped = 0
        self.failed = None
        self.device = device
        # Recording on demand, with what has already been heard. By the time
        # anyone decides a transmission is worth keeping it is half over, so
        # the audio that got through the gate is held in memory and written
        # out ahead of the rest when recording starts.
        self.recording = False
        self.rec_path = None
        self.rec_samples = 0
        # One level per block for the panel's trace. Taken before the AGC,
        # which would otherwise flatten the very dynamics being drawn, and
        # kept relative to the loudest block of the run so the scale does not
        # depend on the gain the radio happens to be set to.
        self.levels = collections.deque(maxlen=600)
        self.level_peak = 1e-9
        self._preroll = collections.deque()
        self._preroll_max = int(preroll_s * out_rate) * 2      # bytes
        self._preroll_held = 0
        self._rec = None
        self._ctl = queue.Queue()
        self._agc = 1.0
        # A one-pole DC blocker at about 20 Hz, and the speech band above it.
        # Both keep their state between blocks: that is the whole point.
        r = 1.0 - 2.0 * np.pi * 20.0 / out_rate
        self._b_dc, self._a_dc = np.array([1.0, -1.0]), np.array([1.0, -r])
        self._zi_dc = np.zeros(1)
        nyq = out_rate / 2.0
        if self.VOICE_HI and self.VOICE_HI < nyq * 0.95:
            self._b_voice = firwin(255, [self.VOICE_LO / nyq,
                                         self.VOICE_HI / nyq], pass_zero=False)
            self._zi_voice = np.zeros(len(self._b_voice) - 1)
        else:
            self._b_voice = None
            self._zi_voice = None
        n = self.NR_FFT
        self._nr_win = np.hanning(n + 1)[:n].astype(np.float32)
        self._nr_noise = np.zeros(n // 2 + 1, dtype=np.float32)
        self._nr_seen = 0
        self._nr_carry = np.zeros(0, dtype=np.float32)
        self._live_run = 0
        self._delay = collections.deque()
        self._nr_tail = np.zeros(n - n // 2, dtype=np.float32)
        self._q = queue.Queue(maxsize=depth)
        self._proc = None
        self._wav = None
        argv = find_player(out_rate, cmd, device)
        if argv is None:
            raise SystemExit(
                "no audio player found. Install ffmpeg (brew install ffmpeg) or "
                "pass --audio-cmd with a command that reads raw mono s16 at %d Hz "
                "on stdin." % out_rate)
        self._argv = argv
        self._wav_path = wav_path
        self._t = threading.Thread(target=self._run, name="audio", daemon=True)
        self._t.start()

    def _shape(self, env):
        """Carrier out, speech band kept. Both with memory.

        Subtracting each block's own mean removed the carrier, but the carrier
        moves, so the figure subtracted jumped at every block boundary and put
        a step into the audio several times a second. A one-pole blocker with
        state carried across blocks takes out the same DC and leaves no seam.

        Then the speech band. There was no audio filter here at all, so
        everything the channel passed came through: a measured airband
        transmission had a third of its power outside 300 to 3400 Hz, which is
        hiss above the voice and rumble below it and nothing that helps.
        """
        y, self._zi_dc = lfilter(self._b_dc, self._a_dc, env, zi=self._zi_dc)
        if self._b_voice is not None:
            y, self._zi_voice = lfilter(self._b_voice, [1.0], y,
                                        zi=self._zi_voice)
        return y.astype(np.float32)

    def _denoise(self, y, quiet):
        """Spectral subtraction, overlap-added across block boundaries.

        While the gate is shut the channel carries noise and nothing else, so
        that is when the noise spectrum is measured. While it is open the
        measurement is held still and taken off each bin, which leaves the
        parts of the band speech occupies and flattens the rest.

        Hann windows at half-overlap sum to a constant, so the windowed pieces
        add back to unity without a comb across the joins. The tail of the last
        block is carried, which is what makes this continuous rather than a
        series of independently processed chunks with a seam at each edge.
        """
        n = self.NR_FFT
        hop = n // 2
        y = np.concatenate([self._nr_carry, y])
        if len(y) < n:
            self._nr_carry = y
            return np.zeros(0, dtype=np.float32)
        nframes = 1 + (len(y) - n) // hop
        out = np.zeros(nframes * hop + n, dtype=np.float32)
        for i in range(nframes):
            seg = y[i * hop:i * hop + n] * self._nr_win
            S = np.fft.rfft(seg)
            mag = np.abs(S)
            if quiet:
                # Converge quickly at first, then follow slowly: the floor of a
                # channel moves with the gain and the band, not by the second.
                r = 1.0 if self._nr_seen == 0 else self.NR_ADAPT
                self._nr_noise += r * (mag - self._nr_noise)
                self._nr_seen += 1
            keep = np.maximum(mag - self.NR_OVER * self._nr_noise,
                              self.NR_FLOOR * mag)
            S = S * (keep / np.maximum(mag, 1e-12))
            out[i * hop:i * hop + n] += np.fft.irfft(S, n).astype(np.float32)
        out[:len(self._nr_tail)] += self._nr_tail
        done = nframes * hop
        self._nr_tail = out[done:done + n - hop].copy()
        self._nr_carry = y[done:]
        return out[:done]

    def _run(self):
        try:
            self._proc = subprocess.Popen(
                self._argv, stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if self._wav_path:
                self._wav = Wav(self._wav_path, self.out_rate)
            while True:
                while True:
                    try:
                        cmd, arg = self._ctl.get_nowait()
                    except queue.Empty:
                        break
                    if cmd == "rec":
                        self._start_rec(arg)
                    elif cmd == "stop":
                        self._stop_rec()
                item = self._q.get()
                if item is None:
                    break
                block, hold, offset = item
                if offset is not None:
                    self.demod.set_offset(offset)
                    # A new channel starts its own count. Two hot frames on
                    # one channel and one on the next are not three in a row
                    # on either, and should not open the gate on the second.
                    self._live_run = 0
                env = self.demod.feed(np.frombuffer(block, dtype="<i2"))
                env = self._shape(env)
                # The detector's answer for this frame, and how many frames it
                # has now said yes to in a row.
                self._live_run = self._live_run + 1 if hold else 0
                live = self._live_run >= self.OPEN_FRAMES
                if self.OPEN_FRAMES > 1:
                    # Held back by OPEN_FRAMES-1 frames, so the ones that made
                    # the case are still in hand when it is proved and can be
                    # played rather than thrown away. Without this the gate
                    # would open on the third frame and the first two, which
                    # carry the start of the speech, would already be gone.
                    self._delay.append(env)
                    if len(self._delay) < self.OPEN_FRAMES:
                        continue
                    env = self._delay.popleft()
                if self.DENOISE:
                    # Measured before the hold is applied, so the block that
                    # opens the gate is still counted as noise: it is, up to
                    # the moment the detector says otherwise.
                    env = self._denoise(env, not self.gate.open)
                if live:
                    self.gate.hold()
                was_open = self.gate.open
                open_now = self.gate.open
                if not len(env):
                    # The denoiser is still filling its first window.
                    continue
                if not open_now and was_open:
                    self._agc_floor = 1e9
                audio = self.gate.apply(env)
                rms = float(np.sqrt(np.mean(audio * audio))) if open_now else 0.0
                if rms > self.level_peak:
                    self.level_peak = rms
                self.levels.append(rms)
                if open_now:
                    # AGC on the open gate only, so the level between stations
                    # evens out without the noise floor being pumped up to meet
                    # it. Fast down, slow up: a transmission that starts loud
                    # must not spend its first syllable clipping, and one that
                    # pauses must not have the gain crawl up into the silence.
                    #
                    # Two limits, both there to stop the same thing. The gain
                    # only moves while the detector still says the channel is
                    # live: through the hang at the end there is nothing under
                    # the gate but noise, and letting the gain chase it lifts
                    # that noise about 12 dB in eight tenths of a second, which
                    # is heard as a hiss swelling after every transmission. And
                    # within one transmission it may not climb more than
                    # AGC_RANGE above the quietest setting it has needed, so a
                    # weak signal is brought up but the floor under it is not
                    # brought up with it.
                    peak = float(np.abs(audio).max())
                    if peak > 1e-6 and self.AGC:
                        want = min(0.6 / peak, self._agc_floor * self.AGC_RANGE)
                        # The gain may always come down, and may only go up
                        # while the detector still says the channel is live.
                        # Freezing it outright instead cost 7 dB on a signal
                        # marginal enough that the detector flickers, which is
                        # exactly the signal that needed the gain.
                        if not hold:
                            want = min(want, self._agc)
                        rate = self.AGC_FALL if want < self._agc else self.AGC_RISE
                        self._agc += rate * (want - self._agc)
                        self._agc_floor = min(self._agc_floor, self._agc)
                    audio = audio * (self._agc * self.gain)
                    # The AGC still only reacts after the fact, so a limiter
                    # takes the first block of a burst rather than the clipper.
                    top = float(np.abs(audio).max())
                    if top > 0.95:
                        audio = audio * (0.95 / top)
                pcm = np.clip(audio * 32767.0, -32767, 32767).astype("<i2")
                # The player is fed every block, silence included. It paces
                # itself by the sample rate, so a stream that stops whenever
                # the squelch shuts arrives late by the whole of the silence
                # and the lag never comes back.
                if self._proc.stdin:
                    self._proc.stdin.write(pcm.tobytes())
                # The wav keeps only what was audible; events.jsonl carries the
                # timing, and an hour of recorded silence is 115 MB.
                raw = pcm.tobytes()
                if open_now and self._wav:
                    # The unattended wav keeps transmissions only: it runs for
                    # hours and the silence between them is not worth the disk.
                    self._wav.write(raw)
                # A recording started by hand is what was actually heard, gaps
                # and all, so that its length means something and nothing in
                # the middle of a transmission can be quietly missing.
                if self._rec is not None:
                    self._rec.write(raw)
                    self.rec_samples += len(pcm)
                else:
                    self._preroll.append(raw)
                    self._preroll_held += len(raw)
                    while self._preroll_held > self._preroll_max and self._preroll:
                        self._preroll_held -= len(self._preroll.popleft())
        except (OSError, ValueError, BrokenPipeError) as exc:
            self.failed = str(exc)
        finally:
            self._stop_rec()
            if self._wav:
                try:
                    self._wav.close()
                except Exception:
                    pass
            if self._proc and self._proc.stdin:
                try:
                    self._proc.stdin.close()
                except OSError:
                    pass

    def _start_rec(self, directory):
        if self._rec is not None:
            return
        os.makedirs(directory, exist_ok=True)
        # The time the first sample in the file was received, not the time the
        # key was pressed. They differ by the whole preroll, and the name has
        # to agree with the audio so that a recording can be lined up against
        # events.jsonl without anyone remembering to subtract ten seconds.
        held = self._preroll_held / 2.0 / self.out_rate
        start = time.time() - held
        # The frequency as it is at the moment recording starts: following the
        # band, the channel can change between one recording and the next.
        path = os.path.join(directory, "rec-%s-%s-%03d.wav" % (
            self.frequency_label,
            time.strftime("%Y%m%d-%H-%M-%S", time.localtime(start)),
            int((start % 1.0) * 1000)))
        self._rec = Wav(path, self.out_rate)
        self.rec_samples = 0
        for blk in self._preroll:
            self._rec.write(blk)
            self.rec_samples += len(blk) // 2
        self._preroll.clear()
        self._preroll_held = 0
        self.rec_path = path
        self.recording = True

    def _stop_rec(self):
        if self._rec is None:
            return
        self._rec.close()
        self._rec = None
        self.recording = False

    def record(self, directory):
        """Start recording, from the audio already held. Safe from any thread."""
        self._ctl.put(("rec", directory))

    def record_stop(self):
        self._ctl.put(("stop", None))

    def record_toggle(self, directory):
        """Returns what the state is about to become."""
        if self.recording:
            self.record_stop()
            return False
        self.record(directory)
        return True

    @property
    def frequency_hz(self):
        return self.center_hz + self.demod.offset_hz

    @property
    def frequency_label(self):
        """The tuned channel as a filename fragment, e.g. xxx.xxx0MHz."""
        hz = self.frequency_hz
        if hz <= 0:
            return "unknown"
        return "%.4fMHz" % (hz / 1e6)

    @property
    def preroll_seconds(self):
        return self._preroll_held / 2.0 / self.out_rate

    def send(self, block, hold, offset=None):
        """Queue a block. Drops the oldest rather than blocking the read loop."""
        try:
            self._q.put_nowait((block, hold, offset))
        except queue.Full:
            self.dropped += 1
            try:
                self._q.get_nowait()
                self._q.put_nowait((block, hold, offset))
            except (queue.Empty, queue.Full):
                pass

    def stop(self):
        try:
            self._q.put(None, timeout=2.0)
        except queue.Full:
            pass
        self._t.join(timeout=5.0)
        if self._proc:
            try:
                self._proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                self._proc.kill()
