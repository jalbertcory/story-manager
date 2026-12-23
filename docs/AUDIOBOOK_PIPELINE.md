# Audiobooks

## Audio-only imports and adding EPUBs

Audio-only books can be imported from **Import → Audiobook**; books without a library match automatically become audio-only books.
Select audio files, a ZIP, or a Libation folder. The title and author are suggested from
filenames and CUE metadata; you can edit them or leave them to automatic detection.
After upload, embedded tags fill missing author/series information and attached cover
art is extracted. The Audible identifier is retained and a normal metadata lookup is
queued; uncertain matches follow the existing review workflow.
In **Libation backup**, unmatched entries are automatically selected for audio-only import.
Audiobooks upload directly from the selection page without a separate review step.
Embedded chapter markers and CUE files split the source into chapter tracks; files without
markers remain individual tracks. The original audio is retained for later rebuilds.
Audio-only books appear in the reader catalog once import finishes. Story Reader for
Android opens a track list with playback, chapter selection, offline downloads, and
resume positions. Text alignment and AI narration require an EPUB.

To find audiobooks still missing text, choose **Library → Source → Audio only (missing EPUB)**.
You can group this list by series or universe, or choose **Group by → None** for a flat list.
Upload purchased EPUBs normally, individually or in a bulk ZIP/folder. A unique identifier
or matching title and author attaches the EPUB to the existing audiobook entry, preserving
its ID, audio, notes, cover, and metadata. Chapter matching runs automatically, and the book
leaves the missing-EPUB list. The import preview shows which audiobook will receive the EPUB;
ambiguous matches are flagged for correction. Re-uploading the same Libation backup skips
editions already imported, including books that have since gained an EPUB.

## Import human narration

The **Audiobooks** tab on every book accepts existing human-narrated audio as
an alternative to generated speech. Upload one or more audio files, a
chaptered M4B, or a ZIP export from Libation. If a Libation archive includes
both M4B and MP3 copies, Story Manager prefers the M4B. It checks the Audible
ASIN first. If several titles match, the series and volume in the audio filename
can identify the right book. Check the book before importing if the series differ.

Imports run on a durable background queue and are stored under
`library/audiobooks/{book_id}/imports/{edition_id}`. Story Manager keeps the
original recording. For a file with multiple chapters, it also creates a
seekable audio file for each chapter. A CUE sheet takes precedence over the
markers in a single audio file.

1. Select the matching library book and upload the files in **Sources**.
2. Story Manager reads CUE or embedded chapter boundaries and matches chapter
   titles/numbers to the EPUB.
3. Open **Track matching and more options** to correct individual matches.
   Credits may remain unmatched.
4. Select the ready human-narrated edition under **Listen & Read**. Playback
   starts at the exact source boundary, text is highlighted, and any sentence
   can be clicked to seek.

Story Manager estimates sentence times from text length. If you configure
WhisperX under **Speech-to-Text Endpoints**, it queues timestamp alignment
after the chapter checks pass. For an existing edition, open **Sources →
Track matching and more options**. Choose **Improve timestamps with Whisper**
for estimated timing or **Re-align with Whisper** to update existing Whisper
timing. Story Manager caches each track's transcript and updates the sentence
times for the web reader and SMIL.
Whisper can also check for a prologue in **Opening Credits** lasting at
least two minutes, or match a prologue track to an untitled opening section.
A **Prologue** or **Epigraph** of at least 30 seconds can also match the
page just before chapter one when the page has a generated heading or
repeats a title from the front matter.
When subtitles differ, Whisper can check a numbered track against a
unique printed number between two confirmed matches. Story Manager adds
these matches only if at least 50 words agree and the match covers at least
80% of both the transcript and the printed text. A track you unpaired
manually stays unpaired.

WhisperX sometimes skips a passage and puts the next sentence too early.
Story Manager checks for a group of unusually short estimates followed
by a gap of at least 10 seconds in the transcript. It can transcribe that
passage again. It tries to fit short passages into 30 seconds of audio
with at least 1.5 seconds of context on each side. If the surrounding
words are missing, it can retry once with 15 seconds of context on each
side. Long passages and passages that need more words for verification
use the wider clip directly.
It uses the new timing only if the surrounding words still line up, at least 50 words
match and the speech and text agree in both directions. For a shorter
passage, the 50 words must match exactly across the passage and the
complete sentences immediately before and after it. One more complete
sentence on either side can supply the remaining words. A count like
`0/1` can match “zero of one” and counts as two words. Story Manager
keeps the chapter transcript, caches the short clip's transcript separately and
leaves the chapter score unchanged. A pause alone does not trigger a retry.

Some part tracks include a short quotation. A track labeled **Part I**
can match a page that lists both **Part I** and its subtitle as separate
headings above the quotation. Story Manager checks for a unique part number,
the expected neighboring chapters and enough time to read the passage.
It leaves a three-second announcement unpaired in this case.

