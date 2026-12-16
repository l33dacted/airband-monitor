# airband-monitor

Watch the whole VHF airband at once on a bladeRF, and keep the raw IQ of
anything that transmits.

A scanner visits one channel at a time. A pass over 800 channels takes minutes,
and an airband transmission is over in two to five seconds, so a scanner mostly
hears nothing, and cannot tell you whether the band was quiet or the receiver
was broken. This reads every channel in every frame instead.

```text
bladeRF  ->  20 MHz of IQ  ->  8192-point FFT  ->  800 channels, 25 kHz apart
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
* injects a synthetic signal of known strength, so that a run with no events
  can be told apart from a detector that does not work

## Requirements

* a bladeRF, with `bladeRF-cli` on `PATH` (used on a bladeRF 2.0 micro xA4)
* zsh, and Python 3.9 or newer
* an antenna cut for the band, which matters more than anything in this repo

```sh
pip install -r requirements.txt
```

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
| `--segment` | 600 s | The stream is restarted this often, because `bladeRF-cli` has been seen to exit without an error partway through a long run. A restart costs about six seconds of baseline. |
| `--gain` | 20 dB | Set it from a sweep. Too much gain saturates the front end and manufactures detections. Watch the `clipped` count and keep it near zero. |
| `--center` | middle of the band | Held 12.5 kHz off the channel grid, so the receiver's DC spike lands between two channels instead of inside one. Keep that offset if you move it. |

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

## Troubleshooting

| Symptom | Likely cause | What to do |
|:--|:--|:--|
| `radio produced no samples within 30 s` | `bladeRF-cli` did not start, or quit during setup | read `bladerf-cli.log` |
| `No bladeRF device(s) available` | the device dropped off USB, or an old `bladeRF-cli` still holds it | reconnect it, and check `pgrep -fl bladeRF-cli` |
| `source stopped producing samples` | the stream died mid-segment | nothing, the launcher starts the next segment |
| many events, `clipped` climbing | the front end is saturated | lower `--gain` |
| long transmissions have no capture | the segment's capture budget is spent | raise `--max-captures` or `--capture-after` |
| `warning: ...x realtime` | reception stalled, and the band went unwatched | look for something else loading the machine or the disk |

To stop a run, stop the launcher. Killing only `monitor.py` makes it start the
next segment.

## Before you use it

Rules on receiving, recording and sharing radio traffic differ by country. Check
the ones that apply to you.
