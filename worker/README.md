# Python Worker for Subgen

**Status**: Under Development (EPIC_02, STORY_01 in progress)

This is the Python transcription worker component of the hybrid Go/Python Subgen architecture.

## Overview

The Python worker is responsible for:
- gRPC server listening on port 50051
- Whisper model management (faster-whisper)
- Audio transcription using stable-ts
- Subtitle generation (SRT/LRC)
- Memory monitoring and health reporting

## Directory Structure

```
worker/
├── src/
│   ├── main.py                  # gRPC server entry point
│   ├── grpc_server/             # gRPC server implementation
│   │   ├── __init__.py
│   │   └── server.py            # TranscriptionServicer (TO BE IMPLEMENTED)
│   ├── transcription/           # Transcription logic (TO BE IMPLEMENTED)
│   ├── audio/                   # Audio extraction (TO BE IMPLEMENTED)
│   ├── language/                # Language detection (TO BE IMPLEMENTED)
│   ├── subtitles/               # Subtitle generation (TO BE IMPLEMENTED)
│   ├── config/                  # Configuration management
│   │   ├── __init__.py
│   │   └── settings.py          # Pydantic settings ✅
│   └── utils/                   # Utilities
│       ├── __init__.py
│       └── logging.py           # Structured logging ✅
├── pb/                          # Generated protobuf code
│   └── __init__.py              # Placeholder (needs generation)
├── tests/
│   ├── conftest.py              # Pytest fixtures ✅
│   ├── unit/                    # Unit tests (TO BE IMPLEMENTED)
│   └── integration/             # Integration tests (TO BE IMPLEMENTED)
├── requirements.txt             # Production dependencies ✅
├── requirements-dev.txt         # Development dependencies ✅
├── pyproject.toml               # Tool configuration (pytest, mypy, ruff) ✅
├── generate_proto.sh            # Protobuf generation script ✅
└── README.md                    # This file

✅ = Completed
🚧 = In Progress
⏳ = Not Started
```

## Setup (for development)

### Prerequisites
- Python 3.11+
- FFmpeg (for audio extraction)

### Installation

```bash
# Create virtual environment
python3 -m venv venv
source venv/activate  # Linux/Mac
# or: venv\Scripts\activate  # Windows

# Install dependencies
pip install -r requirements.txt
pip install -r requirements-dev.txt

# Generate protobuf code
./generate_proto.sh
```

## Configuration

Configuration is managed via environment variables (pydantic-settings):

| Variable | Default | Description |
|----------|---------|-------------|
| `GRPC_HOST` | 0.0.0.0 | gRPC server bind address |
| `GRPC_PORT` | 50051 | gRPC server port |
| `WHISPER_MODEL` | medium | Whisper model size |
| `WHISPER_THREADS` | 4 | CPU threads for transcription |
| `DEVICE` | cpu | Device for inference (cpu/cuda) |
| `MEMORY_THRESHOLD_MB` | 3000 | Memory threshold for model unload |
| `MODEL_CLEANUP_DELAY` | 30 | Seconds before unloading model |
| `BACKFILL` | `true` | when `false`, scans (startup + monitor) only enqueue files newer than dispatcher startup — the pre-existing library is never processed |

See `src/config/settings.py` for full list.

### Translation pipeline

Two-goal subtitle handling (video files; audio keeps the plain
transcription path because its native output is `.lrc`):

1. **Native first** — when the media has no subtitle in its own (detected)
   language, it is transcribed first. Per-language model overrides let
   demanding languages use a bigger model:

   | Variable | Default | Description |
   |----------|---------|-------------|
   | `WHISPER_MODEL_OVERRIDES` | (empty) | `code:model` pairs, e.g. `zh:large-v3,ja:large-v3` — the resident model is swapped per job; a swap never tears down a model another job is using |
   | `TARGET_LANGUAGES` | (empty) | comma/pipe-separated output languages, e.g. `zh-tw,eng,ko` |

2. **Glossary-driven translation** — for each missing target language the
   native subtitle is translated by a self-hosted OpenAI-compatible LLM,
   preserving segment timing. A glossary first pass extracts names,
   places, organizations, and genre/topic terms from the transcript and
   fixes their translations for every target (`<media>.glossary.yml`,
   persisted and reused across runs).

   | Variable | Default | Description |
   |----------|---------|-------------|
   | `TRANSLATION_PROVIDER` | `none` | `openai` (any OpenAI-compatible endpoint) or `none` to disable translation |
   | `TRANSLATION_BASE_URL` | — | e.g. `http://llm.home:11434/v1` |
   | `TRANSLATION_MODEL` | — | model name at the endpoint |
   | `TRANSLATION_API_KEY` | — | optional bearer token |
   | `TRANSLATION_TIMEOUT` | `300` | per-request timeout (seconds) |
   | `TRANSLATION_TEMPERATURE` | `0` | keep at 0 for deterministic output |
   | `TRANSLATION_BATCH_SECONDS` | `45` | source segments batched per LLM call |
   | `GLOSSARY_DIR` | `/config/glossary` | shared glossary store |
   | `TRANSLATION_USE_OPENCC` | `true` | Traditional-Chinese post-conversion for `zh-tw`-style targets (`zh-cn` stays Simplified) |

   Without a provider, `eng` targets fall back to Whisper's built-in
   translate task (English only); other targets are skipped with a logged
   warning. Runs are idempotent: languages whose subtitle already exists
   are never regenerated, and a failed target is isolated — it fails the
   task (retried up to the attempt cap) without discarding its siblings.

