# hdradio-cast

> [!WARNING]
> This project was vibecoded. Its code and documentation may contain mistakes,
> unsafe assumptions, or untested edge cases. Review and validate it yourself
> before relying on it, especially in production or safety-critical settings.

`hdradio-cast` is a reference receiver appliance for United States FM HD
Radio (NRSC-5). It uses a readily available RTL-SDR, the open-source
[`nrsc5`](https://github.com/theori-io/nrsc5) decoder, and FFmpeg to turn every
HD audio program on a station into a standard AAC-LC/MPEG-TS transport stream.
It can also measure the diversity-delay alignment between the station's analog
FM L+R audio and HD1 from the same RF capture.

The project deliberately exposes two different products:

- A playable, interoperable MPEG-TS stream containing 44.1 kHz stereo AAC-LC.
- A diversity-verification report and two-track evidence MPEG-TS containing
  sample-clocked analog FM L+R and HD1 audio.
- A separate analysis MPEG-TS carrying each reconstructed HDC record
  byte-for-byte as private data, plus optional RF IQ, JSONL metrics, HDC
  sidecar, and AAS files.

HDC is not ordinary AAC. It is retained as opaque analysis data and is never
misrepresented as a standard AAC stream.

## What is included

- [Hardware bill of materials and RF requirements](docs/HARDWARE.md)
- An installable Python CLI with no Python runtime dependencies
- Container build with `nrsc5` pinned to v3.2.0 and a verified commit
- Live RTL-SDR, `rtl_tcp`, CU8-file, and CS16-file inputs
- Every decoded HD program in one playable AAC MPEG-TS by default
- Analog-FM/HD1 diversity-delay measurement with a configurable sample
  tolerance, receiver-path calibration, and JSON evidence report
- Optional `--program` filtering for one HD service
- Opaque HDC private-data MPEG-TS to a file or UDP
- JSON Lines receiver events plus optional IQ, HDC, and AAS capture
- Playback, transport-inspection, and byte-exact HDC extraction commands
- A [receive-and-play example](examples/receive-and-play)
- Unit tests and a real FFmpeg/FFprobe media integration test

## Signal path

```text
88–108 MHz antenna
        │
        ▼
RTL2832U/R820T2 SDR ── 1,488,375 complex CU8 samples/s
        │
        ▼
nrsc5 ── OFDM acquisition, FEC, NRSC-5 service decode, patched HDC decode
        │
        ├── HDC records ── private PID 0x101 / HDRD MPEG-TS ── file or UDP
        ├── raw IQ / HDC / AAS / receiver events (analysis sidecars)
        ├── analog FM L+R ─┐
        │                  ├── shared 44.1 kHz timeline ── delay report + TS
        └── HD1 PCM ───────┘
        │
        ▼
program-tagged 44,100 Hz, 16-bit stereo PCM frames
        │
        ▼
FFmpeg ── one AAC-LC stream and TS program per HD service ── MPEG-TS
        │
        ├── file or stdout
        └── UDP unicast/multicast, capped at 1,316 bytes/datagram
```

See [Architecture](docs/ARCHITECTURE.md) for the format boundaries and
tradeoffs.

## Recommended hardware

The baseline build is:

| Item | Recommended part | Approximate price (July 2026) |
|---|---|---:|
| SDR | Nooelec NESDR SMArt v5 | $41.95 |
| Antenna | Adjustable VHF dipole with SMA connector | $17.95 |
| Host | Existing Linux/macOS computer, or Raspberry Pi 5 2 GB | existing / $65+ |
| Accessories | Short USB extension, Ethernet, adapters as needed | $10–30 |

An existing computer setup is roughly $60–80. Do not make the discontinued
RTL-SDR Blog V4 the basis of a new build. Full alternatives, antenna dimensions,
storage rates, and overload guidance are in [Hardware](docs/HARDWARE.md).

## Install

Python 3.10 or later, `nrsc5` v3.2.0, and FFmpeg are required. FFplay and
FFprobe are recommended.

On Debian, Ubuntu, or Raspberry Pi OS:

```bash
sudo apt update
sudo apt install \
  git build-essential cmake autoconf automake libtool patch pkg-config \
  libao-dev libfftw3-dev librtlsdr-dev libusb-1.0-0-dev \
  ffmpeg python3-venv rtl-sdr xz-utils

git clone --branch v3.2.0 --depth 1 https://github.com/theori-io/nrsc5.git
patch -d nrsc5 -p1 < patches/nrsc5-hap1.patch
cmake -S nrsc5 -B nrsc5/build -DCMAKE_BUILD_TYPE=Release
cmake --build nrsc5/build --parallel
sudo cmake --install nrsc5/build
sudo ldconfig

python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
hdradio-cast doctor
```

For macOS, Windows, pinned source details, and Docker, see
[Installation](docs/INSTALL.md).

## First reception

Confirm the station actually broadcasts HD Radio, place the dipole high or near
a window, and start with automatic tuner gain:

```bash
hdradio-cast receive 99.5 \
  --output capture.ts \
  --metadata-jsonl capture.events.jsonl
```

Stop with `Ctrl-C`, then inspect and play:

```bash
hdradio-cast inspect capture.ts
hdradio-cast play capture.ts
```

For a live local stream, use two terminals.

Receiver:

```bash
hdradio-cast receive 99.5 \
  --output 'udp://127.0.0.1:5000'
```

Player:

```bash
hdradio-cast play \
  'udp://127.0.0.1:5000?reuse=1&fifo_size=8192&overrun_nonfatal=1'
```

The wrapper adds `pkt_size=1316` to UDP outputs unless it is already present.
This caps each datagram at seven 188-byte MPEG-TS packets for an ordinary
Ethernet MTU. Start/end flushes can produce shorter datagrams.

The executable example starts both sides of the playable audio path:

```bash
./examples/receive-and-play 99.5
```

It does not publish or decode the opaque HDC analysis transport; use
`--analysis-output` with a real file or listening UDP research consumer for
that separate path.

By default the transport contains every HD program that the station advertises
and the decoder produces. Each appears as a separate MPEG-TS program named
`HD1`, `HD2`, and so on. Pass `--program 0` (through `--program 7`) to retain
the former single-program behavior. HDC capture options require `--program`
because the existing byte-preserving analysis format has no program field.

## Verify diversity delay

Capture at least 60 seconds of a strong, stable signal:

```bash
hdradio-cast verify-diversity 99.5 \
  --duration 60 \
  --output diversity.ts \
  --report diversity.json \
  --metadata-jsonl diversity.events.jsonl
```

The diagnostic derives both tracks from one IQ/sample clock, places HD1 on the
timeline using the broadcast-signaled post-decoded common delay, and measures
the remaining waveform offset before AAC encoding. Positive residual delay
means matching content occurs later on analog FM than on HD1. The default pass
window is ±3 samples at 44.1 kHz (about ±68 microseconds); change it with
`--tolerance-samples`.

`diversity.ts` contains one MPEG-TS program with analog FM L+R on PID `0x0100`
and HD1 on PID `0x0101`. The analog track is mono duplicated to stereo because
L+R is the stable diversity-alignment reference; the TS is listening evidence,
while `diversity.json` is the authoritative pre-AAC measurement.

Exit status 0 means pass, 1 means a confident out-of-tolerance result, 2 means
a configuration/runtime failure, and 3 means inconclusive audio, missing HD1,
or a service that does not enable diversity blending. Without a measured
receiver-path calibration, the report is deliberately labeled
`diagnostic_uncalibrated`; use `--calibration-samples` only with a known test
fixture. See [Diversity delay verification](docs/DIVERSITY_DELAY.md) for the
measurement method, calibration procedure, and interpretation.

## Capture for analysis

One command can retain all useful receiver boundaries:

```bash
mkdir -p analysis

hdradio-cast receive 99.5 \
  --program 0 \
  --output analysis/audio.ts \
  --analysis-output analysis/hdc.ts \
  --save-iq analysis/rf.cu8 \
  --save-hdc analysis/program0.hdc \
  --metadata-jsonl analysis/events.jsonl \
  --aas-dir analysis/aas
```

Raw CU8 IQ consumes about 10.7 GB/hour. `hdc.ts` carries the same records as
`program0.hdc`, one record per private-data PES packet under the `HDRD` tag.
Extract the byte-identical sidecar from the transport:

```bash
hdradio-cast extract-hdc analysis/hdc.ts extracted.hdc
cmp analysis/program0.hdc extracted.hdc
```

The seven-byte record envelope looks like ADTS, but its payload is HDC—not
ordinary AAC. Neither stock FFmpeg nor the upstream `nrsc5` CLI decodes this
standalone file. FFmpeg can consequently probe this private PID as AAC even
though its PMT stream type is private data; use `extract-hdc`, not FFmpeg's
codec classification, for lossless recovery. Use `audio.ts` for playback,
retain IQ for deterministic re-decoding, and see
[Analysis formats](docs/ANALYSIS.md) for limitations.

Replay captured IQ deterministically:

```bash
hdradio-cast receive \
  --iq-input analysis/rf.cu8 \
  --iq-format cu8 \
  --program 0 \
  --output replay.ts \
  --metadata-jsonl replay.events.jsonl
```

The supported file rates are fixed by `nrsc5`:

| Format | FM complex sample rate | Bytes per complex sample |
|---|---:|---:|
| CU8 | 1,488,375 samples/s | 2 |
| CS16 | nominally 744,187.5 samples/s | 4 |

## CLI

```text
hdradio-cast receive [FREQUENCY] [options]
hdradio-cast verify-diversity [FREQUENCY] [options]
hdradio-cast play SOURCE [options]
hdradio-cast inspect SOURCE
hdradio-cast extract-hdc INPUT OUTPUT [-y]
hdradio-cast doctor [--device-test] [--json]
```

Use `hdradio-cast receive --help` or `hdradio-cast verify-diversity --help` for
tuner, transport, and diagnostic options.
`--dry-run` prints shell-escaped commands without needing the external tools or
opening hardware.

## Test

```bash
make check
```

The test suite exercises validation, exact command construction, metadata
parsing, failure-safe subprocess management, AAC transport, and byte-preserving
HDC private-data transport. Integration tests verify AAC-LC stereo audio at
44.1 kHz, the HDC PID and `HDRD` registration, exact HDC extraction, synthetic
sample-accurate delay measurement, and the two-track diversity TS layout.

An attached SDR and a local HD station are still needed for RF acceptance
testing; see [the verification matrix](docs/TESTING.md).

## Current scope

- FM HD Radio only; AM NRSC-5 is outside this project's goal.
- One RF station per process, with every decoded HD audio program by default.
- Diversity verification compares analog FM L+R with HD1 only. Weak signals,
  multipath, silence, unrelated content, or disabled blending can make a run
  inconclusive. Compliance-grade results require a calibrated receiver path.
- All-program reception requires the included HAP1 `nrsc5` patch; `doctor`
  verifies it. Explicit `--program` reception retains the upstream WAV path.
- MPEG-TS carries interoperable transcoded audio and a configured static
  service identity.
  Dynamic receiver metadata remains in JSONL for this release.
- A separate MPEG-TS carries ordered reconstructed HDC records on project
  private PID `0x101`. It preserves record bytes and boundaries but has no PTS,
  per-frame CRC result, or sample-accurate timing because the upstream CLI does
  not expose them.
- UDP has no authentication, encryption, congestion control, or recovery. Keep
  it on a trusted LAN or place an appropriate gateway in front of it.
- Reception and local analysis do not grant rights to redistribute copyrighted
  programming. “HD Radio” is a trademark of Xperi; this project is independent
  and unaffiliated.

See [Security](SECURITY.md), [third-party notices](THIRD_PARTY_NOTICES.md), and
the [roadmap](docs/ROADMAP.md).

## License

Copyright (C) 2026 Jason Chua.

The original `hdradio-cast` source, tests, examples, and documentation are free
software licensed under the GNU General Public License, version 3 or (at your
option) any later version (`GPL-3.0-or-later`). See [LICENSE](LICENSE).

The included `nrsc5` patch is also distributed under `GPL-3.0-or-later` because
it modifies the GPL-covered decoder. Other third-party components retain their
respective licenses; see [third-party notices](THIRD_PARTY_NOTICES.md).

Container images built from this repository retain the exact patched `nrsc5`
build source under `/usr/src/nrsc5`. They also install FFmpeg and libraries from
Debian; the image is not itself a complete corresponding-source offer.
Distributors must audit the complete image and satisfy every upstream license
and source-offer obligation.

Receiver captures, broadcast programming, station metadata, and other
third-party content are not licensed as part of `hdradio-cast`.
