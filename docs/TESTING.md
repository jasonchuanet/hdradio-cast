# Verification matrix

## Automated checks

Run:

```bash
make check
```

The repository's standard-library `unittest` suite covers:

- configuration bounds and mutually exclusive inputs,
- overwrite protection,
- exact `nrsc5`, FFmpeg, and FFplay argument construction,
- strict HDD1 framing and shared-timeline validation,
- synthetic positive/negative, calibrated, polarity-inverted, silent, and
  inconclusive diversity-delay cases,
- UDP 1,316-byte maximum protocol packet sizing,
- receiver diagnostic parsing and unknown-event preservation,
- CLI dry runs and user-facing validation,
- synthetic one- and two-program PCM decoders,
- real FFmpeg AAC-LC/MPEG-TS generation,
- FFprobe verification that HD1 and HD2 are distinct MPEG-TS programs,
- TS packet alignment and sync bytes,
- FFprobe codec, profile, rate, and channel verification,
- FFprobe verification of one diversity program with analog PID `0x100` and
  HD1 PID `0x101`,
- HDC PSI CRC, continuity, private PID/tag, strict exact extraction, malformed
  input rejection, and UDP batching.

The synthetic integration test runs when `ffmpeg` and `ffprobe` are available.

## Decoder acceptance

CI runs the Python matrix before building the container. Before any registry
push, the same image must pass the single-program HDC round trip, default HAP1
HD1/HD2 replay and HDD1 diversity checks. Pull requests never publish. To run
the same checks locally with the installed CLI and patched v3.2.0 decoder:

```bash
python3 scripts/check_decoder.py nrsc5/support/sample.xz
```

To inspect the artifacts manually:

```bash
xz -dc nrsc5/support/sample.xz |
  hdradio-cast receive \
    --iq-input - \
    --iq-format cu8 \
    --program 0 \
    --output sample.ts \
    --analysis-output sample.hdc.ts \
    --save-hdc sample.hdc \
    --metadata-jsonl sample.events.jsonl

hdradio-cast inspect sample.ts
ffmpeg -v error -i sample.ts -map 0:a:0 -f null -
hdradio-cast extract-hdc sample.hdc.ts recovered.hdc
cmp sample.hdc recovered.hdc
```

Acceptance:

- decoder reports synchronization,
- TS is nonempty and divisible by 188,
- FFprobe reports AAC LC, 44,100 Hz, stereo,
- full audio decode reports no FFmpeg errors,
- the extractor validates private type `0x06`, tag `HDRD`, and PID `0x101`,
- `recovered.hdc` is byte-identical to `sample.hdc`,
- event JSONL parses one object per line.

The same IQ sample can exercise the complete diversity path. Its historical
station alignment is not a golden pass/fail reference, so accept the artifact
and report structure rather than a particular residual:

```bash
xz -dc nrsc5/support/sample.xz |
  hdradio-cast verify-diversity \
    --iq-input - \
    --iq-format cu8 \
    --max-offset-seconds 2 \
    --output sample.diversity.ts \
    --report sample.diversity.json

ffprobe -v error -show_programs -of json sample.diversity.ts
```

An exit status of 0 or 1 is a conclusive measurement; 3 is a valid
inconclusive diagnostic. Verify that the JSON schema is
`org.hdradio-cast.diversity.v1`, the signaled delay is present, and any created
transport has exactly the documented two PIDs.

## RF acceptance

Test at least:

| Dimension | Cases |
|---|---|
| Host | x86-64 Linux, ARM64 Pi, macOS |
| SDR | NESDR SMArt v5, RTL-SDR Blog V3 |
| Signal | strong local, fringe, multipath indoor |
| Program | HD1 plus at least one HD2/HD3 station |
| Output | file, stdout pipe, UDP unicast, UDP multicast |
| Gain | automatic, manually reduced near transmitter |
| Duration | 30 seconds, 1 hour, 24 hours |
| Diversity | aligned reference, known positive/negative offset, normal station |

Record hardware, station, approximate location, antenna, gain, PPM, decoder
version, and FFmpeg version.

Acceptance:

- no unbounded process memory growth,
- no child remains after `Ctrl-C` or output failure,
- repeated PAT/PMT lets a UDP listener join after startup,
- unfiltered output contains each advertised, decoded HD program exactly once,
- audio remains decodable for the full capture,
- BER/MER/sync events explain reception gaps,
- raw IQ replay reproduces decoder behavior,
- a failed UDP listener does not affect a file-only run.

For live diversity acceptance, also verify:

- the event log remains synchronized throughout the analyzed interval,
- the service advertises blend control `enabled`,
- repeated captures return the same residual within the calibrated receiver's
  uncertainty,
- positive residuals consistently mean analog lags HD1,
- silence, unrelated audio, or insufficient HD1 returns exit 3 rather than a
  false pass,
- the evidence transport contains one program and both fixed PIDs with equal
  start timing.

## Negative tests

- no SDR attached,
- SDR already claimed by another process,
- nonexistent IQ file,
- incorrect IQ format/rate,
- output file already exists,
- unwritable output directory,
- FFmpeg missing,
- FFmpeg output network error,
- decoder exits before producing WAV,
- weak station with no digital synchronization,
- HD1 with diversity blending disabled,
- silent, steady-tone, or unrelated analog/HD1 content,
- deliberate interruption during capture.

Every case should exit nonzero or return interrupt status 130, show which stage
failed, and stop both subprocesses.

Diversity signal/content insufficiency is specifically exit 3 and produces an
`inconclusive` report when the decoder launched normally. Tool, device,
filesystem, and malformed-protocol failures remain exit 2.

## Analysis validation

- Compare the captured CU8 byte rate with 2,976,750 bytes/s.
- Confirm JSONL sequence numbers are contiguous and UTC timestamps are
  nondecreasing at host-observation granularity.
- Correlate sync loss and CRC mismatch messages with audible concealment.
- Keep HDC opaque; verify that no documentation or MIME label calls it standard
  AAC.
- Extract AAS only in a disposable directory and inspect for unsafe names.
