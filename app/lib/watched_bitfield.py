"""Stremio's zlib-compressed, anchored watched-video bitmap."""

import zlib
from base64 import b64decode, b64encode
from binascii import Error as Base64Error
from dataclasses import dataclass


class InvalidWatchedField(ValueError):
    pass


@dataclass(frozen=True)
class WatchedField:
    anchor: str
    length: int
    values: bytes


def parse(value: str, video_count: int) -> WatchedField:
    max_output = (video_count + 7) // 8 + 1024
    if not isinstance(value, str) or len(value) > 2 * (max_output + 128):
        raise InvalidWatchedField()
    parts = value.rsplit(":", 2)
    if len(parts) != 3:
        raise InvalidWatchedField()
    anchor, length, encoded = parts
    if not anchor or not length.isascii() or not length.isdecimal() or not 1 <= len(length) <= 10:
        raise InvalidWatchedField()
    decoder = zlib.decompressobj()
    try:
        values = decoder.decompress(b64decode(encoded, validate=True), max_output + 1)
    except (Base64Error, zlib.error):
        raise InvalidWatchedField() from None
    if not decoder.eof or decoder.unused_data or decoder.unconsumed_tail or len(values) > max_output:
        raise InvalidWatchedField()
    return WatchedField(anchor, int(length), values)


def _has_bit(values: bytes | bytearray, index: int) -> bool:
    return 0 <= index < len(values) * 8 and bool(values[index // 8] & (1 << (index % 8)))


def _set_bit(values: bytearray, index: int) -> None:
    values[index // 8] |= 1 << (index % 8)


def construct_with_videos(field: WatchedField, videos: list[str], *, for_write: bool = False) -> bytearray:
    count = len(videos)
    width = (count + 7) // 8
    try:
        offset = field.length - videos.index(field.anchor) - 1
    except ValueError:
        if for_write:
            raise InvalidWatchedField() from None
        return bytearray(width)
    if not offset:
        if for_write and any(_has_bit(field.values, bit) for bit in range(count, len(field.values) * 8)):
            raise InvalidWatchedField()
        return bytearray(field.values.ljust(width, b"\0"))
    values = bytearray(width)
    for previous in range(len(field.values) * 8):
        if not _has_bit(field.values, previous):
            continue
        target = previous - offset
        if 0 <= target < count:
            _set_bit(values, target)
        elif for_write:
            raise InvalidWatchedField()
    return values


def serialize(values: bytes | bytearray, videos: list[str]) -> str:
    last = next((index for index in range(len(videos) - 1, -1, -1) if _has_bit(values, index)), 0)
    anchor = videos[last] if videos else "undefined"
    return f"{anchor}:{last + 1}:{b64encode(zlib.compress(values)).decode('ascii')}"


def add_watched(value, videos: list[str], start: int, end: int) -> str | None:
    if not 0 <= start < end <= len(videos):
        raise InvalidWatchedField()
    values = (
        bytearray((len(videos) + 7) // 8) if value is None or value == ""
        else construct_with_videos(parse(value, len(videos)), videos, for_write=True)
    )
    previous = bytes(values)
    for index in range(start, end):
        _set_bit(values, index)
    return serialize(values, videos) if values != previous else None
