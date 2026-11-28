#!/usr/bin/env python3
"""
Pure-Stdlib Animated Terminal GIF Renderer (`examples/render_demo_gif.py`).

Runs `bash examples/run_demo.sh` inside its isolated temporary workspace,
captures real stdout across all 5 timed beats (`[00-15s]` to `[70-90s]`),
and renders a crisp multi-frame `GIF89a` animation to `docs/assets/demo.gif`
using Python 3.11+ standard library only (zero third-party dependencies).
"""
from __future__ import annotations

import gzip
import os
from pathlib import Path
import re
import struct
import subprocess
import sys
import textwrap

REPO_ROOT = Path(__file__).resolve().parent.parent
DEMO_SCRIPT = REPO_ROOT / "examples" / "run_demo.sh"
DEFAULT_OUTPUT = REPO_ROOT / "docs" / "assets" / "demo.gif"

# Canvas geometry
WIDTH = 920
HEIGHT = 530
HEADER_HEIGHT = 40
FOOTER_HEIGHT = 50
BODY_TOP = HEADER_HEIGHT
BODY_BOTTOM = HEIGHT - FOOTER_HEIGHT
PAD_X = 24
PAD_Y = 16
CHAR_W = 8
CHAR_H = 16
LINE_H = 20
MAX_CHARS = (WIDTH - 2 * PAD_X) // CHAR_W  # 109 chars
MAX_LINES = (BODY_BOTTOM - BODY_TOP - 2 * PAD_Y) // LINE_H  # 20 lines

# Fixed 16-color indexed GIF palette (indices 0..15)
PALETTE: list[tuple[int, int, int]] = [
    (0x0D, 0x11, 0x17),  # 0: #0d1117 terminal background
    (0x16, 0x1B, 0x22),  # 1: #161b22 header/footer surface
    (0x30, 0x36, 0x3D),  # 2: #30363d border / hairline
    (0x21, 0x26, 0x2D),  # 3: #21262d track / badge bg
    (0x48, 0x4F, 0x58),  # 4: #484f58 dim text
    (0x8B, 0x94, 0x9E),  # 5: #8b949e muted text
    (0xE6, 0xED, 0xF3),  # 6: #e6edf3 crisp light text
    (0xFF, 0xFF, 0xFF),  # 7: #ffffff bright white
    (0x2D, 0xD4, 0xBF),  # 8: #2dd4bf accent teal
    (0x0F, 0x6B, 0x6E),  # 9: #0f6b6e deep teal badge
    (0x38, 0xBD, 0xF8),  # 10: #38bdf8 bright cyan
    (0xB4, 0x4C, 0x00),  # 11: #b44c00 human-gate amber fill
    (0xF5, 0x9E, 0x0B),  # 12: #f59e0b amber highlight text
    (0x3F, 0xB9, 0x50),  # 13: #3fb950 green success / dot
    (0xFF, 0x5F, 0x56),  # 14: #ff5f56 red window dot
    (0xFF, 0xBD, 0x2E),  # 15: #ffbd2e yellow window dot
]

IDX_BG = 0
IDX_SURFACE = 1
IDX_BORDER = 2
IDX_TRACK = 3
IDX_DIM = 4
IDX_MUTED = 5
IDX_TEXT = 6
IDX_WHITE = 7
IDX_TEAL = 8
IDX_DEEP_TEAL = 9
IDX_CYAN = 10
IDX_AMBER_FILL = 11
IDX_AMBER = 12
IDX_GREEN = 13
IDX_RED = 14
IDX_YELLOW = 15

BEAT_META = [
    ("00-15s", "Observe", "DEMO - SYNTHETIC", IDX_DEEP_TEAL),
    ("15-30s", "Learn", "DEMO - SYNTHETIC", IDX_DEEP_TEAL),
    ("30-50s", "Approve", "HUMAN GATE", IDX_AMBER_FILL),
    ("50-70s", "Route", "VERIFIED LIVE EVIDENCE", IDX_CYAN),
    ("70-90s", "Holdout", "DEMO + LIVE BASELINE", IDX_DEEP_TEAL),
]