When a recording ends with a publisher announcement, Story Manager can
stop highlighting at the last printed word. It checks the spoken ending,
the pause and the announcement first. The entire recording still plays.
If the last matched track includes a **Postscript**, **Bloopers** or
**Extras** section, Story Manager checks the remaining narration against
the text through its final sentence. It can skip a **Sequel Page** link
before **Bloopers** or **Extras**. It leaves unspoken sections and sections
with their own tracks alone.

Some recordings include long passages that appear only as images in the
EPUB. A narrator may describe an illustration before a chapter, read a
chart between sentences or read a newspaper after the chapter. Story
Manager can leave these passages unhighlighted. It looks for at least
30 unmatched words and checks eight matching words at each printed edge.
At the start or end of a track, the passage must span at least 25 seconds
with a one-second pause. Between sentences it must span at least 30 seconds
with a 1.5-second pause on both sides.

A long audio-only bonus scene can bring the track score below 80%. In
that case only the last highlight of the last matched track can end early.
The printed text and the speech up to the final printed word must each
score at least 90%, with at least 50 matching words and a three-second
pause. The full recording still counts toward the track score and must
meet the usual minimum for transcript coverage.

### Recover an import or rebuild

Open **Background activity** and select **Audiobooks**. Choose the filter that matches
the problem.

- Under **In progress**, a queued job may say **Waiting for a transcription
  endpoint**. If no host accepts a connection, the job keeps its retry count.
  A dropped connection after upload counts as one attempt for that job.
  In both cases Story Manager releases the job, keeps completed transcripts
  and checks service health after each cooldown. While the GPU is offline or
  loading its model, you can cancel queued jobs and run backups. Uploads
  resume automatically when a host is ready. Connection metrics count
  uploads and manual endpoint tests. Automatic recovery checks leave
  those counts and response times unchanged.
- Under **Audio processing stopped**, read the job error. For an earlier
  connection timeout, test the transcription endpoint before selecting
  **Retry processing**. If a clip keeps failing on a healthy service, check
  the recording and model settings. A damaged recording needs a clean copy.
- Under **Needs match review**, select **Review matches** to check one edition.
  Compare the spoken chapter openings with the EPUB. If the audio belongs
  to another volume, check the title and series before changing any matches.
  You can still play the recording while synchronized text is unavailable.

After a matching update, filter by **Needs match review** and use search to
narrow the list. With multiple eligible editions visible, select **Rematch to
book text for all**. Check the titles and edition numbers. Uncheck any
editions you want to keep as they are, such as a dramatization or an older
recording with incorrect markers. Confirm with **Queue selected** or
**Queue all**.
Story Manager skips editions that no longer need review. It rereads each EPUB,
updates automatic matches, and keeps manual matches and exclusions.

If a playable edition highlights a contents page or an ad after the last chapter,
open **Sources → Track matching and more options** for that edition and select
**Rematch to book text**. Story Manager rereads the headings even when the
EPUB has not changed. It can separate linked contents pages, requests for
reviews and invitations to read a sequel sample from the chapter timing.

Rematching can recover chapter headings from paragraphs and separate two
narrated chapters that share one EPUB file. If a short section announcement
has all the text for a longer scene, Story Manager checks the printed
subtitle and the scene length before moving the match. A track index alone
cannot establish a chapter number. A missing heading, conflicting
chapter order, or poor agreement between the recording and text can still
require review. Rematching cannot move a recording to a different book or
correct misplaced timestamps in the original chapter markers.

### Bundled WhisperX service

Story Manager publishes
`ghcr.io/jalbertcory/story-manager-transcription:latest`. Its Docker image
includes FFmpeg, CUDA 12.8, cuDNN, CPU fallback, and a persistent `/models`
volume. See [`services/transcription/README.md`](../services/transcription/README.md)
for deployment and configuration.

# EPUB-to-Audiobook Pipeline

## Overview

This pipeline converts any stored EPUB into an EPUB 3 Media Overlay audiobook. The system is a **sentence-level state machine**: each sentence in the book is independently tracked through diarization → TTS → assembly, enabling surgical regeneration of specific audio snippets without full rebuilds. The authoritative pipeline, publication, preview, chapter, sentence, import, and alignment vocabularies live in `backend/app/lifecycle.py`; recovery behavior is documented in [Application lifecycles](LIFECYCLES.md).

The five pipeline phases are:
1. **Ingestion** — parse EPUB, inject sentence `<span>` IDs, seed the database
2. **Roster Generation** — LLM extracts named characters and assigns provider-neutral voice profiles
3. **Diarization** — LLM assigns a speaker and non-verbal tags to every sentence
4. **Audio Generation** — the configured TTS provider produces an MP3 snippet per sentence
5. **Assembly** — MP3 snippets are level-matched, re-paced, and joined per chapter; SMIL timing files and the final EPUB 3 Media Overlay package are generated

---

## Architecture Flow

