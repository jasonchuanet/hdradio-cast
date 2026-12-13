"""Smoke-test the installed CLI and patched nrsc5 against its pinned IQ sample."""

import json
import lzma
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory


def probe(path: str) -> list[dict]:
    output = subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_programs", "-of", "json", path]
    )
    subprocess.run(
        ["ffmpeg", "-v", "error", "-xerror", "-i", path, "-map", "0:a", "-f", "null", "-"],
        check=True,
    )
    return json.loads(output)["programs"]


def check_decoder(sample: Path) -> None:
    with TemporaryDirectory() as directory:
        iq = Path(directory, "sample.cu8")
        with lzma.open(sample) as source, iq.open("wb") as target:
            shutil.copyfileobj(source, target)

        def cli(*args: str, check: bool = True) -> int:
            return subprocess.run(
                ["hdradio-cast", *args], cwd=directory, check=check
            ).returncode

        source_args = ("--iq-input", str(iq), "--iq-format", "cu8")
        with iq.open("rb") as stream:
            subprocess.run(
                [
                    "hdradio-cast", "receive", "--iq-input", "-", "--iq-format", "cu8",
                    "--program", "0", "--output", "single.ts",
                    "--analysis-output", "analysis.ts", "--save-hdc", "audio.hdc",
                    "--metadata-jsonl", "events.jsonl",
                ],
                stdin=stream,
                cwd=directory,
                check=True,
            )
        probe(str(Path(directory, "single.ts")))
        cli("extract-hdc", "analysis.ts", "recovered.hdc")
        original = Path(directory, "audio.hdc").read_bytes()
        if not original or original != Path(directory, "recovered.hdc").read_bytes():
            raise RuntimeError("HDC extraction did not round-trip")

        cli("receive", *source_args, "--output", "all.ts")
        programs = probe(str(Path(directory, "all.ts")))
        if sorted(program["program_id"] for program in programs) != [1, 2]:
            raise RuntimeError("expected HD1 and HD2 from pinned HAP1 sample")

        # A diagnostic pass, fail, or inconclusive result is valid. This
        # historical recording isn't a calibrated station alignment reference.
        status = cli(
            "verify-diversity", *source_args, "--max-offset-seconds", "2",
            "--output", "diversity.ts", "--report", "diversity.json", check=False,
        )
        if status not in (0, 1, 3):
            raise RuntimeError(f"diversity diagnostic failed with exit {status}")
        report = json.loads(Path(directory, "diversity.json").read_text())
        expected_status = {0: "pass", 1: "fail", 3: "inconclusive"}[status]
        if (
            report["schema"] != "org.hdradio-cast.diversity.v1"
            or report["measurement"]["status"] != expected_status
            or report["signaled_hd1"]["common_delay_samples"] is None
        ):
            raise RuntimeError("invalid HDD1 report")
        if report["transport"]["created"]:
            (program,) = probe(str(Path(directory, "diversity.ts")))
            if [int(stream["id"], 16) for stream in program["streams"]] != [256, 257]:
                raise RuntimeError("expected analog and HD1 diversity tracks")
        elif status != 3:
            raise RuntimeError("conclusive diversity result without a transport")


if __name__ == "__main__":
    check_decoder(Path(sys.argv[1]))
