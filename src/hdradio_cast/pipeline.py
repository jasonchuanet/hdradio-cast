"""Lifecycle management for the nrsc5 -> ffmpeg receive pipeline."""

from __future__ import annotations

import os
import queue
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from enum import Enum, auto
from pathlib import Path
from tempfile import SpooledTemporaryFile, TemporaryDirectory
from typing import IO, BinaryIO

from .analysis_transport import HdcMpegTsWriter
from .commands import build_ffmpeg_command, build_nrsc5_command
from .errors import ConfigurationError, DependencyError, PipelineError
from .events import EventSink
from .models import ReceiveConfig, expand_local_path, is_local_output
from .program_stream import (
    AudioFrame,
    MAGIC as PROGRAM_STREAM_MAGIC,
    ProgramManifest,
    iter_program_records,
)

_PROGRAM_DISCOVERY_TIMEOUT = 5.0
_PCM_QUEUE_FRAMES = 256
_DISCOVERY_SPOOL_BYTES = 1024 * 1024  # Per program; larger replays spill to disk.
_PCM_EOF = object()


def require_binary(name: str) -> str:
    """Resolve an executable or raise a concise user-facing error."""
    resolved = shutil.which(name)
    if resolved is None:
        raise DependencyError(
            f"required executable not found: {name}; run 'hdradio-cast doctor'"
        )
    return resolved