# Compact 5x7 fallback font scaled to 8x16 if Linux console PSF fonts are unavailable
FALLBACK_5X7: dict[str, tuple[int, ...]] = {
    " ": (0, 0, 0, 0, 0, 0, 0),
    "!": (0x04, 0x04, 0x04, 0x04, 0x00, 0x04, 0x00),
    '"': (0x0A, 0x0A, 0x00, 0x00, 0x00, 0x00, 0x00),
    "#": (0x0A, 0x1F, 0x0A, 0x1F, 0x0A, 0x00, 0x00),
    "$": (0x04, 0x0F, 0x14, 0x0E, 0x05, 0x1E, 0x04),
    "%": (0x18, 0x19, 0x02, 0x04, 0x08, 0x13, 0x03),
    "&": (0x08, 0x14, 0x14, 0x08, 0x15, 0x12, 0x0D),
    "'": (0x04, 0x04, 0x00, 0x00, 0x00, 0x00, 0x00),
    "(": (0x02, 0x04, 0x08, 0x08, 0x08, 0x04, 0x02),
    ")": (0x08, 0x04, 0x02, 0x02, 0x02, 0x04, 0x08),
    "*": (0x00, 0x15, 0x0E, 0x1F, 0x0E, 0x15, 0x00),
    "+": (0x00, 0x04, 0x04, 0x1F, 0x04, 0x04, 0x00),
    ",": (0x00, 0x00, 0x00, 0x00, 0x04, 0x04, 0x08),
    "-": (0x00, 0x00, 0x00, 0x1F, 0x00, 0x00, 0x00),
    ".": (0x00, 0x00, 0x00, 0x00, 0x00, 0x04, 0x00),
    "/": (0x01, 0x01, 0x02, 0x04, 0x08, 0x10, 0x10),
    "0": (0x0E, 0x11, 0x13, 0x15, 0x19, 0x11, 0x0E),
    "1": (0x04, 0x0C, 0x04, 0x04, 0x04, 0x04, 0x0E),
    "2": (0x0E, 0x11, 0x01, 0x02, 0x04, 0x08, 0x1F),
    "3": (0x1F, 0x02, 0x04, 0x02, 0x01, 0x11, 0x0E),
    "4": (0x02, 0x06, 0x0A, 0x12, 0x1F, 0x02, 0x02),
    "5": (0x1F, 0x10, 0x1E, 0x01, 0x01, 0x11, 0x0E),
    "6": (0x06, 0x08, 0x10, 0x1E, 0x11, 0x11, 0x0E),
    "7": (0x1F, 0x01, 0x02, 0x04, 0x08, 0x08, 0x08),
    "8": (0x0E, 0x11, 0x11, 0x0E, 0x11, 0x11, 0x0E),
    "9": (0x0E, 0x11, 0x11, 0x0F, 0x01, 0x02, 0x0C),
    ":": (0x00, 0x04, 0x00, 0x00, 0x00, 0x04, 0x00),
    ";": (0x00, 0x04, 0x00, 0x00, 0x04, 0x04, 0x08),
    "<": (0x02, 0x04, 0x08, 0x10, 0x08, 0x04, 0x02),
    "=": (0x00, 0x00, 0x1F, 0x00, 0x1F, 0x00, 0x00),
    ">": (0x08, 0x04, 0x02, 0x01, 0x02, 0x04, 0x08),
    "?": (0x0E, 0x11, 0x01, 0x02, 0x04, 0x00, 0x04),
    "@": (0x0E, 0x11, 0x17, 0x15, 0x17, 0x10, 0x0E),
    "A": (0x0E, 0x11, 0x11, 0x1F, 0x11, 0x11, 0x11),
    "B": (0x1E, 0x11, 0x11, 0x1E, 0x11, 0x11, 0x1E),
    "C": (0x0E, 0x11, 0x10, 0x10, 0x10, 0x11, 0x0E),
    "D": (0x1C, 0x12, 0x11, 0x11, 0x11, 0x12, 0x1C),
    "E": (0x1F, 0x10, 0x10, 0x1E, 0x10, 0x10, 0x1F),
    "F": (0x1F, 0x10, 0x10, 0x1E, 0x10, 0x10, 0x10),
    "G": (0x0E, 0x11, 0x10, 0x17, 0x11, 0x11, 0x0F),
    "H": (0x11, 0x11, 0x11, 0x1F, 0x11, 0x11, 0x11),
    "I": (0x0E, 0x04, 0x04, 0x04, 0x04, 0x04, 0x0E),
    "J": (0x07, 0x02, 0x02, 0x02, 0x02, 0x12, 0x0C),
    "K": (0x11, 0x12, 0x14, 0x18, 0x14, 0x12, 0x11),
    "L": (0x10, 0x10, 0x10, 0x10, 0x10, 0x10, 0x1F),
    "M": (0x11, 0x1B, 0x15, 0x15, 0x11, 0x11, 0x11),
    "N": (0x11, 0x19, 0x15, 0x13, 0x11, 0x11, 0x11),
    "O": (0x0E, 0x11, 0x11, 0x11, 0x11, 0x11, 0x0E),
    "P": (0x1E, 0x11, 0x11, 0x1E, 0x10, 0x10, 0x10),
    "Q": (0x0E, 0x11, 0x11, 0x11, 0x15, 0x12, 0x0D),
    "R": (0x1E, 0x11, 0x11, 0x1E, 0x14, 0x12, 0x11),
    "S": (0x0E, 0x11, 0x10, 0x0E, 0x01, 0x11, 0x0E),
    "T": (0x1F, 0x04, 0x04, 0x04, 0x04, 0x04, 0x04),
    "U": (0x11, 0x11, 0x11, 0x11, 0x11, 0x11, 0x0E),
    "V": (0x11, 0x11, 0x11, 0x11, 0x11, 0x0A, 0x04),
    "W": (0x11, 0x11, 0x11, 0x15, 0x15, 0x1B, 0x11),
    "X": (0x11, 0x11, 0x0A, 0x04, 0x0A, 0x11, 0x11),
    "Y": (0x11, 0x11, 0x0A, 0x04, 0x04, 0x04, 0x04),
    "Z": (0x1F, 0x01, 0x02, 0x04, 0x08, 0x10, 0x1F),
    "[": (0x0E, 0x08, 0x08, 0x08, 0x08, 0x08, 0x0E),
    "\\": (0x10, 0x10, 0x08, 0x04, 0x02, 0x01, 0x01),
    "]": (0x0E, 0x02, 0x02, 0x02, 0x02, 0x02, 0x0E),
    "^": (0x04, 0x0A, 0x11, 0x00, 0x00, 0x00, 0x00),
    "_": (0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x1F),
    "`": (0x08, 0x04, 0x00, 0x00, 0x00, 0x00, 0x00),
    "a": (0x00, 0x00, 0x0E, 0x01, 0x0F, 0x11, 0x0F),
    "b": (0x10, 0x10, 0x1E, 0x11, 0x11, 0x11, 0x1E),
    "c": (0x00, 0x00, 0x0E, 0x11, 0x10, 0x11, 0x0E),
    "d": (0x01, 0x01, 0x0F, 0x11, 0x11, 0x11, 0x0F),
    "e": (0x00, 0x00, 0x0E, 0x11, 0x1F, 0x10, 0x0E),
    "f": (0x06, 0x08, 0x1E, 0x08, 0x08, 0x08, 0x08),
    "g": (0x00, 0x00, 0x0F, 0x11, 0x0F, 0x01, 0x0E),
    "h": (0x10, 0x10, 0x1E, 0x11, 0x11, 0x11, 0x11),
    "i": (0x04, 0x00, 0x0C, 0x04, 0x04, 0x04, 0x0E),
    "j": (0x02, 0x00, 0x06, 0x02, 0x02, 0x12, 0x0C),
    "k": (0x10, 0x10, 0x12, 0x14, 0x18, 0x14, 0x12),
    "l": (0x0C, 0x04, 0x04, 0x04, 0x04, 0x04, 0x0E),
    "m": (0x00, 0x00, 0x1A, 0x15, 0x15, 0x11, 0x11),
    "n": (0x00, 0x00, 0x1E, 0x11, 0x11, 0x11, 0x11),
    "o": (0x00, 0x00, 0x0E, 0x11, 0x11, 0x11, 0x0E),
    "p": (0x00, 0x00, 0x1E, 0x11, 0x1E, 0x10, 0x10),
    "q": (0x00, 0x00, 0x0F, 0x11, 0x0F, 0x01, 0x01),
    "r": (0x00, 0x00, 0x16, 0x19, 0x10, 0x10, 0x10),
    "s": (0x00, 0x00, 0x0F, 0x10, 0x0E, 0x01, 0x1E),
    "t": (0x08, 0x08, 0x1E, 0x08, 0x08, 0x09, 0x06),
    "u": (0x00, 0x00, 0x11, 0x11, 0x11, 0x11, 0x0F),
    "v": (0x00, 0x00, 0x11, 0x11, 0x11, 0x0A, 0x04),
    "w": (0x00, 0x00, 0x11, 0x11, 0x15, 0x15, 0x0A),
    "x": (0x00, 0x00, 0x11, 0x0A, 0x04, 0x0A, 0x11),
    "y": (0x00, 0x00, 0x11, 0x11, 0x0F, 0x01, 0x0E),
    "z": (0x00, 0x00, 0x1F, 0x02, 0x04, 0x08, 0x1F),
    "{": (0x02, 0x04, 0x04, 0x08, 0x04, 0x04, 0x02),
    "|": (0x04, 0x04, 0x04, 0x04, 0x04, 0x04, 0x04),
    "}": (0x08, 0x04, 0x04, 0x02, 0x04, 0x04, 0x08),
    "~": (0x00, 0x00, 0x08, 0x15, 0x02, 0x00, 0x00),
}


