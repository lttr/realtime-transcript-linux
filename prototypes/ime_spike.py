#!/usr/bin/env python3
"""Spike: act as a Wayland input method (zwp_input_method_v2) and type a fake
dictation into the focused text field as live, rewritable preedit text.

Pure stdlib: speaks the Wayland wire protocol over the compositor socket, so it
needs neither libwayland headers nor pywayland.

Usage:
    ./prototypes/ime_spike.py            # one demo in the next focused field, then exit
    ./prototypes/ime_spike.py --repeat   # replay the demo on every focus change

Focus a text field in any app. If the app supports text-input-v3 the compositor
activates us and the demo plays: underlined words that grow and get corrected,
then committed as real text. If nothing happens in an app, it does not support
text-input-v3 (the log shows no ACTIVATE for it). The clipboard is never touched.
Log: stdout + /tmp/ime_spike.log
"""
import os
import socket
import struct
import sys
import threading
import time

LOG_PATH = "/tmp/ime_spike.log"
_log_file = open(LOG_PATH, "a", buffering=1)


def log(msg):
    line = f"{time.strftime('%H:%M:%S')} {msg}"
    print(line, flush=True)
    _log_file.write(line + "\n")


# --- wire format -------------------------------------------------------------

def u32(v):
    return struct.pack("<I", v)


def i32(v):
    return struct.pack("<i", v)


def wstr(s):
    b = s.encode() + b"\0"
    return u32(len(b)) + b + b"\0" * (-len(b) % 4)


def read_str(payload, off):
    (n,) = struct.unpack_from("<I", payload, off)
    s = payload[off + 4: off + 4 + n - 1].decode(errors="replace")
    return s, off + 4 + n + (-n % 4)


class Wayland:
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
            if os.environ.get("IME_DEBUG"):
                log(f"  <- obj={obj} op={opcode} len={len(payload)}")
            handler = self.handlers.get(obj)
            if handler:
                handler(opcode, payload)

    def roundtrip(self):
        done = threading.Event()
        cb = self.new_id(lambda op, p: done.set())
        self.send(self.DISPLAY, 0, u32(cb))  # wl_display.sync
        while not done.is_set():
            self.dispatch_once()

    def _on_display(self, opcode, payload):
        if opcode == 0:  # error
            obj, code = struct.unpack_from("<II", payload)
            msg, _ = read_str(payload, 8)
            log(f"PROTOCOL ERROR object={obj} code={code}: {msg}")
            os._exit(1)


# --- input method ------------------------------------------------------------