def _require_all_program_support(name: str) -> None:
    """Require the small tagged-PCM extension used by all-program mode."""
    try:
        result = subprocess.run(
            [name, "--hdradio-cast-pcm-protocol"],
            capture_output=True,
            timeout=8,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise DependencyError(
            f"could not query nrsc5 all-program support: {exc}"
        ) from exc
    if result.returncode != 0 or result.stdout.strip() != PROGRAM_STREAM_MAGIC:
        raise DependencyError(
            "nrsc5 lacks all-program support; install the hdradio-cast "
            "nrsc5 patch or pass --program"
        )


def _prepare_paths(config: ReceiveConfig) -> None:
    if config.iq_input not in {None, "-"}:
        iq_input = Path(expand_local_path(config.iq_input))
        if not iq_input.is_file():
            raise PipelineError(f"IQ input file not found: {iq_input}")
    for value in (
        config.output if is_local_output(config.output) else None,
        config.save_iq,
        config.save_hdc,
        (
            config.analysis_output
            if config.analysis_output
            and is_local_output(config.analysis_output)
            else None
        ),
        config.metadata_jsonl,
    ):
        if value:
            Path(value).expanduser().parent.mkdir(parents=True, exist_ok=True)
    if not config.overwrite:
        # Reserve upstream-owned sidecar names atomically. nrsc5 subsequently
        # opens these placeholders for writing; a concurrent wrapper cannot
        # pass the same O_EXCL reservation.
        for value in (
            config.save_iq,
            config.save_hdc if config.analysis_output is None else None,
        ):
            if value:
                descriptor = os.open(
                    expand_local_path(value),
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                    0o600,
                )
                os.close(descriptor)
    if config.aas_dir:
        Path(config.aas_dir).expanduser().mkdir(parents=True, exist_ok=False)


def _drain_lines(
    stream: IO[str],
    *,
    source: str,
    sink: EventSink,
    tail: deque[str],
    relay: bool,
    target: IO[str],
) -> None:
    try:
        for line in stream:
            clean = line.rstrip("\r\n")
            if not clean:
                continue
            tail.append(clean)
            sink.write_tool_line(source, clean)
            sink_error = sink.take_error_notice()
            if sink_error is not None:
                try:
                    print(
                        f"[hdradio-cast] metadata logging disabled: {sink_error}",
                        file=target,
                        flush=True,
                    )
                except OSError:
                    pass
            if relay:
                try:
                    print(f"[{source}] {clean}", file=target, flush=True)
                except OSError:
                    relay = False
    finally:
        stream.close()


class _StopOutcome(Enum):
    """How a child reached its terminal state."""

    ALREADY_EXITED = auto()
    INTERRUPTED = auto()
    KILLED = auto()


class _TerminationSignal(BaseException):
    def __init__(self, signum: int):
        super().__init__(signum)
        self.signum = signum


def _install_termination_handlers() -> dict[int, object]:
    """Trap service-stop signals while the main thread supervises children."""
    if threading.current_thread() is not threading.main_thread():
        return {}
    previous: dict[int, object] = {}

    def raise_signal(signum: int, _frame: object) -> None:
        raise _TerminationSignal(signum)

    for name in ("SIGTERM", "SIGHUP"):
        signum = getattr(signal, name, None)
        if signum is not None:
            previous[signum] = signal.getsignal(signum)
            signal.signal(signum, raise_signal)
    return previous


def _restore_termination_handlers(previous: dict[int, object]) -> None:
    for signum, handler in previous.items():
        signal.signal(signum, handler)
    previous.clear()


class _AnalysisRelay:
    """Route nrsc5's HDC dump through a byte-preserving private TS PID."""

    def __init__(self, config: ReceiveConfig):
        self.config = config
        self.enabled = config.analysis_output is not None
        self.temporary_directory: TemporaryDirectory[str] | None = None
        self.fifo_path: Path | None = None
        self.writer: HdcMpegTsWriter | None = None
        self.thread: threading.Thread | None = None
        self.errors: list[BaseException] = []

    def __enter__(self) -> "_AnalysisRelay":
        if not self.enabled:
            return self
        if os.name == "nt":
            raise ConfigurationError(
                "--analysis-output currently requires Linux or macOS"
            )
        self.temporary_directory = TemporaryDirectory(
            prefix="hdradio-cast-hdc-"
        )
        self.fifo_path = Path(self.temporary_directory.name, "hdc.fifo")
        os.mkfifo(self.fifo_path, mode=0o600)
        return self

    @property
    def dump_path(self) -> str | None:
        if not self.enabled:
            return None
        assert self.fifo_path is not None
        return str(self.fifo_path)

    def open_writer(self) -> None:
        if not self.enabled:
            return
        assert self.config.analysis_output is not None
        self.writer = HdcMpegTsWriter(
            self.config.analysis_output,
            overwrite=self.config.overwrite,
            sidecar=self.config.save_hdc,
        )

    def decoder_started(self) -> None:
        return None

    def make_thread(self) -> threading.Thread | None:
        if not self.enabled:
            return None
        assert self.fifo_path is not None
        assert self.writer is not None
        fifo_path = self.fifo_path
        writer = self.writer
        self.writer = None

        def relay() -> None:
            with fifo_path.open("rb", buffering=0) as source:
                try:
                    writer.write_stream(source)
                except BaseException as exc:
                    self.errors.append(exc)
                    # Keep draining after a transport/parser failure so nrsc5
                    # cannot deadlock on a full analysis pipe.
                    try:
                        while source.read(65536):
                            pass
                    except BaseException as drain_exc:
                        self.errors.append(drain_exc)
                finally:
                    try:
                        writer.close()
                    except BaseException as exc:
                        self.errors.append(exc)

        self.thread = threading.Thread(
            target=relay,
            name="hdradio-cast-hdc-relay",
            daemon=True,
        )
        return self.thread

    @property
    def error(self) -> BaseException | None:
        return self.errors[0] if self.errors else None

    def unblock(self) -> None:
        """Release a relay still waiting for a decoder that never opened FIFO."""
        if self.fifo_path is None or not self.fifo_path.exists():
            return
        try:
            descriptor = os.open(
                self.fifo_path, os.O_RDWR | os.O_NONBLOCK
            )
        except OSError:
            return
        os.close(descriptor)

    def close(self) -> None:
        self.unblock()
        if self.thread is not None and self.thread.is_alive():
            self.thread.join(timeout=5)
        if self.writer is not None:
            try:
                self.writer.close()
            except BaseException as exc:
                self.errors.append(exc)
            self.writer = None
        if self.temporary_directory is not None:
            self.temporary_directory.cleanup()
            self.temporary_directory = None
            self.fifo_path = None

    def __exit__(self, *_: object) -> None:
        self.close()


def _terminate(
    process: subprocess.Popen[bytes] | subprocess.Popen[str],
) -> _StopOutcome:
    if process.poll() is not None:
        return _StopOutcome.ALREADY_EXITED
    signal_sent = False
    try:
        if os.name != "nt":
            process.send_signal(signal.SIGINT)
        else:
            process.terminate()
        signal_sent = True
        process.wait(timeout=3)
    except ProcessLookupError:
        pass
    except subprocess.TimeoutExpired:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=3)
            return _StopOutcome.KILLED
    return (
        _StopOutcome.INTERRUPTED
        if signal_sent
        else _StopOutcome.ALREADY_EXITED
    )


