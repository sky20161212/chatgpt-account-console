"""Verify ICO frames in Windows executables without running them."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import shutil
import struct
import tempfile
import zipfile


ICON_HEADER = struct.Struct("<HHH")
ICO_ENTRY = struct.Struct("<BBBBHHII")
GROUP_ENTRY = struct.Struct("<BBBBHHIH")
RT_ICON = 3
RT_GROUP_ICON = 14
LOAD_LIBRARY_AS_DATAFILE = 0x00000002
LOAD_LIBRARY_AS_IMAGE_RESOURCE = 0x00000020
RESOURCE_ENUM_LN = 0x0001
RESOURCE_ENUM_VALIDATE = 0x0008


def directory_count(data, record, *, group=False):
    if len(data) < ICON_HEADER.size:
        raise ValueError("Truncated icon directory")
    reserved, kind, count = ICON_HEADER.unpack_from(data)
    directory_end = ICON_HEADER.size + count * record.size
    if reserved != 0 or kind != 1 or count == 0 or directory_end > len(data):
        raise ValueError("Invalid icon directory")
    if group and directory_end != len(data):
        raise ValueError("Invalid RT_GROUP_ICON resource length")
    return count, directory_end


def image_dimensions(data):
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        if len(data) < 33 or data[8:16] != b"\x00\x00\x00\x0dIHDR":
            raise ValueError("Invalid PNG icon frame header")
        return struct.unpack_from(">II", data, 16)

    if len(data) < 12:
        raise ValueError("Truncated DIB icon frame")
    header_size, = struct.unpack_from("<I", data)
    if header_size == 12:
        width, height = struct.unpack_from("<HH", data, 4)
    elif 40 <= header_size <= len(data):
        width, height = struct.unpack_from("<ii", data, 4)
    else:
        raise ValueError("Invalid DIB icon frame header")
    # A Windows icon DIB stores a color bitmap and a same-height AND mask.
    if width <= 0 or height <= 0 or height % 2:
        raise ValueError("Invalid DIB icon frame dimensions")
    return width, height // 2


def load_ico(path):
    data = path.read_bytes()
    count, directory_end = directory_count(data, ICO_ENTRY)
    frames = Counter()
    for index in range(count):
        width, height, _, reserved, _, _, size, offset = ICO_ENTRY.unpack_from(
            data, ICON_HEADER.size + index * ICO_ENTRY.size)
        if reserved != 0 or not size or offset < directory_end or offset + size > len(data):
            raise ValueError(f"Invalid ICO frame data in entry {index + 1}")
        image = data[offset:offset + size]
        dimensions = width or 256, height or 256
        if image_dimensions(image) != dimensions:
            raise ValueError(f"ICO frame dimensions disagree with directory entry {index + 1}")
        frames[(*dimensions, image)] += 1
    return frames


def size_list(dimensions):
    return ", ".join(f"{width}x{height}" for width, height in sorted(set(dimensions)))


class WindowsResources:
    def __init__(self):
        if os.name != "nt":
            raise ValueError("PE icon resource verification requires Windows")

        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        pointer = ctypes.c_void_p
        self.enum_callback = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HMODULE,
                                                pointer, pointer, wintypes.LPARAM)
        signatures = {
            "LoadLibraryExW": (wintypes.HMODULE, [wintypes.LPCWSTR, wintypes.HANDLE, wintypes.DWORD]),
            "FreeLibrary": (wintypes.BOOL, [wintypes.HMODULE]),
            "EnumResourceNamesExW": (wintypes.BOOL, [wintypes.HMODULE, pointer, self.enum_callback,
                                                    wintypes.LPARAM, wintypes.DWORD, wintypes.WORD]),
            "FindResourceW": (wintypes.HRSRC, [wintypes.HMODULE, pointer, pointer]),
            "SizeofResource": (wintypes.DWORD, [wintypes.HMODULE, wintypes.HRSRC]),
            "LoadResource": (wintypes.HGLOBAL, [wintypes.HMODULE, wintypes.HRSRC]),
            "LockResource": (pointer, [wintypes.HGLOBAL]),
        }
        for name, (result, arguments) in signatures.items():
            function = getattr(self.kernel, name)
            function.restype = result
            function.argtypes = arguments

    @contextmanager
    def map_file(self, path):
        flags = LOAD_LIBRARY_AS_DATAFILE | LOAD_LIBRARY_AS_IMAGE_RESOURCE
        module = self.kernel.LoadLibraryExW(str(path.resolve(strict=True)), None, flags)
        if not module:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            yield module
        finally:
            self.kernel.FreeLibrary(module)

    def icon_groups(self, module):
        groups = []

        @self.enum_callback
        def collect(_module, _kind, name, _parameter):
            # MAKEINTRESOURCE identifiers are pointers with a zero high word.
            groups.append(ctypes.wstring_at(name) if name > 0xFFFF else name)
            return True

        flags = RESOURCE_ENUM_LN | RESOURCE_ENUM_VALIDATE
        if not self.kernel.EnumResourceNamesExW(module, RT_GROUP_ICON, collect, 0, flags, 0):
            code = ctypes.get_last_error()
            if code in (1812, 1813):  # No resource section or no group icon type.
                return []
            raise ctypes.WinError(code)
        return groups

    def read(self, module, kind, name, *, max_size):
        name_pointer = name
        if isinstance(name, str):
            name_pointer = ctypes.cast(ctypes.c_wchar_p(name), ctypes.c_void_p)
        resource = self.kernel.FindResourceW(module, name_pointer, kind)
        if not resource:
            raise ctypes.WinError(ctypes.get_last_error())
        size = self.kernel.SizeofResource(module, resource)
        if not 0 < size <= max_size:
            raise ValueError(f"Invalid embedded resource size for type {kind} and ID {name!r}")
        handle = self.kernel.LoadResource(module, resource)
        pointer = self.kernel.LockResource(handle) if handle else None
        if not pointer:
            raise ValueError(f"Could not access resource type {kind} and ID {name!r}")
        return ctypes.string_at(pointer, size)


def group_frames(resources, module, name, expected):
    size_limit = ICON_HEADER.size + sum(expected.values()) * GROUP_ENTRY.size
    group = resources.read(module, RT_GROUP_ICON, name, max_size=size_limit)
    count, _ = directory_count(group, GROUP_ENTRY, group=True)
    expected_sizes = Counter()
    for (width, height, image), frequency in expected.items():
        expected_sizes[(width, height, len(image))] += frequency

    frames = Counter()
    for index in range(count):
        width, height, _, reserved, _, _, size, resource_id = GROUP_ENTRY.unpack_from(
            group, ICON_HEADER.size + index * GROUP_ENTRY.size)
        dimensions = width or 256, height or 256
        if reserved != 0 or not resource_id or (not expected_sizes[(*dimensions, size)]):
            raise ValueError("Unexpected frame dimensions, size, or icon ID in RT_GROUP_ICON")
        image = resources.read(module, RT_ICON, resource_id, max_size=size)
        if len(image) != size:
            raise ValueError(f"RT_ICON {resource_id} byte length differs from its group entry")
        frames[(*dimensions, image)] += 1
    return frames


def verify_pe(resources, path, expected):
    mismatches = []
    with resources.map_file(path) as module:
        for name in resources.icon_groups(module):
            try:
                if group_frames(resources, module, name, expected) == expected:
                    return name
                mismatches.append(f"{name!r}: frames differ from source ICO")
            except (OSError, ValueError) as error:
                mismatches.append(f"{name!r}: {error}")
    details = ", ".join(mismatches) or "no RT_GROUP_ICON resources"
    raise ValueError(f"No complete matching icon group ({details})")


def copy_zip_entry(archive, entry_point, target):
    with zipfile.ZipFile(archive) as source:
        entries = [entry for entry in source.infolist() if entry.filename == entry_point and not entry.is_dir()]
        if len(entries) != 1:
            raise ValueError(f"Expected exactly one ZIP entry named {entry_point!r}; found {len(entries)}")
        # The supplied ZIP name selects the input only. The output name is fixed.
        with source.open(entries[0]) as original, target.open("xb") as extracted:
            shutil.copyfileobj(original, extracted)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--icon", type=Path, required=True, help="Reference multi-frame ICO file")
    parser.add_argument("--expected-sizes", type=int, nargs="+", help="Exact set of square frame sizes in pixels")
    parser.add_argument("--exe", type=Path, help="Standalone executable to verify")
    parser.add_argument("--archive", type=Path, help="Portable ZIP archive containing a launcher")
    parser.add_argument("--entry-point", help="Exact launcher entry name inside the ZIP archive")
    args = parser.parse_args()
    if bool(args.archive) != bool(args.entry_point):
        parser.error("--archive and --entry-point must be supplied together")

    try:
        expected = load_ico(args.icon)
        dimensions = {(width, height) for width, height, _ in expected}
        if args.expected_sizes and dimensions != {(size, size) for size in args.expected_sizes}:
            raise ValueError(f"Expected ICO sizes: {args.expected_sizes}. Found: {size_list(dimensions)}")
        print(f"{args.icon}: {sum(expected.values())} ICO frames ({size_list(dimensions)})", flush=True)
    except (OSError, ValueError) as error:
        parser.exit(1, f"{args.icon}: {error}\n")

    if not (args.exe or args.archive):
        return

    label = "Windows icon verification"
    try:
        resources = WindowsResources()
        # Isolate both binaries so resource lookup cannot see adjacent .mui files.
        with tempfile.TemporaryDirectory(prefix="verify-windows-icon-") as directory:
            scratch = Path(directory)
            if args.exe:
                label = str(args.exe)
                candidate = scratch / "standalone.exe"
                shutil.copyfile(args.exe, candidate)
                name = verify_pe(resources, candidate, expected)
                print(f"{label}: matching embedded icon group {name!r}")
            if args.archive:
                label = f"{args.archive}!{args.entry_point}"
                candidate = scratch / "portable.exe"
                copy_zip_entry(args.archive, args.entry_point, candidate)
                name = verify_pe(resources, candidate, expected)
                print(f"{label}: matching embedded icon group {name!r}")
    except (OSError, ValueError, zipfile.BadZipFile) as error:
        parser.exit(1, f"{label}: {error}\n")


if __name__ == "__main__":
    main()