```
User: "Start Pipeline"
        │
        ▼
POST /api/books/{id}/audiobook/start
        │  sets books.audiobook_pipeline_status = "ingesting"
        ▼
AudiobookQueue.enqueue(book_id)
        │
        ▼
┌──────────────────────────────────────────────────────────┐
│  AudiobookQueue worker (_run loop)                        │
│                                                          │
│  Phase 1 – Ingestion (status="ingesting")                │
│    audiobook_ingestion.ingest_epub(book_id)              │
│    • parse EPUB via ebooklib                             │
│    • tokenize with spaCy en_core_web_sm                  │
│    • inject <span id="ch{N}_s{M}"> around each sentence  │
│    • write modified EPUB to library/audiobooks/{id}/      │
│    • INSERT audiobook_chapters + audiobook_sentences     │
│    • set status = "roster_gen"                           │
│                                                          │
│  Phase 2 – Roster Gen (status="roster_gen")              │
│    audiobook_llm.generate_character_roster(book_id)      │
│    • sample story chapters across the book → LLM         │
│    • parse characters + voice params                     │
│    • INSERT audiobook_characters (incl. Narrator)        │
│    • set status = "diarizing"                            │
│                                                          │
│  Phase 3 – Diarization (status="diarizing")              │
│    audiobook_llm.diarize_sentences(book_id)              │
│    • batch 40 sentences + 8-sentence context window      │
│    • LLM assigns speaker, confidence, rationale + tags   │
│    • UPDATE sentence status → "ready_for_audio"          │
│    • set status = "audio_gen" when all done              │
│                                                          │
│  Phase 4 – TTS (status="audio_gen")                      │
│    audiobook_tts.generate_audio_for_book(book_id)        │
│    • for each "ready_for_audio" sentence:                │
│      call configured provider {voice profile/id, text}   │
│      save mp3 to library/audiobooks/{id}/snippets/       │
│      UPDATE sentence: audio_file_path, duration_ms,     │
│                        status="audio_generated"          │
│    • when chapter complete → chapter.needs_reassembly=T  │
│    • set status = "assembling" when all done             │
│                                                          │
│  Phase 5 – Assembly (status="assembling")                │
│    audiobook_assembly.assemble_book(book_id)             │
│    • for each chapter where needs_reassembly=True:       │
│      master snippets → ch{N}.mp3 (ffmpeg)               │
│      generate .smil from html_element_id + timestamps   │
│      chapter.needs_reassembly = False                    │
│    • patch content.opf media-overlay attributes          │
│    • repackage modified EPUB                             │
│    • set status = "complete"                             │
└──────────────────────────────────────────────────────────┘
```

---

## Surgical Rebuild Logic

Changes propagate via cascades without requiring full rebuilds.

**Character voice profile updated:**
```
PUT /api/audiobook/characters/{id}
  → promote the profile into the series roster and update matching sibling-book characters
  → UPDATE sentences SET status="ready_for_audio", audio_file_path=NULL
      WHERE character_id = {id}
  → UPDATE chapters SET needs_reassembly=TRUE
      WHERE id IN (SELECT chapter_id FROM audiobook_sentences WHERE character_id = {id})
  → wait for an explicit chapter preview or full pipeline run
```

**Sentence speaker or tags changed:**
```
PUT /api/audiobook/sentences/{id}
  → UPDATE sentence: character_id, tagged_text, status="ready_for_audio", audio_file_path=NULL
  → UPDATE chapter SET needs_reassembly=TRUE WHERE id = sentence.chapter_id
  → wait for an explicit sentence/chapter preview or full pipeline run
```

In the Script Editor, **Generate audio** queues only that ready sentence. Its durable status moves through
`audio_queued` → `audio_generating` → `audio_generated` (or `error`), and the row polls while work is active so the
button is replaced with visible progress and then an audio player. Manual sentence jobs share the same serial worker
as chapter previews and the full pipeline, and are recovered after an app restart.

---

## Database Schema

### New tables (migration 0018)

**`audiobook_settings`** — global LLM and TTS configuration
| Column | Type | Notes |
|---|---|---|
| id | Integer PK | |
| llm_provider | String | `"stub"`, `"ollama"`, `"openai"`, `"anthropic"`, `"custom"` |
| llm_api_key | String | Stored plaintext; masked on GET |
| llm_base_url | String | Override for custom/local LLMs |
| llm_model | String | e.g. `"gpt-4o"`, `"claude-opus-4-7"` |
| tts_provider | String | `"stub"`, `"omnivoice"`, `"qwen3"`, `"openai-compatible"`, `"openai"`, or `"elevenlabs"` |
| tts_api_key | String | Optional provider credential; masked on GET |
| tts_base_url | String | Provider base URL; required for local servers |
| tts_model | String | Provider model name, when applicable |
| tts_default_voice | String | Default fixed voice ID, when applicable |
| tts_max_block_chars | Integer | Maximum text length for an adjacent same-speaker generation block |
| tts_voice_drift_margin | Float | Standard deviations below a local voice's calibrated similarity before a take is retried (default 3; 0 disables drift and cast checks) |
| tts_quality_attempts | Integer | Maximum signal/speaker validation attempts in a local adapter |
| roster_prompt_template | Text | Override default roster extraction prompt |
| diarization_prompt_template | Text | Override default diarization prompt |