class _AllProgramsRelay:
    """Discover tagged PCM programs and feed one bounded pipe per FFmpeg input."""

    def __init__(self, source: BinaryIO):
        self.source = source
        self.condition = threading.Condition()
        self.programs: set[int] = set()
        self.manifest: set[int] | None = None
        self.pending: dict[int, SpooledTemporaryFile[bytes]] = {}
        self.queues: dict[int, queue.Queue[bytes | object]] | None = None
        self.first_audio_at: float | None = None
        self.eof = False
        self.errors: list[BaseException] = []
        self.failed = threading.Event()
        self.reader = threading.Thread(
            target=self._read,
            name="hdradio-cast-program-reader",
            daemon=True,
        )
        self.writers: list[threading.Thread] = []

    def start(self) -> None:
        self.reader.start()

    def _put(self, destination: queue.Queue[bytes | object], item: bytes | object) -> None:
        while not self.failed.is_set():
            try:
                destination.put(item, timeout=0.1)
                return
            except queue.Full:
                continue

    def _read(self) -> None:
        try:
            for record in iter_program_records(self.source):
                destination: queue.Queue[bytes | object] | None = None
                payload: bytes | None = None
                with self.condition:
                    if isinstance(record, AudioFrame):
                        if self.first_audio_at is None:
                            self.first_audio_at = time.monotonic()
                        self.programs.add(record.program)
                        if self.queues is None:
                            if record.program not in self.pending:
                                self.pending[record.program] = SpooledTemporaryFile(
                                    max_size=_DISCOVERY_SPOOL_BYTES
                                )
                            self.pending[record.program].write(record.pcm)
                        else:
                            destination = self.queues.get(record.program)
                            payload = record.pcm
                    elif isinstance(record, ProgramManifest):
                        self.manifest = set(record.programs)
                    self.condition.notify_all()
                if destination is not None and payload is not None:
                    self._put(destination, payload)
        except BaseException as exc:
            self.errors.append(exc)
        finally:
            try:
                self.source.close()
            except OSError:
                pass
            with self.condition:
                self.eof = True
                destinations = tuple((self.queues or {}).values())
                self.condition.notify_all()
            for destination in destinations:
                self._put(destination, _PCM_EOF)

    @property
    def error(self) -> BaseException | None:
        return self.errors[0] if self.errors else None

    def wait_for_programs(self, deadline: float | None) -> tuple[int, ...] | None:
        """Wait for an exact SIG manifest or a bounded observed-program fallback."""
        with self.condition:
            while True:
                if self.error is not None:
                    raise PipelineError(
                        f"all-program PCM relay failed: {self.error}"
                    )
                if self.manifest and self.manifest.issubset(self.programs):
                    return tuple(sorted(self.manifest))
                if self.eof:
                    return tuple(sorted(self.programs))

                now = time.monotonic()
                fallback_at = (
                    self.first_audio_at + _PROGRAM_DISCOVERY_TIMEOUT
                    if self.first_audio_at is not None
                    else None
                )
                if fallback_at is not None and now >= fallback_at:
                    return tuple(sorted(self.programs))
                if deadline is not None and now >= deadline:
                    return None

                wake_at = fallback_at
                if deadline is not None:
                    wake_at = deadline if wake_at is None else min(wake_at, deadline)
                timeout = None if wake_at is None else max(0.0, wake_at - now)
                self.condition.wait(timeout=timeout)

    def activate(self, programs: tuple[int, ...]) -> tuple[int, ...]:
        """Create PCM pipes, start writers, and return inherited read fds."""
        destinations: dict[int, queue.Queue[bytes | object]] = {}
        read_fds: list[int] = []
        write_fds: list[int] = []
        for program in programs:
            read_fd, write_fd = os.pipe()
            read_fds.append(read_fd)
            write_fds.append(write_fd)
            destinations[program] = queue.Queue(maxsize=_PCM_QUEUE_FRAMES)

        # Hand the discovery bytes to the pipe writers, not the bounded queues.
        # Fast file replay can already be at EOF here. Blocking on a full queue
        # would deadlock: FFmpeg cannot read from these pipes until we return.
        with self.condition:
            if self.queues is not None:
                raise RuntimeError("all-program PCM relay is already active")
            self.queues = destinations
            if self.eof:
                # The reader already took its snapshot of active destinations.
                for destination in destinations.values():
                    destination.put_nowait(_PCM_EOF)

        for program, write_fd in zip(programs, write_fds, strict=True):
            writer = threading.Thread(
                target=self._write_pcm,
                args=(write_fd, self.pending[program], destinations[program]),
                name=f"hdradio-cast-HD{program + 1}-writer",
                daemon=True,
            )
            self.writers.append(writer)
            writer.start()

        return tuple(read_fds)

    def _write_pcm(
        self,
        fd: int,
        backlog: SpooledTemporaryFile[bytes],
        frames: queue.Queue[bytes | object],
    ) -> None:
        try:
            with os.fdopen(fd, "wb", buffering=0) as output:
                # Once queues are installed, the reader no longer touches the
                # spool. Preserve byte order across this handoff, including EOF.
                with backlog:
                    backlog.seek(0)
                    while not self.failed.is_set() and (chunk := backlog.read(65536)):
                        output.write(chunk)
                while not self.failed.is_set():
                    frame = frames.get()
                    if frame is _PCM_EOF:
                        break
                    assert isinstance(frame, bytes)
                    output.write(frame)
        except OSError as exc:
            if not self.failed.is_set():
                self.errors.append(exc)
            self.failed.set()

    def stop(self) -> None:
        self.failed.set()
        for destination in (self.queues or {}).values():
            try:
                destination.put_nowait(_PCM_EOF)
            except queue.Full:
                pass

    def join(self) -> None:
        self.reader.join()
        for writer in self.writers:
            writer.join(timeout=5)
        # Includes non-selected programs and aborted discovery.
        for backlog in self.pending.values():
            backlog.close()
        self.pending.clear()


