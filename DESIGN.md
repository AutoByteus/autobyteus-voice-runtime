# Design

How this project is built and the design rules a change here follows. Read it
before designing a solution, architecture or refactor, and during
implementation and review. It holds what is specific to this project; general
design practice is not repeated here.

It holds what every future change here follows. One ticket's decisions and
evidence stay in that ticket's documents.

This file describes the 0.4.x line (the Python worker). The v1.0 work on `main`
has a different architecture and keeps its own design notes.

## Architecture Overview

- **Release bundle** (`scripts/build-runtime.sh`, `metadata/runtime-assets.json`):
  one archive per platform and architecture holding the launcher, the worker and
  the backend's `requirements-*.txt`, the detector module, Silero ONNX model and
  `THIRD_PARTY_NOTICES.md`. No Python packages or Whisper weights are bundled.
  Darwin arm64 uses the MLX backend (`mlx-whisper`); darwin x64, linux x64
  and win32 x64 use `faster-whisper`.
- **Launcher** (`runtime/voice-input-worker.sh`, `.cmd`): finds a Python,
  delegates creating or refreshing `.venv` to `prepare_guard.py`, then runs the worker with the same arguments.
- **Worker** (`runtime/voice_input_worker.py`): `prepare` downloads a model into a
  folder; `serve` starts one backend for one model folder and answers
  transcription requests over stdin/stdout. Each backend class in `speech_backends.py` owns its library
  and its loaded model.
- **Manifest** (`scripts/generate-manifest.mjs`): `voice-input-runtime-manifest.json`
  with each bundle's URL, checksum, backend, entrypoint and model source; the
  desktop app installs from it.
- **Release** (`.github/workflows/release-voice-runtime.yml`): a `v*` tag builds the
  four bundles, runs the tests, generates the manifest and publishes the GitHub
  release. A push to a `release/**` branch, or a dispatch with `publish` false,
  runs the same builds and tests without publishing, so the commit to be tagged
  is proven first. Bundles are packaging only (copy and `tar`): darwin and linux
  build on `ubuntu-latest`; win32 builds on `windows-latest`, whose checkout gives
  the `.cmd` launcher its CRLF line endings. Use GitHub's `-latest` runner labels,
  never a pinned image.

## The Worker Protocol

The contract between the worker and its callers (the desktop app's Voice Input
service and the Voice Input extension). Callers depend on it; change it only by
adding, never by renaming or removing.

- `serve --backend <mlx|faster-whisper> --model-path <folder>`.
- Start: the worker loads its model and detector, then warms each directly with
  the same short generated tone. The tone bypasses the speech decision. Only then does it
  write `{"type":"ready","backendKind":"<backend>"}` on stdout. `ready` means
  the worker can transcribe now; the first request after it pays no load cost.
- A start that fails writes no `ready`, writes one line to stderr
  (`Voice Input worker could not start the <backend> backend: <reason>`) and
  exits with code 1. Callers show that line.
- Requests, one JSON object per stdin line:
  `{"type":"transcribe-file","requestId","audioPath","languageMode"}`; replies,
  one per line: `{"requestId","ok","text","detectedLanguage","noSpeech","error"}`.
  The file must be a 16 kHz mono PCM16 WAV. Audio under 0.15 s, or audio in which
  Silero VAD finds no speech, is answered empty without the model. Otherwise the model
  hears each speech chunk separately, without conditioning on previous text. At most
  26 s of audio plus 1 s of silence on each side stays inside Whisper's 30 s window.
  Looping segments (`compression_ratio` > 2.4) are dropped. The rest are joined in order
  with the model's own spacing. Within a chunk, if a new decoding window repeats the end
  of the text so far, the repeated opening is trimmed (at least six letters or digits;
  for spaced text the match must start at a word boundary). This can remove a genuine
  repeat at that boundary. No text is deduplicated across separate speech chunks.
  Use the requested language or, in auto mode, the language
  of the first chunk with a kept segment. Empty text means
  `noSpeech: true`. A request that fails is answered `ok: false` with the error; the worker keeps serving.

## HTTP and preparation

