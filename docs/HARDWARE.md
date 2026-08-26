# Hardware bill of materials and requirements

Prices and availability were checked in July 2026. Prices exclude tax and
shipping and will drift; product links are included so they can be refreshed.

## Baseline receiver

| Qty. | Part | Requirement and rationale | Approx. price |
|---:|---|---|---:|
| 1 | [Nooelec NESDR SMArt v5](https://www.nooelec.com/store/nesdr-smart-sdr.html) | RTL2832U plus R820T2/R860, 50-ohm SMA input, 0.5 ppm TCXO, direct `nrsc5` support | $41.95 |
| 1 | [Adjustable dipole kit](https://www.rtl-sdr.com/buy-rtl-sdr-dvb-t-dongles/) | Two telescoping elements, SMA coax, and a mount; about 0.75 m per arm near mid-band | $17.95 |
| 1 | General-purpose computer | Python 3.10+, USB 2.0, and enough CPU for `nrsc5` plus one AAC encode | existing |
| 1 | Short USB extension cable | Moves the receiver away from computer-generated RF noise and mechanical strain | $5–10 |
| 1 | Wired network connection | Preferred for continuous UDP transport | existing / $5–15 |

The [SMArt v5 product documentation](https://support.nooelec.com/hc/en-us/articles/360005807694-NESDR-SMArt-Series)
lists its RTL2832U interface, R820T2 tuner, 100 kHz–1.75 GHz range, TCXO, and
SMA input. The [datasheet](https://nooelec.com/store/downloads/dl/file/id/111/product/249/nesdr_smart_rtl_sdr_v5_datasheet_revision_1.pdf)
specifies roughly 270–330 mA current draw.

The [$51.95 SMArt v5 bundle](https://www.nooelec.com/store/sdr/nesdr-smart.html)
is convenient if no antenna hardware is available, but an adjustable dipole cut
for the FM band is a better known starting point.

## Host choices

An upstream decoder benchmark does not exist, so these are support targets to
verify rather than guarantees:

- Existing x86-64 or Apple Silicon desktop/laptop: preferred for development.
- Modern dual/quad-core Linux mini-PC with 2 GB RAM: comfortable appliance.
- Raspberry Pi 5 with 2 GB RAM: preferred small dedicated receiver.
- Raspberry Pi 4 with 2 GB RAM: provisional minimum; use the upstream NEON
  build option and validate under the intended signal conditions.

The [Raspberry Pi 4 specification](https://www.raspberrypi.com/products/raspberry-pi-4-model-b/specifications/)
lists a quad-core Cortex-A72, USB 3, and Gigabit Ethernet. For a Pi 5 plus SDR
and USB SSD, use the official 27 W supply; Raspberry Pi's
[power documentation](https://www.raspberrypi.com/documentation/computers/raspberry-pi.html)
notes the lower USB-current limit when a 3 A supply is used.

For a dedicated Pi appliance, add:

| Item | Guidance |
|---|---|
| Power | Official supply appropriate to the Pi model |
| Boot storage | 16–32 GB high-endurance microSD |
| Capture storage | USB 3 SSD if retaining IQ |
| Cooling | Pi 5 case/fan or active cooler |
| Network | Wired Ethernet |

Expected total: about $150–210 depending on storage and enclosure.

## RF requirements

The receiver path must cover:

- RF coverage: United States FM broadcast band, 88–108 MHz.
- Usable complex bandwidth: at least 500 kHz.
- Stable sample delivery with no drops.
- Stable oscillator; a TCXO is strongly recommended.
- Complex sample input accepted by stable `nrsc5` v3.2.0:
  - CU8 at exactly 1,488,375 samples/s.
  - CS16 at nominally 744,187.5 samples/s.

Hybrid FM digital sidebands extend to approximately ±198.402 kHz. The
[NRSC-5-E reference documents](https://www.nrscstandards.org/standards-and-guidelines/documents/standards/nrsc-5-e/NRSC-5-E_reference_documents.pdf)
describe the FM Layer 1 signal. Narrow sound-card IQ paths at 192–250 kHz are
not wide enough.

The RTL-SDR's 1,488,375 CU8 stream is about 2.98 MB/s or 10.7 GB/hour. Use an
SSD for long IQ captures.

At 108 MHz, a 0.5 ppm oscillator error is only about 54 Hz. This is small, and
`nrsc5` also accepts a measured integer PPM correction. An external frequency
reference is unnecessary for normal single-receiver work.

## Antenna

A center-fed half-wave dipole is the dependable low-cost starting point.
Quarter wavelength for each arm is:

```text
arm length in metres ≈ 74.95 / frequency in MHz
```

That is approximately:

| Frequency | Each arm |
|---:|---:|
| 88 MHz | 0.85 m |
| 98 MHz | 0.76 m |
| 108 MHz | 0.69 m |

Set both telescoping arms to about 0.75 m initially. Place the antenna high and
away from computers, displays, switching power supplies, and metal. Try both
vertical and horizontal orientation because local transmit polarization and
multipath vary. Move it near a window before purchasing gain hardware.

For outdoor antennas, use weatherproofing, grounding, and lightning protection
appropriate to the structure and local code. Disconnect during electrical
storms.

## Compatible alternatives

### RTL-SDR Blog V3

The [official store](https://www.rtl-sdr.com/buy-rtl-sdr-dvb-t-dongles/)
continues to list the V3, which has a compatible RTL2832U/R820T2 path, 1 ppm
TCXO, SMA input, and switchable bias tee. It is a valid direct replacement when
available.

Do not base a new BOM on the V4. Its manufacturer
[announced end of production in May 2026](https://www.rtl-sdr.com/rtl-sdr-blog-v4-end-of-line/)
after exhausting the discontinued R828D tuner supply. Existing V4 units can
work when the updated driver is installed.

### Higher dynamic range receivers

The [Airspy HF+ Discovery](https://airspy.com/airspy-hf-discovery/) is attractive
in severe urban RF environments because it includes an FM-band preselector and
advertises 660 kHz alias-free bandwidth at 768 kS/s. It is not a phase-one
plug-in replacement: stock `nrsc5` cannot open it directly. A future frontend
must acquire and rationally resample its IQ to the decoder's exact rate.

Treat other Airspy, SDRplay, HackRF, and SoapySDR radios the same way. “Can tune
to 100 MHz” is not sufficient; the frontend must preserve adequate bandwidth,
produce an accepted complex format at the exact rate, and avoid sample drops.

## Optional RF parts

Start without these:

- **LNA:** only for a weak station or meaningful feed-line loss. A
  [Nooelec LaNA](https://www.nooelec.com/store/lana.html) provides roughly
  24 dB near 100 MHz and should be mounted near the antenna. It can overload an
  inexpensive receiver in a strong urban RF field.
- **Attenuator:** try 6–10 dB or reduce tuner gain when close to a transmitter
  and reception becomes worse at high gain.
- **88–108 MHz band-pass preselector:** helpful when measurements show
  out-of-band overload.

Do not buy a “broadcast FM trap” or FM band-stop filter: it rejects the desired
signal.

## Reception expectations

HD Radio digital sidebands may be substantially weaker than the analog FM
carrier. Clear analog audio therefore does not guarantee digital
synchronization. First use the JSONL `sync`, `mer`, `ber`, frequency-offset, and
CRC events to distinguish:

- inadequate signal,
- overload from excessive gain,
- multipath or antenna placement,
- oscillator correction,
- USB sample loss.
