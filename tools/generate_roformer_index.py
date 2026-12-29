#!/usr/bin/env python3
"""Generate the read-only tensor layout from the engine's pinned local checkpoints.

Run with app/audio/引擎/.venv/bin/python. Only offsets, names, dtypes and shapes
go into the index. Check both printed hashes when updating the engine.
"""
import argparse
import gzip
import hashlib
import json
import mmap
from pathlib import Path
import struct
import zipfile

import torch


ENGINE = Path(__file__).resolve().parents[1] / "app/audio/引擎"


def checkpoint_layout(path, record):
    with path.open("rb") as source:
        if (path.stat().st_size != record["bytes"] or
                hashlib.file_digest(source, "sha256").hexdigest() != record["sha256"]):
            raise ValueError(f"本机模型与清单不符：{path.name}")

    state = torch.load(path, map_location="cpu", weights_only=True, mmap=True)
    state = state.get("state_dict", state.get("model", state))
    with zipfile.ZipFile(path) as archive, path.open("rb") as source, \
            mmap.mmap(source.fileno(), 0, access=mmap.ACCESS_READ) as data:
        sizes = {}
        for entry in archive.infolist():
            if "/data/" not in entry.filename:
                continue
            header = entry.header_offset
            if entry.compress_type != zipfile.ZIP_STORED or data[header:header+4] != b"PK\x03\x04":
                raise ValueError(f"不支持此权重文件格式：{path.name}")
            # ZIP local header is 30 bytes plus a filename and an optional extra field.
            name_len, extra_len = struct.unpack_from("<HH", data, header + 26)
            sizes[header + 30 + name_len + extra_len] = entry.file_size

        # Each pinned file maps its first ZIP storage to the lowest tensor
        # address. Reject any mismatch, including views with a nonzero offset.
        origin = min(t.data_ptr() for t in state.values()) - min(sizes)
        rows = {}
        for name, tensor in state.items():
            array = tensor.numpy()
            start = tensor.data_ptr() - origin
            if (not tensor.is_contiguous() or tensor.storage_offset() != 0 or
                    array.dtype.str not in ("<f4", "<f2") or sizes.get(start) != array.nbytes or
                    data[start:start+array.nbytes] != array.tobytes()):
                raise ValueError(f"无法按原始字节读取：{path.name} / {name}")
            rows[name] = (start, array.dtype.str, array.shape)
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Verify the supplied index without writing.")
    args = parser.parse_args()
    manifest = json.loads((ENGINE / "模型清单.json").read_text(encoding="utf-8"))
    index = {}
    for record in manifest.values():
        path = ENGINE / "模型" / record["filename"]
        if path.suffix == ".ckpt":
            index[record["sha256"]] = checkpoint_layout(path, record)
    if not index:
        raise ValueError("模型清单里找不到权重文件。")

    raw = json.dumps(index, separators=(",", ":")).encode()
    target = ENGINE / "roformer-layout.json.gz"
    if args.check:
        packed = target.read_bytes()
        if gzip.decompress(packed) != raw:
            raise ValueError("索引与当前模型不一致。")
    else:
        packed = gzip.compress(raw, compresslevel=9, mtime=0)
        target.write_bytes(packed)
    print(len(index), "models,", sum(map(len, index.values())), "tensors")
    print("JSON SHA-256", hashlib.sha256(raw).hexdigest())
    print("gzip SHA-256", hashlib.sha256(packed).hexdigest())


if __name__ == "__main__":
    main()
