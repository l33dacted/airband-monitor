# airband-monitor

Watches every channel of a band at once and tells you which ones carried a
signal.

Most receivers listen to one channel. A scanner steps through a list and is
somewhere else whenever a channel it is not on opens. This reads the whole
band as one stream, measures every channel in it on every frame, and reports
the channels that stood up — with the time, the duration and how far above
their own noise they were. Nothing has to be chosen in advance, and nothing is
missed because the receiver was looking elsewhere.

Written and used on macOS.

## How it decides

Each channel is measured against **its own** rolling baseline rather than one
threshold for the band. A quiet channel and a channel with a permanent carrier
on it both sit at zero, so a transmission is a rise, not a level, and a
channel nobody uses does not need to be excluded to stay quiet.

On top of that:

- a detection has to hold for a minimum duration, so a click is not an event
- a frame where too many channels rise at once is discarded as broadband noise
- a channel has to stand above its neighbours, so one strong signal does not
  light up the channels either side of it
- a frame that reached full scale is neither searched nor folded into the
  baseline, because that is the front end overloading, not a signal

The audio and the event log come from the same decision, so they cannot
disagree: what you hear is what was written down.

## Requires

- a bladeRF 2.0 (`bladeRF-cli`) or a HackRF One (`hackrf_transfer`)
- Python 3.9+, numpy, scipy
- ffmpeg, for audio

## Start

```sh
./airband-monitor                       # the airband, every channel
./airband-monitor --band 145            # amateur VHF, narrowband FM
./airband-monitor --band list           # the bands it knows
```

Listen to one channel while it runs:

```sh
./airband-monitor --list-devices                 # numbers the outputs
./airband-monitor --listen --only xxx.xxx --gain 30 --device 1
./airband-monitor --listen --only xxx.xxx --gain 30 --forever
```

## Keys, while it runs

| key | what it does |
|---|---|
| `up` `down` `pgup` `pgdn` | scroll the log. `end` returns to live. A terminal keeps nothing that leaves a scrolling region, so the panel holds the log itself and the window's own scrollbar does not reach it |
| `r` | start and stop a recording |
| `g` `G` | gain down and up, 3 dB a press |
| `t` `T` | detector threshold, 0.5 dB a press |
| `v` `V` | volume |
| `b` `B` `c` `n` | filter width, captures on and off, grouping on and off |

Press `r` while it is running to start and stop a recording. The ten seconds
before you pressed it are kept too, so a transmission you decide halfway
through is worth keeping is not half missing. Files are named by channel and
by the time of their first sample.

## Modes

`am`, `nfm` and `wbfm`. Which one a run uses is read off the frequency, so a
band or a channel is usually all that needs naming; `--mode` overrides it.
`wbfm` is broadcast FM: 75 kHz deviation, audio to 15 kHz, 50 us de-emphasis,
no AGC and no squelch, because a station is levelled before it is transmitted
and never stops. `am` and `nfm` recover voice, so both keep the AGC, and the
audio is held to 300-3400 Hz.

## Bands

A band wider than the radio sees at one tuning is swept: the tuner moves
across it, one window a segment, and the run says at the end which windows it
covered. A segment costs more wall time than its own length at a high sample
rate, and `--total` counts wall time, so a whole sweep needs a `--total` of
roughly windows x `--segment` x 2.

```
--band air             118 - 138 MHz   AM    air traffic
--band 145             144 - 146 MHz   NFM   amateur, also '2m'
--band 435             430 - 440 MHz   NFM   amateur, also '70cm'
--band marine          156 - 162 MHz   NFM   marine VHF
```

Any frequency works too, in MHz or in Hz, alone or as a range:
`--band 433.5`, `--band 806`, `--band 806-812`, `--band 806000000`.
The sample rate is chosen to cover whatever was asked for and no more.

## Options

| | default | |
|:--|:--|:--|
| `--band` | air | which band, by name or frequency |
| `--mode` | am | `am` or `nfm` |
| `--gain` | 20 | raise until signals appear, lower if `clipped` is not zero |
| `--bandwidth` | the sample rate | the analog filter ahead of the converter. Narrower keeps out-of-band power off it |
| `--rate` | fits the band | sample rate in Hz |
| `--only` | all | watch one channel, or a few |
| `--listen` | off | play the audio |
| `--device` | system | audio output: the number `--list-devices` gives it, or any part of its name. That numbering counts only the devices that can be played to, so it is not CoreAudio's own, which also counts microphones. A device that cannot be found is reported and the system default is used; the run carries on and the log is still written |
| `--volume` | 1 | multiply the audio. The automatic gain sets the level; this is on top of it |
| `--no-squelch` | off | keep the gate open whatever the detector says, for a carrier that never stops |
| `--audio-frames` | 3 | frames a channel must stay hot in a row before the gate opens. The log needs `--min-frames` of them, about a second; the gate used to open on one, so a spike too short to be logged still played about a second of noise. The audio is held back by `N-1` frames, 315 ms at the default, so the frames that made the case are played and not clipped |
| `--audio-threshold` | the detector's | the speaker's own threshold, when it should be stricter. Every detection is still logged; only what is played is held back |
| `--denoise` | off | measure the noise while the squelch is shut and subtract it from what comes through while it is open. Needs the squelch to close sometimes, so it does nothing under `--no-squelch` |
| `--audio-bw` | 7000 Hz | channel width to demodulate, as a receiver counts it |
| `--total` `--segment` | 3600 / 600 | how long to run, and how often to restart the radio |
| `--forever` | off | run until ctrl-c. The same as `--total 0`. The radio is restarted every hour so that a stream which dies in the night comes back |

Anything after `--` goes to the detector:

| | default | |
|:--|:--|:--|
| `--threshold` | 3.0 dB | how far above its own baseline a channel must rise |
| `--min-frames` | 10 | frames it must hold, about one second |
| `--max-hot` | 20 | more channels than this in one frame is noise, not traffic |
| `--contrast` | 2.5 dB | how far it must stand above its neighbours |
| `--exclude` | none | channels to ignore, as `xxx.xxx,xxx.xxx` |
| `--squelch` | 0.35 | nfm: how much hiss above the speech still counts as a signal |
| `--deviation` | 2500 Hz | nfm: deviation of a full-scale signal |
| `--inject` | none | add a synthetic signal, `xxx.xxx:-55:25:4`. Repeat it to prove the detector finds several at once |
| `--runs` | beside the events | where to write the run log |
| `--group-gap` | 1 | channels below the threshold allowed inside one emission |
| `--no-group` | off | report every channel separately instead |

## Output

- `events.jsonl` — one line a detection: centre channel, time, duration, dB
  above baseline, and how wide it was. A transmitter wider than the channel
  step covers several channels at once; those are reported as the one emission
  they are, with its centre and width, not once per channel
- `events-runs.jsonl` — one line a run: what was watched, for how long, and how
  much it heard. Written whether anything was heard or not, so an hour of quiet
  and an hour that never started are not the same empty file
- `caps/` — raw IQ around a detection, when captures are on
- `recordings/` — what you asked it to keep
- `analyse.py` — reads a capture back

## Testing it without a signal

`--inject` puts a synthetic signal on a channel of your choosing. Give it
several times and the detector has to pick those channels out of the whole
band with no hint, which is the thing this tool is for and the quickest way to
see that the whole path works.

## Responsibility

This is a receiver. What may be listened to, recorded or passed on is set by
the law where you are, and in most places that is a short list. Amateur bands
are open by design. Many other services are not, and intercepting them is an
offence whatever the equipment. Know which you are pointing it at.

Event logs, captures and recordings describe what can be received at your
location. Treat them as personal data.
