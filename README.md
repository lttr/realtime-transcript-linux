# Voice Transcription with Global Keyboard Shortcut

My own voice (@lttr):

> This is vibe coded, personal software. It was created only for me, with Claude Code and Claude Pro subscription.
> I used my keyboard for the first couple of the prompts, then used text generated from my voice using this software.

---

A real-time voice transcription system for Linux that transcribes speech and automatically types it into the currently active window. Both engines use WebSocket streaming: ElevenLabs Scribe v2 Realtime (default) and AssemblyAI.

## Features

- **Real-time streaming transcription** - results stream in as you speak
- **Automatic language detection** - Seamlessly handles mixed Czech/English conversations
- **Dual cloud engines** - ElevenLabs Scribe v2 Realtime (default) and AssemblyAI, both WebSocket streaming
- **Progressive text injection** - types text as you speak, not just at the end
- **Global keyboard shortcut** integration with GNOME
- **Instance locking** - prevents overlapping sessions

## Installation

### 1. System Dependencies

**X11 (GNOME):**
```bash
sudo apt install python3 python3-pip python3-dev portaudio19-dev xdotool xsel libnotify-bin
```

**Wayland (Cosmic DE):**
```bash
sudo apt install python3 python3-pip python3-dev portaudio19-dev wl-clipboard wtype libnotify-bin gir1.2-gtklayershell-0.1
```

### 2. Project Setup

```bash
cd ~/code/realtime-transcript-linux
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

### 3. API Keys

```bash
cp .env.example .env
nano .env
```

Add at least one API key (no quotes, no extra spaces):
```bash
ASSEMBLYAI_API_KEY=your_key_here
ELEVENLABS_API_KEY=your_key_here
```

### 4. GNOME Keyboard Shortcut

**Settings** > **Keyboard** > **Custom Shortcuts** > **+**

- **Name**: `Voice Transcription`
- **Command**: `/home/lukas/code/realtime-transcript-linux/voice_transcription.py`
- **Shortcut**: `Ctrl+Shift+Alt+K`

Optional stop shortcut:
- **Command**: `/home/lukas/code/realtime-transcript-linux/voice_transcription.py stop`
- **Shortcut**: `Ctrl+Shift+Alt+S`

## Usage

1. Press `Ctrl+Shift+Alt+K`
2. Speak - text appears progressively during natural pauses
3. Stop: wait for silence or press `Ctrl+Shift+Alt+S`

**Voice command:** end a phrase with "just enter" (then pause) to press Enter after it. The text before it is typed with an `(enter)` marker, e.g. "Commit and just enter" types `Commit and (enter)` and presses Enter. Any closing punctuation the model adds works (`.`, `?`, `!`, `,`). In the middle of a sentence it is ordinary text.

```bash
./voice_transcription.py                     # Default (ElevenLabs)
./voice_transcription.py --engine elevenlabs  # Use ElevenLabs
./voice_transcription.py status              # Engine availability
./voice_transcription.py ping                # Test connectivity
./voice_transcription.py lang [auto|en|cs]   # Language mode
./voice_transcription.py history [N]         # Last N dictated sessions (~/.local/share/voice-transcription/history.jsonl)
```

## Troubleshooting

```bash
# Check logs
tail -f /tmp/voice_transcription.log

# Test connectivity
./voice_transcription.py ping

# Stale lock file (if "already in progress" after crash)
rm /tmp/voice_transcription.pid
```

- **Text not injecting**: X11: check `xdotool`/`xsel` installed. Wayland: check `wl-copy` is installed and `/dev/uinput` is writable by your user (`getfacl /dev/uinput`); without it the paste falls back to `wtype`, which on Cosmic can type a bare `v`. Ensure target window is focused.
- **Every session ends with "no speech detected" (ElevenLabs)**: look for `ElevenLabs WebSocket error` in the log. On 2026-12-08 ElevenLabs' server-side pause detection (`commit_strategy=vad`) broke: the server returned no text and after ~14s closed with `queue_overflow` ("audio data is being sent too frequently", which is misleading, the send rate doesn't matter). Credits and the status page were fine. Since then the app ends phrases itself after 1.3s of mic silence (`SERVER_VAD = False` in `elevenlabs_transcriber.py`).
- **Switching back to server pause detection**: once ElevenLabs fixes it, set `SERVER_VAD = True` in `elevenlabs_transcriber.py` and dictate a few sentences. If text appears and the log has no `queue_overflow`, keep it: the server recognises speech, while the local fallback only measures loudness (a cough or keyboard noise during a pause can delay the end of a phrase). If it still fails, set it back to `False`.
- **Poor quality**: Check microphone, reduce background noise, try the other engine.

## Security

- Audio sent to cloud APIs (AssemblyAI/ElevenLabs) for transcription
- API keys stored in `.env` (gitignored)
- Runs with user privileges
