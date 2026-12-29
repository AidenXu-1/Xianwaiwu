"""Optional, exact shortcuts for the verified Mac models. No model or precision changes."""
import gzip
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import stat
import tempfile
import zlib

INDEX = Path(__file__).with_name("roformer-layout.json.gz")
INDEX_SHA256 = "aa4c06c0f5b7cc40ec82f26e605e5e99163d8c7c09098a98a846432a7e16dde3"
BLOCK_LIMIT = 256 * 1024**2


def indexed_state(path, verified_digest):
    """Read only already-verified, uncompressed tensor ranges. See generate_roformer_index.py."""
    import numpy as np

    if not verified_digest:
        return None
    try:
        with gzip.open(INDEX, "rb") as stream:
            payload = stream.read(1024 * 1024)
        if hashlib.sha256(payload).hexdigest() != INDEX_SHA256:
            return None
        layout = json.loads(payload).get(verified_digest)
        if layout:
            source = np.memmap(path, dtype=np.uint8, mode="r")
            return {key: np.ndarray(shape, dtype=dtype, buffer=source, offset=offset)
                    for key, (offset, dtype, shape) in layout.items()}
    except (OSError, ValueError, MemoryError, EOFError, zlib.error):
        pass
    return None


def read_samples(path, key, shape):
    import numpy as np

    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size != 64 + math.prod(shape) * 4 or stream.read(32) != key:
                return None
            expected = stream.read(32)
            samples = np.empty(shape, dtype="<f4")
            if (stream.readinto(samples) == samples.nbytes and hashlib.sha256(samples).digest() == expected
                    and np.isfinite(samples).all()):
                return samples
    except (OSError, MemoryError):
        pass
    return None


def store_samples(path, key, value, reserve):
    """Private files, published only when complete. A cache failure must never lose a result."""
    import numpy as np

    try:
        if shutil.disk_usage(path.parent).free < value.nbytes + reserve + 64 * 1024**2:
            return False
        samples = np.ascontiguousarray(value, dtype="<f4")
        with tempfile.NamedTemporaryFile(dir=path.parent) as stream:
            stream.write(key)
            stream.write(hashlib.sha256(samples).digest())
            stream.write(samples)
            stream.flush()
            os.link(stream.name, path)
        return True
    except (OSError, MemoryError):
        return False


class BlockReuse:
    """One job, shared by its voice and harmony passes. The app owns both temporary folders."""
    def __init__(self, previous, destination, reserve):
        self.previous = Path(previous) if previous else None
        self.destination = Path(destination) if destination else None
        self.reserve = reserve
        self.remaining = BLOCK_LIMIT
        self.hits = 0
        # Snapshot before the first predictor can set these defaults itself.
        options = {k: v for k, v in os.environ.items() if k.startswith("MLX_")}
        options.setdefault("MLX_ENABLE_COMPILE", "1")
        options.setdefault("MLX_USE_FAST_SDP", "1")
        self.options = sorted(options.items())

    def wrap(self, model_id, config, load_predictor):
        import numpy as np

        count = config["model"]["num_stems"]
        predict = None
        # Only the input to this exact predictor is reusable. The next pass (e.g.
        # harmony) must match its own input, not just the original song's time range.
        prefix = hashlib.sha256(f"roformer-metal-v1:{model_id}:{self.options}".encode())

        def infer(block):
            nonlocal predict
            shape = (1, *block.shape) if count == 1 else (1, count, *block.shape)
            size = 64 + math.prod(shape) * 4
            write = self.destination is not None and self.remaining >= size
            result = None
            if self.previous or write:
                h = prefix.copy()
                h.update(f"{block.shape}:{block.dtype}".encode())
                h.update(np.ascontiguousarray(block))
                key = h.digest()
                name = key.hex() + ".f32"
                if self.previous:
                    result = read_samples(self.previous / name, key, shape)
                    if result is not None:
                        self.hits += 1
            if result is None:
                if predict is None:
                    predict = load_predictor()
                result = predict(block)
            if write and result.shape == shape and result.dtype == np.float32:
                if store_samples(self.destination / name, key, result, self.reserve):
                    self.remaining -= size
            return result

        return infer
