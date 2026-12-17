"""Narrowband FM for the monitor, built on the AM tool's channeliser.

Selecting one channel out of a wide stream is the same work whatever rides on
the carrier, so all of that is inherited: the two-stage decimation, the mix
folded into the first filter's taps, and the mixer phase and filter memory
carried across block boundaries. Only the last step differs, and these are the
three ways it differs.

The discriminator. AM reads the envelope, which needs no carrier recovery; FM
reads how fast the phase is turning, which is the angle between one sample and
the one before it. That angle has to be taken across the block boundary too,
so the last sample of each block is kept for the next.

The noise. An AM receiver left open on an empty channel plays the band noise,
which is quiet. An FM discriminator left open on an empty channel plays full
scale hiss, because with no carrier to hold it the phase turns at random and
the discriminator reports that faithfully. This is why every FM radio has a
squelch that measures noise rather than signal: above the audio there is a
band that speech never reaches, and what sits in it is hiss and nothing else.
A carrier suppresses it. That measurement is far steadier than carrier level,
and here it mutes the audio before the gate ever sees it.

The tones. Most NFM traffic carries a sub-audible tone, 67 to 254 Hz, so that
receivers can ignore everyone but their own group. It is below speech and
there is no reason to hear it, so it is filtered out; it is also worth
knowing, so it is measured on the way past.
"""
from __future__ import annotations

import numpy as np
from scipy.signal import firwin, lfilter

import audiolib

# The tones used to keep groups apart. Standard EIA set.
CTCSS = (67.0, 69.3, 71.9, 74.4, 77.0, 79.7, 82.5, 85.4, 88.5, 91.5,
         94.8, 97.4, 100.0, 103.5, 107.2, 110.9, 114.8, 118.8, 123.0, 127.3,
         131.8, 136.5, 141.3, 146.2, 151.4, 156.7, 162.2, 167.9, 173.8, 179.9,
         186.2, 192.8, 203.5, 210.7, 218.1, 225.7, 233.6, 241.8, 250.3)


