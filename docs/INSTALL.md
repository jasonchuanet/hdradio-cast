# Installation

## Version contract

The supported decoder is:

```text
nrsc5 v3.2.0
commit a5c09723b135327aeef157770caae9aebf597547
```

The container verifies both the tag and commit, then applies
`patches/nrsc5-hap1.patch`. The patch adds the versioned HAP1 PCM boundary
required to expose all programs from one RF decode plus the opt-in HDD1 analog
FM/HD1 diversity boundary. `hdradio-cast doctor` verifies the upstream revision
and HAP1 requirement and reports HDD1 support as `nrsc5_diversity`.

Python 3.10+ and an FFmpeg build containing the native AAC encoder and MPEG-TS
muxer are required. FFplay and FFprobe are optional but used by `play`,
`inspect`, and media integration tests.

## Debian, Ubuntu, and Raspberry Pi OS

```bash
sudo apt update
sudo apt install \
  git build-essential cmake autoconf automake libtool patch pkg-config \
  libao-dev libfftw3-dev librtlsdr-dev libusb-1.0-0-dev \
  ffmpeg python3-venv rtl-sdr xz-utils

git clone --branch v3.2.0 --depth 1 https://github.com/theori-io/nrsc5.git
test "$(git -C nrsc5 rev-parse HEAD)" = \
  a5c09723b135327aeef157770caae9aebf597547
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

For a Raspberry Pi ARM build, use system FFTW as above. The upstream fallback
FFTW configuration can select x86 flags on non-x86 systems. `-DUSE_NEON=ON` may
be added for a Pi after validating the generated binary on that exact model.

If a non-root service account needs the receiver, add a udev rule for the
specific RTL2832U USB VID/PID rather than running the application as root.

## macOS

Install build and media dependencies with Homebrew:

```bash
brew install \
  cmake autoconf automake libtool pkgconf \
  librtlsdr libao fftw ffmpeg

git clone --branch v3.2.0 --depth 1 https://github.com/theori-io/nrsc5.git
test "$(git -C nrsc5 rev-parse HEAD)" = \
  a5c09723b135327aeef157770caae9aebf597547
patch -d nrsc5 -p1 < patches/nrsc5-hap1.patch
cmake -S nrsc5 -B nrsc5/build -DCMAKE_BUILD_TYPE=Release
cmake --build nrsc5/build --parallel
sudo cmake --install nrsc5/build

python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
hdradio-cast doctor
```

The upstream one-line Homebrew formula tracks `HEAD`; the explicit tagged build
above is preferred for reproducibility.

## Windows

The wrapper uses portable Python subprocess APIs, but the current maintained
deployment targets are Linux and macOS. Upstream documents an MSYS2 build and
requires the RTL-SDR USB interface to use the WinUSB driver installed with
[Zadig](https://zadig.akeo.ie/).

A Windows installation needs:

1. Python 3.10 or later.
2. `nrsc5.exe` v3.2.0 plus its required DLLs on `PATH`.
3. An FFmpeg build containing `ffmpeg.exe`, `ffplay.exe`, and `ffprobe.exe`.
4. WinUSB assigned to the RTL-SDR device.
5. `python -m pip install .` from this repository.

Run `hdradio-cast doctor` before opening the SDR. Windows RF and interrupt
handling remain an acceptance-test item. All-program mode and the private HDC
`--analysis-output` relay currently uses a POSIX FIFO and is limited to Linux
and macOS; pass `--program` for playable AAC MPEG-TS on Windows.

## Docker

Build the image:

```bash
docker build --tag hdradio-cast:0.1.0 .
docker run --rm hdradio-cast:0.1.0 doctor
```

The packaged Bookworm RTL-SDR driver covers the recommended SMArt v5 and
RTL-SDR Blog V3 baseline. For an existing Blog V4, run a current V4-capable
`rtl_tcp` on the host or rebuild the image with the manufacturer's updated
driver.

On Linux, identify the receiver with `lsusb`, then pass its exact device node.
Run with the host user's IDs so the bind-mounted capture directory is writable,
and add the device's numeric group so the non-root process can open it:

```bash
mkdir -p captures
device=/dev/bus/usb/001/004

docker run --rm \
  --user "$(id -u):$(id -g)" \
  --group-add "$(stat -c '%g' "${device}")" \
  --device "${device}" \
  --volume "$PWD/captures:/captures" \
  hdradio-cast:0.1.0 \
  receive 99.5 \
  --output /captures/capture.ts \
  --metadata-jsonl /captures/events.jsonl
```

Replace bus/device numbers with the attached SDR. USB numbering can change
after replugging. Avoid `--privileged`; grant only the selected device.

Docker Desktop on macOS and Windows does not provide ordinary transparent USB
passthrough to the Linux VM. Use a host installation or run `rtl_tcp` on the
host/LAN and point the container at it. Mount a host directory because files
inside a removed container are not retained:

```bash
mkdir -p captures

docker run --rm \
  --user "$(id -u):$(id -g)" \
  --volume "$PWD/captures:/captures" \
  hdradio-cast:0.1.0 \
  receive 99.5 \
  --rtl-tcp radio-host.local:1234 \
  --output /captures/capture.ts
```

Secure the `rtl_tcp` network. It provides no authentication or encryption.

For an unattended file capture, add container hardening appropriate to the
host. This example leaves only the capture mount and temporary directory
writable, drops Linux capabilities, prevents privilege escalation, and bounds
memory and process count:

```bash
device=/dev/bus/usb/001/004

docker run --rm \
  --read-only \
  --cap-drop ALL \
  --security-opt no-new-privileges \
  --pids-limit 128 \
  --memory 1g \
  --tmpfs /tmp:rw,noexec,nosuid,size=64m \
  --user "$(id -u):$(id -g)" \
  --group-add "$(stat -c '%g' "${device}")" \
  --device "${device}" \
  --volume "$PWD/captures:/captures" \
  hdradio-cast:0.1.0 \
  receive 99.5 --output /captures/capture.ts
```

Replace `device` with the exact receiver node. The image includes a Debian
package manifest beside its license notices at
`/usr/local/share/doc/hdradio-cast/container-packages.txt`; it is an audit aid,
not a complete SBOM or corresponding-source offer.

## Verify

```bash
hdradio-cast doctor
hdradio-cast doctor --device-test
hdradio-cast receive 99.5 --output smoke.ts --duration 30
hdradio-cast inspect smoke.ts
hdradio-cast play smoke.ts
hdradio-cast verify-diversity 99.5 \
  --duration 60 \
  --output diversity.ts \
  --report diversity.json
```

`--duration` is elapsed wall-clock time for the complete receive pipeline, so
it still stops a receiver that has not synchronized or emitted audio.

The device test opens the first RTL-SDR through `rtl_test`; stop other SDR
applications first because only one process can normally claim the USB device.
The diversity command requires the optional doctor check `nrsc5_diversity` to
show `ok`; see [Diversity delay verification](DIVERSITY_DELAY.md) before
interpreting an uncalibrated result.
