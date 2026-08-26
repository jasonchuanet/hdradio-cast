FROM python:3.12-slim-bookworm AS nrsc5-builder

ARG NRSC5_REF=v3.2.0
ARG NRSC5_COMMIT=a5c09723b135327aeef157770caae9aebf597547

RUN apt-get update \
    && apt-get install --yes --no-install-recommends \
        autoconf \
        automake \
        build-essential \
        ca-certificates \
        cmake \
        git \
        libao-dev \
        libfftw3-dev \
        librtlsdr-dev \
        libtool \
        libusb-1.0-0-dev \
        patch \
        pkg-config \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /build
RUN git clone --branch "${NRSC5_REF}" --depth 1 \
        https://github.com/theori-io/nrsc5.git nrsc5 \
    && test "$(git -C nrsc5 rev-parse HEAD)" = "${NRSC5_COMMIT}"
COPY patches/nrsc5-hap1.patch /build/nrsc5-hap1.patch
RUN patch -d nrsc5 -p1 < /build/nrsc5-hap1.patch
RUN cmake -S nrsc5 -B nrsc5/build -DCMAKE_BUILD_TYPE=Release \
    && cmake --build nrsc5/build --parallel \
    && cmake --install nrsc5/build

FROM python:3.12-slim-bookworm AS python-builder

WORKDIR /build/hdradio-cast
COPY pyproject.toml README.md LICENSE THIRD_PARTY_NOTICES.md SECURITY.md ./
COPY src/ src/
RUN python -m pip wheel --no-deps --wheel-dir /wheels .

FROM python:3.12-slim-bookworm

RUN apt-get update \
    && apt-get install --yes --no-install-recommends \
        ffmpeg \
        libao4 \
        libfftw3-single3 \
        librtlsdr0 \
        libusb-1.0-0 \
        rtl-sdr \
        xz-utils \
    && mkdir -p /usr/local/share/doc/hdradio-cast \
    && dpkg-query --show \
        --showformat='${binary:Package}\t${Version}\n' \
        > /usr/local/share/doc/hdradio-cast/container-packages.txt \
    && rm -rf /var/lib/apt/lists/*

COPY --from=nrsc5-builder /usr/local/bin/nrsc5 /usr/local/bin/nrsc5
# Preserve complete upstream and patched FAAD2 source used by this image.
COPY --from=nrsc5-builder /build/nrsc5/ /usr/src/nrsc5/

COPY --from=python-builder /wheels/ /wheels/
RUN python -m pip install --no-index --no-cache-dir \
        /wheels/hdradio_cast-*.whl \
    && rm -r /wheels

RUN useradd --create-home --uid 10001 hdradio
USER hdradio
WORKDIR /home/hdradio

ENTRYPOINT ["hdradio-cast"]
CMD ["doctor"]
