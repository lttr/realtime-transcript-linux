#!/usr/bin/env python3
"""Spike 2: stream dictation as PLAIN text (no preedit styling) through the
Wayland input method, Android-style: stable words appear as you speak, and the
final turn corrects them in place.

    ./prototypes/ime_plain_spike.py                 # corrections via uinput Backspace
    ./prototypes/ime_plain_spike.py --delete=im     # corrections via delete_surrounding_text
    plays once, then exits; add --repeat to replay on every focus change

Streaming rule (StableStreamer):
- a word is typed once it is identical in two consecutive partials and is not
  the last (still changing) word
- on the committed turn, diff against what was typed, delete back to the first
  differing character, type the rest
"""
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(1, os.path.dirname(HERE))

import ime_spike  # noqa: E402
from ime_spike import log  # noqa: E402

KEY_BACKSPACE = 14
# Ordering gap: commit_string travels over Wayland, Backspace over the kernel
# uinput device, so nothing orders the two. Give each a moment to land.
CHANNEL_GAP_S = 0.06


def word_prefix(a, b):
    """Common leading words of a and b."""
    out = []
    for x, y in zip(a.split(), b.split()):
        if x != y:
            break
        out.append(x)
    return out


class StableStreamer:
    def __init__(self, emit, delete_chars):
        self.emit = emit                # emit(text): type text at the cursor
        self.delete_chars = delete_chars  # delete_chars(str): delete those chars before the cursor
        self.typed = ""                 # text typed for the current turn
        self.prev = ""

    def on_partial(self, partial):
        stable = word_prefix(self.prev, partial)
        last_words = partial.split()
        if stable and len(stable) == len(last_words):
            stable = stable[:-1]        # never type the word still being spoken
        self.prev = partial
        target = "".join(w + " " for w in stable)
        if target.startswith(self.typed) and len(target) > len(self.typed):
            self.emit(target[len(self.typed):])
            self.typed = target
        # A stable prefix that later changes is left for the final commit to fix

    def on_final(self, final):
        final = final.strip() + " "
        n = 0
        while n < min(len(self.typed), len(final)) and self.typed[n] == final[n]:
            n += 1
        common = final[:n]
        wrong = self.typed[len(common):]
        if wrong:
            log(f"  correct: delete {wrong!r}, type {final[len(common):]!r}")
            self.delete_chars(wrong)
        if final[len(common):]:
            self.emit(final[len(common):])
        self.typed = ""
        self.prev = ""


DEMO = [
    (["I", "I scream", "I scream is", "Ice cream is my", "Ice cream is my favourite"],
     "Ice cream is my favourite."),
    (["Hello", "Hello world", "Hello world this", "Hello world this is", "Hello world this is a test"],
     "Hello world, this is a test."),
    (["Dobrý", "Dobrý den jak", "Dobrý den jak se", "Dobrý den jak se máš"],
     "Dobrý den, jak se máš?"),
    (["Příliš", "Příliš žluťoučký", "Příliš žluťoučký kůň", "Příliš žluťoučký kůň úpěl",
      "Příliš žluťoučký kůň úpěl ďábelské", "Příliš žluťoučký kůň úpěl ďábelské ódy"],
     "Příliš žluťoučký kůň úpěl ďábelské ódy."),
]


def make_play(delete_mode):
    kbd = None
    if delete_mode == "uinput":
        import uinput_keyboard
        uinput_keyboard._KEYS = uinput_keyboard._KEYS + (KEY_BACKSPACE,)
        kbd = uinput_keyboard.UInputKeyboard()

    def play(im, activation):
        def emit(text):
            im.commit_only(text)
            time.sleep(CHANNEL_GAP_S)

        def delete_chars(chars):
            if kbd:
                time.sleep(CHANNEL_GAP_S)
                for _ in chars:
                    kbd.press_combo(KEY_BACKSPACE)
                time.sleep(CHANNEL_GAP_S)
            else:
                im.delete_before(len(chars.encode()))

        for partials, final in DEMO:
            s = StableStreamer(emit, delete_chars)
            for p in partials:
                if im.activation != activation or not im.active:
                    log("  focus left the field mid-demo, aborting")
                    return
                s.on_partial(p)
                time.sleep(0.4)
            time.sleep(0.4)
            s.on_final(final)
            time.sleep(0.6)
        log("  demo done")

    return play


if __name__ == "__main__":
    mode = "im" if "--delete=im" in sys.argv else "uinput"
    log(f"Plain-text mode, corrections via {mode}")
    ime_spike.main(make_play(mode))