- The CLI also offers `serve-http` (see README). `transcription_server.py` owns the HTTP
  listener, Bearer check, multipart decoding, limits and metadata-only remote logs.
  Successful request outcomes are `transcribed` (text), `no-speech` (empty text) and
  `models` (status check). The server announces
  one JSON line with type listening and port after PCM warm-up. It exits on SIGTERM or stdin EOF.
- `transcription_service.py` serializes calls in arrival order, controls admission and idle unload.
  `Backend` owns the no-speech rule above, shared by both libraries and both entry points.
  `SpeechActivity` runs the bundled Silero VAD v6 model on the CPU, splits long speech
  at pauses where possible and groups adjacent segments within the chunk limit. Its
  ONNX session and the transcription model load and unload together. The settings
  are tuned for Whisper small and Silero v6. On any model or detector change, repeat
  the speech and noise sweeps (autobyteus-876 AC-001 and AC-002) on both backends,
  comparing the entire normalized text in order, not just sentence counts.
  Both entries pass a 16 kHz float32 array to the library.
- Launchers dispatch prepare with --lock-file to `prepare_guard.py` on the system Python before
  bootstrap. Its OS lock covers both environment bootstrap and model download. EOF cancels its
  child, including during bootstrap. The other commands use the same bootstrap before the worker.
  Only `prepare_guard.bootstrap` reads or writes the stamp. Under `.venv.lock`, it creates
  the venv if missing, then installs into it when `.venv/.bootstrap-complete` does not hold
  the SHA-256 of the current backend requirements file. Only a successful install writes
  the hash. An empty stamp therefore refreshes the venv on the first Update.

## Conventions

- Stdout carries protocol messages only; diagnostics go to stderr.
- Speech libraries are imported inside the backend that uses them, so the
  worker module imports without them (the tests and the `prepare` command need
  no speech library).
- Tests (`tests/`) use Python's `unittest` and Node's test runner, with stand-in
  modules for the speech libraries: the release workflow runs them on Linux
  without those libraries. Behavior that depends on a real library is proven
  with the real runtime outside CI.
- Library versions are pinned in `runtime/requirements-*.txt`; code may rely on
  the pinned version's public behavior.

## Design Cases

Each case records a design mistake found in this project and what it taught.
Read the cases before designing or reviewing a change of the same shape. New
cases are appended with the next `DC-` number.

### DC-001: One Python checked for the worker's stderr (autobyteus-655)

- **Problem:** a start failure had to write exactly one stderr line, because callers
  show all of stderr as the error. The design silenced one known library warning and
  was checked on Python 3.9 only. On Python 3.11, the launcher's first choice, the
  worker's own `import audioop` added a two-line `DeprecationWarning`.
- **How it was found:** API/E2E ran the worker through the bundle's launcher on the
  Python it bootstraps; the unit tests call `main()` in-process and cannot see
  import-time warnings.
- **Wrong assumption:** the interpreter used for the check stood for every
  interpreter the launcher can pick (`python3.11`, `3.10`, `3.9`, then any `python3`).
- **Fix:** remove the cause in our own code (the deprecated module), keep a filter
  only for third-party noise, and test start failures as a subprocess run the way the
  launcher runs the worker.
- **Lesson:** check stdout/stderr behavior as a separate process on the Pythons the
  launcher can pick; fix our own warnings at their source instead of filtering them.

### DC-002: A pinned runner image retired, and the tag was the workflow's first run (autobyteus-655)

- **Problem:** the release workflow pinned `runs-on: macos-14` for the darwin bundles.
  GitHub retired that image, so the `v0.3.1` tag run cancelled both darwin builds and
  published nothing, after the tag was already pushed.
- **How it was found:** only at the tag: the workflow ran on `v*` tags, and a manual
  dispatch would have published.
- **Wrong assumption:** a workflow that worked at the last release still works, and the
  darwin bundles need a Mac. They are packaging only and identical to the linux bundle.
- **Fix:** `-latest` runner labels, a Mac-free build for darwin, and build-only runs on
  every push to a `release/**` branch and on a dispatch with `publish` false.
- **Lesson:** a step that cannot be undone (a pushed tag) must not be the first run of
  what it triggers; prove the same jobs on the same commit first, and avoid
  dependencies (a pinned image, an OS) the work does not need.
