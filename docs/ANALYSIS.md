# Analysis formats

## Playable MPEG-TS

The main output is not the original compressed HD Radio audio. It is decoded
PCM re-encoded as AAC-LC:

| Field | Value |
|---|---|
| Container | MPEG-2 Transport Stream |
| Packet size | 188 bytes |
| Service type | advanced-codec digital radio |
| Audio codec | AAC-LC |
| Audio rate | 44,100 Hz |
| Channels | 2 |
| Default bitrate | 128 kbit/s |

Inspect it with:

```bash
hdradio-cast inspect capture.ts
ffmpeg -v error -i capture.ts -map 0:a:0 -f null -
```

For a file, its byte length should be divisible by 188 and every packet should
start with sync byte `0x47`. The test suite checks both properties.

## Raw IQ

`--save-iq PATH` asks `nrsc5` to retain the live RTL-SDR sample stream before
NRSC-5 decoding.

Stable v3.2.0 formats:

| Format | Sample rate | Layout |
|---|---:|---|
| CU8 | 1,488,375 complex samples/s | unsigned I byte, unsigned Q byte |
| CS16 | nominally 744,187.5 complex samples/s | signed 16-bit I, signed 16-bit Q |

Live RTL-SDR capture is CU8. A one-hour file is approximately 10.7 GB.

Always record these facts next to externally produced IQ:

- complex format and byte order,
- exact sample rate,
- tuned center frequency,
- tuner gain and PPM correction,
- hardware/driver identity,
- UTC start time.

Replay a project-created CU8 capture:

```bash
hdradio-cast receive \
  --iq-input rf.cu8 \
  --iq-format cu8 \
  --program 0 \
  --output replay.ts
```

## HDC analysis MPEG-TS and sidecar

`--analysis-output PATH_OR_UDP` routes upstream `nrsc5 --dump-hdc` records into
a separate MPEG-TS:

| Field | Value |
|---|---|
| PMT stream type | `0x06` private PES data |
| Elementary PID | `0x0101` |
| Registration descriptor | `HDRD` |
| PES payload | one complete seven-byte envelope plus opaque HDC payload |
| Timing | ordered records; no PTS |

The output supports a local file or a bare `udp://HOST:PORT`. PAT/PMT repeat
every 32 HDC records and UDP datagrams contain at most seven TS packets.
`--save-hdc PATH` can be used at the same time; the relay tees the identical
record bytes to that sidecar.

Inspect the transport and recover the opaque record stream:

```bash
hdradio-cast inspect hdc.ts
hdradio-cast extract-hdc hdc.ts recovered.hdc
```

The extractor validates MPEG-TS synchronization and continuity, PAT/PMT,
private stream type `0x06`, PID `0x101`, the `HDRD` registration descriptor,
PES structure, and every recovered HDC envelope. It refuses an existing output
unless `--overwrite` is explicit.

The extracted file consists of HDC packets prefixed with the synthetic
ADTS-looking envelope written by upstream. It is useful for packet and codec
research, but it is not standards-compliant AAC:

- stock FFmpeg may identify the private PID as AAC by inspecting its payload,
  despite the PMT's private-data declaration and `HDRD` tag,
- normal AAC decoders fail or produce invalid output,
- HDC decode requires a custom integration of the patched FAAD2 used by
  `nrsc5`; the upstream CLI does not accept this file as an input.

Do not use FFmpeg's `codec_type` guess as the transport contract or attempt to
recover real HDC with `-map 0:d:0`; use `hdradio-cast extract-hdc`.

The envelope does not carry a program number, sequence number, timestamp, or
per-frame CRC result. The selected program comes from the capture command, TS
PES order preserves record order, and JSONL CRC mismatch values are aggregate
decoder diagnostics—not frame-correlated flags. Treat `.hdc` as opaque, keep
the IQ capture when deterministic re-decoding matters, and use `audio.ts` for
ordinary playback.

## Receiver event JSONL

`--metadata-jsonl PATH` writes one UTF-8 JSON object per line. Every object has:

```json
{
  "schema": "org.hdradio-cast.event.v1",
  "sequence": 0,
  "timestamp": "2026-07-26T20:15:12.345Z",
  "source": "nrsc5",
  "event": "sync",
  "message": "Synchronized"
}
```

Structured event examples:

```json
{"event":"mer","lower_db":12.3,"upper_db":10.8}
{"event":"ber","current":0.002,"average":0.003,"minimum":0.001,"maximum":0.01}
{"event":"frequency_offset","hz":-37.0}
{"event":"station_name","value":"KXYZ"}
{"event":"title","value":"Example title"}
```

The real records also include a monotonic sequence number plus the common
schema, timestamp, source, and normalized message keys. The parser removes the
upstream display clock prefix and surrounding whitespace. Unknown future lines
are retained with `event: "log"` so the sidecar is forward-tolerant.

Timestamps are host observation times, not sample-accurate program timestamps.
They are assigned under the output lock and clamped nondecreasing if the host
clock moves backward; `sequence` is the authoritative record order.

## Advanced Application Services

`--aas-dir DIR` lets upstream extract LOT files and other AAS assets. Names and
contents originate in an untrusted broadcast. Upstream marks this option
insecure.

Use it only when:

- the destination is a new disposable directory,
- the destination does not already exist (the wrapper creates it atomically),
- the directory is not served by a web server or media indexer,
- extracted files are not automatically opened,
- the receiver runs with ordinary user privileges,
- the directory is inspected and removed after analysis.

The wrapper displays a warning whenever AAS extraction is enabled.

## Suggested capture manifest

For a research session, keep a small `manifest.json` next to the generated
files:

```json
{
  "schema": "org.hdradio-cast.capture.v1",
  "frequency_mhz": 99.5,
  "program": 0,
  "device": "Nooelec NESDR SMArt v5",
  "gain_db": "automatic",
  "ppm": 0,
  "antenna": "indoor dipole, 0.75 m per arm",
  "location": "approximate test location",
  "start_utc": "2026-07-26T20:00:00Z",
  "files": {
    "transport": "audio.ts",
    "analysis_transport": "hdc.ts",
    "iq": "rf.cu8",
    "hdc": "program0.hdc",
    "events": "events.jsonl",
    "aas": "aas/"
  }
}
```

Avoid publishing precise receiver locations or copyrighted captures without an
explicit reason and appropriate rights.
