#!/home/lukas/code/realtime-transcript-linux/venv/bin/python

import os
import logging
import time
import shutil


def is_wayland() -> bool:
    """Detect if running under a Wayland session."""
    return bool(os.environ.get('WAYLAND_DISPLAY') or
                os.environ.get('XDG_SESSION_TYPE') == 'wayland')


def find_recorder(sample_rate=16000, channels=1):
    """Find available audio recorder command. Priority: pw-record > parecord > arecord."""
    if shutil.which('pw-record'):
        return ['pw-record', '--raw', f'--format=s16', f'--rate={sample_rate}',
                f'--channels={channels}', '-']
    if shutil.which('parecord'):
        return ['parecord', '--raw', '--rate', str(sample_rate),
                '--channels', str(channels), '--format=s16le', '--latency-msec=50']
    if shutil.which('arecord'):
        return ['arecord', '-q', '-f', 'S16_LE', '-r', str(sample_rate),
                '-c', str(channels), '-t', 'raw']
    return None


class NotificationHelper:
    """Helper for desktop notifications"""
    
    @staticmethod
    def show_notification(message, urgency="normal", expire_time=None):
        """Show desktop notification if notify-send is available"""
        import subprocess

        try:
            if expire_time is None:
                expire_time = "800" if urgency == "low" else "1500"

            # Pick icon based on urgency for proper error/warning look
            icon_map = {
                "critical": "dialog-error",
                "normal": "audio-input-microphone",
                "low": "audio-input-microphone",
            }
            icon = icon_map.get(urgency, "audio-input-microphone")

            subprocess.run([
                'notify-send',
                '--app-name', 'Voice Transcription',
                '--icon', icon,
                '--urgency', urgency,
                '--expire-time', str(expire_time),
                '--hint', 'int:transient:1',
                '--hint', 'string:desktop-entry:voice-transcription',
                'Voice Transcription',
                message
            ], check=False)
        except Exception:
            pass  # Silently ignore notification errors


