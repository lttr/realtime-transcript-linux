"""Type dictation into the focused field through a Wayland input method.

Binds zwp_input_method_v2 (input-method-unstable-v2) on the compositor socket,
speaking the Wayland wire protocol directly: stdlib only, no libwayland or
pywayland needed. Text goes in as plain committed text (commit_string), never
the clipboard and never preedit: apps draw preedit with their own styling
(underline in GTK, inverted colours in kitty), which proved distracting.

Live streaming (LiveTyper), Android-style:
- a partial's word is typed once it is identical in two consecutive partials
  and is not the last word (which is still being spoken)
- the committed turn is diffed against what was typed; the typed text is
  deleted back to the first differing character and the rest is typed

Works only where the focused app speaks text-input-v3 (GTK, Qt, Firefox,
kitty on Wayland). The compositor then "activates" us. When nothing is active
(XWayland apps, e.g. kitty with linux_display_server x11) callers fall back to
the clipboard paste. COSMIC offers the protocol; GNOME does not (bind fails).
"""
import logging
import os
import socket
import struct
import threading
import time

logger = logging.getLogger(__name__)

from uinput_keyboard import KEY_BACKSPACE
# commit_string travels over the Wayland socket, Backspace over the kernel
# uinput device, so nothing orders the two. Give each a moment to land.
CHANNEL_GAP_S = 0.06


# --- Wayland wire format -----------------------------------------------------

def _u32(v):
    return struct.pack("<I", v)


def _i32(v):
    return struct.pack("<i", v)


def _wstr(s):
    b = s.encode() + b"\0"
    return _u32(len(b)) + b + b"\0" * (-len(b) % 4)


def _read_str(payload, off):
    (n,) = struct.unpack_from("<I", payload, off)
    s = payload[off + 4: off + 4 + n - 1].decode(errors="replace")
    return s, off + 4 + n + (-n % 4)


class _Wayland:
    DISPLAY = 1

    def __init__(self):
        name = os.environ.get("WAYLAND_DISPLAY", "wayland-0")
        path = name if name.startswith("/") else os.path.join(os.environ["XDG_RUNTIME_DIR"], name)
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.connect(path)
        self.next_id = 2
        self.buf = b""
        self.handlers = {self.DISPLAY: self._on_display}
        self.send_lock = threading.Lock()
        self.error = None

    def new_id(self, handler=None):
        oid = self.next_id
        self.next_id += 1
        if handler:
            self.handlers[oid] = handler
        return oid

    def send(self, obj, opcode, payload=b""):
        size = 8 + len(payload)
        with self.send_lock:
            self.sock.sendall(struct.pack("<II", obj, (size << 16) | opcode) + payload)

    def dispatch_once(self):
        data = self.sock.recv(65536)
        if not data:
            raise ConnectionError("compositor closed the connection")
        self.buf += data
        while len(self.buf) >= 8:
            obj, word = struct.unpack_from("<II", self.buf)
            size, opcode = word >> 16, word & 0xFFFF
            if len(self.buf) < size:
                break
            payload, self.buf = self.buf[8:size], self.buf[size:]
            handler = self.handlers.get(obj)
            if handler:
                handler(opcode, payload)

    def roundtrip(self):
        """Only valid before the reader thread starts."""
        done = []
        cb = self.new_id(lambda op, p: done.append(True))
        self.send(self.DISPLAY, 0, _u32(cb))  # wl_display.sync
        while not done and not self.error:
            self.dispatch_once()

    def _on_display(self, opcode, payload):
        if opcode == 0:  # error
            obj, code = struct.unpack_from("<II", payload)
            msg, _ = _read_str(payload, 8)
            self.error = f"object={obj} code={code}: {msg}"
            logger.error(f"Wayland protocol error {self.error}")


