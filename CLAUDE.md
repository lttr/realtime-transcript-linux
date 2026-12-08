# CLAUDE.md

## Project Overview

Real-time voice transcription for Linux (GNOME + Cosmic DE). Captures speech via global shortcut, injects text into active window. Supports both X11 and Wayland. Dual-engine: ElevenLabs Scribe v2 Realtime (default, the only one bound to the global shortcut) and AssemblyAI. Both use WebSocket streaming with ~150ms latency.

## Key Rules

- When adding transcription features (callbacks, params), update BOTH `assemblyai_transcriber.py` AND `elevenlabs_transcriber.py` for feature parity
- Audio capture uses system `pw-record`/`parecord`/`arecord` subprocess, NOT PyAudio
- Both transcribers manage their own mic subprocess directly
- ElevenLabs uses `previous_text` on first audio chunk for vocabulary priming (equivalent of AssemblyAI's `keyterms_prompt`)
- Wayland: text is typed live through a Wayland input method (`ime_typer.py`, zwp_input_method_v2, stdlib wire protocol): partials stream in as plain committed text once a word is stable across two partials, and the committed turn corrects them (uinput Backspace back to the first differing char, then type the rest). Never preedit: apps style it (GTK underline, kitty inverted colours), which was rejected as distracting. Needs the focused app to speak text-input-v3; XWayland apps (kitty with `linux_display_server x11`) never activate it and fall back to the paste below. GNOME has no input-method-v2, so it always pastes.
- Wayland paste fallback: `wl-copy` + Ctrl+Shift+V sent from a uinput keyboard (`uinput_keyboard.py`), X11: via `xsel` + `xdotool`. Do NOT go back to `wtype` for the paste keystroke: on Cosmic its virtual-keyboard keymap upload drops Ctrl/Shift (the window gets a bare `v`) and flips a cz layout to us. `wtype` is only a fallback when `/dev/uinput` isn't writable. After `wl-copy`, wait until `wl-paste` returns the new text before pasting, otherwise the previous clipboard contents occasionally get pasted. That only proves the compositor has it: also keep `TextInjector.PASTE_SETTLE_S` (0.2s) between `wl-copy` and the keystroke. kitty that owns the clipboard itself (a copy in kitty, Claude Code's OSC 52) pastes its own stale copy if the paste lands <=50ms after the copy (measured; >=100ms was always correct). Symptom: the FIRST phrase after copying something in the terminal pastes the old clipboard
- Both transcribers start the mic subprocess BEFORE the network handshake (token/WS/connect) and buffer chunks in a `queue.Queue` fed by a capture thread. Starting it after the handshake lost the first 1-3s of speech, since the overlay is already on screen by then. Never move the recorder start back below the handshake.
- Audio level scaling lives ONLY in `audio_levels.py` - do not reintroduce local magic numbers in the indicators or transcribers

## Module Map

| File | Role |
|------|------|
| `voice_transcription.py` | Orchestrator, CLI, instance locking, engine selection |
| `assemblyai_transcriber.py` | WebSocket streaming via SDK, own audio capture, event-driven |
| `elevenlabs_transcriber.py` | WebSocket streaming (Scribe v2 Realtime), own audio capture, local silence commits (server VAD behind `SERVER_VAD`) + local audio activity tracking |
| `audio_utils.py` | `is_wayland()`, `find_recorder()`, TextInjector, NotificationHelper |
| `ime_typer.py` | Wayland input-method client + live partial streaming (`LiveTyper`, `StableStreamer`) |
| `uinput_keyboard.py` | Stdlib `/dev/uinput` virtual keyboard for the Wayland paste/Enter keystrokes |
| `transcript_history.py` | Durable per-session JSONL transcript history + reader for the `history` command |
| `audio_levels.py` | Shared RMS->bar-level scaling + silence floor (stdlib only: imported by both venv and system python) |
| `visual_indicator.py` | Wrapper - spawns GTK subprocess (Wayland or X11), IPC via temp file |
| `visual_indicator_gtk.py` | GTK3 floating overlay, audio level bars (X11) |
| `visual_indicator_wayland.py` | GTK3 + gtk-layer-shell overlay (Wayland/Cosmic DE) |

