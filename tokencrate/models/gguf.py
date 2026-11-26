"""Read the head of a GGUF file: its metadata and the names of its tensors.

`weights draft` reads a file's head over HTTP to set `mtp` and to name
the architecture. The layout is GGUF version 2 and 3 (ggml's `gguf.h`):
the magic, the version, the tensor count, the metadata count, the
metadata key-value pairs, then one info record per tensor. Reading stops
after the tensor infos and never goes past `limit` bytes. The head is
remote input, so a length is checked against what is left of the limit
before anything is read for it, and every loop consumes bytes, which
bounds it by the limit too.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import BinaryIO

MAGIC = b"GGUF"
VERSIONS = (2, 3)
# The scalar metadata types by their GGUF type id, as struct formats.
SCALARS = {0: "<B", 1: "<b", 2: "<H", 3: "<h", 4: "<I", 5: "<i", 6: "<f", 7: "<?", 10: "<Q", 11: "<q", 12: "<d"}
STRING, ARRAY = 8, 9
# ggml tensors have at most four dimensions; anything past this is not a GGUF file.
MAX_DIMENSIONS = 8
# Arrays of arrays exist in the format; nesting past this is not a real file.
MAX_NESTING = 4
CHUNK = 64 * 1024


class HeaderError(ValueError):
    """The bytes are not a readable GGUF head within the limit."""


@dataclass(frozen=True)
class Header:
    version: int
    tensor_count: int
    # Scalar and string values; arrays (the tokenizer's vocabulary and the
    # like) are read past, not kept.
    metadata: dict[str, object]
    # The names of the tensors described in this file. A split GGUF lists
    # in each part only the tensors that part holds.
    tensor_names: tuple[str, ...]


class Stream:
    def __init__(self, handle: BinaryIO, limit: int) -> None:
        self.handle = handle
        self.limit = limit
        self.left = limit
        self.buffer = bytearray()

    def read(self, size: int) -> bytes:
        if size > self.left:
            raise HeaderError(f"the header does not fit in its first {self.limit} bytes")
        while len(self.buffer) < size:
            chunk = self.handle.read(max(CHUNK, size - len(self.buffer)))
            if not chunk:
                raise HeaderError("the file ends inside its header")
            self.buffer += chunk
        data = bytes(self.buffer[:size])
        del self.buffer[:size]
        self.left -= size
        return data

    def unpack(self, fmt: str):
        return struct.unpack(fmt, self.read(struct.calcsize(fmt)))[0]

    def string(self) -> str:
        return self.read(self.unpack("<Q")).decode("utf-8", "replace")

    def value(self, kind: int, depth: int = 0) -> object:
        """A scalar or string value; None after reading past an array."""
        if kind in SCALARS:
            return self.unpack(SCALARS[kind])
        if kind == STRING:
            return self.string()
        if kind != ARRAY:
            raise HeaderError(f"unknown metadata type {kind}")
        if depth >= MAX_NESTING:
            raise HeaderError("arrays nested too deep")
        element, count = self.unpack("<I"), self.unpack("<Q")
        if element in SCALARS:
            self.read(count * struct.calcsize(SCALARS[element]))
        else:
            for _ in range(count):
                self.value(element, depth + 1)
        return None


def read_header(handle: BinaryIO, limit: int) -> Header:
    """The head of the GGUF file `handle` starts at, from its first `limit` bytes at most."""
    stream = Stream(handle, limit)
    if stream.read(4) != MAGIC:
        raise HeaderError("not a GGUF file")
    version = stream.unpack("<I")
    if version not in VERSIONS:
        raise HeaderError(f"unsupported GGUF version {version}")
    tensor_count, pairs = stream.unpack("<Q"), stream.unpack("<Q")
    metadata: dict[str, object] = {}
    for _ in range(pairs):
        key = stream.string()
        value = stream.value(stream.unpack("<I"))
        if value is not None:
            metadata[key] = value
    names = []
    for _ in range(tensor_count):
        names.append(stream.string())
        dimensions = stream.unpack("<I")
        if dimensions > MAX_DIMENSIONS:
            raise HeaderError(f"a tensor with {dimensions} dimensions")
        # The dimensions, the type, and the data offset.
        stream.read(8 * dimensions + 4 + 8)
    return Header(version, tensor_count, metadata, tuple(names))
