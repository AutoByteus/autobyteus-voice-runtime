# AutoByteus Voice Runtime

This project packages the downloadable `Voice Input` runtime used by the Voice Input extension.

## Responsibilities

- package platform-specific Voice Input worker bundles
- publish lightweight release metadata for local bilingual bootstrap
- generate the runtime manifest consumed by Voice Input
- publish versioned runtime assets under this repository's own `v*` release lane

## Intended Output

Each runtime release should publish:

- one runtime worker bundle per supported platform and architecture
- one `voice-input-runtime-manifest.json` file with checksums, URLs, backends, entrypoints, and upstream model metadata

## Suggested Directory Shape

```text
autobyteus-voice-runtime/
  .github/workflows/
  runtime/
  scripts/
  dist/
  metadata/
  tests/
```

## Local Scripts

- `scripts/build-runtime.sh <platform> <arch>`
  - packages the launcher, worker, and backend requirements for one platform asset
  - writes the runtime bundle into `dist/`
- `scripts/generate-manifest.mjs`
  - computes SHA-256 checksums
  - emits the schema v2 manifest with GitHub release bundle URLs and local-bootstrap model metadata

## Transcription server (0.4)

Voice Input prepares the runtime only when the owner chooses Built-in. The bundle includes the
Silero VAD v6 speech detector and its notice, not the Whisper transcription model or Python
environment. macOS on Apple silicon uses MLX; Intel macOS, Linux x64 and
Windows x64 use faster-whisper. Both backends need ONNX Runtime. The launcher
uses the backend requirements file's SHA-256 to refresh the environment when dependencies
change; an upgrade can require network access even with the transcription model cached.

Run the bundle launcher with `prepare --backend KIND --model-path DIR --model-source-repo REPO
--lock-file PATH`, then `serve-http --backend KIND --model-path DIR --host 127.0.0.1 --port 0`.
Keep stdin open for both commands. Wait for the JSON listening line with the selected port.
Sharing (`--host 0.0.0.0`) requires AUTOBYTEUS_TRANSCRIPTION_API_KEY in the process environment
and Authorization: Bearer on every request. Use a trusted private network; HTTP is not encrypted.

GET /v1/models lists the model. POST /v1/audio/transcriptions accepts multipart form data up
to 25 MiB, with a mono 16 kHz PCM16 WAV as file, optional language (en or zh; otherwise automatic),
and response_format=json. It answers with text (empty for silence) and language when detected.
The server detects speech before transcription and processes bounded speech chunks in memory
without ffmpeg. Remote metadata distinguishes `models`, `transcribed` and `no-speech`. It accepts one active dictation and four waiting;
another gets 503. It releases the model after 30 minutes idle while remaining reachable.

The file-based serve and prepare without a lock file remain available. See DESIGN.md and TESTING.md.
