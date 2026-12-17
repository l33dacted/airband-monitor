# airband-monitor

Watch the whole VHF airband at once on a bladeRF or a HackRF, and keep the raw
IQ of anything that transmits.

A scanner visits one channel at a time. A pass over 800 channels takes minutes,
and an airband transmission is over in two to five seconds, so a scanner mostly
hears nothing, and cannot tell you whether the band was quiet or the receiver
was broken. This reads every channel in every frame instead.

```text
 radio   ->  20 MHz of IQ  ->  8192-point FFT  ->  800 channels, 25 kHz apart
                                                        |
                             each channel against its own 30 s rolling baseline
                                                        |
                                    event log  +  raw IQ around the detection
```

Frequencies in this document are written `xxx.xxx`. Put in a channel of your
own, in MHz, wherever one appears.

## What it does

* measures all 800 channels every 105 ms
* compares each channel with its own rolling median, so a loud band edge or a
  strong neighbour does not raise the bar everywhere
* throws away broadband clicks, which light up many channels in the same frame
  where a voice transmission lights up one
* saves the IQ around a detection, from about 2.5 s before it to 3 s after,
  with a sidecar recording how it was captured
* plays what it hears, silent until a channel transmits, with the detector
  itself as the squelch
* watches one named channel instead of the band, which makes it a receiver
* draws a panel of the live state above the log, so a long run can be watched
  rather than read
* injects a synthetic signal of known strength, so that a run with no events
  can be told apart from a detector that does not work

## Requirements

Written and run on macOS, on Apple silicon. Nothing here is deliberately tied
to it: the detector, the capture path and `--listen` are NumPy, zsh and
`ffplay`. The exception is choosing an output: `--device` and `--list-devices`
go through ffmpeg's `audiotoolbox`, which is CoreAudio, so elsewhere they will
find nothing and the system default is what plays. Only tested on macOS.

* a bladeRF with `bladeRF-cli` on `PATH` (developed on a bladeRF 2.0 micro
  xA4), or a HackRF with `hackrf_transfer` on `PATH`
* zsh, and Python 3.9 or newer
* an antenna cut for the band, which matters more than anything in this repo
* for `--listen`, `ffplay` on `PATH` (`brew install ffmpeg`), or any command
  that reads raw mono signed 16-bit samples on stdin

```sh
pip install -r requirements.txt
```

## Radios

Both are driven into the same FIFO and everything past that is shared. The
differences are real, though, and they are not small.

| | bladeRF 2.0 | HackRF One |
|:--|:--|:--|
| samples | 16-bit, `s16` | 8-bit, `s8` |
| dynamic range | about 74 dB | about 50 dB |
| USB | 3.0, 80 MB/s at 20 MSPS is comfortable | 2.0, 40 MB/s at 20 MSPS is its ceiling |
| gain | one figure, 0 to 60 dB | LNA in 8 dB steps, VGA in 2 dB steps, plus an amplifier |
| antenna ports | separate RX and TX | one, shared |

`--radio` picks one. With no `--radio` a bladeRF is looked for first, then a
HackRF.

**The whole band on a HackRF is the wrong job for it.** Watching 800 channels
at once means a strong channel and a weak one have to fit in the same samples,
and 8 bits is 24 dB less room for that than 12. One strong local carrier takes
a large share of what there is. One channel at a time is a different matter,
and there a HackRF is fine:

```sh
./airband-monitor --radio hackrf --listen --only xxx.xxx
```

Naming one channel on a HackRF also drops the rate to 2 MSPS, which is what
one channel needs and what USB 2.0 carries without losing samples, and tunes
the radio to that channel rather than to the middle of the band.

Neither radio has a narrow filter in front of it. The FM broadcast band sits
just below the airband and is very strong near a transmitter, so it can
intermodulate in the front end and put carriers in the airband that are not on
the air. The HackRF's amplifier makes this worse, which is why it is off by
default. If channels light up that have nothing on them, an FM notch or an
airband bandpass filter in the feedline does more than any setting here.

## Quick start

Check the detector first. This adds a synthetic signal, four seconds on in every
twenty-five. Expect one event each time it comes on, except the first, which falls
inside the few seconds the baseline takes to build:

