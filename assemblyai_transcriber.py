#!/home/lukas/code/realtime-transcript-linux/venv/bin/python

import os
import time
import logging
import numpy as np
import queue
import threading
import subprocess
from typing import Optional, Type
from pathlib import Path
from audio_utils import find_recorder

# Try to import dotenv, but don't fail if not available
try:
    from dotenv import load_dotenv
    DOTENV_AVAILABLE = True
except ImportError:
    DOTENV_AVAILABLE = False

try:
    from assemblyai.streaming.v3 import (
        BeginEvent,
        StreamingClient,
        StreamingClientOptions,
        StreamingError,
        StreamingEvents,
        StreamingParameters,
        StreamingSessionParameters,
        TerminationEvent,
        TurnEvent,
    )
    ASSEMBLYAI_AVAILABLE = True
except ImportError:
    ASSEMBLYAI_AVAILABLE = False


class AssemblyAITranscriber:
    """AssemblyAI Speech-to-Text streaming client with real-time transcription"""

    def __init__(self, api_key: Optional[str] = None, skip_availability_check: bool = False):
        # Initialize logger first
        self.logger = logging.getLogger(__name__)

        self.api_key = api_key or self._load_api_key()
        self.skip_availability_check = skip_availability_check

        # Streaming settings
        self.sample_rate = 16000
        self.chunk_size = 1024
        self.bytes_per_sample = 2  # 16-bit audio
        self.chunk_bytes = self.chunk_size * self.bytes_per_sample

        # State tracking for progressive transcription
        self.full_text = ""
        self.text_callback = None
        self.partial_callback = None
        self.client = None
        self.recorder_process = None  # parecord subprocess
        self.is_streaming = False
        self.stop_streaming = None  # Threading event for stopping

        # Find audio recorder command
        self._recorder_cmd = self._find_recorder()

        if not ASSEMBLYAI_AVAILABLE:
            self.logger.warning("AssemblyAI package not installed. Run: pip install assemblyai")
        elif not self.api_key:
            self.logger.warning("No AssemblyAI API key found. Create .env file or set ASSEMBLYAI_API_KEY environment variable.")

    def _find_recorder(self):
        """Find available audio recorder command"""
        return find_recorder(self.sample_rate)

    def _load_api_key(self) -> Optional[str]:
        """Load API key from .env file, then environment variable"""

        # First try to load from .env file in the script's directory
        if DOTENV_AVAILABLE:
            try:
                script_dir = Path(__file__).parent
                env_file = script_dir / '.env'

                if env_file.exists():
                    load_dotenv(env_file)
                    self.logger.debug(f"Loaded .env file from {env_file}")

            except Exception as e:
                self.logger.debug(f"Could not load .env file: {e}")

        # Try environment variable (works with both .env loaded and system env)
        api_key = os.getenv('ASSEMBLYAI_API_KEY')

        if api_key:
            return api_key

        # If no key found, log helpful message
        if DOTENV_AVAILABLE:
            self.logger.debug("No API key found in .env file or environment variables")
        else:
            self.logger.debug("No API key found in environment variables (python-dotenv not available)")

        return None

    def is_available(self) -> bool:
        """Quick connectivity test to AssemblyAI API"""
        if not ASSEMBLYAI_AVAILABLE:
            self.logger.debug("AssemblyAI package not installed")
            return False

        if not self.api_key:
            return False

        # If skip check is enabled, assume it's available (optimistic)
        if self.skip_availability_check:
            return True

        try:
            # Quick test by creating a client (doesn't make network call)
            # Real validation happens on first connection
            return True

        except Exception as e:
            self.logger.debug(f"API availability check error: {e}")
            return False

    def _get_keyterms(self):
        """Key terms to boost recognition accuracy ($0.04/hr add-on, max 100 terms, 50 chars each)"""
        return [
            # AI / LLM
            "Claude", "Claude Code", "Claude AI", "Anthropic",
            "ChatGPT", "OpenAI", "Cursor", "Copilot",
            "LLM", "MCP", "API",
            # Frontend
            "Vue", "Nuxt", "React", "Next.js", "Svelte",
            "TypeScript", "JavaScript", "Tailwind", "Vite",
            "composables", "components", "middleware",
            # Dev tools
            "pnpm", "npm", "npx", "Node.js",
            "package.json", "tsconfig", "ESLint", "Prettier",
            "Docker", "GitHub", "Git",
            # System
            "Linux", "GNOME", "Ubuntu", "PipeWire", "PulseAudio",
            "systemd", "systemctl",
            # General dev
            "refactor", "deploy", "localhost", "webhook",
            "PostgreSQL", "Prisma", "Redis",
        ]

    def _create_event_handlers(self):
        """Create event handler functions that have access to self"""
        transcriber = self  # Capture self in closure

        def on_begin(client: Type[StreamingClient], event: BeginEvent):
            """Handle session start event"""
            transcriber.logger.info(f"AssemblyAI session started: {event.id}")
            transcriber.is_streaming = True
            transcriber.full_text = ""

        def on_turn(client: Type[StreamingClient], event: TurnEvent):
            """Handle turn event - this is where we get transcribed text"""
            # Update last turn time
            transcriber.last_turn_time = time.time()

            transcriber.logger.debug(f"Turn event: '{event.transcript}', end={event.end_of_turn}, formatted={event.turn_is_formatted}")

            transcript = event.transcript.strip()

            # Anything short of the final formatted turn is a partial: the
            # turn's transcript so far (unformatted, so the final rewrites it)
            if transcript and not (event.end_of_turn and event.turn_is_formatted):
                if transcriber.partial_callback:
                    try:
                        transcriber.partial_callback(transcript)
                    except Exception as e:
                        transcriber.logger.error(f"Error in partial callback: {e}")

            # Only inject when we have a FINAL, FORMATTED transcript
            if transcript and event.end_of_turn and event.turn_is_formatted:
                transcriber.logger.info(f"Final formatted transcript: '{transcript}'")

                # Add to full text
                if transcriber.full_text and not transcriber.full_text.endswith(" "):
                    transcriber.full_text += " "
                transcriber.full_text += transcript

                # Call text callback to inject the complete, finalized phrase
                if transcriber.text_callback:
                    try:
                        transcriber.text_callback(transcript, transcriber.full_text.strip())
                    except Exception as e:
                        transcriber.logger.error(f"Error in text callback: {e}")

        def on_terminated(client: Type[StreamingClient], event: TerminationEvent):
            """Handle session termination"""
            transcriber.logger.info(f"Session terminated: {event.audio_duration_seconds:.1f}s processed")
            transcriber.is_streaming = False
            if transcriber.stop_streaming:
                transcriber.stop_streaming.set()

        def on_error(client: Type[StreamingClient], error: StreamingError):
            """Handle streaming errors"""
            transcriber.logger.error(f"Streaming error: {error}")
            transcriber.is_streaming = False
            if transcriber.stop_streaming:
                transcriber.stop_streaming.set()

        return on_begin, on_turn, on_terminated, on_error

    def _stop_recorder(self):
        """Terminate the mic subprocess if it is still running."""
        if not self.recorder_process:
            return
        try:
            self.recorder_process.terminate()
            self.recorder_process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            self.recorder_process.kill()
        except Exception:
            pass
        self.recorder_process = None

    def transcribe_streaming(self, audio_capture, text_callback=None, stop_flag=None, language: str = "en", volume_callback=None, partial_callback=None) -> str:
        """
        Perform streaming transcription with progressive results

        Args:
            audio_capture: AudioCapture instance (not used - AssemblyAI captures directly)
            text_callback: Function called with each transcribed phrase
            stop_flag: Shared dictionary to signal stop
            language: Language code for transcription (default: en, None for auto)
            volume_callback: Function called with audio volume level for visual indicator
            partial_callback: Function called with the current turn's partial text

        Returns:
            Complete transcribed text
        """
        if not ASSEMBLYAI_AVAILABLE:
            self.logger.error("AssemblyAI package not installed")
            return ""

        if not self.api_key:
            self.logger.error("No AssemblyAI API key available")
            return ""

        # Store callbacks for use in event handlers
        self.text_callback = text_callback
        self.partial_callback = partial_callback
        self.full_text = ""
        self.last_turn_time = time.time()
        self.silence_timeout = 5.0  # Stop after 5 seconds of silence

        # Check for audio recorder
        if not self._recorder_cmd:
            self.logger.error("No audio recorder found. Install pulseaudio-utils or alsa-utils.")
            return ""

        # --- Start capturing BEFORE the network handshake ---
        # client.connect() plus the keyterms round-trip takes 1-3s. The overlay
        # is already on screen, so the user starts talking straight away - and
        # until now the mic subprocess wasn't running yet, so those first seconds
        # were silently lost. Start the recorder first and buffer chunks in
        # memory; audio_generator() flushes the backlog once streaming begins. A
        # dedicated reader thread does the buffering because the 64KB stdout pipe
        # would only hold ~2s of 16kHz mono PCM before pw-record blocks.
        self.stop_streaming = threading.Event()
        pending_chunks = queue.Queue()

        try:
            self.recorder_process = subprocess.Popen(
                self._recorder_cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL
            )
        except Exception as e:
            self.logger.error(f"Failed to start audio recorder: {e}")
            return ""

        def capture_audio():
            """Read PCM from the recorder, meter volume, queue for streaming."""
            try:
                while not self.stop_streaming.is_set():
                    data = self.recorder_process.stdout.read(self.chunk_bytes)
                    if not data or len(data) < self.chunk_bytes:
                        break
                    # Volume drives the visual indicator
                    if volume_callback:
                        try:
                            audio_array = np.frombuffer(data, dtype=np.int16)
                            volume = np.sqrt(np.mean(audio_array.astype(np.float32) ** 2))
                            volume_callback(volume)
                        except Exception:
                            pass
                    pending_chunks.put(data)
            except Exception as e:
                self.logger.debug(f"Capture thread error: {e}")
            finally:
                pending_chunks.put(None)  # unblock the audio generator

        capture_thread = threading.Thread(target=capture_audio, daemon=True)
        capture_thread.start()

        try:
            # Create streaming client
            self.logger.info("Creating AssemblyAI streaming client...")
            client = StreamingClient(
                StreamingClientOptions(
                    api_key=self.api_key,
                    api_host="streaming.assemblyai.com",
                )
            )
            self.client = client

            # Create and register event handlers
            on_begin, on_turn, on_terminated, on_error = self._create_event_handlers()
            client.on(StreamingEvents.Begin, on_begin)
            client.on(StreamingEvents.Turn, on_turn)
            client.on(StreamingEvents.Termination, on_terminated)
            client.on(StreamingEvents.Error, on_error)

            # Prepare streaming parameters
            params = StreamingParameters(
                sample_rate=self.sample_rate,
                format_turns=True,  # Enable capitalization and punctuation
            )

            # Connect to streaming service
            self.logger.info("Connecting to AssemblyAI streaming service...")
            client.connect(params)

            # Send keyterms after connection (can't be URL-encoded in connect params)
            keyterms = self._get_keyterms()
            if keyterms:
                self.logger.info(f"Sending {len(keyterms)} keyterms for vocabulary boosting")
                client.set_params(StreamingSessionParameters(keyterms_prompt=keyterms))

            # Start a timeout monitor thread to stop after silence

            def timeout_monitor():
                """Monitor for silence timeout"""
                max_duration = 300  # Maximum recording duration (5 minutes)
                start_time = time.time()
                stop_file = "/tmp/voice_transcription_stop.flag"

                while not self.stop_streaming.is_set():
                    time.sleep(0.5)  # Check every 0.5 seconds

                    # Check max duration
                    if time.time() - start_time > max_duration:
                        self.logger.info("Maximum duration reached, stopping...")
                        self.stop_streaming.set()
                        break

                    # Check silence timeout
                    silence_duration = time.time() - self.last_turn_time
                    if silence_duration > self.silence_timeout and self.full_text.strip():
                        self.logger.info(f"Silence detected for {silence_duration:.1f}s, stopping...")
                        self.stop_streaming.set()
                        break

                    # Check stop flag (in-memory)
                    if stop_flag and stop_flag.get('stop', False):
                        self.logger.info("Stop flag set, stopping...")
                        self.stop_streaming.set()
                        break

                    # Check stop file (inter-process communication)
                    # Don't delete - let voice_transcription.py handle cleanup after showing stop indicator
                    if os.path.exists(stop_file):
                        self.logger.info("Stop file detected, stopping...")
                        self.stop_streaming.set()
                        break

                # Disconnect when stopped
                try:
                    # Terminate recorder process
                    if self.recorder_process:
                        self.recorder_process.terminate()
                    client.disconnect(terminate=True)
                except Exception as e:
                    self.logger.debug(f"Cleanup error in monitor: {e}")

            monitor_thread = threading.Thread(target=timeout_monitor, daemon=True)
            monitor_thread.start()

            # Start streaming captured audio
            try:
                # Generator that drains the capture queue. The first iterations
                # flush whatever was buffered during the handshake, so speech
                # from before the connection opened still reaches the API.
                def audio_generator():
                    """Generator that yields buffered audio chunks"""
                    try:
                        while not self.stop_streaming.is_set():
                            data = pending_chunks.get()
                            if data is None:  # capture thread finished
                                break
                            yield data
                    finally:
                        if self.recorder_process:
                            self.recorder_process.terminate()
                            try:
                                self.recorder_process.wait(timeout=1)
                            except subprocess.TimeoutExpired:
                                self.recorder_process.kill()

                client.stream(audio_generator())

            except KeyboardInterrupt:
                self.logger.info("Streaming interrupted by user")
            except Exception as e:
                self.logger.error(f"Streaming error: {e}")
            finally:
                # Signal monitor to stop
                self.stop_streaming.set()

                # Terminate recorder process
                if self.recorder_process:
                    try:
                        self.recorder_process.terminate()
                        self.recorder_process.wait(timeout=1)
                        self.logger.info("Audio recorder stopped")
                    except subprocess.TimeoutExpired:
                        self.recorder_process.kill()
                    except:
                        pass

                # Wait for monitor thread
                monitor_thread.join(timeout=2)

                # Cleanup client
                self.logger.info("Disconnecting from AssemblyAI...")
                try:
                    client.disconnect(terminate=True)
                except:
                    pass

                self.recorder_process = None

            return self.full_text.strip()

        except KeyboardInterrupt:
            self.logger.info("Streaming interrupted by user")
            if self.client:
                self.client.disconnect(terminate=True)
            self._stop_recorder()
            return self.full_text.strip()

        except Exception as e:
            self.logger.error(f"Streaming error: {e}")
            if self.client:
                try:
                    self.client.disconnect(terminate=True)
                except:
                    pass
            # The recorder now starts before the handshake, so a failure anywhere
            # in the setup above can leave it running - always tear it down.
            self._stop_recorder()
            return self.full_text.strip()

class AssemblyAIError(Exception):
    """Custom exception for AssemblyAI API errors"""
    pass
