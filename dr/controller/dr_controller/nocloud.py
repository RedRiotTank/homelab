"""Build a minimal NoCloud seed image (FAT16, label CIDATA).

Cloud-init's NoCloud datasource reliably detects a small FAT filesystem with
the volume label ``CIDATA`` attached as a disk. Some hypervisors/BIOSes do not
surface a CD-ROM seed early enough for ``ds-identify``, which silently disables
cloud-init for that boot. Building the FAT image here avoids depending on
``mtools``/``mkfs.vfat`` on the hypervisor.
"""

from __future__ import annotations

import math
import struct

SECTOR = 512
SECTORS_PER_CLUSTER = 4
RESERVED_SECTORS = 1
NUM_FATS = 2
ROOT_ENTRIES = 512
TOTAL_SECTORS = (16 * 1024 * 1024) // SECTOR


def _short_name(name: str) -> str:
    base = "".join(ch for ch in name.upper() if ch.isalnum())[:6] or "FILE"
    return (base + "~1").ljust(11)


def _lfn_checksum(short: str) -> int:
    total = 0
    for byte in short.encode("ascii"):
        total = (((total & 1) << 7) + (total >> 1) + byte) & 0xFF
    return total


def _lfn_entries(name: str, short: str) -> list[bytes]:
    checksum = _lfn_checksum(short)
    encoded = name.encode("utf-16-le")
    chunks = [encoded[i : i + 26] for i in range(0, len(encoded), 26)]
    if len(encoded) % 26:
        chunks[-1] = chunks[-1] + b"\x00\x00" * ((26 - len(chunks[-1]) % 26) // 2)
    entries: list[bytes] = []
    for index, chunk in enumerate(chunks):
        sequence = index + 1
        if index == len(chunks) - 1:
            sequence |= 0x40
        chunk = chunk.ljust(26, b"\xff")
        entry = bytearray(32)
        entry[0] = sequence
        entry[1:11] = chunk[0:10]
        entry[11] = 0x0F
        entry[12] = 0
        entry[13] = checksum
        entry[14:26] = chunk[10:22]
        entry[26:28] = b"\x00\x00"
        entry[28:32] = chunk[22:26]
        entries.append(bytes(entry))
    return list(reversed(entries))


def _layout(file_count: int) -> tuple[int, int, int]:
    fat_sectors = 32
    while True:
        root_sectors = math.ceil(ROOT_ENTRIES * 32 / SECTOR)
        data_sectors = TOTAL_SECTORS - RESERVED_SECTORS - NUM_FATS * fat_sectors - root_sectors
        clusters = data_sectors // SECTORS_PER_CLUSTER
        needed = math.ceil((clusters + 2) * 2 / SECTOR)
        if needed <= fat_sectors:
            return fat_sectors, root_sectors, clusters
        fat_sectors = needed


def build_seed_image(path: str, files: dict[str, bytes]) -> None:
    """Write a FAT16 image labelled CIDATA containing ``files`` at the root."""
    fat_sectors, root_sectors, clusters = _layout(len(files))
    root_offset = (RESERVED_SECTORS + NUM_FATS * fat_sectors) * SECTOR
    data_offset = root_offset + root_sectors * SECTOR
    cluster_bytes = SECTOR * SECTORS_PER_CLUSTER
    total_bytes = TOTAL_SECTORS * SECTOR
    image = bytearray(total_bytes)

    boot = bytearray(SECTOR)
    boot[0:3] = b"\xeb\x3c\x90"
    boot[3:11] = b"MSWIN4.1"
    struct.pack_into("<H", boot, 11, SECTOR)
    boot[13] = SECTORS_PER_CLUSTER
    struct.pack_into("<H", boot, 14, RESERVED_SECTORS)
    boot[16] = NUM_FATS
    struct.pack_into("<H", boot, 17, ROOT_ENTRIES)
    struct.pack_into("<H", boot, 19, TOTAL_SECTORS if TOTAL_SECTORS < 0x10000 else 0)
    boot[21] = 0xF8
    struct.pack_into("<H", boot, 22, fat_sectors)
    struct.pack_into("<H", boot, 24, 32)
    struct.pack_into("<H", boot, 26, 64)
    struct.pack_into("<I", boot, 28, 0)
    struct.pack_into("<I", boot, 32, TOTAL_SECTORS if TOTAL_SECTORS >= 0x10000 else 0)
    boot[36] = 0x80
    boot[38] = 0x29
    struct.pack_into("<I", boot, 39, 0x12345678)
    boot[43:54] = b"CIDATA     "
    boot[54:62] = b"FAT16   "
    boot[510:512] = b"\x55\xaa"
    image[0:SECTOR] = boot

    fat = bytearray(fat_sectors * SECTOR)
    struct.pack_into("<H", fat, 0, 0xFFF8)
    struct.pack_into("<H", fat, 2, 0xFFFF)
    next_cluster = 2
    directory = bytearray()
    label = bytearray(32)
    label[0:11] = b"CIDATA     "
    label[11] = 0x08
    directory += label
    for name, content in files.items():
        short = _short_name(name)
        directory += b"".join(_lfn_entries(name, short))
        entry = bytearray(32)
        entry[0:11] = short.encode("ascii")
        entry[11] = 0x20
        if content:
            clusters_needed = math.ceil(len(content) / cluster_bytes)
            for offset in range(clusters_needed):
                cluster = next_cluster + offset
                following = cluster + 1 if offset + 1 < clusters_needed else 0xFFFF
                struct.pack_into("<H", fat, cluster * 2, following)
                start = data_offset + (cluster - 2) * cluster_bytes
                chunk = content[offset * cluster_bytes : (offset + 1) * cluster_bytes]
                image[start : start + len(chunk)] = chunk
            struct.pack_into("<H", entry, 26, next_cluster & 0xFFFF)
            next_cluster += clusters_needed
        entry[28:32] = struct.pack("<I", len(content))
        directory += entry
    if len(directory) > root_sectors * SECTOR:
        raise ValueError("NoCloud seed root directory overflow")
    for index in range(NUM_FATS):
        start = (RESERVED_SECTORS + index * fat_sectors) * SECTOR
        image[start : start + len(fat)] = fat
    image[root_offset : root_offset + len(directory)] = directory
    if next_cluster - 2 > clusters:
        raise ValueError("NoCloud seed image is too small for the payload")
    with open(path, "wb") as handle:
        handle.write(image)