```sh
./airband-monitor --total 120 -- --inject xxx.xxx:-55:25:4 --no-capture
```

Then run it for an hour:

```sh
./airband-monitor --total 3600
```

Anything after `--` goes straight to `monitor.py`. The detector also runs on a
recording, with no radio attached:

```sh
python3 monitor.py capture.cs16 --seconds 600 --no-capture
```

## Listening

A receiver left open on an airband channel plays noise, because the channel is
quiet almost all the time. `--listen` gates the audio on the detector, so it
stays silent until a channel actually transmits:

```sh
./airband-monitor --listen --only xxx.xxx     # one channel, like a radio
./airband-monitor --listen                    # whichever channel transmits
```

With no `--only` it follows the band: when a channel opens, the audio moves to
it, and it stays there until that transmission ends. The squelch is the
detector, not a second threshold of its own, so what you hear and what lands in
`events.jsonl` can never disagree.

`--listen` records nothing. To listen and keep the IQ as well, ask for the
audio directly:

```sh
./airband-monitor --total 3600 -- --audio
```

The audio runs about one frame, 105 ms, behind the air. To keep what was
played, add `-- --audio-wav heard.wav`: only the parts the squelch opened for
are written, and a run restarting its segments appends rather than starts over.

### How wide a channel

Three different widths get called bandwidth, and only one of them is in the
radio:

| | Option | Where | Default at 2 MSPS |
|:--|:--|:--|--:|
| analog filter before the ADC | `--bandwidth` | radio hardware | 2 MHz |
| sample rate | `--rate` | radio hardware | 2 MSPS |
| AM channel demodulated | `--audio-bw` | software | 7 kHz |
| channel width integrated per detection | `-- --halfbw` | software | ±3.5 kHz |

The one a receiver's "bandwidth" control usually means is `--audio-bw`.
Narrowing it costs nothing and removes hiss. Narrowing `--bandwidth` keeps
power off the converter. Narrowing `--rate` is the only one that reduces how
much of the band can be seen at all.

### The gain between stations

The audio AGC only moves while the detector still says the channel is live. Through
the hang at the end of a transmission there is nothing under the open gate but
noise, and a gain that chases it lifts that noise about 12 dB in eight tenths of
a second, heard as a hiss swelling after every transmission. Within one
transmission the gain may not climb more than 18 dB above the quietest setting
it has needed, so a weak station is brought up without the floor coming up with
it. Measured on a second of speech followed by the hang: before, the gain went
1.4x to 11x and the noise rose 11.8 dB; after, both are flat.

### Where it plays

```sh
./airband-monitor --list-devices              # the numbers
./airband-monitor --listen --only xxx.xxx --device 3
```

The default is whatever macOS is using. The list includes inputs, because
CoreAudio numbers them all together; pick an output.

To check the audio path without waiting for a real transmission, put a tone
into the stream and listen to that:

```sh
./airband-monitor --total 30 --listen --only xxx.xxx --device 1 \
  -- --inject xxx.xxx:-35:8:3 --min-frames 8
```

A three-second tone every eight seconds, loud enough to detect. Three events
in thirty seconds means the radio, the detector, the squelch and the player
are all working, and anything you do not hear after that is the band being
quiet rather than the tool being broken.

### Recording a transmission you are listening to

Press `r`. Press it again to stop. The file goes to `recordings/`, or wherever
`--rec DIR` says:

```
rec-xxx.xxx0MHz-20261217-13-38-17-704.wav
    |           |        |  |  |  |
    |           |        |  |  |  milliseconds
    |           |        h  m  s
    |           date
    the channel, as tuned
```

The time is **when the first sample in the file was received**, not when the key
was pressed; the two differ by the whole preroll. That is what makes a recording
line up with `events.jsonl` without having to remember to subtract ten seconds.
Checked against a real run: the file above begins at 13:38:17.704 and its second
burst starts 12.0 s in, at 13:38:29.70, where the event log has that transmission
running from 13:38:29.73.