def load_bitmap_font() -> dict[str, list[int]]:
    """Load an 8x16 glyph map from Linux PSF fonts if present, else fallback 5x7->8x16."""
    candidates = [
        Path("/usr/share/consolefonts/Lat15-Terminus16.psf.gz"),
        Path("/usr/share/consolefonts/Uni2-Terminus16.psf.gz"),
        Path("/usr/share/consolefonts/Lat15-VGA16.psf.gz"),
        Path("/usr/share/consolefonts/Uni1-VGA16.psf.gz"),
    ]
    for path in candidates:
        if not path.is_file():
            continue
        try:
            raw = gzip.decompress(path.read_bytes())
            glyphs = _parse_psf_font(raw)
            if glyphs and "A" in glyphs and "0" in glyphs:
                return glyphs
        except (OSError, ValueError, struct.error):
            continue

    fallback: dict[str, list[int]] = {}
    for ch, rows in FALLBACK_5X7.items():
        scaled = [0, 0]
        for r in rows:
            # Map 5-bit row into 8px cleanly (1px pad + 5px glyph + 2px pad)
            b = (r & 0x1F) << 2
            scaled.append(b)
            scaled.append(b)
        fallback[ch] = scaled[:16]
    return fallback


def _parse_psf_font(data: bytes) -> dict[str, list[int]]:
    """Parse PSF1 or PSF2 bitmap font bytes into a char -> 16-row uint8 map."""
    if len(data) < 4:
        return {}

    if data[:2] == b"\x36\x04":
        mode = data[2]
        charsize = data[3]
        if charsize != 16:
            return {}
        num_glyphs = 512 if (mode & 0x01) else 256
        offset = 4
        glyph_table = [list(data[offset + i * 16 : offset + (i + 1) * 16]) for i in range(num_glyphs)]
        unicode_off = offset + num_glyphs * 16
        mapping: dict[str, list[int]] = {}
        if (mode & 0x02 or mode & 0x04) and unicode_off < len(data):
            idx = 0
            pos = unicode_off
            while pos + 2 <= len(data) and idx < num_glyphs:
                val = struct.unpack_from("<H", data, pos)[0]
                pos += 2
                if val == 0xFFFF:
                    idx += 1
                elif val == 0xFFFE:
                    # Skip combining sequence up to 0xFFFF
                    while pos + 2 <= len(data):
                        v2 = struct.unpack_from("<H", data, pos)[0]
                        pos += 2
                        if v2 == 0xFFFF:
                            idx += 1
                            break
                elif 0x20 <= val <= 0x7E or val in (0x2022, 0x2014, 0x2013, 0x2192):
                    mapping.setdefault(chr(val), glyph_table[idx])
        else:
            for code in range(0x20, 0x7F):
                mapping[chr(code)] = glyph_table[code]
        return mapping

    if data[:4] == b"\x72\xb5\x4a\x86" and len(data) >= 32:
        _ver, hdr_size, flags, length, charsize, height, width = struct.unpack_from("<IIIIIII", data, 4)
        if height != 16 or width != 8 or charsize != 16:
            return {}
        glyph_table = [list(data[hdr_size + i * 16 : hdr_size + (i + 1) * 16]) for i in range(length)]
        mapping = {}
        if flags & 0x01:
            pos = hdr_size + length * 16
            idx = 0
            while pos < len(data) and idx < length:
                end = data.find(b"\xff", pos)
                if end == -1:
                    break
                entry = data[pos:end]
                pos = end + 1
                if b"\xfe" in entry:
                    entry = entry.split(b"\xfe", 1)[0]
                try:
                    decoded = entry.decode("utf-8", errors="ignore")
                except UnicodeDecodeError:
                    decoded = ""
                for ch in decoded:
                    if 0x20 <= ord(ch) <= 0x7E or ch in ("•", "—", "–", "→"):
                        mapping.setdefault(ch, glyph_table[idx])
                idx += 1
        else:
            for code in range(0x20, min(0x7F, length)):
                mapping[chr(code)] = glyph_table[code]
        return mapping

    return {}


