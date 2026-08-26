# Security policy

## Report a vulnerability

Do not publish a working exploit or malicious broadcast fixture in a public
issue. On GitHub, use the repository's **Security → Report a vulnerability**
private-reporting form. If private reporting is unavailable, open an issue
containing no exploit or sensitive fixture and ask the maintainer to establish
a private channel. Include:

- affected version and platform,
- exact input type,
- minimal reproduction,
- impact,
- whether the input can arrive over RF, `rtl_tcp`, IQ, MPEG-TS, or AAS.

This early project does not yet promise a fixed response SLA.

## Trust boundaries

- RF, IQ files, `rtl_tcp`, station strings, and AAS payloads are untrusted.
- `nrsc5`, FFmpeg, FFplay, and FFprobe are native parsers outside Python's
  memory-safety boundary.
- Audio/HDC UDP and `rtl_tcp` have no authentication, encryption, or peer
  identity.
- Extracted AAS files must never be automatically opened or directly served.
- MPEG-TS output may contain copyrighted program content.

## Safe operation

- Run as an ordinary dedicated user, never root.
- Grant only the selected USB device, not full host privileges.
- Keep decoder and FFmpeg packages patched.
- Bind UDP to a trusted interface and use multicast TTL 1 on a local LAN.
- Put a secure tunnel or authenticated gateway around remote transport.
- Decode unknown IQ and extract AAS in a disposable container or VM.
- Do not mount sensitive host directories into the receiver container.
- Use explicit output paths; the CLI refuses replacement without
  `--overwrite`.

The upstream `nrsc5 --dump-aas-files` option is explicitly marked insecure.
`hdradio-cast` therefore requires an explicit directory and emits a warning,
but it cannot make upstream filename handling safe.