The recording begins **10 seconds before the key**, because by the time you
have decided a transmission is worth keeping it is half over. That much audio
is always held in memory and written to the front of the file. Unlike
`--audio-wav`, a recording keeps the silence as well, so its length is the time
it covers and nothing in the middle is quietly missing.

If the panel's key hint reads `kill -USR1 <pid>` instead of `[r] record`, the
process has no terminal to read a key from (it was started by a script or
redirected). Send the signal instead, which does the same thing:

```sh
kill -USR1 $(pgrep -f monitor.py)
```

## Transmit

The launcher never starts a transmit stream. Every device command it issues
names `rx1`, and `libbladeRF` leaves a module disabled until something enables
it, which only `tx start` does.

The one part of a bladeRF 2.0 that can put anything out of a port without a
stream is the bias tee, which feeds DC to the connector. The launcher prints
what the bias tees were set to, warns if a transmit one was on, switches both
of them off for the run, and puts all of them back as they were when it exits.
A firmware that does not answer is reported and left alone.

This has not been tried against hardware. It was written with the device
unplugged, and checked against a stand-in.

## Output

Detections are appended to `events.jsonl`, one object per line:

```text
{"clock": "HH:MM:SS", "t": 431.07, "dur": 1.47, "mhz": xxx.xxx, "snr": 15.7}
```

| Field | Meaning |
|:--|:--|
| `clock` | local time the transmission started |
| `t` | the same moment, in seconds since the current segment began |
| `dur` | how long it held, in seconds |
| `mhz` | channel |
| `snr` | peak level above that channel's baseline, in dB |

IQ is written to `caps/` as `.cs16`, each with a `.json` sidecar. A capture is
about 444 MB.

Event logs and captures describe what can be received where you are. They are in
`.gitignore` for that reason.

### The panel in band mode

Watching one channel and watching eight hundred want different things on the
screen, so they get different panels. Over a band, a time history of one
channel describes one channel in eight hundred, and the audio level describes
whichever one happens to be transmitting; neither answers the question the run
is actually asking, which is **which channels carry anything**. So that panel
replaces the audio trace with a ranked tally:

```
├─ band  118.000 - 137.975 MHz  (799 ch) ──────────────── 3 dB opens the squelch ─┤
│  25dB·                                                                          │
│      ·        █                                                                 │
│     0┤ ▁▂▁▁▁▁▂█▁▁▁▁▂▁▂▂▁▂▁▂▁▂▁▂▂▂▁▇▁▁▁▁▂▁▁▁▂▂▂▂▁▁▁▁▁▂▁▂▁▁▁▁▂▂▂▂▁▁▂▄▁▂▁▁▂▂▁▁▁▁▂▁│
│        └118       └120       └123       └125       └127       └130       └132   │
├─ busiest channels ─────────────────────────────── 11 of 799 have carried anything ─┤
│ xxx.xxx0 x14  xxx.xxx0 x9  xxx.xxx0 x6  xxx.xxx0 x5  xxx.xxx0 x3  xxx.xxx0 x2     │
```

Channels transmitting right now are marked. The counts are of whole
transmissions, not frames, and nothing is dropped: whatever will not fit is
counted in a `+N` on the last row, so the list and the total always agree.

## Looking at a capture

Five views of the same file, in the order that saves the most time:

```sh
python3 analyse.py timeline caps/<capture>.cs16   # is there a carrier, and when
python3 analyse.py carrier  caps/<capture>.cs16   # offset, sidebands, modulation depth
python3 analyse.py tones    caps/<capture>.cs16   # signalling or speech
python3 analyse.py voice    caps/<capture>.cs16   # pitch tracking
python3 analyse.py wav      caps/<capture>.cs16   # demodulate to a wav file
```

Start with `timeline`. Pitch tracking finds a pitch in noise too if it is let
loose on it, so the other views only mean something once a carrier is there.

## Settings

For the launcher, before the `--`:

| Option | Default | Notes |
|:--|:--|:--|
| `--total` | 3600 s | Length of the whole run. |
| `--segment` | 600 s, or the whole run with `--listen` | The stream is restarted this often, because `bladeRF-cli` has been seen to exit without an error partway through a long run. A restart costs about six seconds of baseline. |
| `--gain` | 20 dB | Set it from a sweep. Too much gain saturates the front end and manufactures detections. Watch the `clipped` count and keep it near zero. |
| `--radio` | probe | `bladerf` or `hackrf`. |
| `--center` | middle of the band | Held 12.5 kHz off the channel grid, so the receiver's DC spike lands between two channels instead of inside one. Keep that offset if you move it. With one channel named and a rate too narrow for the band, it is that channel plus half a step instead. |
| `--rate` | 20 MSPS | 2 MSPS with one channel named, on either radio. |
| `--bandwidth` | the sample rate | The analog filter ahead of the converter, 200 kHz to 56 MHz on a bladeRF and a fixed list on a HackRF. Narrower than the rate keeps out-of-band power off the ADC; wider lets the band edges fold back in. Watching one channel next to something strong, narrowing it is the cheapest way to stop clipping: on one busy channel at 35 dB, 2 MHz gave 4 clipped frames in 25 s and 600 kHz gave 1. The value the device adopted is reported, and differs from the request on a HackRF, which only offers fixed widths. |
| `--lna` `--vga` `--amp` | 24, 20, 0 | HackRF only, and rounded to the steps it accepts. Raise the LNA until the noise floor lifts, trim with the VGA, leave the amplifier alone. |
| `--only` | none | Watch these channels and no others, as `xxx.xxx,xxx.xxx`, snapped to the grid. Fewer than five channels turns the neighbour-contrast test off, because there are no neighbours to compare against. |
| `--listen` | off | Shorthand for `--audio --no-capture`. |
| `--audio-bw` | 7000 Hz | Width of the AM channel, as SDR++ and other receivers count it. |
| `--device` | system default | Audio output to play to. `--list-devices` prints the numbers, inputs included, because CoreAudio numbers them together. |
| `--rec` | `recordings/` | Where `r` writes a recording. |

For the detector, after the `--`:

| Option | Default | Notes |
|:--|:--|:--|
| `--threshold` | 3.0 dB | Level above a channel's own baseline. The baseline varies by about 0.42 dB, so this is roughly seven sigma. |
| `--contrast` | 2.5 dB | Level above the neighbouring channels, which separates a narrow carrier from a wideband lift. |
| `--max-hot` | 20 | A frame with more hot channels than this is discarded as a click. |
| `--min-frames` | 10 | Frames a detection must hold, about 1.05 s. |
| `--exclude` | none | Channels to ignore, as `xxx.xxx,xxx.xxx`. For a local interferer that is detected whenever it is powered. |

For captures, after the `--`:

| Option | Default | Notes |
|:--|:--|:--|
| `--no-capture` | off | Log events only. |
| `--max-captures` | 12 | Per segment, as a disk guard. |
| `--capture-after` | twice `--min-frames` | Frames a detection must hold before it claims a capture, so long transmissions outrank short artefacts. |
| `--capture-queue` | one capture plus 8 | Frames held for the disk, 8 MiB each. If it fills, the capture is dropped and reception carries on. |
| `--wall-limit` | 1.25 x `--seconds` + 30 s | Ends a segment that is receiving far slower than realtime. |

For audio, after the `--`:

| Option | Default | Notes |
|:--|:--|:--|
| `--audio` | off | Play the channel that is transmitting. |
| `--audio-hang` | 0.8 s | How long the squelch stays open after a transmission ends, so a pause mid-sentence does not cut it off. |
| `--audio-rate` | 16000 Hz | Must divide the sample rate. |
| `--audio-bw` | 7000 Hz | Width of the AM channel to demodulate, counted the way a receiver counts it: the whole channel, not the distance from its centre, so the audio kept is half of it. Airband voice carries almost nothing above 2 kHz, so 4000 throws away hiss and not speech. Measured on a channel carrying tones: at 4000, 2.5 kHz comes back 12 dB down and 3.4 kHz 35 dB down. |
| `--audio-gain` | 1.0 | Multiplies the level after the automatic gain. |
| `--audio-cmd` | `ffplay` | A command that reads raw mono signed 16-bit samples on stdin. |
| `--audio-wav` | none | Also keep what was played, transmissions only. |
| `--audio-device` | system default | What `--device` passes through. |
| `--record-dir` | `recordings/` | What `--rec` passes through. |
| `--record-preroll` | 10 s | Audio held in memory, so pressing `r` also keeps what has just been heard. Costs 320 kB a second. |
| `--list-audio-devices` | | Print the devices and exit. |