def run_receive(config: ReceiveConfig, *, stderr: IO[str] = sys.stderr) -> int:
    """Validate and run one receive pipeline with scoped analysis resources."""
    config.validate()
    with _AnalysisRelay(config) as analysis:
        if config.program is None:
            return _run_receive_all(config, stderr=stderr)
        return _run_receive(config, analysis=analysis, stderr=stderr)


def _run_receive_all(config: ReceiveConfig, *, stderr: IO[str]) -> int:
    """Run one decoder and publish every discovered HD audio program."""
    if os.name == "nt":
        raise ConfigurationError(
            "all-program mode currently requires Linux or macOS; pass --program"
        )
    require_binary(config.nrsc5_binary)
    require_binary(config.ffmpeg_binary)
    _require_all_program_support(config.nrsc5_binary)
    _prepare_paths(config)

    decoder_stdin: int | None = (
        None if config.iq_input == "-" else subprocess.DEVNULL
    )
    with EventSink(config.metadata_jsonl, overwrite=config.overwrite) as sink:
        decoder = subprocess.Popen(
            build_nrsc5_command(config),
            stdin=decoder_stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=False,
        )
        assert decoder.stdout is not None
        assert decoder.stderr is not None

        started = time.monotonic()
        deadline = started + config.duration if config.duration is not None else None
        decoder_tail: deque[str] = deque(maxlen=20)
        ffmpeg_tail: deque[str] = deque(maxlen=20)
        interrupted_status: int | None = None
        decoder_stop = _StopOutcome.ALREADY_EXITED
        deadline_expired = False
        muxer_ended_before_decoder = False
        muxer_finalize_timed_out = False
        muxer: subprocess.Popen[bytes] | None = None
        muxer_code: int | None = None
        read_fds: tuple[int, ...] = ()
        relay = _AllProgramsRelay(decoder.stdout)

        decoder_text = _TextReader(decoder.stderr)
        decoder_stderr_thread = threading.Thread(
            target=_drain_lines,
            kwargs={
                "stream": decoder_text,
                "source": "nrsc5",
                "sink": sink,
                "tail": decoder_tail,
                "relay": config.show_events,
                "target": stderr,
            },
            daemon=True,
        )
        decoder_stderr_thread.start()
        relay.start()
        termination_handlers = _install_termination_handlers()
        muxer_stderr_thread: threading.Thread | None = None
        try:
            programs = relay.wait_for_programs(deadline)
            if programs is None:
                deadline_expired = True
                decoder_stop = _terminate(decoder)
                programs = relay.wait_for_programs(time.monotonic() + 5)
            if not programs:
                if decoder.poll() is None:
                    decoder_stop = _terminate(decoder)
                decoder.wait(timeout=5)
                relay.join()
                if relay.error is not None:
                    raise PipelineError(
                        f"all-program PCM relay failed: {relay.error}"
                    )
                detail = "\n".join(decoder_tail)
                if decoder.returncode not in {0, None}:
                    raise PipelineError(
                        f"nrsc5 exited with status {decoder.returncode}"
                        + (f":\n{detail}" if detail else "")
                    )
                raise PipelineError("nrsc5 produced no decoded HD audio programs")

            read_fds = relay.activate(programs)
            inputs = tuple(f"pipe:{descriptor}" for descriptor in read_fds)
            ffmpeg_command = build_ffmpeg_command(
                config, programs=programs, input_sources=inputs
            )
            try:
                muxer = subprocess.Popen(
                    ffmpeg_command,
                    stdin=subprocess.DEVNULL,
                    stdout=None,
                    stderr=subprocess.PIPE,
                    pass_fds=read_fds,
                    text=False,
                )
            finally:
                for descriptor in read_fds:
                    os.close(descriptor)
                read_fds = ()
            assert muxer.stderr is not None
            muxer_text = _TextReader(muxer.stderr)
            muxer_stderr_thread = threading.Thread(
                target=_drain_lines,
                kwargs={
                    "stream": muxer_text,
                    "source": "ffmpeg",
                    "sink": sink,
                    "tail": ffmpeg_tail,
                    "relay": config.show_events,
                    "target": stderr,
                },
                daemon=True,
            )
            muxer_stderr_thread.start()

            if deadline is None:
                muxer_code = muxer.wait()
            else:
                try:
                    muxer_code = muxer.wait(
                        timeout=max(0.0, deadline - time.monotonic())
                    )
                except subprocess.TimeoutExpired:
                    deadline_expired = True
                    decoder_stop = _terminate(decoder)
                    try:
                        muxer_code = muxer.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        muxer_finalize_timed_out = True
                        relay.stop()
                        _terminate(muxer)
                        muxer_code = muxer.returncode

            if decoder.poll() is None:
                if not deadline_expired and muxer_code == 0:
                    try:
                        decoder.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        muxer_ended_before_decoder = True
                        decoder_stop = _terminate(decoder)
                else:
                    muxer_ended_before_decoder = not deadline_expired
                    decoder_stop = _terminate(decoder)
        except KeyboardInterrupt:
            interrupted_status = 130
            decoder_stop = _terminate(decoder)
            if muxer is not None:
                try:
                    muxer_code = muxer.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    relay.stop()
                    _terminate(muxer)
                    muxer_code = muxer.returncode
        except _TerminationSignal as exc:
            interrupted_status = 128 + exc.signum
            _restore_termination_handlers(termination_handlers)
            decoder_stop = _terminate(decoder)
            if muxer is not None:
                try:
                    muxer_code = muxer.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    relay.stop()
                    _terminate(muxer)
                    muxer_code = muxer.returncode
        finally:
            _restore_termination_handlers(termination_handlers)
            if muxer is not None and muxer.poll() is None:
                relay.stop()
                _terminate(muxer)
            if decoder.poll() is None:
                _terminate(decoder)
            for descriptor in read_fds:
                try:
                    os.close(descriptor)
                except OSError:
                    pass
            relay.stop()
            relay.join()
            decoder_stderr_thread.join()
            if muxer_stderr_thread is not None:
                muxer_stderr_thread.join()

    if interrupted_status is not None:
        return interrupted_status
    if sink.error is not None:
        raise PipelineError(f"metadata log failed: {sink.error}")
    if muxer_finalize_timed_out:
        raise PipelineError(
            "ffmpeg did not finalize within 5 seconds after the duration limit"
        )
    if relay.error is not None and not isinstance(
        relay.error, (BrokenPipeError, OSError)
    ):
        raise PipelineError(f"all-program PCM relay failed: {relay.error}")
    if muxer_code not in {0, None}:
        detail = "\n".join(ffmpeg_tail or decoder_tail)
        raise PipelineError(
            f"ffmpeg exited with status {muxer_code}"
            + (f":\n{detail}" if detail else "")
        )
    if muxer_ended_before_decoder:
        raise PipelineError("ffmpeg exited before nrsc5 completed")
    decoder_code = decoder.returncode
    duration_stopped_decoder = (
        deadline_expired
        and decoder_stop in {_StopOutcome.INTERRUPTED, _StopOutcome.KILLED}
    )
    if decoder_code not in {0, None} and not duration_stopped_decoder:
        detail = "\n".join(decoder_tail)
        raise PipelineError(
            f"nrsc5 exited with status {decoder_code}"
            + (f":\n{detail}" if detail else "")
        )
    return 0