**`audiobook_chapters`**
| Column | Type | Notes |
|---|---|---|
| id | Integer PK | |
| book_id | FK → books CASCADE | |
| chapter_number | Integer | Spine order |
| content_file_name | String | Original EPUB spine document path used by SMIL text refs |
| smil_file_path | String | Relative path to generated `.smil` |
| audio_file_path | String | Relative path to concatenated chapter MP3 |
| needs_reassembly | Boolean | Worker polls for `True` |
| preview_status | String | `queued`, `generating`, `ready`, or `error` for a manual preview |
| preview_error | Text | Last preview-generation error |

**`audiobook_characters`**
| Column | Type | Notes |
|---|---|---|
| id | Integer PK | |
| book_id | FK → books CASCADE | |
| series_character_id | FK → audiobook_series_characters SET NULL | Shared series voice/profile link |
| name | String | |
| description | Text | LLM-generated summary |
| voice_prompt | String | Provider-neutral tokens plus a distinctive acoustic description |
| tts_voice_id | String | Optional provider voice ID overriding the global default |
| tts_voice_provider | String | Provider that owns `tts_voice_id`; mismatched IDs are ignored |
| tts_seed | Integer | Stable per-character seed, shared through the series roster |
| is_narrator | Boolean | |

**`audiobook_series_characters`** (migration 0021) — the canonical character and voice profile roster shared by
all audiobook-enabled books in a named series. Book-specific character rows remain stable for sentence assignments,
while edits to a linked voice profile propagate to matching sibling-book characters and invalidate only their derived
audio. Roster generation includes previously identified series characters as context and reuses their profiles when
the same character appears in a later book.

**`audiobook_sentences`** — the state engine
| Column | Type | Notes |
|---|---|---|
| id | Integer PK | |
| chapter_id | FK → audiobook_chapters CASCADE | |
| character_id | FK → audiobook_characters SET NULL | Nullable |
| html_element_id | String | Matches injected span ID e.g. `ch1_s42` |
| sequence_order | Integer | Absolute order within chapter |
| original_text | Text | Pure extracted text |
| tagged_text | Text | Text with non-verbal tags e.g. `[laughter]` |
| audio_file_path | String | Path to snippet MP3 |
| audio_duration_ms | Integer | Used for SMIL timestamp calculation |
| status | String | `pending_diarization` → `ready_for_audio` → `audio_generated` / `error` |
| speaker_confidence | Float | Model confidence from `0` to `1`; manual assignments use `1` |
| speaker_reason | Text | Short attribution rationale for review |

**New columns on `books`**:
- `audiobook_enabled` (Boolean, default `false`) — per-book opt-in gate for this pipeline
- `audiobook_pipeline_status` (String, nullable)
Values: `None` (idle), `ingesting`, `roster_gen`, `diarizing`, `audio_gen`, `assembling`, `complete`, `error`, `paused`
- `audiobook_stop_after_phase` (String, nullable) — persisted checkpoint for a single-stage run
- `audiobook_pause_requested` (Boolean, default `false`) — cooperative pause request acknowledged at a durable boundary
- `audiobook_last_error` (Text, nullable) — actionable worker error shown in the book UI
- `audiobook_summary` (Text, nullable) — roster-stage, spoiler-light story analysis
- `audiobook_progress_current` / `audiobook_progress_total` — current phase work counters
- `audiobook_progress_detail` — human-readable active operation
- `audiobook_pipeline_started_at` / `audiobook_pipeline_updated_at` — run timing
- `audiobook_batch_limit` — durable work-unit budget for **Run One Batch**
- `audiobook_llm_requests` — model calls made during the current run

Migration `0020_audiobook_observability.py` also adds chapter summaries, character aliases/evidence, and sentence
confidence/rationales. Migration `0021_series_roster_and_chapter_previews.py` adds the shared series roster links and
durable manual chapter-preview state. Migration `0022_provider_neutral_tts.py` preserves existing OmniVoice settings
and voice profiles while renaming them and adding provider, model, API key, default voice, and per-character voice ID
fields.

Migration `0025_audiobook_transcription_alignment.py` adds WhisperX provider
settings, alignment errors, cached transcript paths, and per-track alignment
scores. Imported cue rows continue to hold the active timestamps, method, and
confidence.

Migration `0037_audiobook_voice_consistency.py` adds deterministic character seeds, same-speaker block controls,
and per-sentence generation-group, speaker-similarity, and attempt diagnostics. It preserves existing roster and
sentence data; seeds are assigned lazily when a character is next synthesized.