For the panel and the log, after the `--`:

| Option | Default | Notes |
|:--|:--|:--|
| `--no-dashboard` | off | Log lines only. Also what happens with no terminal, so a pipe or a log file needs nothing. |
| `--frame-ms` | 105 ms | One analysis frame. Every frame count in the detector is measured in these, so changing it moves the baseline, the hold and the capture window together. |
| `--format` | `s16` | `s8` for a HackRF. The launcher sets it. Eight-bit input is widened on the way in, so captures are one format whatever produced them. |

`python3 monitor.py --help` lists the rest.

## Measuring the detection floor

Zero events means nothing until you know what the detector can hear. Lower the
injected level until it stops being found:

```sh
for level in -45 -50 -55 -60; do
  ./airband-monitor --total 120 -- --inject "xxx.xxx:$level:25:4" --no-capture
done
```

On one bladeRF 2.0 micro the floor came out near -63 dBFS. It depends on the
hardware, the gain and the room, so measure your own.

One caveat on 8-bit input: the signal is injected after the samples are
widened, so it is not quantised the way a real one of the same strength would
be. A floor measured on a HackRF this way is optimistic.

## Troubleshooting

| Symptom | Likely cause | What to do |
|:--|:--|:--|
| ctrl-c does not stop it | Fixed. A trap that only cleaned up used to return to the loop, which started the next segment. | Update. One ctrl-c now ends the run and exits 130. |
| `done.` mid-listen, then it starts again | The stream is restarted on a timer to survive `bladeRF-cli` exiting silently on a long unattended run. | `--listen` no longer segments; pass `--segment` to get it back. |
| No panel, only log lines | The window is under 78 columns or 16 rows, or the output is piped. | It says which on the first line. Widen the window: the panel has five heights and drops its traces to fit a short one. |
| Wrong device, or an index that is an input | The one numbering covers inputs and outputs. | It refuses before the run and names the indexes that are outputs. |
| Panel, but nothing audible | The player exited. | The squelch field reads `PLAYER STOPPED` with the reason beside it. Usually ffmpeg is missing: `brew install ffmpeg`. |
| `radio produced no samples within 30 s` | `bladeRF-cli` did not start, or quit during setup | read `bladerf-cli.log` |
| `No bladeRF device(s) available` | the device dropped off USB, or an old `bladeRF-cli` still holds it | reconnect it, and check `pgrep -fl bladeRF-cli` |
| `source stopped producing samples` | the stream died mid-segment | nothing, the launcher starts the next segment |
| many events, `clipped` climbing | the front end is saturated | lower `--gain` |
| long transmissions have no capture | the segment's capture budget is spent | raise `--max-captures` or `--capture-after` |
| `warning: ...x realtime` | reception stalled, and the band went unwatched | look for something else loading the machine or the disk |
| `--listen needs a player` | no `ffplay` on `PATH` | `brew install ffmpeg`, or pass `-- --audio-cmd` |
| audio plays but nothing is ever heard | the channel is quiet, or the detector is not firing | check `events.jsonl`; prove the path end to end with `--inject` |
| the panel does not appear | output is not a terminal, or the window is under 12 rows | nothing; the log carries everything the panel shows |
| the panel is left behind after a crash | the scrolling region was not reset | `printf '\033[r\033[?25h'`, or just `reset` |
| `dropped N audio block(s)` | the source outran the audio thread, which is normal when a recording is read faster than realtime | nothing, unless it happens on live reception, where it means something else is loading the machine |

To stop a run, stop the launcher. Killing only `monitor.py` makes it start the
next segment.

## Before you use it

Rules on receiving, recording and sharing radio traffic differ by country. Check
the ones that apply to you.