class InputMethod:
    """zwp_input_method_v2 client. Raises OSError if it can't take the seat."""

    def __init__(self):
        self.wl = _Wayland()
        self.globals = {}
        registry = self.wl.new_id(self._on_registry)
        self.wl.send(_Wayland.DISPLAY, 1, _u32(registry))  # get_registry
        self.wl.roundtrip()
        if "zwp_input_method_manager_v2" not in self.globals:
            self.wl.sock.close()
            raise OSError("compositor does not offer zwp_input_method_manager_v2")

        seat = self._bind(registry, "wl_seat", 1)
        manager = self._bind(registry, "zwp_input_method_manager_v2", 1)
        self.im = self.wl.new_id(self._on_im)
        # Double-buffered state, applied on `done`
        self.serial = 0
        self._pending_active = False
        self.active = False
        self.activation = 0  # bumps on every fresh activation (focus change)
        self.unavailable = False
        self.wl.send(manager, 0, _u32(seat) + _u32(self.im))  # get_input_method
        self.wl.roundtrip()
        if self.unavailable or self.wl.error:
            self.wl.sock.close()
            raise OSError("another input method already holds the seat")

        threading.Thread(target=self._pump, daemon=True, name="ime-wayland").start()

    def _pump(self):
        try:
            while True:
                self.wl.dispatch_once()
        except OSError as e:
            logger.debug(f"Input method connection closed: {e}")
            self.active = False

    def _on_registry(self, opcode, payload):
        if opcode == 0:  # global
            (name,) = struct.unpack_from("<I", payload)
            iface, off = _read_str(payload, 4)
            (version,) = struct.unpack_from("<I", payload, off)
            self.globals[iface] = (name, version)

    def _bind(self, registry, iface, version):
        name, _ = self.globals[iface]
        oid = self.wl.new_id()
        self.wl.send(registry, 0, _u32(name) + _wstr(iface) + _u32(version) + _u32(oid))
        return oid

    def _on_im(self, opcode, payload):
        if opcode == 0:  # activate
            self._pending_active = True
        elif opcode == 1:  # deactivate
            self._pending_active = False
        elif opcode == 5:  # done
            self.serial += 1
            if self._pending_active and not self.active:
                self.activation += 1
            self.active = self._pending_active
        elif opcode == 6:  # unavailable
            self.unavailable = True
            self.active = False

    def commit_string(self, text):
        self.wl.send(self.im, 0, _wstr(text))
        self.wl.send(self.im, 3, _u32(self.serial))  # commit

    def delete_before(self, n_bytes):
        self.wl.send(self.im, 2, _u32(n_bytes) + _u32(0))  # delete_surrounding_text
        self.wl.send(self.im, 3, _u32(self.serial))

    def close(self):
        try:
            self.wl.send(self.im, 6)  # destroy
            self.wl.sock.close()
        except OSError:
            pass


# --- Live streaming ----------------------------------------------------------

def _word_prefix(a, b):
    out = []
    for x, y in zip(a.split(), b.split()):
        if x != y:
            break
        out.append(x)
    return out


class StableStreamer:
    """Turns a stream of partials + a final into type/delete operations.

    emit(text) types text at the cursor; delete_chars(text) deletes those
    characters before the cursor. Pure logic, no I/O.
    """

    def __init__(self, emit, delete_chars):
        self.emit = emit
        self.delete_chars = delete_chars
        self.reset()

    def reset(self):
        self.typed = ""  # text typed for the current turn
        self.prev = ""
        self.can_delete = True

    def on_partial(self, partial):
        stable = _word_prefix(self.prev, partial)
        if stable and len(stable) == len(partial.split()):
            stable = stable[:-1]  # never type the word still being spoken
        self.prev = partial
        target = "".join(w + " " for w in stable)
        # Only ever extend. A typed word that later changes is fixed by on_final.
        if target.startswith(self.typed) and len(target) > len(self.typed):
            self.emit(target[len(self.typed):])
            self.typed = target

    def on_final(self, final):
        n = 0
        while n < min(len(self.typed), len(final)) and self.typed[n] == final[n]:
            n += 1
        wrong = self.typed[n:]
        if wrong and self.can_delete:
            logger.debug(f"Correcting: delete {wrong!r}, type {final[n:]!r}")
            self.delete_chars(wrong)
        elif wrong:
            # Focus moved mid-turn: the typed words are in another window and
            # Backspace would hit whatever is focused now. Continue after them.
            n = len(self.typed)
        if final[n:]:
            self.emit(final[n:])
        self.reset()


class LiveTyper:
    """StableStreamer wired to the input method (+ uinput Backspace)."""

    def __init__(self, ukbd=None):
        self.im = InputMethod()
        self.ukbd = ukbd
        self.streamer = StableStreamer(self._emit, self._delete)
        self._turn_activation = None

    @property
    def active(self):
        return self.im.active

    def _emit(self, text):
        self.im.commit_string(text)
        time.sleep(CHANNEL_GAP_S)

    def _delete(self, chars):
        if self.ukbd is not None:
            # Backspace is verified in GTK and kitty; delete_surrounding_text
            # depends on each app's text-input-v3 support. One press per char.
            for _ in chars:
                self.ukbd.press_combo(KEY_BACKSPACE)
            time.sleep(CHANNEL_GAP_S)
        else:
            self.im.delete_before(len(chars.encode()))

    def _track_focus(self):
        if self._turn_activation is None:
            self._turn_activation = self.im.activation
        elif self.im.activation != self._turn_activation:
            self.streamer.can_delete = False

    def partial(self, text):
        if not self.active:
            return
        self._track_focus()
        self.streamer.on_partial(text)

    def final(self, text):
        """Type the committed turn. Returns the part NOT typed (to paste) when
        the field isn't active, else ''."""
        try:
            if not self.active:
                # Focus left for a non-input-method app (or none). Already-typed
                # words stay where they are; hand back the rest for pasting.
                typed = self.streamer.typed
                n = 0
                while n < min(len(typed), len(text)) and typed[n] == text[n]:
                    n += 1
                return text[n:]
            self._track_focus()
            self.streamer.on_final(text)
            return ""
        finally:
            self.streamer.reset()
            self._turn_activation = None

    def close(self):
        self.im.close()