class Canvas:
    """Indexed-palette 2D pixel buffer with crisp rectangle, circle, and text drawing."""

    def __init__(self, width: int, height: int, font: dict[str, list[int]]) -> None:
        self.width = width
        self.height = height
        self.font = font
        self.buf = bytearray([IDX_BG] * (width * height))

    def fill_rect(self, x: int, y: int, w: int, h: int, color: int) -> None:
        x0 = max(0, x)
        y0 = max(0, y)
        x1 = min(self.width, x + w)
        y1 = min(self.height, y + h)
        if x1 <= x0 or y1 <= y0:
            return
        row_bytes = bytes([color]) * (x1 - x0)
        for yy in range(y0, y1):
            start = yy * self.width + x0
            self.buf[start : start + (x1 - x0)] = row_bytes

    def stroke_rect(self, x: int, y: int, w: int, h: int, color: int) -> None:
        self.fill_rect(x, y, w, 1, color)
        self.fill_rect(x, y + h - 1, w, 1, color)
        self.fill_rect(x, y, 1, h, color)
        self.fill_rect(x + w - 1, y, 1, h, color)

    def fill_circle(self, cx: int, cy: int, r: int, color: int) -> None:
        r2 = r * r
        for dy in range(-r, r + 1):
            yy = cy + dy
            if not (0 <= yy < self.height):
                continue
            for dx in range(-r, r + 1):
                xx = cx + dx
                if 0 <= xx < self.width and dx * dx + dy * dy <= r2:
                    self.buf[yy * self.width + xx] = color

    def draw_text(self, x: int, y: int, text: str, color: int) -> None:
        cx = x
        for ch in text:
            if cx + CHAR_W > self.width - 8:
                break
            rows = self.font.get(ch)
            if rows is None:
                fallback_ch = {"•": "*", "—": "-", "–": "-", "→": ">"}.get(ch, " ")
                rows = self.font.get(fallback_ch)
            if rows is not None:
                for row_idx, bits in enumerate(rows):
                    yy = y + row_idx
                    if not (0 <= yy < self.height):
                        continue
                    row_off = yy * self.width + cx
                    for bit in range(8):
                        if bits & (0x80 >> bit):
                            self.buf[row_off + bit] = color
            cx += CHAR_W

    def clone_bytes(self) -> bytes:
        return bytes(self.buf)