### Burned-in (hardsub) subtitles

ASR reads audio — for hardsubbed media it would only capture the dub.
With `HARDSUB_OCR=true` the pipeline instead OCRs the burned text
(RapidOCR/onnxruntime, CPU) and feeds the recovered SRT into the standard
glossary/translation flow as the native source; the dub is never
transcribed. The text's language is detected from its script (han →
`zh`, kana → `ja`, hangul → `ko`, …), overriding the audio language.

| Variable | Default | Description |
|----------|---------|-------------|
| `HARDSUB_OCR` | `false` | OCR burned-in subtitles when no native subtitle file exists |
| `HARDSUB_DETECT_INTERVAL` | `6.0` | sparse text-presence probe: seconds between detection samples before committing to the full OCR pass (clean videos skip it entirely) |
| `HARDSUB_DETECT_MIN_RATIO` | `0.1` | probe frames with detected text needed to classify the media as hardsubbed |
| `HARDSUB_SAMPLE_FPS` | `2.0` | frame sampling rate for OCR (async job; higher = better cue boundaries) |
| `HARDSUB_BAND_START` | `0.78` | top of the subtitle band (fraction of frame height) |
| `HARDSUB_SIDE_MARGIN` | `0.05` | side margins to skip letterboxing/overlays |
| `HARDSUB_MIN_CONFIDENCE` | `0.6` | drop OCR boxes below this confidence |
| `HARDSUB_MIN_TEXT_LENGTH` | `2` | drop sub-word noise |
| `HARDSUB_WATERMARK_RATIO` | `0.9` | cues covering this much of the runtime are treated as channel marks and dropped |

If OCR recovers nothing (clean video, stylized text the recognizer
can't read) the pipeline falls back to normal audio transcription.

Known limitations: only the bottom band is scanned — signs hard-coded at
the TOP of the frame (some anime) are not recovered; and static overlay
text shown for less than `HARDSUB_WATERMARK_RATIO` of the runtime
(brief bugs, sponsor cards) survives the watermark filters.

## Running the Worker

```bash
# Development (from worker/ directory)
python -m src.main

# Production (with Docker)
docker build -t subgen-worker .
docker run -p 50051:50051 subgen-worker
```

## Testing

```bash
# Run all tests
pytest

# Run with coverage
pytest --cov=src --cov-report=html

# Run only unit tests
pytest tests/unit/

# Run only integration tests
pytest tests/integration/
```

## Development Workflow (STORY_01)

STORY_01 focuses on gRPC server setup. Implementation order:

1. ✅ **Project scaffolding** - Directory structure, requirements.txt, config
2. ✅ **Configuration** - Pydantic settings for type-safe config
3. ✅ **Logging** - Structured JSON logging
4. ✅ **Test fixtures** - Pytest conftest.py with mocks
5. 🚧 **Protobuf generation** - Generate Python gRPC code from .proto
6. ⏳ **gRPC server** - TranscriptionServicer implementation
7. ⏳ **Service stubs** - Transcribe, DetectLanguage, HealthCheck methods
8. ⏳ **Unit tests** - Test all RPC methods with mocks
9. ⏳ **Integration tests** - End-to-end gRPC server tests
10. ⏳ **Docker image** - Containerization
11. ⏳ **Work log** - Document completion

## Memory Leak Prevention

This implementation fixes 3 critical memory leaks from legacy subgen.py:

1. **No task_results dict** - Worker is stateless, orchestrator manages state
2. **ModelManager with hard limits** - Immediate unload on memory threshold
3. **Context managers** - All resources (BytesIO, files) use `with` statements

See `docs/DESIGN/02_MEMORY_MANAGEMENT.md` for details.

## gRPC Protocol

The worker implements 3 RPC methods defined in `api/transcription.proto`:

- **Transcribe**: Transcribe audio file to subtitles (SRT/LRC)
- **DetectLanguage**: Detect audio language from sample
- **HealthCheck**: Report worker health and memory usage

## Integration with Orchestrator

- **Phase 1**: Single pod, orchestrator → worker via localhost:50051
- **Phase 2**: Separate deployments, orchestrator → workers via K8s Service

## Next Steps (for STORY_01 completion)

1. Install dependencies: `pip install -r requirements.txt -r requirements-dev.txt`
2. Generate protobuf code: `./generate_proto.sh`
3. Implement `grpc_server/server.py` with TranscriptionServicer
4. Implement stub methods (return mock responses)
5. Write unit tests for each RPC method
6. Run tests: `pytest -v`
7. Create Dockerfile
8. Create work log in `docs/WORKLOGS/EPIC_02/`

## Related Documentation

- **README-LLM.md** - Development workflow, TDD, critical rules
- **EPIC_02/README.md** - Epic overview, 5 stories
- **00_HYBRID_ARCHITECTURE.md** - System architecture
- **02_MEMORY_MANAGEMENT.md** - Memory leak fixes (CRITICAL)
- **api/transcription.proto** - gRPC protocol definition

## License

Same as parent project.
