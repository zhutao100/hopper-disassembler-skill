#!/usr/bin/env python3
"""Bounded arm64 Mach-O pattern matching, address references, and patch plans."""

import argparse
import json
import struct
from bisect import bisect_right
from dataclasses import dataclass
from pathlib import Path

from macho_address_map import parse_file


@dataclass(frozen=True)
class Pattern:
    words: tuple[tuple[int, int], ...]

    @classmethod
    def parse(cls, text: str):
        """Words are VALUE[/MASK] in hex; ? matches one instruction."""
        words = []
        for token in text.split():
            if token == "?":
                words.append((0, 0))
            else:
                value, _, mask = token.partition("/")
                words.append((int(value, 16), int(mask, 16) if mask else 0xFFFFFFFF))
        if not words:
            raise ValueError("empty instruction pattern")
        return cls(tuple(words))


def signed(value: int, bits: int) -> int:
    return value - (1 << bits) if value & (1 << (bits - 1)) else value


def branch(source: int, target: int) -> bytes:
    delta = target - source
    if delta % 4 or not -(1 << 27) <= delta < (1 << 27):
        raise ValueError("unaligned or out-of-range arm64 branch")
    return struct.pack("<I", 0x14000000 | ((delta // 4) & 0x3FFFFFF))


def adrp(register: int, source: int, target: int) -> int:
    delta = ((target & ~0xFFF) - (source & ~0xFFF)) // 4096
    if not -(1 << 20) <= delta < (1 << 20):
        raise ValueError("out-of-range ADRP")
    immediate = delta & 0x1FFFFF
    return 0x90000000 | ((immediate & 3) << 29) | ((immediate >> 2) << 5) | register


def exported_symbols(blob: bytes, base: int) -> list[tuple[str, int]]:
    def uleb(offset):
        value, shift = 0, 0
        while offset < len(blob) and shift < 64:
            byte = blob[offset]
            offset += 1
            value |= (byte & 0x7F) << shift
            if not byte & 0x80:
                return value, offset
            shift += 7
        raise ValueError("invalid export-trie ULEB128")

    result, pending = [], [(0, "", frozenset())]
    visited = 0
    while pending:
        node, prefix, ancestors = pending.pop()
        if node in ancestors or visited > len(blob) * 2:
            raise ValueError("cyclic or excessive export trie")
        visited += 1
        terminal_size, position = uleb(node)
        children = position + terminal_size
        if children >= len(blob):
            raise ValueError("export-trie node exceeds its data")
        if terminal_size:
            flags, position = uleb(position)
            if not flags & 8:
                address, position = uleb(position)
                if position > children:
                    raise ValueError("export-trie terminal exceeds its node")
                result.append((prefix, address if flags & 3 == 2 else base + address))
        count, position = blob[children], children + 1
        for _ in range(count):
            end = blob.find(b"\0", position)
            if end < 0:
                raise ValueError("unterminated export-trie edge")
            edge = blob[position:end].decode("utf-8")
            target, position = uleb(end + 1)
            pending.append((target, prefix + edge, ancestors | {node}))
    return result


class Image:
    def __init__(self, path: Path, arch: str = "arm64"):
        self.path = Path(path)
        self.data = self.path.read_bytes()
        self.fat, slices = parse_file(self.path)
        selected = [s for s in slices if s.arch == arch]
        if len(selected) != 1 or selected[0].bits != 64 or selected[0].endian != "little":
            raise ValueError(f"expected one little-endian 64-bit {arch} slice")
        self.slice = selected[0]
        if self.slice.warnings:
            raise ValueError("; ".join(self.slice.warnings))
        self.sections = [s for seg in self.slice.segments for s in seg.sections]
        self.text = self.section("__text")
        self.base = next(s.vmaddr for s in self.slice.segments if s.name == "__TEXT")
        self._functions = None
        self._formats = None
        self._symbols = None

    def section(self, name: str):
        matches = [s for s in self.sections if s.sectname == name]
        if len(matches) != 1:
            raise ValueError(f"expected one {name} section, found {len(matches)}")
        return matches[0]

    def offset(self, address: int) -> int:
        for segment in self.slice.segments:
            offset = segment.address_to_offset(address)
            if offset is not None:
                return self.slice.offset + offset
        raise ValueError(f"address has no file bytes: {address:#x}")

    def read(self, address: int, size: int) -> bytes:
        offset = self.offset(address)
        self.offset(address + size - 1)
        return self.data[offset : offset + size]

    def word(self, address: int) -> int:
        return struct.unpack("<I", self.read(address, 4))[0]

    def commands(self):
        start = self.slice.offset
        count = struct.unpack_from("<I", self.data, start + 16)[0]
        position = start + 32
        for _ in range(count):
            command, size = struct.unpack_from("<II", self.data, position)
            yield command, self.data[position : position + size]
            position += size

    def symbol(self, name: str) -> int:
        """Resolve one defined address from LC_SYMTAB and the dyld export trie."""
        if self._symbols is None:
            command = next((raw for cmd, raw in self.commands() if cmd == 2), None)
            symbols = {}
            if command is not None:
                symoff, count, stroff, size = struct.unpack_from("<IIII", command, 8)
                if symoff + count * 16 > self.slice.size or stroff + size > self.slice.size:
                    raise ValueError("symbol table exceeds the selected slice")
                strings = self.data[self.slice.offset + stroff : self.slice.offset + stroff + size]
                for index in range(count):
                    string, kind, _, _, address = struct.unpack_from(
                        "<IBBHQ", self.data, self.slice.offset + symoff + index * 16
                    )
                    if kind & 0xE0 or kind & 0x0E != 0x0E:
                        continue
                    end = strings.find(b"\0", string)
                    if string >= size or end < 0:
                        raise ValueError("invalid symbol string offset")
                    symbol = strings[string:end].decode("utf-8")
                    symbols.setdefault(symbol, set()).add(address)
            export_range = None
            for cmd, raw in self.commands():
                if cmd == 0x80000033:
                    export_range = struct.unpack_from("<II", raw, 8)
                    break
                if cmd in (0x22, 0x80000022):
                    export_range = struct.unpack_from("<II", raw, 40)
            if export_range and export_range[1]:
                offset, size = export_range
                if offset + size > self.slice.size:
                    raise ValueError("export trie exceeds the selected slice")
                blob = self.data[self.slice.offset + offset : self.slice.offset + offset + size]
                for symbol, address in exported_symbols(blob, self.base):
                    symbols.setdefault(symbol, set()).add(address)
            self._symbols = symbols
        matches = self._symbols.get(name, [])
        if len(matches) != 1:
            raise ValueError(f"expected one defined symbol {name!r}, found {len(matches)}")
        return next(iter(matches))

    def function_bounds(self, address: int) -> tuple[int, int]:
        if self._functions is None:
            command = next((raw for cmd, raw in self.commands() if cmd == 0x26), None)
            if command is None:
                raise ValueError("LC_FUNCTION_STARTS is required for function-scoped matching")
            offset, size = struct.unpack_from("<II", command, 8)
            blob = self.data[self.slice.offset + offset : self.slice.offset + offset + size]
            starts, current, value, shift = [], self.base, 0, 0
            for byte in blob:
                value |= (byte & 0x7F) << shift
                if byte & 0x80:
                    shift += 7
                    if shift > 63:
                        raise ValueError("invalid function-start ULEB128")
                    continue
                if value == 0:
                    break
                current += value
                starts.append(current)
                value, shift = 0, 0
            self._functions = starts + [self.text.address + self.text.size]
        index = bisect_right(self._functions, address) - 1
        if index < 0 or index + 1 >= len(self._functions):
            raise ValueError(f"no function boundary for {address:#x}")
        return self._functions[index], self._functions[index + 1]

    def find(self, pattern: Pattern, bounds: tuple[int, int] | None = None) -> list[int]:
        start, end = bounds or (self.text.address, self.text.address + self.text.size)
        start = max(start, self.text.address)
        end = min(end, self.text.address + self.text.size)
        matches = []
        first_value, first_mask = pattern.words[0]
        offset = self.offset(start)
        for address in range(start, end - len(pattern.words) * 4 + 1, 4):
            word = struct.unpack_from("<I", self.data, offset + address - start)[0]
            if word & first_mask != first_value & first_mask:
                continue
            if all(
                self.word(address + 4 * i) & mask == value & mask
                for i, (value, mask) in enumerate(pattern.words[1:], 1)
            ):
                matches.append(address)
        return matches

    def unique(self, pattern: Pattern, bounds: tuple[int, int] | None = None) -> int:
        matches = self.find(pattern, bounds)
        if len(matches) != 1:
            raise ValueError(
                f"expected one pattern match, found {len(matches)}: "
                + ", ".join(hex(a) for a in matches[:8])
            )
        return matches[0]

    def string(self, value: str, section: str) -> int:
        region = self.section(section)
        encoded = value.encode() + b"\0"
        blob = self.read(region.address, region.size)
        matches, cursor = [], 0
        while (position := blob.find(encoded, cursor)) >= 0:
            matches.append(region.address + position)
            cursor = position + 1
        if len(matches) != 1:
            raise ValueError(f"expected one {value!r} in {section}, found {len(matches)}")
        return matches[0]

    def pointer(self, address: int) -> int | None:
        raw = struct.unpack("<Q", self.read(address, 8))[0]
        if self._formats is None:
            self._formats = {}
            fixups = self.slice.chained_fixups
            if fixups:
                origin = fixups["absolute_dataoff"]
                starts = origin + struct.unpack_from("<I", self.data, origin + 4)[0]
                count = struct.unpack_from("<I", self.data, starts)[0]
                for index in range(count):
                    relative = struct.unpack_from("<I", self.data, starts + 4 + index * 4)[0]
                    if relative:
                        self._formats[index] = struct.unpack_from(
                            "<H", self.data, starts + relative + 6
                        )[0]
        segment = next(
            i
            for i, s in enumerate(self.slice.segments)
            if s.vmaddr <= address < s.vmaddr + s.vmsize
        )
        pointer_format = self._formats.get(segment)
        if pointer_format is None:
            return raw
        if pointer_format not in (2, 6):
            raise ValueError(f"unsupported chained-pointer format: {pointer_format}")
        if raw >> 63:
            return None
        target = raw & ((1 << 36) - 1)
        return self.base + target if pointer_format == 6 else target | (((raw >> 36) & 0xFF) << 56)

    def selector(self, name: str) -> int:
        string = self.string(name, "__objc_methname")
        references = self.section("__objc_selrefs")
        matches = [
            a
            for a in range(references.address, references.address + references.size, 8)
            if self.pointer(a) == string
        ]
        if len(matches) != 1:
            raise ValueError(f"expected one selector reference for {name!r}, found {len(matches)}")
        return matches[0]

    def cfstring(self, value: str) -> int:
        string = self.string(value, "__cstring")
        region = self.section("__cfstring")
        matches = [
            a
            for a in range(region.address, region.address + region.size, 32)
            if self.pointer(a + 16) == string
        ]
        if len(matches) != 1:
            raise ValueError(f"expected one CFString for {value!r}, found {len(matches)}")
        return matches[0]

    def branch_target(self, address: int) -> int:
        word = self.word(address)
        if word & 0x7C000000 == 0x14000000:
            return address + signed(word & 0x3FFFFFF, 26) * 4
        if word & 0x7E000000 == 0x34000000:
            return address + signed((word >> 5) & 0x7FFFF, 19) * 4
        if word & 0x7E000000 == 0x36000000:
            return address + signed((word >> 5) & 0x3FFF, 14) * 4
        if word & 0xFF000010 == 0x54000000:
            return address + signed((word >> 5) & 0x7FFFF, 19) * 4
        raise ValueError(f"not a supported direct branch at {address:#x}")

    def address_pair(self, address: int) -> tuple[int, str] | None:
        first, second = self.word(address), self.word(address + 4)
        if first & 0x9F000000 != 0x90000000:
            return None
        register = first & 31
        immediate = ((first >> 29) & 3) | (((first >> 5) & 0x7FFFF) << 2)
        page = (address & ~0xFFF) + signed(immediate, 21) * 4096
        if (second >> 5) & 31 != register:
            return None
        if second & 0xFFC00000 == 0x91000000:
            return page + ((second >> 10) & 0xFFF), "add"
        if second & 0xFFC00000 == 0xF9400000:
            return page + ((second >> 10) & 0xFFF) * 8, "ldr"
        return None

    def references(self, target: int) -> list[int]:
        result = []
        start = self.text.address
        blob = self.read(start, self.text.size)
        for offset in range(0, len(blob) - 4, 4):
            if struct.unpack_from("<I", blob, offset)[0] & 0x9F000000 != 0x90000000:
                continue
            address = start + offset
            pair = self.address_pair(address)
            if pair and pair[0] == target:
                result.append(address)
        return result


class Plan:
    def __init__(self, image: Image):
        self.image = image
        self.edits = []

    def edit(self, address: int, replacement: bytes, purpose: str):
        before = self.image.read(address, len(replacement))
        offset = self.image.offset(address)
        if any(
            offset < e["offset"] + len(bytes.fromhex(e["after"]))
            and e["offset"] < offset + len(replacement)
            for e in self.edits
        ):
            raise ValueError(f"overlapping patch at {address:#x}")
        self.edits.append(
            {
                "address": hex(address),
                "offset": offset,
                "slice_offset": offset - self.image.slice.offset,
                "before": before.hex(),
                "after": replacement.hex(),
                "purpose": purpose,
            }
        )

    def address_pair(self, address: int, target: int, purpose: str):
        pair = self.image.address_pair(address)
        if pair is None:
            raise ValueError("expected adjacent ADRP/address instruction pair")
        first, second = self.image.word(address), self.image.word(address + 4)
        shift = 3 if pair[1] == "ldr" else 0
        immediate = target & 0xFFF
        if immediate % (1 << shift):
            raise ValueError("unaligned address-pair target")
        replacement = struct.pack(
            "<II",
            adrp(first & 31, address, target),
            (second & ~(0xFFF << 10)) | ((immediate >> shift) << 10),
        )
        self.edit(address, replacement, purpose)

    def apply(self) -> bytes:
        data = bytearray(self.image.data)
        for edit in self.edits:
            offset = edit["offset"]
            original = bytes.fromhex(edit["before"])
            if data[offset : offset + len(original)] != original:
                raise ValueError("patch preimage changed")
            data[offset : offset + len(original)] = bytes.fromhex(edit["after"])
        return bytes(data)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--pattern", required=True, help="hex VALUE[/MASK] words, or ?")
    parser.add_argument("--expect", type=int)
    parser.add_argument("--max-matches", type=int, default=32)
    args = parser.parse_args()
    if args.max_matches < 0:
        parser.error("--max-matches must be nonnegative")
    try:
        image = Image(args.binary)
        matches = image.find(Pattern.parse(args.pattern))
        print(
            json.dumps(
                {
                    "architecture": image.slice.arch,
                    "count": len(matches),
                    "truncated": len(matches) > args.max_matches,
                    "matches": [
                        {"address": hex(a), "offset": hex(image.offset(a))}
                        for a in matches[: args.max_matches]
                    ],
                }
            )
        )
        if args.expect is not None and len(matches) != args.expect:
            raise ValueError(f"expected {args.expect} matches, found {len(matches)}")
    except ValueError as error:
        parser.exit(2, f"{error}\n")


if __name__ == "__main__":
    main()