def lzw_compress_gif(indices: bytes, min_code_size: int = 4) -> bytes:
    """Compress indexed pixel bytes into a GIF89a variable-bit-width LZW stream."""
    clear_code = 1 << min_code_size
    eoi_code = clear_code + 1
    code_size = min_code_size + 1
    next_code = eoi_code + 1
    table: dict[tuple[int, int], int] = {}

    bit_buf = 0
    bit_len = 0
    out = bytearray()

    def write_code(code: int, width: int) -> None:
        nonlocal bit_buf, bit_len
        bit_buf |= code << bit_len
        bit_len += width
        while bit_len >= 8:
            out.append(bit_buf & 0xFF)
            bit_buf >>= 8
            bit_len -= 8

    write_code(clear_code, code_size)
    if not indices:
        write_code(eoi_code, code_size)
        if bit_len > 0:
            out.append(bit_buf & 0xFF)
        return bytes(out)

    prefix = indices[0]
    for pix in indices[1:]:
        key = (prefix, pix)
        hit = table.get(key)
        if hit is not None:
            prefix = hit
        else:
            write_code(prefix, code_size)
            if next_code < 4096:
                table[key] = next_code
                next_code += 1
                if next_code > (1 << code_size) and code_size < 12:
                    code_size += 1
            else:
                write_code(clear_code, code_size)
                table.clear()
                code_size = min_code_size + 1
                next_code = eoi_code + 1
            prefix = pix

    write_code(prefix, code_size)
    write_code(eoi_code, code_size)
    if bit_len > 0:
        out.append(bit_buf & 0xFF)
    return bytes(out)


