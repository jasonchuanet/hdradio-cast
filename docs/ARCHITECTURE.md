# Architecture

## Design goals

The first release optimizes for:

1. Hardware that the stable upstream decoder supports directly.
2. A playable and analyzable transport format using common tools.
3. Preservation of the closest available broadcast bitstream without making
   false format claims.
4. Deterministic replay from raw IQ.
5. Minimal application dependencies and visible subprocess boundaries.

## Components

### `nrsc5`

The decoder is pinned to
[`v3.2.0`](https://github.com/theori-io/nrsc5/releases/tag/v3.2.0), commit
`a5c09723b135327aeef157770caae9aebf597547`. It provides:

- RTL-SDR and `rtl_tcp` acquisition.
- CU8 and CS16 IQ file/pipe input.
- FM NRSC-5 synchronization, OFDM processing, FEC, and service multiplex
  decoding.
- HDC audio packets and patched HDC decoding.
- 44.1 kHz signed 16-bit stereo audio.
- Diagnostic analog FM L+R demodulation slaved to the FM NRSC-5 playout clock.
- station, program, AAS, and RF-quality events.

`hdradio-cast` starts the pinned CLI without a shell. The included patch adds a
small `HAP1` pipe protocol: each record identifies its zero-based HD program
and carries little-endian, 44.1 kHz stereo PCM; SIG records provide the complete
advertised audio-program set. The supervisor demultiplexes these records into
bounded per-program pipes without decoding RF repeatedly. While discovering
programs it spools up to 1 MiB of PCM per program in memory, spilling larger
backlogs to temporary storage. Each pipe writer drains its discovery audio
before taking live frames from the bounded queue, including at EOF. An explicit
`--program` continues to request upstream's self-describing streaming WAV.
Diagnostic lines are drained concurrently, relayed to the terminal, and
optionally normalized into versioned JSONL.

The patch also adds a separate `HDD1` diagnostic protocol. Its audio records
carry a 64-bit start sample on a common 44.1 kHz timeline: track 0 is analog FM
L+R and track 1 is HD1 after broadcast-signaled post-decoded common-delay
placement. Service records retain blend control, digital gain, common delay,
and codec latency. Keeping HDD1 opt-in leaves HAP1 and ordinary receive output
unchanged.

Using a process boundary is intentional: the patched upstream remains a
separately distributed GPL executable, crashes are contained, and the Python
package has no binary extension or runtime dependency. A future direct C API
integration can expose every callback and sample-accurate HDC timing without
changing the public transport contract.

### FFmpeg

FFmpeg consumes the per-program PCM pipes (or the filtered streaming WAV) and
performs:

- signed PCM decode for every discovered HD audio program,
- one AAC-LC encode per program at 44.1 kHz stereo and 128 kbit/s by default,
- one MPEG-TS program and elementary stream per HD audio program,
- file, stdout, UDP unicast, or UDP multicast output.

The transport announces provider `hdradio-cast` and a configured or derived
service name for each HD program. MPEG-TS program numbers follow broadcast
labels: HD1 is program 1, HD2 is program 2, and so on.
Resent MPEG-TS headers and bounded packet batches reduce late-join delay.

For diversity verification, FFmpeg consumes two finite, timeline-aligned PCM
files and creates one program with two AAC-LC streams. PID `0x0100` is analog FM
L+R and PID `0x0101` is HD1. The authoritative residual-delay calculation is
made before AAC encoding; the TS is an evidence and listening artifact.

### Diversity measurement

The diagnostic analog path performs a complex channel low-pass, quadrature FM
discrimination, DC rejection, 15 kHz audio low-pass, and 75 microsecond
de-emphasis. It resamples each variable RF timing interval to exactly 4,096
frames instead of free-running on a second clock. L+R is duplicated to stereo.

The supervisor preserves the HDD1 sample indices, intersects the available
analog/HD1 interval, and applies identical conditioning before multiresolution
correlation. Coarse energy correlation finds offsets over seconds; medium and
full-rate waveform stages refine the result to a fractional 44.1 kHz sample.
Low activity, ambiguous periodic peaks, weak correlation, unstable windows,
missing HD1, and disabled diversity blending are reported as inconclusive.

### HDC analysis muxer

The dependency-free analysis muxer reads each seven-byte-envelope HDC record
from a private FIFO connected to `nrsc5`. It emits one byte-identical record per
`private_stream_1` PES packet on PID `0x0101`. The PMT uses private stream type
`0x06` and the project registration tag `HDRD`; PAT/PMT are repeated every 32
records. The same relay can exclusively open and tee records to an `.hdc`
sidecar.

This is a separate MPEG-TS from playable audio. Separating them avoids claiming
that proprietary HDC is AAC and lets an analysis consumer retain the compressed
records without accepting an audio transcode.

### HDC analysis extractor

The dependency-free `extract-hdc` command demultiplexes the project's private
PID without relying on codec probing. It validates TS synchronization and
continuity, the PAT/PMT relationship, private stream type `0x06`, registration
tag `HDRD`, bounded `private_stream_1` PES packets, and every seven-byte HDC
envelope before writing records in order.

This explicit extractor matters because the HDC envelope resembles ADTS closely
enough that FFmpeg may heuristically label the private PID as AAC. That content
guess does not override the PMT contract and must not be used to decode or
losslessly recover HDC.

### CLI lifecycle

Both child stderr pipes are continuously drained on independent threads, which
prevents a high-volume diagnostic stream from deadlocking the radio/audio pipe.
On interruption or downstream failure, the other child receives a graceful
signal, then is killed after a bounded timeout. No command passes through a
shell.

Existing output and sidecar files are rejected unless `--overwrite` is
explicit. This protects large captures from accidental replacement.

## Format boundaries

| Boundary | Format | Purpose |
|---|---|---|
| RTL-SDR → decoder | complex unsigned 8-bit, 1,488,375 samples/s | live RF |
| File → decoder | CU8 at 1,488,375 or CS16 at nominal 744,187.5 samples/s | deterministic replay |
| Decoder → supervisor | HAP1 program-tagged signed 16-bit stereo PCM, 44.1 kHz | every decoded program over one pipe |
| Decoder → diversity supervisor | HDD1 sample-indexed analog FM L+R, HD1 PCM, and delay metadata | one-clock diversity verification |
| Supervisor → FFmpeg | one bounded signed 16-bit little-endian PCM pipe per program | parallel audio inputs |
| Decoder → HDC sidecar | ADTS-looking records containing HDC payload | opaque codec research |
| Decoder → analysis muxer | same complete HDC records | byte-preserving transport |
| Decoder → metadata sidecar | `org.hdradio-cast.event.v1` JSON Lines | station and receiver analysis |
| FFmpeg → consumer | AAC-LC in 188-byte MPEG-TS packets | standard playback/analysis |
| Analysis muxer → consumer | PID `0x0101`, type `0x06`, tag `HDRD` | opaque HDC analysis |
| MPEG-TS → UDP | up to seven packets per 1,316-byte datagram | LAN distribution |

## Why HDC is not copied into the AAC PID

The upstream `--dump-hdc` code writes a conventional-looking seven-byte ADTS
header before each HDC packet. The payload itself is an HDC variant, and
upstream builds a substantially patched FAAD2 plus calls an HDC-specific
initialization path. Stock FFmpeg may probe the file as AAC but cannot correctly
decode it.

The project therefore:

- preserves each upstream envelope and HDC payload byte-for-byte in a sidecar
  and/or private-data MPEG-TS,
- uses the decoder's valid PCM output for a new AAC-LC encode,
- describes the MPEG-TS as transcoded audio,
- never labels original HDC as interoperable AAC.

The NRSC-5 air-interface standard does not itself standardize the proprietary
source codec. See the
[NRSC-5-E standard and references](https://www.nrscstandards.org/standards-and-guidelines/documents/standards/nrsc-5-e/nrsc-5-e.pdf).

## Metadata

The v1 JSONL contract records:

- synchronization and loss of synchronization,
- lower/upper sideband MER,
- current/average/minimum/maximum BER,
- frequency offset,
- decoded audio bitrate and CRC mismatch counts,
- station identity and location,
- SIG service discovery,
- title, artist, album, and genre,
- audio service, LOT, and emergency-alert log events,
- unrecognized upstream lines as forward-compatible normalized log records.

A configured or source-derived static service identity is included in the
MPEG-TS service descriptor. Dynamic metadata remains out of band in v1 because
the upstream CLI does not attach sample-accurate timing to its text diagnostics.

## Analysis transport contract

Each HDC PES payload is exactly one record produced by `nrsc5 --dump-hdc`:
the synthetic seven-byte ADTS-looking envelope followed by the opaque HDC
payload. PES boundaries are the record boundaries. The TS continuity counter
detects packet loss, but there is intentionally no PTS because the upstream CLI
does not expose a sample index for each HDC callback.

The envelope itself has no program, sequence, UTC time, or per-frame CRC field.
The selected program is capture configuration; ordering comes from PES order.
Receiver JSONL is a separate observation stream, and its aggregate CRC mismatch
count cannot be assigned to a specific HDC record.

## Timing

The direct C API produces audio in 2,048-sample frames. AAC-LC uses 1,024-sample
frames. The HDD1 diagnostic path keeps a 64-bit counter in the 44,100 Hz audio
timebase and maps both analog and HD1 to the same playout intervals. FFmpeg
generates the evidence TS timestamps after the supervisor intersects that
timeline.

The ordinary streaming-PCM/FFmpeg boundary still delegates audio timestamp
generation to FFmpeg. A future direct C API integration can add
sample-correlated HDC PTS without changing the private PID or registration tag.

## Failure model

- No digital sync: the stream may not begin because there is no decoded audio;
  watch receiver events.
- Decoder exits: its pipe closes and FFmpeg finalizes the TS.
- FFmpeg/output fails: the decoder is stopped so it cannot block on a full pipe.
- UDP loss: packets are lost; MPEG-TS headers recur, but audio is not recovered.
- Slow file storage while retaining IQ: the upstream writer can become the
  bottleneck; use SSD storage and monitor sample loss.
- Corrupt HDC: the upstream decoder reports aggregate CRC mismatch events and
  may conceal missing audio. They are not per-record flags; preserve events and
  IQ beside the TS when analytical provenance matters.