---

## TTS Provider Integration

The audiobook pipeline routes a common request—text, descriptive voice profile, and optional fixed voice ID—to the
selected provider:

| Provider | HTTP contract | Voice selection |
|---|---|---|
| `omnivoice` | `POST {base_url}/generate` | Persistent character voice ID plus descriptive `voice_prompt`; expression tags preserved |
| `qwen3` | `POST {base_url}/generate` | `preset:<speaker>`, persistent designed clone, or `lora:<adapter>` voice ID |
| `openai-compatible` | `POST {base_url}/v1/audio/speech` | Character/default voice ID; compatible core fields only |
| `openai` | `POST /v1/audio/speech` | Character/default voice ID; instructions on supported models |
| `elevenlabs` | `POST /v1/text-to-speech/{voice_id}` | Character/default voice ID |
| `stub` | No network request | Timed silent MP3 |

For providers without Story Manager expression-tag support, known tags are removed so they are not spoken aloud.
The compact speed profile maps to the provider's speed parameter. A character voice ID overrides
`tts_default_voice`. Consecutive single-role sentences assigned to the same character are synthesized as one longer
block (up to `tts_max_block_chars`) and then split back into sentence MP3s. This preserves the existing SMIL cue
granularity while giving the model more context. Mixed dialogue/narration sentences stay isolated so each role keeps
its own voice.

Block boundaries are recovered from the pauses in the generated waveform (`audiobook_block_split.py`). All
boundaries are chosen together: the splitter picks one pause per sentence break so that every slice lasts about as
long as its text should take to say. If a slice would contain no speech, or be spoken at an implausible pace for its
length, the block is discarded and its sentences are generated one at a time instead, so a misplaced cut never
reaches the audiobook.

### Chapter Mastering

Sentence clips arrive at whatever level and with whatever surrounding silence the model produced. Assembly
(`audiobook_mastering.py`) decodes each clip, trims it to its speech, brings the speech to a common level
(−21 dBFS gated mean, peaks held under −1 dBFS), and inserts a pause chosen from how the sentence ends: 380 ms after
a full stop, 480 ms when the speaker changes, 160 ms after a clause, and 900 ms at the end of a chapter. The chapter
is then encoded once, and each SMIL cue covers a sentence's speech plus the pause that follows it. Stored snippets
are left untouched, so mastering can be retuned and reapplied by reassembling; changing `AUDIOBOOK_ASSEMBLY_MARKER`
forces that for existing books.

Provider locking prevents endpoint routing from crossing into another TTS engine. Persistent `omnivoice-...` and
`qwen3-...` voice IDs are backed by files in the worker's voice store, so same-engine fallback endpoints must share or
replicate that store. If a fallback worker does not have the saved voice, generation fails rather than silently using
a different performance.

### OmniVoice HTTP Contract

OmniVoice is a self-hosted TTS worker. The endpoint URL is configured in `audiobook_settings`.

Voice design is intentionally not speaker-deterministic across independent calls. On first use, Story Manager calls
`POST {base_url}/voices/design` once for the character profile, stores the returned provider voice ID on the book and
series roster, and sends it as `voice_id` on every later generation. The worker persists the generated enrollment WAV
in `$OMNIVOICE_VOICE_STORE` and converts it to a cached `VoiceClonePrompt`. In Docker this defaults to
`/models/voices`, so the existing model-cache volume also preserves character voices across worker restarts.

```
POST {tts_base_url}/generate
Content-Type: application/json
Accept: audio/mpeg

{
  "voice": "[gender-female][pitch-high][speed-normal]",
  "voice_id": "omnivoice-0123456789abcdef0123456789abcdef",
  "seed": 123456789,
  "drift_margin": 3.0,
  "cast_voice_ids": ["omnivoice-narrator...", "omnivoice-rival..."],
  "quality_attempts": 3,
  "text": "She laughed. [laughter] \"I can't believe it,\" she said."
}

Response: 200 OK
Content-Type: audio/mpeg
X-Voice-Similarity: 0.812345
X-Generation-Attempts: 1
Body: raw MP3 bytes
```

The `voice_id` is obtained from `POST {tts_base_url}/voices/design`; omit it only when creating an enrollment sample
or intentionally using one-shot voice design.

For every local character, Story Manager stores a deterministic seed and sends it with each request. Validation
retries use the reproducible sequence `seed`, `seed + 1`, and so on. Designed/cloned voices are compared with their
enrollment WAV using WeSpeaker ResNet34 speaker embeddings (`SPEAKER_VERIFIER_MODEL` selects another verifier).

