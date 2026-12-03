"""Read and encode worker-visible UTF-8 text without newline translation."""

from codecs import BOM_UTF8
from dataclasses import dataclass
from re import Pattern


def normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


@dataclass(frozen=True, slots=True)
class TextFile:
    text: str
    bom: bytes = b""
    line_ending: str = "\n"

    def encode(self, text: str) -> bytes:
        if not self.bom:
            # At the first byte, U+FEFF would introduce a BOM.
            text = text.lstrip("\ufeff")
        return self.bom + normalize_newlines(text).replace(
            "\n", self.line_ending
        ).encode("utf-8")


def decode_text(data: bytes) -> TextFile:
    """Decode a text file and record the BOM and predominant line ending."""
    if b"\0" in data:
        raise ValueError("Binary file contains a NUL byte")

    bom = BOM_UTF8 if data.startswith(BOM_UTF8) else b""
    text = data[len(bom) :].decode("utf-8")
    crlf = data.count(b"\r\n")
    newline_count = data.count(b"\n")
    lf = newline_count - crlf
    first_lf = data.find(b"\n")
    first_is_crlf = first_lf > 0 and data[first_lf - 1 : first_lf] == b"\r"
    line_ending = "\r\n" if crlf > lf or (crlf == lf and first_is_crlf) else "\n"
    return TextFile(normalize_newlines(text), bom, line_ending)


def utf8_prefix(text: str, limit: int) -> str:
    """Take at most limit bytes, ending at a complete UTF-8 character."""
    return text.encode("utf-8")[:limit].decode("utf-8", errors="ignore")


def numbered_outline(
    text: str, pattern: Pattern[str], *, max_chars: int | None = None
) -> str:
    """Number matching definitions, or show the start and end of the file."""
    lines = text.removesuffix("\n").split("\n") if text else []
    matches = [
        f"{number}: {line[:max_chars]}"
        for number, line in enumerate(lines, start=1)
        if pattern.search(line)
    ]
    if len(matches) >= 5:
        return "\n".join(matches)

    head = [
        f"{number}: {line[:max_chars]}"
        for number, line in enumerate(lines[:60], start=1)
    ]
    tail_start = max(len(head), len(lines) - 30)
    omitted = tail_start - len(head)
    if omitted:
        head.append(f"... {omitted} lines omitted ...")
    head.extend(
        f"{number}: {line[:max_chars]}"
        for number, line in enumerate(lines[tail_start:], start=tail_start + 1)
    )
    return "\n".join(head)
