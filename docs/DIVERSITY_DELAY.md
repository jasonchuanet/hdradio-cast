# Diversity delay verification

`hdradio-cast verify-diversity` checks whether matching program audio arrives
at the same time on analog FM and HD1. It produces both a machine-readable JSON
result and a two-track MPEG-TS evidence recording.

## Why the shared clock matters

Two separately opened audio devices or FFmpeg inputs do not preserve receiver
startup latency. A plausible-looking correlation from those inputs can be
wrong by seconds. The diversity workflow instead taps the normalized IQ inside
the patched `nrsc5` decoder and uses each NRSC-5 playout interval as the common
44.1 kHz clock:

1. The analog branch filters the FM channel, demodulates the composite signal,
   extracts L+R, applies 75 microsecond de-emphasis, and produces exactly 4,096
   frames for each decoder playout interval.
2. The HD branch emits decoded HD1 PCM with the same interval sample index.
3. The broadcast post-decoded common delay is converted from audio-frame
   periods to samples and added to the HD1 timeline. The value is also retained
   in the report.
4. Both tracks receive identical speech-band conditioning. A coarse envelope
   search and two waveform-refinement stages find the residual offset.
5. Pass/fail is calculated from the pre-AAC PCM. FFmpeg subsequently encodes
   both aligned tracks into the evidence transport.

The `HDD1` decoder protocol is separate from the existing `HAP1` all-program
protocol so ordinary `receive` behavior and compatibility remain unchanged.

## Run a measurement

Use a strong signal and program material with changing speech or music. Sixty
seconds is a practical starting point:

```bash
hdradio-cast verify-diversity 99.5 \
  --duration 60 \
  --output 99.5-diversity.ts \
  --report 99.5-diversity.json \
  --metadata-jsonl 99.5-diversity.events.jsonl
```

Raw IQ can be retained for a deterministic rerun:

```bash
hdradio-cast verify-diversity 99.5 \
  --duration 60 \
  --save-iq 99.5.cu8 \
  --output first.ts \
  --report first.json

hdradio-cast verify-diversity \
  --iq-input 99.5.cu8 \
  --iq-format cu8 \
  --output replay.ts \
  --report replay.json
```

For a finite IQ file, `--duration` remains a wall-clock upper bound; decoding
normally finishes at end of file.

## Interpret the result

Positive delay means the matching waveform occurs later in analog FM than in
HD1. Negative delay means analog leads HD1. The report's
`recommended_analog_delay_change_samples` has the opposite sign: it is the
change that would move analog toward the measured alignment point.

The default tolerance is ±3 samples at 44.1 kHz, approximately ±68
microseconds, following the operational alignment window in
[NRSC-G203](https://nrscstandards.org/standards-and-guidelines/documents/guidelines/g203.pdf).
The limit is configurable:

```bash
hdradio-cast verify-diversity 99.5 --tolerance-samples 2
```

The broadcast delay field is not treated as proof of alignment. The
[NRSC audio transport specification](https://www.nrscstandards.org/standards-and-guidelines/documents/archive/nrsc-5-d/reference-docs/1017s.pdf)
defines the post-decoded common delay in units of four audio-frame periods;
the patched decoder reports the expanded frame-period value and
`hdradio-cast` converts it to 44.1 kHz samples. Waveform correlation verifies
the residual after that signaled delay is placed on the shared timeline.

| Exit | Report status | Meaning |
|---:|---|---|
| 0 | `pass` | Confident result is within the configured tolerance. |
| 1 | `fail` | Confident result is outside the configured tolerance. |
| 2 | no valid result | Configuration, decoder, filesystem, or muxer failure. |
| 3 | `inconclusive` | Too little/common audio, weak correlation, unstable delay, missing HD1, or diversity blending is not enabled. |

An inconclusive result is never promoted to pass merely because its estimated
peak happens to fall inside the tolerance.

## Evidence transport

The evidence file is one MPEG-TS program:

| PID | Track | Encoding |
|---:|---|---|
| `0x0100` | Analog FM L+R, duplicated to stereo | AAC-LC, 44.1 kHz |
| `0x0101` | HD1 after signaled common-delay placement | AAC-LC, 44.1 kHz |

Both tracks start at the same retained sample interval. MPEG-TS does not
reliably retain per-stream titles across tools, so consumers should use the
fixed PID mapping. The JSON report repeats the mapping and records whether the
transport was created.

## Receiver-path calibration

The analog demodulator and HD decoder have different fixed filter and decoder
delays. Consequently, a default report is labeled `diagnostic_uncalibrated`.
Do not use an uncalibrated result as a formal proof of transmitter compliance.

Measure the receiver bias with a known, repeatable RF/IQ fixture whose analog
and digital content timing is independently established. Repeat the capture,
use the stable median bias in samples, then supply that value:

```bash
hdradio-cast verify-diversity 99.5 \
  --calibration-samples 12.4 \
  --output calibrated.ts \
  --report calibrated.json
```

The software subtracts this value from the raw measured residual. Record the
fixture, SDR, decoder build, sample format, and calibration date alongside the
report. Recalibrate after changing the receiver, decoder build, analog DSP, or
sample-rate path.

## Operating limits

- The analog evidence track is L+R mono, not decoded FM stereo. L+R is the
  common blend reference and avoids pilot/stereo-lock transitions corrupting
  the timing result.
- Analog and HD1 must carry the same program material. Deliberate split content
  or long substitutions are inconclusive.
- Silence, steady tones, heavy clipping, weak RF, and severe multipath can
  create ambiguous correlation peaks.
- A sync loss or service metadata change invalidates the affected interval;
  repeat a run whose event log shows unstable reception.
- The result describes the captured receiver and station interval. Repeat
  measurements are needed to characterize drift or intermittent air-chain
  changes.