def encode_gif_subblocks(payload: bytes) -> bytes:
    """Wrap GIF image stream bytes in <=255-byte sub-blocks + zero terminator."""
    chunks = bytearray()
    for off in range(0, len(payload), 255):
        block = payload[off : off + 255]
        chunks.append(len(block))
        chunks.extend(block)
    chunks.append(0)
    return bytes(chunks)


def build_animated_gif(frames: list[tuple[bytes, int]]) -> bytes:
    """Encode a list of full-frame `(pixel_bytes, delay_cs)` tuples into `GIF89a`."""
    buf = bytearray()
    buf.extend(b"GIF89a")
    # Global color table flag=1, 8-bit res=7, sort=0, size=3 (16 colors) -> 0xF3
    buf.extend(struct.pack("<HHBBB", WIDTH, HEIGHT, 0xF3, IDX_BG, 0))
    for r, g, b in PALETTE:
        buf.extend((r, g, b))
    # Netscape 2.0 infinite loop application extension
    buf.extend(b"\x21\xFF\x0BNETSCAPE2.0\x03\x01\x00\x00\x00")

    prev_frame: bytes | None = None
    for idx, (frame_bytes, delay_cs) in enumerate(frames):
        if prev_frame is None:
            x0, y0, fw, fh = 0, 0, WIDTH, HEIGHT
            sub_pixels = frame_bytes
            disposal = 2
        else:
            # Find tight dirty bounding rectangle to minimize GIF file size
            min_x, min_y = WIDTH, HEIGHT
            max_x, max_y = -1, -1
            for y in range(HEIGHT):
                row_s = y * WIDTH
                row_e = row_s + WIDTH
                if frame_bytes[row_s:row_e] != prev_frame[row_s:row_e]:
                    if y < min_y:
                        min_y = y
                    if y > max_y:
                        max_y = y
                    for x in range(WIDTH):
                        if frame_bytes[row_s + x] != prev_frame[row_s + x]:
                            if x < min_x:
                                min_x = x
                            if x > max_x:
                                max_x = x
            if max_x < min_x:
                x0, y0, fw, fh = 0, 0, 1, 1
                sub_pixels = bytes([frame_bytes[0]])
            else:
                x0, y0 = min_x, min_y
                fw, fh = max_x - min_x + 1, max_y - min_y + 1
                cropped = bytearray(fw * fh)
                for dy in range(fh):
                    src = (y0 + dy) * WIDTH + x0
                    cropped[dy * fw : (dy + 1) * fw] = frame_bytes[src : src + fw]
                sub_pixels = bytes(cropped)
            disposal = 1  # Keep previous frame intact outside dirty rectangle

        buf.extend(struct.pack("<BBBBHBB", 0x21, 0xF9, 4, (disposal & 0x07) << 2, delay_cs, 0, 0))
        buf.extend(struct.pack("<BHHHHB", 0x2C, x0, y0, fw, fh, 0))
        buf.append(4)  # LZW minimum code size = 4 for 16-color palette
        compressed = lzw_compress_gif(sub_pixels, min_code_size=4)
        buf.extend(encode_gif_subblocks(compressed))
        prev_frame = frame_bytes

    buf.append(0x3B)  # GIF trailer
    return bytes(buf)


def run_demo_capture() -> str:
    """Execute `examples/run_demo.sh` live in an isolated environment and return stdout."""
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"AGY_DISABLE_HOOKS", "AGY_ROUTING_POLICY_PATH", "AGY_PRIVATE_DIR", "AGY_CLI_HOME"}
    }
    proc = subprocess.run(
        ["bash", str(DEMO_SCRIPT)],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=90,
        check=True,
    )
    return proc.stdout


def normalize_for_terminal(line: str) -> str:
    """Normalize ephemeral temp paths and unicode dashes for crisp 8x16 rendering."""
    cleaned = re.sub(r"/tmp/agy-demo\.[A-Za-z0-9]+", "/tmp/agy-demo.demo", line)
    cleaned = cleaned.replace("—", "-").replace("–", "-").replace("→", "->").replace("•", "*")
    return cleaned