class FMDemod(audiolib.ChannelDemod):
    """One NFM channel, fed block by block.

    passband is the half width of the radio channel, not of the audio: an FM
    signal is wider than what modulates it, and clipping its skirts distorts
    the recovered audio rather than merely dulling it. For 12.5 kHz spacing
    that is about 6 kHz, for 25 kHz about 8.
    """

    AUDIO_HI = 3400.0        # speech, and the top of it
    AUDIO_LO = 300.0         # below this is tone, hum and wind
    NOISE_LO = 5000.0        # above speech: only hiss lives here
    DEEMPH_US = 750.0        # the standard NFM pre-emphasis, undone

    def __init__(self, offset_hz, in_rate, out_rate=25000, passband=6000.0,
                 deviation=2500.0, squelch=0.35, deemphasis=True):
        self.deviation = float(deviation)
        self.squelch = float(squelch)
        self.deemphasis = bool(deemphasis)
        self.noise = 1.0          # last block's hiss measure, 0 quiet, 1 open
        self.tone = None          # last block's CTCSS tone in Hz, or None
        self._tone_acc = None
        super().__init__(offset_hz, in_rate, out_rate, passband=passband)

    def set_offset(self, offset_hz):
        super().set_offset(offset_hz)
        rate = self.out_rate
        nyq = rate / 2.0
        # Audio: speech only. The high pass is what removes the sub-audible
        # tone, so it comes before anything looks at the audio.
        self._b_audio = firwin(255, [self.AUDIO_LO / nyq,
                                     min(self.AUDIO_HI, nyq * 0.95) / nyq],
                               pass_zero=False).astype(np.float64)
        # Hiss: a band speech cannot reach. If the top of the channel is below
        # it there is nothing to measure and the squelch stands down.
        self._has_noise_band = self.NOISE_LO < nyq * 0.92
        if self._has_noise_band:
            self._b_noise = firwin(255, [self.NOISE_LO / nyq, 0.95],
                                   pass_zero=False).astype(np.float64)
        else:
            self._b_noise = None
        # Tone: everything below speech, decimated hard before it is examined.
        self._b_tone = firwin(255, 300.0 / nyq).astype(np.float64)
        self._tone_dec = max(int(rate // 2000), 1)
        self._tone_rate = rate / self._tone_dec

        self._zi_audio = np.zeros(len(self._b_audio) - 1)
        self._zi_noise = (np.zeros(len(self._b_noise) - 1)
                          if self._b_noise is not None else None)
        self._zi_tone = np.zeros(len(self._b_tone) - 1)
        self._prev = None                      # last IF sample of the last block
        self._deemph = 0.0
        self._mute = 0.0                       # the squelch's own ramp
        self._tone_buf = np.zeros(0)
        # One pole, set so the 750 us corner lands where it should.
        self._alpha = 1.0 - np.exp(-1.0 / (rate * self.DEEMPH_US * 1e-6))

    def _detect(self, y):
        if not len(y):
            return np.zeros(0, dtype=np.float32)
        # The angle between each sample and the one before it is how far the
        # phase turned in one sample period, which is the instantaneous
        # frequency. Across a block boundary the previous block's last sample
        # is the one before, so it is kept rather than the block restarted.
        prev = self._prev if self._prev is not None else y[0]
        shifted = np.concatenate(([prev], y[:-1]))
        self._prev = y[-1]
        # Scaled so that a signal at full deviation comes out at one.
        f = (np.angle(y * np.conj(shifted))
             * (self.out_rate / (2.0 * np.pi * self.deviation)))

        if self._b_noise is not None:
            n, self._zi_noise = lfilter(self._b_noise, [1.0], f, zi=self._zi_noise)
            total = float(np.sqrt(np.mean(f * f))) + 1e-9
            self.noise = float(np.sqrt(np.mean(n * n))) / total
        else:
            self.noise = 0.0

        t, self._zi_tone = lfilter(self._b_tone, [1.0], f, zi=self._zi_tone)
        self._measure_tone(t[::self._tone_dec])

        if self.deemphasis:
            # One pole, run in place: the standard de-emphasis, and the reason
            # NFM speech sounds dull rather than tinny when it is right.
            f = _onepole(f, self._alpha, self)

        a, self._zi_audio = lfilter(self._b_audio, [1.0], f, zi=self._zi_audio)
        return (a * self._squelch_ramp(len(a))).astype(np.float32)

    def _squelch_ramp(self, n):
        """Open or shut over 10 ms, so the squelch itself makes no sound."""
        want = 0.0 if (self._b_noise is not None
                       and self.noise > self.squelch) else 1.0
        if self._mute == want:
            return want
        step = 1.0 / max(int(0.010 * self.out_rate), 1)
        ramp = np.clip(self._mute + np.arange(1, n + 1) * (step if want else -step),
                       0.0, 1.0)
        self._mute = float(ramp[-1])
        return ramp

    def _measure_tone(self, t):
        """Which CTCSS tone is under the speech, if any.

        A second of audio resolves tones 1.5 Hz apart, which is finer than the
        standard set is spaced, so a second is what is collected before
        answering and the answer then stands until the next second.
        """
        self._tone_buf = np.concatenate([self._tone_buf, t])
        want = int(self._tone_rate)
        if len(self._tone_buf) < want:
            return
        seg = self._tone_buf[-want:]
        self._tone_buf = np.zeros(0)
        seg = seg - seg.mean()
        sp = np.abs(np.fft.rfft(seg * np.hanning(len(seg))))
        fr = np.fft.rfftfreq(len(seg), 1.0 / self._tone_rate)
        band = (fr >= 60) & (fr <= 260)
        if not band.any() or sp[band].max() <= 0:
            self.tone = None
            return
        peak = fr[band][int(np.argmax(sp[band]))]
        # Only call it a tone if it stands clear of the rest of the band.
        rest = sp[band].sum() - sp[band].max()
        if sp[band].max() < 4.0 * rest / max(band.sum() - 1, 1):
            self.tone = None
            return
        near = min(CTCSS, key=lambda c: abs(c - peak))
        self.tone = near if abs(near - peak) <= 1.5 else None


def _onepole(x, alpha, st):
    """y[n] = y[n-1] + alpha*(x[n] - y[n-1]), carrying state between blocks."""
    y, zi = lfilter([alpha], [1.0, -(1.0 - alpha)], x, zi=[st._deemph])
    st._deemph = float(zi[0])
    return y


class FMSpeaker(audiolib.Speaker):
    """A Speaker that demodulates FM.

    Everything else about it is unchanged: the same queue that drops rather
    than waits, the same gate driven by the detector, the same AGC that only
    moves while the channel is live, the same recording with pre-roll.
    """

    DEVIATION = 2500.0
    SQUELCH = 0.35
    DEEMPHASIS = True
    DEMOD = None             # set below, once FMDemod is a name
    PASSBAND = 6000.0
    VOICE_HI = None          # FMDemod already bandpasses its own output

    def __init__(self, *a, **kw):
        passband = kw.pop("passband", self.PASSBAND)
        super().__init__(*a, passband=passband, **kw)
        self.demod = (self.DEMOD or FMDemod)(
                             self.demod.offset_hz, self.demod.in_rate,
                             self.demod.out_rate, passband=passband,
                             deviation=self.DEVIATION, squelch=self.SQUELCH,
                             deemphasis=self.DEEMPHASIS)


FMSpeaker.DEMOD = FMDemod


class WBFMDemod(FMDemod):
    """Broadcast FM: the same discriminator, twenty times the deviation.

    A station on 88 to 108 MHz swings 75 kHz and carries audio to 15 kHz, so
    a narrowband channel reads a tenth of it and recovers a distorted scrap.
    Nothing here is clever; the constants are simply the broadcast ones.

    Mono only. Stereo lives on a 38 kHz subcarrier locked to a 19 kHz pilot,
    and recovering it is a second job, not a different setting.
    """

    AUDIO_HI = 15000.0       # the top of broadcast audio
    AUDIO_LO = 30.0          # it is music, so the bottom stays in
    NOISE_LO = 17000.0       # above the audio, below a 40 kHz Nyquist
    DEEMPH_US = 50.0         # Korea and Europe. The Americas and Japan use 75


class WBFMSpeaker(FMSpeaker):
    DEVIATION = 75000.0
    SQUELCH = 0.5            # a broadcast carrier is strong or it is absent
    DEEMPHASIS = True
    DEMOD = WBFMDemod
    PASSBAND = 100000.0      # the channel, not the voice band
    AGC = False              # already levelled before it was transmitted
