"""Decode text files saved as UTF-8, UTF-16 or an older Windows code page."""
from __future__ import annotations

import codecs
import locale


def decode_text(data: bytes) -> str:
    """Return the file's text, or raise UnicodeError if it isn't text we can read."""
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return data.decode("utf-16")
    if b"\x00" in data:
        raise UnicodeError("The file contains binary data.")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        encoding = locale.getencoding()
        # Greek files are common on PCs set to Western European, where they would
        # decode without an error into the wrong letters.
        if codecs.lookup(encoding).name == "cp1252" and _is_mostly_greek(data):
            encoding = "cp1253"
        return data.decode(encoding)


def _is_mostly_greek(data: bytes) -> bool:
    letters = [char for char in data.decode("cp1253", errors="replace") if char.isalpha()]
    # Accented Latin text reads as a few Greek letters among mostly Latin ones.
    return sum("\u0370" <= char <= "\u03ff" for char in letters) > len(letters) / 2