def color_for_line(line: str) -> int:
    """Assign semantic terminal color index from real demo stdout line content."""
    stripped = line.strip()
    if not stripped:
        return IDX_TEXT
    if stripped.startswith("===="):
        return IDX_TEAL
    if stripped.startswith("[00-15s]") or stripped.startswith("[15-30s]") or stripped.startswith("[30-50s]") or stripped.startswith("[50-70s]") or stripped.startswith("[70-90s]"):
        return IDX_TEAL
    if "Step 3b:" in stripped or "Staged candidate" in stripped or "Human-refined rule" in stripped:
        return IDX_AMBER
    if stripped.startswith(">") or stripped.startswith("[") and "]" in stripped[:22] and not stripped.startswith("[1]"):
        return IDX_CYAN
    if "force_ask" in stripped or '"decision": "ask"' in stripped or "friction_ratio=" in stripped:
        return IDX_AMBER
    if '"decision": "allow"' in stripped or "status=PASS" in stripped or "Overall: PASS" in stripped or "Successfully promoted" in stripped or "|  1.000" in stripped or "15/15" in stripped or "5/5" in stripped:
        return IDX_GREEN
    if stripped.startswith("---") or stripped.startswith("# ") or stripped.startswith("Rule:") or stripped.startswith("Raw input:"):
        return IDX_MUTED
    if '"calibrated": true' in stripped or '"primary_model"' in stripped or "Selected primary model:" in stripped:
        return IDX_GREEN
    return IDX_TEXT


def parse_beats(stdout: str) -> list[list[tuple[str, int]]]:
    """Split real stdout into 5 beat line lists with wrapped colorized `(text, color_idx)` tuples."""
    raw_lines = stdout.splitlines()
    beat_indices: list[int] = []
    beat_pattern = re.compile(r"^\s*\[(00-15s|15-30s|30-50s|50-70s|70-90s)\]")
    for idx, line in enumerate(raw_lines):
        normalized = normalize_for_terminal(line)
        if beat_pattern.search(normalized):
            # Include the preceding ==== separator line if present
            start_idx = idx - 1 if idx > 0 and raw_lines[idx - 1].startswith("====") else idx
            beat_indices.append(start_idx)

    if len(beat_indices) != 5:
        raise RuntimeError(f"Expected 5 demo beats in stdout, found {len(beat_indices)}")

    beats: list[list[tuple[str, int]]] = []
    for b_idx, start in enumerate(beat_indices):
        end = beat_indices[b_idx + 1] if b_idx + 1 < len(beat_indices) else len(raw_lines)
        block_lines: list[tuple[str, int]] = []
        for raw in raw_lines[start:end]:
            norm = normalize_for_terminal(raw)
            if norm.startswith("Demo complete."):
                continue
            color = color_for_line(norm)
            if not norm:
                block_lines.append(("", color))
                continue
            wrapped = textwrap.wrap(norm, width=MAX_CHARS, break_long_words=True, subsequent_indent="    ")
            for w_line in wrapped:
                block_lines.append((w_line, color))
        # Trim trailing blank lines
        while block_lines and not block_lines[-1][0]:
            block_lines.pop()
        beats.append(block_lines)
    return beats