def _run_receive(
    config: ReceiveConfig,
    *,
    analysis: _AnalysisRelay,
    stderr: IO[str],
) -> int:
    """Run a receive pipeline until EOF, duration expiry, or interruption."""
    require_binary(config.nrsc5_binary)
    require_binary(config.ffmpeg_binary)

    if analysis.enabled:
        nrsc5_command = build_nrsc5_command(
            config, hdc_output=analysis.dump_path
        )
    else:
        nrsc5_command = build_nrsc5_command(config)
    ffmpeg_command = build_ffmpeg_command(config)
    _prepare_paths(config)
    analysis.open_writer()

    decoder_stdin: int | None
    if config.iq_input == "-":
        decoder_stdin = None
    else:
        decoder_stdin = subprocess.DEVNULL

    decoder_tail: deque[str] = deque(maxlen=20)
    ffmpeg_tail: deque[str] = deque(maxlen=20)
    interrupted_status: int | None = None
    decoder_stop = _StopOutcome.ALREADY_EXITED
    deadline_expired = False
    muxer_ended_before_decoder = False
    muxer_finalize_timed_out = False
    started = time.monotonic()

    with EventSink(
        config.metadata_jsonl, overwrite=config.overwrite
    ) as sink:
        decoder_options: dict[str, object] = {
            "stdin": decoder_stdin,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": False,
        }
        decoder = subprocess.Popen(nrsc5_command, **decoder_options)
        analysis.decoder_started()
        assert decoder.stdout is not None
        assert decoder.stderr is not None

        try:
            muxer = subprocess.Popen(
                ffmpeg_command,
                stdin=decoder.stdout,
                stdout=None,
                stderr=subprocess.PIPE,
                text=False,
            )
        except BaseException:
            _terminate(decoder)
            raise
        finally:
            # The parent must close its copy so ffmpeg observes EOF when nrsc5 exits.
            decoder.stdout.close()

        assert muxer.stderr is not None
        decoder_stderr = decoder.stderr
        muxer_stderr = muxer.stderr

        # Decode bytes explicitly so malformed station text cannot kill a drain
        # thread and deadlock either child on a full stderr pipe.
        decoder_text = _TextReader(decoder_stderr)
        muxer_text = _TextReader(muxer_stderr)
        threads = [
            threading.Thread(
                target=_drain_lines,
                kwargs={
                    "stream": decoder_text,
                    "source": "nrsc5",
                    "sink": sink,
                    "tail": decoder_tail,
                    "relay": config.show_events,
                    "target": stderr,
                },
                daemon=True,
            ),
            threading.Thread(
                target=_drain_lines,
                kwargs={
                    "stream": muxer_text,
                    "source": "ffmpeg",
                    "sink": sink,
                    "tail": ffmpeg_tail,
                    "relay": config.show_events,
                    "target": stderr,
                },
                daemon=True,
            ),
        ]
        analysis_thread = analysis.make_thread()
        if analysis_thread is not None:
            threads.append(analysis_thread)
        for thread in threads:
            thread.start()

        termination_handlers = _install_termination_handlers()
        try:
            if config.duration is None:
                muxer_code = muxer.wait()
            else:
                deadline = started + config.duration
                try:
                    muxer_code = muxer.wait(
                        timeout=max(0.0, deadline - time.monotonic())
                    )
                except subprocess.TimeoutExpired:
                    deadline_expired = True
                    # Duration is a wall-clock limit for the complete receive
                    # pipeline. Stop the source first, then let ffmpeg consume
                    # EOF and write a valid MPEG-TS trailer.
                    decoder_stop = _terminate(decoder)
                    try:
                        muxer_code = muxer.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        muxer_finalize_timed_out = True
                        _terminate(muxer)
                        muxer_code = muxer.returncode

            # If ffmpeg ended before the decoder, stop the otherwise orphaned
            # source. A successful muxer gets a short grace period because
            # nrsc5 closes its audio device before its final process cleanup.
            # A failed muxer is stopped immediately so nrsc5 cannot block on
            # an abandoned audio pipe.
            if decoder.poll() is None:
                if not deadline_expired and muxer_code == 0:
                    try:
                        decoder_code = decoder.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        muxer_ended_before_decoder = True
                        decoder_stop = _terminate(decoder)
                else:
                    muxer_ended_before_decoder = not deadline_expired
                    decoder_stop = _terminate(decoder)
            decoder_code = decoder.returncode
        except KeyboardInterrupt:
            interrupted_status = 130
            decoder_stop = _terminate(decoder)
            try:
                muxer_code = muxer.wait(timeout=5)
            except subprocess.TimeoutExpired:
                _terminate(muxer)
                muxer_code = muxer.returncode
            decoder_code = decoder.returncode
        except _TerminationSignal as exc:
            interrupted_status = 128 + exc.signum
            # Restore the ordinary handlers before bounded cleanup so a
            # second service-stop signal retains its conventional force.
            _restore_termination_handlers(termination_handlers)
            decoder_stop = _terminate(decoder)
            try:
                muxer_code = muxer.wait(timeout=5)
            except subprocess.TimeoutExpired:
                _terminate(muxer)
                muxer_code = muxer.returncode
            decoder_code = decoder.returncode
        except subprocess.TimeoutExpired:
            _terminate(decoder)
            decoder_code = decoder.returncode
        finally:
            _restore_termination_handlers(termination_handlers)
            if muxer.poll() is None:
                _terminate(muxer)
            if decoder.poll() is None:
                _terminate(decoder)
            analysis.unblock()
            for thread in threads:
                # Both children are terminal, so each pipe now has finite EOF.
                # Finish draining before EventSink closes its shared handle.
                thread.join()

    if interrupted_status is not None:
        return interrupted_status
    if sink.error is not None:
        raise PipelineError(f"metadata log failed: {sink.error}")
    if analysis.error is not None:
        raise PipelineError(f"HDC analysis transport failed: {analysis.error}")
    if muxer_finalize_timed_out:
        raise PipelineError(
            "ffmpeg did not finalize within 5 seconds after the duration limit"
        )
    if muxer_code not in {0, None}:
        detail = "\n".join(ffmpeg_tail or decoder_tail)
        raise PipelineError(
            f"ffmpeg exited with status {muxer_code}"
            + (f":\n{detail}" if detail else "")
        )
    if muxer_ended_before_decoder:
        raise PipelineError("ffmpeg exited before nrsc5 completed")
    duration_stopped_decoder = (
        deadline_expired
        and decoder_stop in {_StopOutcome.INTERRUPTED, _StopOutcome.KILLED}
    )
    if decoder_code not in {0, None} and not duration_stopped_decoder:
        detail = "\n".join(decoder_tail)
        raise PipelineError(
            f"nrsc5 exited with status {decoder_code}"
            + (f":\n{detail}" if detail else "")
        )
    return 0


class _TextReader:
    """Minimal line iterator that decodes a binary subprocess pipe safely."""

    def __init__(self, raw: IO[bytes]):
        self.raw = raw

    def __iter__(self) -> "_TextReader":
        return self

    def __next__(self) -> str:
        line = self.raw.readline()
        if not line:
            raise StopIteration
        return line.decode("utf-8", errors="replace")

    def close(self) -> None:
        self.raw.close()
