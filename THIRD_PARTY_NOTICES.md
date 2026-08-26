# Third-party notices

## nrsc5

`hdradio-cast` invokes the separately maintained
[`theori-io/nrsc5`](https://github.com/theori-io/nrsc5) receiver.

- Supported version: v3.2.0
- Pinned commit: `a5c09723b135327aeef157770caae9aebf597547`
- License: GPL-3.0-or-later

The project applies `patches/nrsc5-hap1.patch`, which adds a versioned tagged
PCM output mode for decoded programs. The project-authored modifications in
that patch are distributed under GPL-3.0-or-later. The Docker image builds the
modified decoder from source and retains the corresponding source tree,
upstream patches, and external-project source under `/usr/src/nrsc5`.
Anyone distributing a built image or extracted binary is responsible for
preserving the GPL license, notices, and complete corresponding source offer.

## FAAD2 HDC patch

The upstream decoder builds FAAD2 2.11.2 with its HDC support patch and normally
links that patched implementation into `nrsc5`.

- Upstream FAAD2 license: GPL-2.0-or-later
- Patch and exact build instructions: included in the pinned `nrsc5` source

## FFmpeg

FFmpeg is used as an external executable for AAC encoding, MPEG-TS muxing,
inspection, and playback. FFmpeg's effective license depends on its build
configuration. The Debian and user-supplied packages are not part of the
project-authored GPL-covered source; the container installs Debian's package.
The `/usr/src/nrsc5` tree is not corresponding source for FFmpeg or Debian
runtime libraries. Anyone distributing the complete image must independently
meet the notices, source, and offer requirements of every installed package.

## Standards, patents, trademarks, and content

Open-source licenses do not grant patent or trademark rights. “HD Radio” is a
trademark of Xperi. This project is independent and unaffiliated.

Receiving a broadcast for local experimentation and redistributing its program
content are different acts. Operators and distributors are responsible for
applicable copyright, communications, privacy, export, and codec-patent rules.
Receiver captures, broadcast programming, station metadata, and other
third-party content are not covered by the `hdradio-cast` software license.