The worker renders three fixed probe sentences with each voice and stores the voice's own similarity median and
MAD-based spread in `<voice>.profile.json` beside the enrollment WAV, keyed by verifier model and revision. OmniVoice
calibrates when a voice is designed; the Qwen workers calibrate on first use, so creating a cast does not swap between
the design and clone models for every character. A take is rejected and retried when it scores more than
`drift_margin` spreads (clamped to a model-specific minimum and maximum) below that median, or when it scores at least
as close to another voice in `cast_voice_ids` as to its own. Story Manager sends up to 256 of the book's other stored
voices for the active provider as the cast, in roster order, and the same cap applies to `avoid_voice_ids` during
design. If every attempt is rejected for drift, the take with the most headroom is kept and a
warning is logged instead of failing the sentence. `min_voice_similarity` is still accepted as a legacy absolute floor
that fails hard.
Similarity scores, attempt counts, and block IDs are returned by the API and shown in the Script Editor.

Qwen3 roster enrollment also compares each new reference with every previously assigned cast reference. A candidate
above the cross-character limit is discarded and regenerated with the character's deterministic attempt seeds. If
free-form design exhausts its attempts, Story Manager tries a gender-compatible official CustomVoice speaker, checks
it against the same cast, and persists the accepted sample as a normal `qwen3-...` clone. Every later line therefore
uses one durable reference and the same 1.7B clone model, rather than switching model families during the book.

### Voice Profile Schema

The LLM roster prompt produces provider-neutral voice profile strings using these parameters:

```
[gender-{male|female|neutral}]
[pitch-{low|medium|high}]
[speed-{slow|normal|fast}]
[accent-{british|american|australian|...}]   # optional
[age-{young|middle|old}]                     # optional
```

The bracket tokens constrain broad traits. Follow them with a unique acoustic description covering timbre,
resonance, diction, and cadence; token-only profiles are expanded deterministically before enrollment.

Examples:

- Narrator: `[gender-male][pitch-low][speed-normal][age-middle] Dry baritone with firm chest resonance, crisp diction, and a measured sardonic cadence.`
- Child character: `[gender-female][pitch-high][speed-fast][age-young] Bright airy soprano with forward resonance, nimble articulation, and playful staccato phrasing.`

Users can manually edit these values in the Character Roster UI.

Provider voice IDs are scoped to the provider selected when they are saved. Switching providers leaves the old ID
available for reference but does not send it to the new provider. Provider changes also clear the stored TTS API key
so credentials are never reused against a different service.

When synthesis settings change, completed books and unfinished books that already have at least 80% of their sentence
audio remain untouched. For unfinished books below 80%, generated sentence clips are reset to `ready_for_audio` so
the next run uses the new provider settings without redoing ingestion or speaker analysis.

### Official Local OmniVoice