def render_frame(
    font: dict[str, list[int]],
    beat_idx: int,
    visible_lines: list[tuple[str, int]],
    progress_frac: float,
) -> bytes:
    """Render one complete terminal window frame at `beat_idx` and line slice."""
    canvas = Canvas(WIDTH, HEIGHT, font)

    # Outer border
    canvas.stroke_rect(0, 0, WIDTH, HEIGHT, IDX_BORDER)

    # Window header bar
    canvas.fill_rect(1, 1, WIDTH - 2, HEADER_HEIGHT - 1, IDX_SURFACE)
    canvas.fill_rect(1, HEADER_HEIGHT - 1, WIDTH - 2, 1, IDX_BORDER)
    canvas.fill_circle(22, 20, 6, IDX_RED)
    canvas.fill_circle(42, 20, 6, IDX_YELLOW)
    canvas.fill_circle(62, 20, 6, IDX_GREEN)
    canvas.draw_text(88, 12, "bash examples/run_demo.sh  (/tmp/agy-demo.isolated)", IDX_MUTED)

    timestamp, _label, badge_text, badge_color = BEAT_META[beat_idx]
    badge_pad = 12
    badge_w = len(badge_text) * CHAR_W + 2 * badge_pad
    badge_x = WIDTH - 16 - badge_w
    canvas.fill_rect(badge_x, 8, badge_w, 24, badge_color)
    text_color = IDX_BG if badge_color in (IDX_CYAN, IDX_TEAL) else IDX_WHITE
    canvas.draw_text(badge_x + badge_pad, 12, badge_text, text_color)

    # Terminal body lines (tail-scrolled if longer than MAX_LINES)
    display_lines = visible_lines[-MAX_LINES:]
    y = BODY_TOP + PAD_Y
    for line_text, line_color in display_lines:
        if line_text:
            canvas.draw_text(PAD_X, y, line_text, line_color)
        y += LINE_H

    # Blinking cursor cue after last visible line
    if display_lines and len(display_lines) < MAX_LINES:
        canvas.fill_rect(PAD_X, y + 2, 8, 14, IDX_TEAL)

    # Bottom timeline progress footer
    canvas.fill_rect(1, BODY_BOTTOM, WIDTH - 2, FOOTER_HEIGHT - 1, IDX_SURFACE)
    canvas.fill_rect(1, BODY_BOTTOM, WIDTH - 2, 1, IDX_BORDER)

    track_x = PAD_X
    track_w = WIDTH - 2 * PAD_X
    track_y = BODY_BOTTOM + 10
    canvas.fill_rect(track_x, track_y, track_w, 6, IDX_TRACK)
    fill_w = max(8, min(track_w, int(track_w * progress_frac)))
    bar_color = IDX_AMBER if beat_idx == 2 else (IDX_CYAN if beat_idx == 3 else IDX_TEAL)
    canvas.fill_rect(track_x, track_y, fill_w, 6, bar_color)

    # Five evenly spaced beat markers along bottom strip
    col_w = track_w // 5
    for idx, (ts, short_label, _btxt, _bcol) in enumerate(BEAT_META):
        mx = track_x + idx * col_w
        marker_text = f"[{ts}] {short_label}"
        if idx == beat_idx:
            m_color = IDX_AMBER if idx == 2 else (IDX_CYAN if idx == 3 else IDX_TEAL)
        elif idx < beat_idx:
            m_color = IDX_MUTED
        else:
            m_color = IDX_DIM
        canvas.draw_text(mx, BODY_BOTTOM + 24, marker_text[: (col_w // CHAR_W) - 1], m_color)

    return canvas.clone_bytes()


def build_demo_frames(beats: list[list[tuple[str, int]]], font: dict[str, list[int]]) -> list[tuple[bytes, int]]:
    """Generate staged reveal frames across all 5 beats captured from stdout."""
    frames: list[tuple[bytes, int]] = []
    for b_idx, lines in enumerate(beats):
        total = len(lines)
        # Split reveal into 3-4 smooth progressive chunks ending on full beat hold
        step_counts = sorted({min(total, max(3, int(total * f))) for f in (0.28, 0.56, 0.82)} | {total})
        for step_pos, count in enumerate(step_counts):
            is_last = step_pos == len(step_counts) - 1
            frac = (b_idx + ((step_pos + 1) / len(step_counts))) / 5.0
            delay_cs = 260 if is_last else 45
            frame_bytes = render_frame(font, b_idx, lines[:count], frac)
            frames.append((frame_bytes, delay_cs))
    return frames


def main() -> int:
    out_path = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_OUTPUT
    out_path.parent.mkdir(parents=True, exist_ok=True)

    stdout = run_demo_capture()
    beats = parse_beats(stdout)
    font = load_bitmap_font()
    frames = build_demo_frames(beats, font)
    gif_bytes = build_animated_gif(frames)
    out_path.write_bytes(gif_bytes)

    size_kb = len(gif_bytes) / 1024.0
    print(f"Rendered {len(frames)} frames -> {out_path} ({size_kb:.1f} KB)")
    if not gif_bytes.startswith(b"GIF89a") or len(frames) < 2 or len(gif_bytes) >= 1_500_000:
        raise RuntimeError("Generated GIF failed size/frame/header validation")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