class TextInjector:
    """Helper for injecting text into active window"""

    # Minimum gap between wl-copy and the paste keystroke on Wayland (see
    # _do_inject). Also covers the focus-stability delay X11 sleeps up front.
    PASTE_SETTLE_S = 0.2

    def __init__(self, use_xdotool=False):
        self.logger = logging.getLogger(__name__)
        self.use_xdotool = use_xdotool  # False = clipboard (default), True = xdotool type
        self._wayland = is_wayland()
        self._ukbd = None

        # Verify required tools at startup
        if self._wayland:
            missing = []
            if not shutil.which('wl-copy'):
                missing.append('wl-copy (wl-clipboard)')
            if not shutil.which('wtype'):
                missing.append('wtype')
            if missing:
                self.logger.warning(f"Wayland tools missing: {', '.join(missing)}")
            # Paste keystrokes go through a uinput keyboard, not wtype (see
            # uinput_keyboard.py for why). Created here, at startup, so the
            # compositor has registered it by the time the first turn commits.
            try:
                from uinput_keyboard import UInputKeyboard
                self._ukbd = UInputKeyboard()
            except OSError as e:
                self.logger.warning(f"uinput keyboard unavailable ({e}), falling back to wtype")
        else:
            # X11 support: xdotool + xsel required for text injection
            missing = []
            if not shutil.which('xdotool'):
                missing.append('xdotool')
            if not shutil.which('xsel'):
                missing.append('xsel')
            if missing:
                self.logger.warning(f"X11 tools missing: {', '.join(missing)}")

        # Live typing through a Wayland input method (ime_typer.py). Bound
        # lazily on the first transcript so commands like `stop` don't grab
        # the seat's input-method slot.
        self._typer = None
        self._typer_tried = False

        # Only very short filler words - conservative list
        self.filler_words = {'uh', 'um', 'er', 'ah', 'eh', 'uhm', 'hmm', 'hm', 'mm'}
    
    def _clean_filler_words(self, text):
        """Remove short filler words from text"""
        import re
        
        # Simple approach: remove filler words with word boundaries
        pattern = r'\b(' + '|'.join(re.escape(word) for word in self.filler_words) + r')\b'
        
        # Remove filler words (case insensitive)
        result = re.sub(pattern, '', text, flags=re.IGNORECASE)

        # Strip ASR disfluency artifacts from slow/hesitant speech. The model
        # punctuates pauses with an ellipsis ("...", "…") and cut-off words with
        # a trailing dash. These can appear anywhere in a commit, not just the
        # ends ("That is actually... Yeah"), so replace ellipses globally with a
        # space. (ElevenLabs no_verbatim=true is requested but the realtime model
        # currently ignores it, so this client-side pass is the real fix; it also
        # covers the AssemblyAI engine.)
        result = re.sub(r'\s*(?:\.{2,}|…)\s*', ' ', result)  # ellipsis anywhere -> space
        result = re.sub(r'\s*[-–—]+\s*$', '', result)        # trailing dash (cut-off word)
        result = re.sub(r'^\s*[-–—]+\s*', '', result)        # leading dash (e.g. orphan from "Mm-hmm")

        # Clean up extra spaces and punctuation issues
        result = re.sub(r'\s+', ' ', result)  # Multiple spaces to single space
        result = re.sub(r'\s*,\s*,\s*', ', ', result)  # Double commas
        result = re.sub(r'^\s*[.;:]+(?=\s|$)', '', result)  # Orphan leading ". " (keeps ".NET")
        result = re.sub(r'^[,\s]+', '', result)  # Leading comma/space
        result = re.sub(r'[,\s]+$', '', result)  # Trailing comma/space
        result = re.sub(r'\s+([,.!?;:])', r'\1', result)  # Remove space before punctuation

        # Safety net for ElevenLabs auto-detect drift: the user speaks ONLY
        # Czech/English (Latin script), so any Cyrillic is a mis-detection to
        # Russian/Ukrainian. Drop the whole turn rather than inject wrong-script
        # gibberish. (Polish drift is Latin and can't be caught here - it's
        # filtered upstream by the per-turn language_code guard in the
        # transcriber. This backstop also covers the AssemblyAI engine.)
        if re.search(r'[Ѐ-ӿԀ-ԯ]', result):
            return ''

        return result.strip()

    def _get_typer(self):
        if self._typer_tried:
            return self._typer
        self._typer_tried = True
        if not self._wayland or self.use_xdotool:
            return None
        try:
            from ime_typer import LiveTyper
            self._typer = LiveTyper(self._ukbd)
            self.logger.info("Live typing via Wayland input method enabled")
        except OSError as e:
            self.logger.info(f"Input method unavailable ({e}), using clipboard paste")
        return self._typer

    def inject_partial(self, text):
        """Stream a partial transcript into the focused field (input method
        only; a no-op where only the clipboard paste is available)."""
        typer = self._get_typer()
        if not typer:
            return
        try:
            typer.partial(self._clean_filler_words(text))
        except OSError as e:
            self.logger.warning(f"Live typing failed ({e}), back to clipboard paste")
            self._typer = None

    def close(self):
        if self._typer:
            self._typer.close()
            self._typer = None

    def _do_inject(self, text):
        """Perform the actual text injection using clipboard + paste"""
        import subprocess

        if self._wayland:
            # Wayland: wl-copy + Ctrl+Shift+V (uinput, wtype fallback)
            proc = subprocess.Popen(['wl-copy'], stdin=subprocess.PIPE, text=True)
            proc.communicate(input=text)
            if proc.returncode != 0:
                raise subprocess.CalledProcessError(proc.returncode, 'wl-copy')
            copied_at = time.monotonic()

            # Wait until the compositor actually serves the new selection.
            # A fixed short sleep occasionally lost the race and the paste
            # injected the PREVIOUS clipboard contents.
            deadline = time.monotonic() + 0.5
            while time.monotonic() < deadline:
                current = subprocess.run(['wl-paste', '-n'], capture_output=True,
                                         text=True).stdout
                if current == text:
                    break
                time.sleep(0.02)
            else:
                self.logger.warning("Clipboard not confirmed after 0.5s, pasting anyway")

            # wl-paste only proves the COMPOSITOR has the new selection, not
            # that the target client has caught up. kitty that owns the
            # clipboard itself (a copy in kitty, or Claude Code's OSC 52) keeps
            # pasting its own cached copy until it processes losing ownership:
            # measured, a paste <=50ms after wl-copy got the stale text, >=100ms
            # never did. Hold the paste until PASTE_SETTLE_S after the copy.
            remaining = self.PASTE_SETTLE_S - (time.monotonic() - copied_at)
            if remaining > 0:
                time.sleep(remaining)

            # Always Ctrl+Shift+V on Wayland (works in both terminals and apps)
            if self._ukbd:
                self._ukbd.paste()
            else:
                subprocess.run(['wtype', '-M', 'ctrl', '-M', 'shift', '-k', 'v',
                               '-m', 'shift', '-m', 'ctrl'], check=True)
        elif self.use_xdotool:
            # X11 support: direct keystroke simulation
            subprocess.run(['xdotool', 'type', '--delay', '0', text], check=True)
        else:
            # X11 support: clipboard-based injection via xsel + xdotool paste
            if not shutil.which('xsel'):
                self.logger.error("xsel not installed (required for clipboard mode)")
                raise subprocess.CalledProcessError(1, 'xsel')

            # Copy text to clipboard
            proc = subprocess.Popen(['xsel', '--clipboard', '--input'],
                                   stdin=subprocess.PIPE, text=True)
            proc.communicate(input=text)
            if proc.returncode != 0:
                raise subprocess.CalledProcessError(proc.returncode, 'xsel')

            # Small delay to ensure clipboard is ready
            time.sleep(0.05)

            # Detect if active window is a terminal (needs Ctrl+Shift+V)
            paste_key = 'ctrl+v'
            try:
                window_id = subprocess.run(['xdotool', 'getactivewindow'],
                                          capture_output=True, text=True, check=True).stdout.strip()
                wm_class = subprocess.run(['xprop', '-id', window_id, 'WM_CLASS'],
                                         capture_output=True, text=True, check=True).stdout.lower()
                # Common terminal emulators
                terminals = ['gnome-terminal', 'kitty', 'alacritty', 'konsole', 'xterm',
                            'tilix', 'terminator', 'urxvt', 'st', 'foot', 'wezterm']
                if any(term in wm_class for term in terminals):
                    paste_key = 'ctrl+shift+v'
            except subprocess.CalledProcessError:
                pass  # Fall back to ctrl+v if detection fails

            # Paste using detected shortcut
            subprocess.run(['xdotool', 'key', paste_key], check=True)

    def inject_text(self, text):
        """Inject text into the currently active window"""
        import subprocess
        import re

        start_time = time.time()

        try:
            if not text.strip():
                return False

            # Preserve trailing space before cleaning
            has_trailing_space = text.endswith(' ')

            # Clean filler words from text
            cleaned_text = self._clean_filler_words(text)
            if not cleaned_text.strip():
                self.logger.debug(f"Text injection skipped - only filler words: '{text}'")
                return False

            # Restore trailing space if it was present
            if has_trailing_space and not cleaned_text.endswith(' '):
                cleaned_text += ' '

            # "just enter" voice command: type the rest, then press Enter
            # Any closing punctuation: the model may hear it as a question
            # ("And can I just enter?") or an exclamation.
            just_enter_match = re.search(r'(.*)\bjust\s+enter[\s.,!?]*$', cleaned_text.strip(), re.IGNORECASE)
            if just_enter_match:
                preceding_text = just_enter_match.group(1).strip()
                text_to_inject = (preceding_text + " (enter)") if preceding_text else "(enter)"
            else:
                text_to_inject = cleaned_text

            # Live typing: the input method types whatever the partials didn't
            # already, and hands back what it couldn't (focused app without
            # text-input-v3) for the clipboard paste below.
            typer = self._get_typer()
            to_paste = text_to_inject
            if typer:
                try:
                    to_paste = typer.final(text_to_inject)
                except OSError as e:
                    self.logger.warning(f"Live typing failed ({e}), back to clipboard paste")
                    self._typer = None

            if not to_paste.strip():
                method = "input-method"
            elif self._wayland:
                # Wayland tool check
                if not shutil.which('wl-copy'):
                    self.logger.error("wl-copy not installed (required for Wayland)")
                    return False
                if not self._ukbd and not shutil.which('wtype'):
                    self.logger.error("No uinput access and wtype not installed")
                    return False
                if self.use_xdotool:
                    self.logger.warning("--xdotool not supported on Wayland, using clipboard")
                method = "wayland-clipboard" + ("" if self._ukbd else "+wtype")
            else:
                # X11 support: tool check
                if not shutil.which('xdotool'):
                    self.logger.error("xdotool not installed")
                    return False
                method = "xdotool" if self.use_xdotool else "clipboard"

            self.logger.info(f"Starting text injection ({method}): '{cleaned_text[:30]}{'...' if len(cleaned_text) > 30 else ''}'")

            if to_paste.strip():
                # Small delay for focus stability. On Wayland this is folded into
                # the longer copy->paste settle in _do_inject.
                if not self._wayland:
                    time.sleep(0.1)
                self._do_inject(to_paste)

            if just_enter_match:
                if self._wayland and self._ukbd:
                    self._ukbd.enter()
                elif self._wayland:
                    subprocess.run(['wtype', '-k', 'Return'], check=True)
                else:
                    subprocess.run(['xdotool', 'key', 'Return'], check=True)  # X11 support

            elapsed = time.time() - start_time
            self.logger.info(f"Text injection completed ({elapsed*1000:.0f}ms): '{cleaned_text[:30]}{'...' if len(cleaned_text) > 30 else ''}'")
            return True

        except subprocess.CalledProcessError as e:
            elapsed = time.time() - start_time
            self.logger.error(f"Text injection failed ({elapsed*1000:.0f}ms): {e}")
            return False
        except Exception as e:
            elapsed = time.time() - start_time
            self.logger.error(f"Unexpected injection error ({elapsed*1000:.0f}ms): {e}")
            return False