Story Manager includes a native adapter for the official
[`k2-fsa/OmniVoice`](https://github.com/k2-fsa/OmniVoice) 0.2.1 release. It uses the upstream model directly, keeps it
resident between requests, translates existing bracket-style voice profiles into official voice-design attributes,
spells out numbers, dates, and currency where the upstream normalizer is installed (Linux x86_64 and the Docker
image), and converts the 24 kHz output to MP3.

```bash
make run-omnivoice
curl http://127.0.0.1:8001/health
```

The isolated service environment lives under `services/omnivoice/.venv`. The first start downloads about 3.3 GB of
public model weights. CUDA, Intel XPU, Apple MPS, and CPU are auto-detected; Apple Silicon uses native MPS with the
upstream audio tokenizer on CPU. Choose **OmniVoice** and configure `http://127.0.0.1:8001` as its base URL in
**Audio Settings**.
The `stub` LLM provider may remain selected for deterministic local roster generation and diarization while the
OmniVoice adapter produces real speech.

The defaults use 16 diffusion steps for interactive local throughput. Set `OMNIVOICE_NUM_STEPS=32` before
`make run-omnivoice` for the upstream quality default. Other adapter options are documented in
`services/omnivoice/README.md`.

### Local Qwen3-TTS

The Qwen3-TTS adapter implements the same local HTTP contract and lazily loads the model variant required by the
selected voice mode. Start it with:

```bash
make run-qwen3-tts
curl http://127.0.0.1:8003/health
```

Choose **Qwen3-TTS** and use `http://127.0.0.1:8003`. Character voice IDs may be built-in CustomVoice speakers such
as `preset:Ryan`, persistent `qwen3-...` voices created from the roster, or PEFT adapters named
`lora:<directory-name>`. Adapter directories and their required `voice.json` enrollment metadata are documented in
`services/qwen3_tts/README.md`. The service stores model weights, designed reference voices, LoRA files, and the
WeSpeaker speaker-verifier ONNX model under the configured model cache.

## Deterministic Local Harness

The pipeline works without API keys or network services. The `stub` LLM creates a single Narrator and assigns every
sentence to it. Independently, the `stub` TTS provider generates timed silent placeholder MP3s through the installed
`ffmpeg` binary. Selecting both exercises ingestion, durable state transitions, surgical rebuilds, chapter assembly,
SMIL generation, and final EPUB packaging end to end.

Choose **Deterministic local harness** in Audio Settings to make this mode explicit. To switch to real generation,
choose an LLM provider and configure any supported TTS provider. The harness is intentionally deterministic; it is
a validation and UI-development path, not synthetic speech.

## Recommended Local LLM (Ollama)

The recommended local analysis model is `qwen3.5:9b`. The model is about 6.6 GB, has enough instruction-following
capacity for schema-constrained roster and speaker assignment, and is substantially more practical for the many
calls required by a full book than the 17 GB 27B quality tier. Install Ollama, start its service, and pull the model:

```bash
# macOS
brew install ollama
brew services start ollama
make pull-ollama-model

curl http://127.0.0.1:11434/api/tags
```

In **Audio Settings**, click **Use Recommended Local Ollama**, then **Save & Test LLM**. The preset uses provider
`ollama`, base URL `http://127.0.0.1:11434`, and model `qwen3.5:9b`. Calls use Ollama's schema-constrained structured
outputs, thinking disabled, temperature 0, and a 32K working context. This makes roster and speaker output directly
machine-validated instead of relying on best-effort JSON prompting.

## Review and Recovery Controls

The book UI offers **Run Next Stage** for debugging or reviewing intermediate artifacts, **Run One Batch** for one
40-sentence diarization batch, one TTS sentence, or one assembly chapter, and **Run to Completion**
for unattended processing. A single-stage run persists its target phase and moves to `paused` only after that phase
has committed. **Pause Safely** is cooperative: diarization pauses between batches, TTS between sentences, and
assembly between chapters. Roster LLM requests and individual external TTS calls finish before the pause is
acknowledged. Starting or stepping again infers the next safe phase from durable chapter/sentence state, so an app
restart does not require restarting the entire book.

Worker exceptions are stored in `audiobook_last_error` and returned by the status endpoint. Retrying clears the
stale message; failed sentence audio is reset to `ready_for_audio` before TTS resumes.

The Characters tab also offers **Regenerate Character Roster**. It preserves the parsed EPUB and sentence IDs while
clearing roster, diarization, summaries, and derived audio state. Roster generation samples real story chapters
across the book and sibling books in the same series. It supplements those excerpts with capitalized-name frequency
hints and any existing series roster, reducing the chance that front matter or a one-scene cameo displaces a recurring
speaker. **Sync Series Roster** can promote an already-generated standalone book roster after its series metadata is
assigned.

## Manual Voice Evaluation

Voice-profile edits deliberately do not start a potentially expensive full-book TTS run. In **Chapter Assembly**, a
fully diarized chapter exposes **Generate Preview** (or **Rebuild Preview** after a voice change). The preview job runs
through the same serial worker as the full pipeline, generates or reuses only that chapter's sentence clips, assembles
its MP3 and SMIL, and leaves the full-book pipeline paused. A partially analyzed chapter shows its analyzed sentence
count and keeps the action disabled, preventing audio from being generated against incomplete speaker assignments.

Ready previews appear in **Listen & Read**, which provides chapter navigation, a seekable audio player, the chapter
summary, and the chapter transcript with speaker names available as sentence tooltips. This supports early voice
evaluation without pretending the final voice roster is complete; after refining a series profile, rebuild the chosen
chapter explicitly to compare it.

The library catalog shows a headphone badge on audiobook-enabled books and a count on series rows. The Audiobook
filter can show only enabled or non-enabled books, and the main sort control can order enabled books first.

---

## File Storage Layout

```
library/
└── audiobooks/
    └── {book_id}/
        ├── working.epub          # span-injected working copy of the EPUB
        ├── snippets/
        │   └── {sentence_id}.mp3 # per-sentence TTS output
        ├── ch1.mp3               # assembled chapter audio
        ├── ch1.smil              # EPUB 3 Media Overlay timing file
        ├── ch2.mp3
        ├── ch2.smil
        └── audiobook.epub        # final repackaged EPUB 3 MO
```

All paths stored in the database as relative to `LIBRARY_PATH.parent`, matching the existing pattern for `immutable_path` and `current_path`.

---

## API Endpoints

| Method | Path | Description |
|---|---|---|
| POST | `/api/books/{id}/audiobook/start` | Start or resume pipeline |
| POST | `/api/books/{id}/audiobook/step` | Run only the next recoverable phase, then pause for review |
| POST | `/api/books/{id}/audiobook/run-batch` | Run one diarization/TTS/assembly work unit, then pause |
| POST | `/api/books/{id}/audiobook/pause` | Request a cooperative pause at the next durable boundary |
| POST | `/api/books/{id}/audiobook/rebuild` | Force full rebuild |
| POST | `/api/books/{id}/audiobook/roster/rebuild` | Preserve ingestion and regenerate roster/speaker analysis |
| POST | `/api/books/{id}/audiobook/roster/share-series` | Link/promote the book roster into its series roster |
| POST | `/api/books/{id}/audiobook/chapters/{cid}/preview-audio` | Queue an explicit single-chapter audio preview |
| POST | `/api/books/{id}/audiobook/sentences/{sid}/generate-audio` | Queue speech generation for one ready sentence |
| GET | `/api/books/{id}/audiobook/status` | Status, model, progress, summary, review flags, and sentence counts |
| GET | `/api/books/{id}/audiobook/characters` | List characters |
| PUT | `/api/audiobook/characters/{char_id}` | Update voice profile (triggers cascade) |
| GET | `/api/books/{id}/audiobook/sentences` | Paginated sentences (`?page=&limit=&chapter_id=&review_only=`) |
| PUT | `/api/audiobook/sentences/{id}` | Update speaker/tags (triggers cascade) |
| GET | `/api/audiobook/sentences/{id}/audio` | Stream sentence snippet MP3 |
| GET | `/api/books/{id}/audiobook/chapters` | Chapter list with assembly status |
| GET | `/api/books/{id}/audiobook/chapters/{cid}/audio` | Stream chapter MP3 |
| GET | `/api/books/{id}/audiobook/download` | Download the completed EPUB 3 Media Overlay audiobook |
| GET | `/api/audiobook/settings` | Get LLM/TTS config (API key masked) |
| PUT | `/api/audiobook/settings` | Upsert LLM/TTS config |
| POST | `/api/audiobook/settings/test-llm` | Validate the saved model with a structured-output request |
| POST | `/api/audiobook/settings/test-tts` | Generate a short sample through the saved TTS provider |

---

## Backend File Map

| File | Purpose |
|---|---|
| `backend/app/models.py` | Audiobook models and per-book pipeline/control state |
| `backend/alembic/versions/0018_audiobook_pipeline.py` | Core audiobook schema migration |
| `backend/alembic/versions/0019_audiobook_pipeline_controls.py` | Review, pause, and error-state migration |
| `backend/alembic/versions/0020_audiobook_observability.py` | Progress, summaries, evidence, confidence, and batch controls |
| `backend/alembic/versions/0021_series_roster_and_chapter_previews.py` | Shared series profiles and chapter-preview state |
| `backend/alembic/versions/0022_provider_neutral_tts.py` | Provider-neutral TTS configuration and voice IDs |
| `backend/app/crud/audiobook.py` | DB queries for all new tables |
| `backend/app/services/audiobook_ingestion.py` | Phase 1: EPUB parse + span injection |
| `backend/app/services/audiobook_llm.py` | Phases 2 & 3: character roster + diarization |
| `backend/app/services/audiobook_tts.py` | Phase 4: provider-neutral TTS orchestration per sentence |
| `backend/app/services/tts_providers.py` | OmniVoice, OpenAI-compatible, OpenAI, ElevenLabs, and stub clients |
| `backend/app/services/audiobook_assembly.py` | Phase 5: chapter mastering + SMIL + EPUB repackage |
| `backend/app/services/audiobook_queue.py` | Audiobook pipeline worker invoked by the durable processing queue |
| `backend/app/routers/audiobook.py` | All API endpoints |
| `backend/app/main.py` | Wire queue lifecycle + router |

## Frontend File Map

| File | Purpose |
|---|---|
| `frontend/src/api/audiobook.js` | HTTP client helpers |
| `frontend/src/lib/navigation.js` | +Audio Settings tab |
| `frontend/src/components/AudiobookSettings.jsx` | Global LLM/TTS config page |
| `frontend/src/components/AudiobookPipeline.jsx` | Pipeline tab container (progress + sub-tabs) |
| `frontend/src/components/audiobook/CharacterRoster.jsx` | Character card grid with voice editing |
| `frontend/src/components/audiobook/ScriptEditor.jsx` | Paginated sentence table with inline editing |
| `frontend/src/components/audiobook/ChapterAssembly.jsx` | Chapter assembly status and manual preview controls |
| `frontend/src/components/audiobook/AudiobookReader.jsx` | Playable preview chapters with read-along text |
| `frontend/src/components/BookList.jsx` | Library audiobook filter and enabled counts |
| `frontend/src/App.jsx` | +Audio Settings tab routing and audiobook-enabled sorting |
| `frontend/src/components/BookSettings.jsx` | +Audiobook Pipeline tab |

---

## Dependencies Added

**`pyproject.toml`** (core):
- `spacy>=3.8,<3.9` — sentence tokenization
- `en-core-web-sm` — the spaCy English model, pinned to the 3.8.0 wheel URL in `[tool.uv.sources]` and recorded in
  `uv.lock`, so every environment installs the same model without a `spacy download` step
- `httpx==0.28.1` — HTTP client for LLM and TTS provider calls (`import httpx`)
- `mutagen>=1.47,<2` — MP3 duration extraction

**`pyproject.toml`** (`dev` extra):
- `httpx2` — required by Starlette's `TestClient` in tests; it installs only the `httpx2` module

**`Dockerfile`**:
- `ffmpeg` — placeholder MP3 generation and chapter concatenation
