"""Replay auction evidence with an installed GGUF and a private llama.cpp process."""

import argparse
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import re
import secrets
import socket
import subprocess
import sys
from tempfile import TemporaryFile
import time

import httpx
from openai import OpenAI

from bench.run_single import replay
from pipeline.extractor import LLMClient


_SERVER_SETTINGS = {
    "ctx-size": 32768,
    "parallel": 1,
    "reasoning": "off",
    "threads": 4,
}


class LocalClient(LLMClient):
    def __init__(self, model: str, base_url: str, api_key: str, transport: httpx.Client):
        # Use the same structured lot and settlement response formats as the OpenAI arm.
        self.provider = "openai"
        self.model = model
        self.input_tokens = self.output_tokens = self.n_calls = 0
        self._client = OpenAI(
            api_key=api_key, base_url=base_url, organization="", project="",
            http_client=transport, max_retries=0, timeout=300,
        )

    def completion_options(self) -> dict:
        return {"max_tokens": 8192, "temperature": 0, "seed": 42}


def _file_digest(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def _video_id(evidence: Path) -> str:
    matches = [re.fullmatch(r"transcript_([A-Za-z0-9_-]{11})\.json", path.name)
               for path in evidence.glob("transcript_*.json") if path.is_file()]
    ids = [match[1] for match in matches if match is not None]
    if len(ids) != 1 or not (evidence / f"ocr_results_{ids[0]}.json").is_file():
        raise ValueError(f"Expected one transcript and its matching OCR checkpoint in {evidence}")
    return ids[0]


def _wait_for_model(process: subprocess.Popen, transport: httpx.Client, base_url: str,
                    model: str, api_key: str) -> None:
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(f"llama.cpp exited with code {process.returncode}")
        try:
            response = transport.get(f"{base_url}/models", headers={"Authorization": f"Bearer {api_key}"})
            if response.is_success and any(row.get("id") == model for row in response.json().get("data", [])):
                return
        except (httpx.TransportError, ValueError):
            pass
        time.sleep(0.4)
    raise RuntimeError("llama.cpp did not load the requested model within 90 seconds")


@contextmanager
def _local_server(server: Path, model: Path):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    base_url = f"http://127.0.0.1:{port}/v1"
    # A per-process dummy key keeps readiness checks tied to this server.
    api_key = secrets.token_urlsafe(24)
    env = {key: val for key, val in os.environ.items()
           if not key.upper().startswith(("LLAMA_", "GGML_", "HF_", "HUGGINGFACE_"))}
    env["LLAMA_API_KEY"] = api_key
    command = [str(server), "--model", str(model), "--alias", model.stem,
               "--host", "127.0.0.1", "--port", str(port), "--offline"]
    for key, value in _SERVER_SETTINGS.items():
        command.extend((f"--{key}", str(value)))

    with TemporaryFile() as server_log, httpx.Client(trust_env=False, timeout=2) as transport:
        process = subprocess.Popen(
            command, cwd=server.parent, env=env, stdout=subprocess.DEVNULL, stderr=server_log,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        try:
            try:
                _wait_for_model(process, transport, base_url, model.stem, api_key)
            except RuntimeError as exc:
                size = server_log.seek(0, os.SEEK_END)
                server_log.seek(max(0, size - 2000))
                detail = server_log.read().decode("utf-8", errors="replace").replace(api_key, "[redacted]")
                raise RuntimeError(f"{exc}\n{detail.strip()}") from exc
            yield base_url, api_key
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server", type=Path, required=True, help="Installed llama-server executable")
    parser.add_argument("--model", type=Path, required=True, help="Installed GGUF weights")
    parser.add_argument("--results-dir", type=Path, required=True)
    parser.add_argument("evidence", nargs="+", type=Path, help="Directories with paired transcript/OCR evidence")
    args = parser.parse_args(argv)

    server, model = args.server.resolve(), args.model.resolve()
    if not server.is_file() or not model.is_file() or model.suffix.lower() != ".gguf":
        parser.error("Provide existing llama-server and GGUF files")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", model.stem):
        parser.error("Use an alphanumeric GGUF filename with optional dots, underscores or hyphens")

    try:
        inputs = [(_video_id(directory), directory) for directory in args.evidence]
        backend = {
            "name": "llama.cpp",
            "model_sha256": _file_digest(model),
            "runtime_files": {
                path.name: _file_digest(path) for path in [server, *sorted(server.parent.glob("*.dll"))]
            },
            "settings": _SERVER_SETTINGS,
            "adapter_sha256": _file_digest(Path(__file__)),
        }
        failed = 0
        with _local_server(server, model) as (base_url, dummy_key):
            for video_id, evidence in inputs:
                with httpx.Client(trust_env=False, timeout=300) as transport:
                    client = LocalClient(model.stem, base_url, dummy_key, transport)
                    failed += replay(video_id, client, evidence, args.results_dir,
                                     backend_identity=backend, variant=f"llama-cpp__{model.stem}")
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"Local replay could not finish ({exc})", file=sys.stderr)
        return 1
    return int(failed != 0)


if __name__ == "__main__":
    sys.exit(main())
