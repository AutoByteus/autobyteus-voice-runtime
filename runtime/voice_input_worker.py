#!/usr/bin/env python3
import argparse
import json
import os
import re
import sys
import tempfile
import traceback
import warnings
from pathlib import Path
from typing import Any

from speech_backends import (Backend, ModelFolderNotFoundError, build_backend, is_probable_no_speech,
                             normalize_language_mode, prepare_model_install, write_warm_up_clip)


def start_backend(kind: str, model_path: str) -> Backend:
    """The worker's start: the backend loads its model and transcribes a generated clip before anything is announced."""
    if not Path(model_path).is_dir():
        raise ModelFolderNotFoundError(model_path)
    # Importing huggingface_hub on a LibreSSL Python warns about urllib3; that is not a start problem (stderr is the
    # failure text callers show).
    warnings.filterwarnings("ignore", message="urllib3 v2 only supports OpenSSL")
    backend = build_backend(kind, model_path)
    with tempfile.TemporaryDirectory(prefix="voice-input-warm-up-") as directory:
        backend.load()
        backend.transcribe_file(write_warm_up_clip(directory), "en", warm_up=True)
    return backend


def start_failure_line(kind: str, error: Exception) -> str:
    reason = str(error) if isinstance(error, ModelFolderNotFoundError) else f"{error.__class__.__name__}: {error}"
    one_line = re.sub(r"\s*\n\s*", " ", reason).strip()
    return f"Voice Input worker could not start the {kind} backend: {one_line}"


def emit(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload) + "\n")
    sys.stdout.flush()


def main() -> int:
    parser = argparse.ArgumentParser(description="AutoByteus Voice Input worker")
    subparsers = parser.add_subparsers(dest="command", required=True)

    prepare_parser = subparsers.add_parser("prepare", help="Bootstrap local dependencies and model assets")
    prepare_parser.add_argument("--backend", choices=["mlx", "faster-whisper"], required=True)
    prepare_parser.add_argument("--model-path", required=True)
    prepare_parser.add_argument("--model-source-repo", required=True)
    prepare_parser.add_argument("--model-source-revision")

    serve_parser = subparsers.add_parser("serve", help="Run the Voice Input worker")
    serve_parser.add_argument("--backend", choices=["mlx", "faster-whisper"], required=True)
    serve_parser.add_argument("--model-path", required=True)

    http = subparsers.add_parser("serve-http", help="Run the AutoByteus Transcription Server")
    http.add_argument("--backend", choices=["mlx", "faster-whisper"], required=True)
    http.add_argument("--model-path", required=True)
    http.add_argument("--host", choices=["127.0.0.1", "0.0.0.0"], required=True)
    http.add_argument("--port", type=int, required=True)
    args = parser.parse_args()

    if args.command == "serve-http":
        from transcription_server import serve
        return serve(args, os.environ.get("AUTOBYTEUS_TRANSCRIPTION_API_KEY"))

    if args.command == "prepare":
        prepare_model_install(args.model_path, args.model_source_repo, args.model_source_revision)
        return 0

    try:
        backend = start_backend(args.backend, args.model_path)
    except Exception as error:
        sys.stderr.write(start_failure_line(args.backend, error) + "\n")
        sys.stderr.flush()
        return 1
    emit({
        "type": "ready",
        "backendKind": args.backend,
    })

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue

        request_id: str | None = None
        try:
            payload = json.loads(line)
            request_id = payload.get("requestId")
            if payload.get("type") != "transcribe-file":
                emit({
                    "requestId": request_id,
                    "ok": False,
                    "text": "",
                    "detectedLanguage": None,
                    "noSpeech": False,
                    "error": f"Unsupported request type: {payload.get('type')}",
                })
                continue

            audio_path = payload["audioPath"]
            language_mode = normalize_language_mode(payload.get("languageMode"))

            if is_probable_no_speech(audio_path):
                emit({
                    "requestId": request_id,
                    "ok": True,
                    "text": "",
                    "detectedLanguage": None,
                    "noSpeech": True,
                    "error": None,
                })
                continue

            result = backend.transcribe_file(audio_path, language_mode)
            emit({
                "requestId": request_id,
                "ok": True,
                "text": result.text,
                "detectedLanguage": result.detected_language,
                "noSpeech": False,
                "error": None,
            })
        except Exception as error:  # pragma: no cover - exercised through integration
            emit({
                "requestId": request_id,
                "ok": False,
                "text": "",
                "detectedLanguage": None,
                "noSpeech": False,
                "error": f"{error.__class__.__name__}: {error}",
            })
            traceback.print_exc(file=sys.stderr)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