class InputMethod:
    def __init__(self, wl):
        self.wl = wl
        self.globals = {}
        registry = wl.new_id(self._on_registry)
        wl.send(Wayland.DISPLAY, 1, u32(registry))  # get_registry
        wl.roundtrip()

        if "zwp_input_method_manager_v2" not in self.globals:
            log("Compositor does not offer zwp_input_method_manager_v2")
            sys.exit(1)

        seat = self._bind(registry, "wl_seat", 1)
        manager = self._bind(registry, "zwp_input_method_manager_v2", 1)
        self.im = wl.new_id(self._on_im)
        wl.send(manager, 0, u32(seat) + u32(self.im))  # get_input_method

        # Double-buffered state: pending until `done`
        self.serial = 0
        self.pending_active = False
        self.active = False
        self.activation = 0  # bumps on every fresh activation
        self.unavailable = False
        self.changed = threading.Condition()
        wl.roundtrip()

    def _on_registry(self, opcode, payload):
        if opcode == 0:  # global
            (name,) = struct.unpack_from("<I", payload)
            iface, off = read_str(payload, 4)
            (version,) = struct.unpack_from("<I", payload, off)
            self.globals[iface] = (name, version)

    def _bind(self, registry, iface, version):
        name, _ = self.globals[iface]
        oid = self.wl.new_id()
        self.wl.send(registry, 0, u32(name) + wstr(iface) + u32(version) + u32(oid))
        return oid

    def _on_im(self, opcode, payload):
        with self.changed:
            if opcode == 0:
                self.pending_active = True
            elif opcode == 1:
                self.pending_active = False
            elif opcode == 2:
                text, off = read_str(payload, 0)
                cursor, anchor = struct.unpack_from("<II", payload, off)
                log(f"  surrounding_text cursor={cursor} anchor={anchor} text={text[-40:]!r}")
            elif opcode == 4:
                hint, purpose = struct.unpack_from("<II", payload)
                log(f"  content_type hint={hint:#x} purpose={purpose}")
            elif opcode == 5:  # done
                self.serial += 1
                if self.pending_active and not self.active:
                    self.activation += 1
                    log(f"ACTIVATE (serial {self.serial})")
                elif self.active and not self.pending_active:
                    log(f"DEACTIVATE (serial {self.serial})")
                self.active = self.pending_active
            elif opcode == 6:
                self.unavailable = True
                log("UNAVAILABLE: another input method (ibus/fcitx?) already holds the seat")
            self.changed.notify_all()

    # requests
    def preedit(self, text):
        n = len(text.encode())
        self.wl.send(self.im, 1, wstr(text) + i32(n) + i32(n))
        self.wl.send(self.im, 3, u32(self.serial))

    def commit_text(self, text):
        self.wl.send(self.im, 0, wstr(text))
        self.wl.send(self.im, 1, wstr("") + i32(0) + i32(0))
        self.wl.send(self.im, 3, u32(self.serial))

    def commit_only(self, text):
        self.wl.send(self.im, 0, wstr(text))
        self.wl.send(self.im, 3, u32(self.serial))

    def delete_before(self, n_bytes):
        self.wl.send(self.im, 2, u32(n_bytes) + u32(0))
        self.wl.send(self.im, 3, u32(self.serial))

    def destroy(self):
        self.wl.send(self.im, 6)


# Partial transcripts as ElevenLabs would stream them, then the committed turn.
DEMO = [
    (["I", "I scream", "I scream is", "Ice cream is my", "Ice cream is my favourite"],
     "Ice cream is my favourite. "),
    (["Dobrý", "Dobrý den, jak", "Dobrý den, jak se", "Dobrý den, jak se máš"],
     "Dobrý den, jak se máš? "),
    (["Příliš", "Příliš žluťoučký kůň", "Příliš žluťoučký kůň úpěl ďábelské ódy"],
     "Příliš žluťoučký kůň úpěl ďábelské ódy. "),
]


def play_demo(im, activation):
    for partials, final in DEMO:
        for text in partials:
            if im.activation != activation or not im.active:
                log("  focus left the field mid-demo, aborting")
                return
            im.preedit(text)
            time.sleep(0.35)
        im.commit_text(final)
        time.sleep(0.5)
    log("  demo done")


def main(play=None):
    play = play or play_demo
    once = "--repeat" not in sys.argv
    wl = Wayland()
    im = InputMethod(wl)
    if im.unavailable:
        sys.exit(1)

    def pump():
        while True:
            wl.dispatch_once()

    threading.Thread(target=pump, daemon=True).start()

    log("Bound as input method. Focus a text field (Ctrl+C to quit).")
    grace_until = time.time() + 4  # don't type into the terminal we were started from
    played = 0
    try:
        while True:
            with im.changed:
                im.changed.wait_for(lambda: im.activation != played or im.unavailable, timeout=1)
            if im.unavailable:
                sys.exit(1)
            if im.activation == played:
                continue
            played = im.activation
            if time.time() < grace_until:
                log("  (startup grace, not typing here)")
                continue
            time.sleep(0.8)  # let the user see where focus landed
            if im.activation == played and im.active:
                play(im, played)
                if once:
                    break
    except KeyboardInterrupt:
        pass
    finally:
        if im.active:
            im.preedit("")
        im.destroy()
        time.sleep(0.2)  # the reader thread owns the socket; just let the requests flush


if __name__ == "__main__":
    main()