## Runtime Files

- Log: `/tmp/voice_transcription.log`
- Transcript history: `~/.local/share/voice-transcription/history.jsonl` (one line per session that produced text, with per-phrase `injected` flag; written in the orchestrator's `finally`, so crashed/interrupted sessions are kept too)
- Lock: `/tmp/voice_transcription.pid`
- Stop signal: `/tmp/voice_transcription_stop.flag`
- Visual IPC: `/tmp/voice_indicator_level`

## Dev Commands

```bash
./voice_transcription.py                    # Run (ElevenLabs default)
./voice_transcription.py --engine assemblyai # AssemblyAI engine
./voice_transcription.py --xdotool          # xdotool instead of clipboard
./voice_transcription.py status             # Engine availability
./voice_transcription.py ping               # Test API connectivity
./voice_transcription.py stop               # Stop active recording
./voice_transcription.py lang [auto|en|cs]  # Language mode
./voice_transcription.py history [N]        # Last N dictated sessions
tail -f /tmp/voice_transcription.log        # View logs
./test_audio.py                             # Test microphone
./test_audio.py calibrate                   # Measure silence vs speech, check audio_levels constants
./test_setup.py                             # Verify dependencies
```

## VAD Tuning (elevenlabs_transcriber.py)

- Silence threshold: `audio_levels.SILENCE_RMS` (120 int16 RMS, local mic activity detection). Shared with the visual indicator so session silence and overlay fade agree by construction rather than by two hand-matched numbers
- Silence timeout: 5.0s of mic silence (audio-only; chosen to coincide with the indicator's ~5s full fade-out so the session ends exactly when the overlay disappears, freeing up for the next session)
- Turn commits are LOCAL for now (`SERVER_VAD = False`): server VAD (`commit_strategy=vad`) broke on 2026-12-08. With real mic audio the server never sends a partial and after ~228 chunks closes with `queue_overflow` ("audio data is being sent too frequently"). That message is misleading: it hits at the same chunk count at any send rate, and the same audio works in the default manual mode. The send thread commits after `COMMIT_SILENCE_S` (1.3s) of audio below `SILENCE_RMS` following speech, measured in audio time from the queued chunks (the handshake backlog drains in a burst, so wall clock would misplace the commit). Loudness is a cruder segmenter than server VAD: retry `SERVER_VAD = True` once ElevenLabs fixes it.
- Commit silence: 1.3s (`COMMIT_SILENCE_S`, also the server VAD threshold when enabled; API default is 1.5s). A trade-off both ways: lower values fragment slow speech into "trailing-off" turns the model punctuates with ellipses, and at 1.0s a thinking pause mid-sentence split it into two turns ("the 5th. Of March"). Raised to 1.3s once live typing made commit latency cheap: most words already appear while speaking, so the wait only delays the last word or two
- `no_verbatim=true`: requested in the WS URL to remove filler words + disfluencies server-side, but the `scribe_v2_realtime` model currently IGNORES it (committed text still contains "uh"/"..."). The real fix is client-side: `_clean_filler_words` in `audio_utils.py` strips filler words, ellipses (anywhere - the model punctuates pauses with `...`), and orphan leading/trailing dashes (cut-off words). Also covers the AssemblyAI engine.
- Force commit interval: 10.0s (fallback for continuous speech with no pause, or a stalled server VAD)
- Final commit on manual stop: the server only commits after the VAD silence, so a short phrase followed by an immediate stop used to be dropped with the socket. On stop (with speech since the last commit) the monitor stops the mic, the send thread drains the backlog and sends `commit: true`, and the socket closes only once that commit's transcript was injected (4s timeout; an empty commit answers in ~250ms). AssemblyAI gets the same via the SDK's `disconnect(terminate=True)`, which waits for the final Turn.
- Max duration: 300s

## Audio level scaling (`audio_levels.py`)

Measured on this setup (pw-record, 16kHz mono int16): silent room 16-40 RMS
(stray keyboard/mouse transients up to ~270), conversational speech ~1000-4000,
emphatic ~6000-14000.

TWO floors, deliberately separate - do NOT collapse them into one:

- `SILENCE_RMS` (120) via `is_active()` - is anyone talking? Drives the overlay fade AND the transcriber silence timeout, so the two agree by construction. Sits just above the room noise floor.
- `DISPLAY_FLOOR_RMS` (300) via `rms_to_level()` - bottom of the bar display. Mapping bars down to 30 would squeeze all real speech into the top third of the range and leave them visibly flat. Quiet speech can therefore be "active" while drawing a near-zero bar; that is intended.

- `rms_to_level()` is logarithmic (dB above `DISPLAY_FLOOR_RMS`, normalised to `LOUD_RMS`). The previous linear `volume / 250` conflated both floors and clipped EVERY real speech chunk to 1.0, so the bars filled up and froze at full height.
- The indicators must push every fresh reading into the bar array. An older `abs(new - last) > 0.01` guard froze the display on any steady level.
- Retune with `./test_audio.py calibrate`, never by eye. It records silence and speech as SEPARATE phases and checks the constants against both. Measuring them together is how this went wrong once: a recording of someone talking bottoms out around 1000 RMS, which looks exactly like a noise floor and is not one - the real floor here is ~25. Deriving `SILENCE_RMS` from that number would put the threshold above quiet speech and cut sessions off mid-sentence.
- The bounds the calibration checks: noise floor (median of silence) < `SILENCE_RMS` < quiet speech (p25 of VOICED chunks only - a plain percentile of the speech phase measures the pauses between words, not quiet speech). Sparse keyboard/mouse transients above the threshold are fine; they only reset the overlay fade.
- Speech level varies ~5x with speaking volume and distance (measured p50 413 soft vs 2141 normal) against a near-constant noise floor, so `DISPLAY_FLOOR_RMS`/`LOUD_RMS` CANNOT be tuned from one calibration sample - it will either flatten the bars on loud speech or clip them on soft. Tune them from real dictation: every ElevenLabs session logs `Session levels (RMS): p50=... p90=... max=... active=...`. `grep 'Session levels' /tmp/voice_transcription.log`. The `active=` share is the giveaway for a bad silence threshold: high across a session with normal pauses means `SILENCE_RMS` is under the room's noise floor and the silence timeout will never fire.
- pw-record emits ~0.6s of full-scale (32767) samples at startup; harmless but it does peg the bars briefly at session start.

## Language guard (Czech/English only)

The user speaks ONLY Czech or English, switching whole sentences (not mid-sentence), mostly English. The realtime API has NO candidate-language whitelist - only a single `language_code` or full auto-detect - and forcing one language would butcher the other, so we run auto-detect with a recovery guard:

- WS params request `include_language_detection=true` + `include_timestamps=true` (the detected `language_code` is only surfaced on the `*_with_timestamps` committed message).
- `ALLOWED_LANGS = {cs, ces, cze, en, eng}` (module-level in `elevenlabs_transcriber.py`). A committed turn whose detected language is outside this set is an auto-detect drift (Czech mis-read as Russian/Ukrainian Cyrillic or Polish).
- Recovery, NOT drop: the capture thread buffers raw PCM per turn (`audio_buffer` + `committed_offset` cursor advanced on every commit). A drifted turn's audio slice is re-transcribed via `_recover_as_czech` - the HTTP `POST /v1/speech-to-text` (`model_id=scribe_v2`, `language_code=cs`) endpoint, which is far less drift-prone - and that text is used instead. Adds ~1 HTTP roundtrip latency only on the rare drifted turn; turn is dropped only if recovery also fails.
- Backstop: `_clean_filler_words` in `audio_utils.py` returns `''` on any Cyrillic (`[Ѐ-ӿԀ-ԯ]`) that slips through (e.g. a `committed_transcript` without language_code), preventing wrong-script injection. Covers both engines. Polish drift is Latin so it can't be caught here - the per-turn `language_code` guard handles it.
