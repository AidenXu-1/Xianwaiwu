"""Run a pinned local audio separation job. stdout is reserved for JSON lines."""

import argparse
from fractions import Fraction
import hashlib
from importlib.util import find_spec
import json
import math
import os
from pathlib import Path
import random
import shutil
import signal
import subprocess
import sys
import tempfile
import time

from roformer_accel import BlockReuse, indexed_state, read_samples, store_samples

RATE = 44_100
SEED = 214
DEMUCS_QUALITY = {"standard": (1, 0.25), "precise": (2, 0.50)}
ROOT = Path(__file__).resolve().parent
CHECKPOINTS = Path(os.environ.get("XIANWAIWU_SEPARATION_WEIGHTS", ROOT / "模型"))
UVR_INST = "uvr-inst-hq3"
UVR_KARA = "uvr-kara2"
BS_KARA = "bs-karaoke-frazer-becruily"
BS_CONFIG = "bs-karaoke-config"
BS_VOCALS = "bs-vocals-viperx"
VOCALS_CONFIG = "bs-vocals-viperx-config"
BS_GABOX = "bs-karaoke-gabox-is"
GABOX_CONFIG = "bs-karaoke-gabox-config"
BS_SIX = "bs-six-sw"
SIX_CONFIG = "bs-six-sw-config"
STEMS = {
    "vocals": ("vocals",),
    "instrumental": ("instrumental",),
    "pair": ("vocals", "instrumental"),
    "music6": ("vocals", "drums", "bass", "guitar", "piano", "other"),
    "lead": ("lead",),
    "backing": ("backing",),
    "leadback": ("lead", "backing"),
    "lead3": ("lead", "harmony", "instrumental"),
}


def emit(event, phase, progress, device=None, **info):
    data = {"event": event, "phase": phase, "progress": progress, **info}
    if device:
        data["device"] = device
    print(json.dumps(data, ensure_ascii=False), flush=True)


def verified_checkpoint(record, model_name):
    path = CHECKPOINTS / record["filename"]
    if not path.is_file():
        raise ValueError(f"缺少本地模型 {model_name}。请先运行引擎安装脚本。")
    with path.open("rb") as model_file:
        digest = hashlib.file_digest(model_file, "sha256").hexdigest()
    if digest != record["sha256"]:
        raise ValueError(f"模型 {model_name} 校验失败。请重新安装模型后重试。")
    return path


def load_model(path):
    import numpy as np
    import torch
    from demucs.htdemucs import HTDemucs
    from demucs.states import load_model as make_model

    allowed = [HTDemucs, Fraction, np.dtype, type(np.dtype(np.float64)), type(np.dtype(np.float32)),
               (np._core.multiarray.scalar, "numpy.core.multiarray.scalar")]
    with torch.serialization.safe_globals(allowed):
        checkpoint = torch.load(path, map_location="cpu", weights_only=True)
    return make_model(checkpoint).eval()


def cpu_stems(model, mixture, label, shifts, overlap, report):
    import numpy as np
    import torch
    from demucs.apply import apply_model

    thread_count = min(8, os.cpu_count() or 1)
    torch.set_num_threads(thread_count)
    random.seed(SEED)
    rng = random.Random(SEED)
    stride = int((1 - overlap) * int(float(model.segment) * RATE))
    total = sum(
        math.ceil((mixture.shape[-1] + RATE // 2 - rng.randint(0, RATE // 2)) / stride)
        for _ in range(shifts)
    )
    completed = 0

    def report_chunk(*_):
        nonlocal completed
        completed += 1
        emit("progress", "分离声音", min(87, 35 + int(52 * completed / total)), label)

    hook = model.register_forward_hook(report_chunk) if report else None
    try:
        with torch.inference_mode():
            result = apply_model(model, torch.from_numpy(mixture)[None], device="cpu",
                                 shifts=shifts, overlap=overlap, progress=False)[0]
    finally:
        if hook is not None:
            hook.remove()
    return dict(zip(model.sources, np.asarray(result)))


def metal_stems(model, mixture, shifts, overlap):
    import mlx.core as mx
    import numpy as np
    from mlx_audio_separator.demucs_mlx.apply_mlx import apply_model
    from mlx_audio_separator.demucs_mlx.mlx_convert import convert_single_model

    if not mx.metal.is_available():
        raise RuntimeError("这次运行未获得 Mac GPU 访问权限。")
    mx.set_default_device(mx.gpu)
    converted = convert_single_model(model, verbose=False)
    converted.eval()
    result = apply_model(converted, mx.array(mixture)[None], shifts=shifts, overlap=overlap,
                         batch_size=1, seed=SEED, progress=False, compile=False)[0]
    mx.eval(result)
    return dict(zip(converted.sources, np.asarray(result)))


def demucs_estimates(model, mixture, device, quality, report=True):
    import numpy as np

    center = mixture.mean(axis=0)
    mean = float(center.mean())
    scale = max(float(center.std(ddof=1)) if center.size > 1 else 0, 1e-8)
    normalized = (mixture - mean) / scale
    shifts, overlap = DEMUCS_QUALITY[quality]
    if report:
        emit("progress", "分离声音", 35, device)
    if not np.any(mixture):
        estimates = {name: np.zeros_like(mixture) for name in model.sources}
    elif device == "metal":
        estimates = metal_stems(model, normalized, shifts, overlap)
    else:
        estimates = cpu_stems(model, normalized, device, shifts, overlap, report)
    estimates = {name: result * scale + mean for name, result in estimates.items()}
    estimates["instrumental"] = mixture - estimates["vocals"]
    return estimates


def pair_key(mixture, device, quality, model_sha):
    # The app scopes the slot to one song and exact range. Verify the actual decoded
    # samples as well, so a replaced source or a different decoder cannot hit it.
    identity = f"uvr-pair-v1:{model_sha}:{device}:{quality}:{mixture.shape}:{mixture.dtype}"
    digest = hashlib.sha256(identity.encode())
    digest.update(mixture)
    return digest.digest()


def read_pair(path, key, mixture):
    return read_samples(path, key, mixture.shape)


def save_pair(path, key, instrumental):
    # Reserve room for the next float segment and three PCM24 tracks.
    next_job = instrumental.nbytes + 3 * (instrumental.nbytes * 3 // 4)
    store_samples(path, key, instrumental, next_job)


def separation_models(mode, quality):
    if quality == "guitar":
        if mode != "music6":
            raise ValueError("只有音乐六轨支持找回吉他。")
        return (BS_SIX, SIX_CONFIG, "htdemucs_6s")
    if mode == "music6":
        return (BS_SIX, SIX_CONFIG) if quality == "enhanced" else ("htdemucs_6s",)
    if quality == "enhanced":
        if mode not in ("pair", "lead3"):
            raise ValueError("精细分离仅支持双轨、三轨和音乐六轨。")
        first = (BS_VOCALS, VOCALS_CONFIG)
    else:
        first = (UVR_INST,)
    if mode == "lead3":
        second = (BS_GABOX, GABOX_CONFIG) if quality == "enhanced" else (BS_KARA, BS_CONFIG)
        return first + second
    if mode in ("lead", "backing", "leadback"):
        return first + (UVR_KARA,)
    return first


def first_stage_id(manifest, model_names):
    names = (BS_VOCALS, VOCALS_CONFIG) if BS_VOCALS in model_names else (UVR_INST,)
    return ":".join(manifest[name]["sha256"] for name in names)


def uvr_estimates(model_paths, mixture, device, quality, instrumental=None, prepare=None):
    from uvr_mdx import separate

    def voice(name, config, samples, report):
        if prepare is None:
            return roformer_lead(model_paths[name], model_paths[config], samples, device, quality, report)
        return roformer_blocks(prepare(name, config), samples, quality, report, ("vocals",))["vocals"]

    lead_requested = any(name in model_paths for name in (UVR_KARA, BS_KARA, BS_GABOX))
    end = 59 if lead_requested else 87
    phase = "分离全部人声和乐器"
    if instrumental is not None:
        emit("progress", "已复用同一选段的双轨分离", end, device)
    elif BS_VOCALS in model_paths:
        phase = "精细分离人声和伴奏"
        emit("progress", phase, 35, device)
        # ViperX predicts all vocals. Preserve the same full-precision residual
        # on both paths so a cached pair and a direct three-stem run agree.
        all_vocals = voice(BS_VOCALS, VOCALS_CONFIG, mixture,
                           lambda fraction: emit("progress", phase, 35 + round((end - 35) * fraction), device))
        instrumental = mixture - all_vocals
        del all_vocals
    else:
        emit("progress", phase, 35, device)
        instrumental = separate(UVR_INST, model_paths[UVR_INST], mixture, device, quality,
                                lambda fraction: emit("progress", phase, 35 + round((end - 35) * fraction), device))
    vocals = mixture - instrumental
    if not lead_requested:
        return {"vocals": vocals, "instrumental": instrumental}
    phase = "区分主唱与和声"
    emit("progress", phase, 61, device)
    if BS_KARA in model_paths or BS_GABOX in model_paths:
        name, config = (BS_GABOX, GABOX_CONFIG) if BS_GABOX in model_paths else (BS_KARA, BS_CONFIG)
        lead = voice(name, config, vocals,
                     lambda fraction: emit("progress", phase, 61 + round(26 * fraction), device))
        return {"lead": lead, "harmony": vocals - lead, "instrumental": instrumental}
    harmony = separate(UVR_KARA, model_paths[UVR_KARA], vocals, device, quality,
                       lambda fraction: emit("progress", phase, 61 + round(26 * fraction), device))
    lead = vocals - harmony
    return {"lead": lead, "harmony": harmony, "instrumental": instrumental, "backing": mixture - lead}


def roformer_model(model_path, config_path, device, *, verified_digest=None, blocks=None, config_digest=None):
    import yaml

    config = yaml.load(config_path.read_text(encoding="utf-8"), Loader=yaml.FullLoader)

    def load():
        return roformer_predictor(model_path, config, device, verified_digest)

    if blocks is not None and verified_digest and config_digest and device == "metal":
        return config, blocks.wrap((verified_digest, config_digest), config, load)
    return config, load()


def roformer_predictor(model_path, config, device, verified_digest):
    import numpy as np

    # PyTorch iSTFT omits a partial final hop unless length is provided. Give
    # both backends the same trailing context, then crop without a leading shift.
    trailing_context = int(config["model"]["stft_hop_length"])
    state = indexed_state(model_path, verified_digest) if device == "metal" else None
    if state is None:
        import torch
        state = torch.load(model_path, map_location="cpu", weights_only=True)
        state = state.get("state_dict", state.get("model", state))
    options = config["model"]
    # Mega has a narrower mask head (2x) but retains the standard 4x transformer.
    compact_head = (config.get("training", {}).get("target_instrument") in ("electric-guitar", "keys")
                    and options.get("mlp_expansion_factor") == 2 and options["num_stems"] == 1)
    if device == "metal":
        import mlx.core as mx
        from mlx.utils import tree_flatten
        from mlx_audio_separator.separator.models.roformer.loader import (
            convert_torch_to_mlx_weights, _override_depth_from_weights, create_bs_roformer_mlx)

        if not mx.metal.is_available():
            raise RuntimeError("这次运行未获得 Mac GPU 访问权限。")
        mx.set_default_device(mx.gpu)
        weights = convert_torch_to_mlx_weights(state)
        _override_depth_from_weights(config, set(weights))
        if compact_head:
            from mlx_audio_separator.separator.models.roformer.bs_roformer import MaskEstimator
            model = create_bs_roformer_mlx({**config, "model": dict(options, mlp_expansion_factor=4)})
            model.mask_estimators_0 = MaskEstimator(dim=options["dim"], dim_inputs=model.band_split.dim_inputs,
                                                    depth=options["mask_estimator_depth"], mlp_expansion_factor=2)
        else:
            model = create_bs_roformer_mlx(config)
        if set(dict(tree_flatten(model.parameters()))) != set(weights):
            raise ValueError("分离模型参数与配置不匹配，请重新准备模型。")
        model.load_weights(list(weights.items()), strict=True)
        model.eval()
        mx.eval(model.parameters())

        def predict(block):
            padded = np.pad(block, ((0, 0), (0, trailing_context)), mode="reflect")
            result = model(mx.array(padded[None]))
            mx.eval(result)
            return np.array(result, dtype=np.float32)[..., :block.shape[-1]]
    else:
        try:
            from bs_roformer import BSRoformer
        except ImportError as exc:
            raise ValueError("缺少分离模型的处理器运行组件，请重新运行引擎安装脚本。") from exc

        options = dict(config["model"])
        # Activation checkpointing only affects training. Gabox explicitly disables skip connections.
        options.pop("use_torch_checkpoint", None)
        if options.pop("skip_connection", False):
            raise ValueError("当前处理器不支持此分离模型的跳层设置。")
        if options.pop("linear_transformer_depth", 0) != 0 or options.pop("mlp_expansion_factor", 4) != (2 if compact_head else 4):
            raise ValueError("分离模型配置不受当前处理器实现支持。")
        torch.set_num_threads(min(8, os.cpu_count() or 1))
        try:
            model = BSRoformer(**options)
            if compact_head:
                from bs_roformer.bs_roformer import MaskEstimator
                model.mask_estimators[0] = MaskEstimator(dim=options["dim"], dim_inputs=model.band_split.dim_inputs,
                                                          depth=options["mask_estimator_depth"], mlp_expansion_factor=2)
            model.load_state_dict(state, strict=True)
            model.eval()
        except (TypeError, RuntimeError) as exc:
            raise ValueError(f"分离模型参数与处理器配置不匹配，请重新准备引擎：{exc}") from exc

        def predict(block):
            padded = np.pad(block, ((0, 0), (0, trailing_context)), mode="reflect")
            with torch.inference_mode():
                return model(torch.from_numpy(padded[None])).numpy()[..., :block.shape[-1]]

    return predict


def roformer_lead(model_path, config_path, mixture, device, quality, progress):
    return roformer_estimates(model_path, config_path, mixture, device, quality, progress, ("vocals",))["vocals"]


def roformer_estimates(model_path, config_path, mixture, device, quality, progress, output_names):
    return roformer_blocks(roformer_model(model_path, config_path, device), mixture, quality, progress, output_names)


def roformer_blocks(prepared, mixture, quality, progress, output_names):
    import numpy as np

    config, predict = prepared
    count = int(config["model"]["num_stems"])
    # SW predicts bass first. Never assume that model order matches the player or export order.
    names = config["training"]["instruments"] if count > 1 else output_names
    if count != len(output_names) or len(names) != count or set(names) != set(output_names):
        raise ValueError("分离模型的音轨与所选模式不匹配，请重新准备模型。")
    chunk_length = int(config["audio"]["chunk_size"])
    overlap = int(config["inference"]["num_overlap"]) * (2 if quality == "precise" else 1)
    stride = chunk_length // overlap
    frames = mixture.shape[-1]
    starts = list(range(0, max(1, frames - chunk_length + 1), stride))
    if frames > chunk_length and starts[-1] != frames - chunk_length:
        starts.append(frames - chunk_length)
    result = np.zeros((count, 2, frames), dtype=np.float32)
    counter = np.zeros(frames, dtype=np.float32)
    window = np.hamming(chunk_length).astype(np.float32)
    for index, start in enumerate(starts):
        block = mixture[:, start:start + chunk_length]
        live = block.shape[-1]
        if live < chunk_length:
            block = np.pad(block, ((0, 0), (0, chunk_length - live)), mode="reflect")
        value = predict(block)
        if quality == "precise":
            value = (value - predict(-block)) * 0.5
        if count == 1 and value.ndim == 3:
            value = value[:, None]
        if value.shape != (1, count, 2, chunk_length):
            raise ValueError("分离模型返回的音轨数量或长度异常，请重新准备引擎或切换处理器。")
        result[..., start:start + live] += value[0, ..., :live] * window[:live]
        counter[start:start + live] += window[:live]
        progress((index + 1) / len(starts))
    result /= np.maximum(counter, 1e-8)
    return dict(zip(names, result))


class NoGuitar(ValueError):
    """The requested operation could not isolate a reliable candidate."""


def guitar_experts(manifest, device, used, download_progress):
    """Prepare each auxiliary model only if an ambiguous segment needs it."""
    loaded = {}

    def predict(instrument, samples):
        if instrument not in loaded:
            name = "bs-mega-" + instrument
            records = [manifest[name], manifest[name + "-config"]]
            if os.environ.get("XIANWAIWU_PACKAGED") == "1":
                from model_store import ensure_files
                ensure_files(records, CHECKPOINTS, download_progress)
            paths = [verified_checkpoint(record, name) for record in records]
            config, infer = roformer_model(*paths, device)
            if config["training"].get("target_instrument") != instrument or config["model"]["num_stems"] != 1:
                raise ValueError("吉他与键盘核对模型配置不匹配。")
            loaded[instrument] = int(config["audio"]["chunk_size"]), infer
            used.append(name)
        size, infer = loaded[instrument]
        import numpy as np
        frames = samples.shape[-1]
        if frames > size:
            raise ValueError("核对片段超出模型支持的长度。")
        block = np.pad(samples, ((0, 0), (0, size - frames)), mode="reflect")
        estimate = infer(block)
        if estimate.shape != (1, 2, size) or not np.isfinite(estimate).all():
            raise ValueError("吉他与键盘核对结果异常。")
        return estimate[0, :, :frames]

    return predict


def _level(x):
    import numpy as np
    return float(np.sqrt(np.mean(x * x, dtype=np.float64)))


def _similarity(x, y):
    import numpy as np
    return float(np.mean(x * y, dtype=np.float64)) / max(1e-16, _level(x) * _level(y))


def keyboard_overlap(mix, other, piano, first, second, expert):
    """Second opinion for an almost-full claim on 'other'. Never borrow from piano."""
    import numpy as np
    from scipy.signal import istft, stft

    volume = _level(other)
    has_piano = _level(piano) >= 0.1 * volume
    if (_similarity(first, second) < (0.8 if has_piano else 0.88)
            or _similarity(second, other) < (0.9 if has_piano else 0.65)):
        return None
    params = dict(nperseg=2048, noverlap=1792)

    def spectrum(x):
        return stft(x, **params)[2]

    def energy(x):
        return np.sum(x.real**2 + x.imag**2, axis=0)

    source = spectrum(other)
    power = energy(source)
    if has_piano:
        # A dedicated electric guitar estimate must agree with both views
        # and disagree with the already isolated keys.
        guide = expert("electric-guitar", mix)
        if (_level(guide) < 0.35 * volume or _similarity(guide, second) < 0.8
                or _similarity(guide, first) < 0.75 or abs(_similarity(guide, piano)) > 0.15):
            return None
        ratio = (spectrum(guide) * source.conj()).sum(axis=0) / (power + 1e-18)
        # Limit both the transfer and the remainder to the available magnitude.
        ratio /= np.maximum(1, abs(ratio))
        gain = 1 - (1 - ratio) / np.maximum(1, abs(1 - ratio))
    else:
        # Clean strums and electric keys can share fundamentals. Require an
        # independent, dark keys layer and correlated upper partials.
        hz = np.fft.rfftfreq(params["nperseg"], 1 / RATE).astype(np.float32)
        upper = (hz >= 1200) & (hz <= 6000)
        bright = np.sqrt(power[upper].sum(axis=0))
        if power[upper].sum() < 0.1 * power.sum() or bright.std() < 0.55 * bright.mean():
            return None
        guide = expert("keys", mix)
        keys = energy(spectrum(guide))
        if (_level(guide) < 0.2 * volume or _similarity(guide, other) < 0.35
                or keys[hz >= 1200].sum() > 0.02 * keys.sum()):
            return None
        bright -= bright.mean()
        keyboard = np.sqrt(keys.sum(axis=0))
        if abs(_similarity(bright, keyboard - keyboard.mean())) > 0.5:
            return None

        def support(estimate):
            spec = spectrum(estimate)
            band = spec[:, upper]
            dot = (band * source[:, upper].conj()).real.sum()
            if dot < 0.9 * np.sqrt(energy(band).sum() * power[upper].sum()):
                return 0.0
            strength = energy(spec)
            return strength / (strength + energy(source - spec) + 1e-18)

        # Below the bright band, retain only components moving with the attack.
        envelope = np.sqrt(power)
        envelope -= envelope.mean(axis=1, keepdims=True)
        sync = (envelope @ bright) / (np.linalg.norm(envelope, axis=1) * np.linalg.norm(bright) + 1e-16)
        low = 1 / (1 + (hz / 1100)**10)
        gate = 1 - low * (1 - np.clip((sync - 0.35) / 0.2, 0, 1))
        gain = gate[:, None] * support(first)**0.15 * support(second)**0.75
        gain *= power / (power + 2 * keys + 1e-18)
    part = istft(source * gain, **params)[1][:, :other.shape[-1]]
    return part if _level(part) >= 0.3 * volume else None


def guitar_candidate(mix, guitar, other, piano, predict, expert=None, resplit=None, mix_prediction=None):
    """Only reconsider near-total misses. Both estimates must support the same sound."""
    import numpy as np

    volume = _level(other)
    if (other.shape[-1] < 3 * RATE or volume < max(1e-5, 0.05 * _level(mix))
            or _level(guitar) > 0.06 * volume):
        return None
    if mix_prediction is None:
        mix_prediction = predict(mix)
    first = mix_prediction - guitar
    if _level(first) < 0.25 * volume or _similarity(first, other) < 0.5:
        return None
    second = predict(other)
    if _level(second) < 0.25 * volume or _similarity(second, other) < 0.5:
        return None

    agreement = _similarity(first, second)
    residual = _level(other - second) / volume
    accepted = agreement >= 0.94
    if residual < 0.5:
        # An almost complete claim on 'other' may include a keyboard.
        accepted = False
        if residual <= 0.1 and agreement >= 0.8:
            if _level(piano) > 0.1 * volume and abs(_similarity(second, piano)) < 0.1:
                scale = np.mean(first * piano, dtype=np.float64) / _level(piano)**2
                accepted = _similarity(first - piano * float(np.clip(scale, 0, 1)), second) >= 0.9
            else:
                accepted = agreement >= 0.96
    if not accepted:
        if expert is None:
            return None
        part = keyboard_overlap(mix, other, piano, first, second, expert)
        if part is not None or resplit is None or agreement < 0.7 or _similarity(second, other) < 0.65:
            return part

        # Surrounding audio may split the same keyboard between piano and other.
        # Retry once with short context. Its output can guide a mask but cannot
        # supply any audio to the full-length result.
        local = resplit(mix)
        guide = guitar_candidate(mix, local["guitar"], local["other"], local["piano"], predict,
                                 expert, mix_prediction=mix_prediction)
        if (guide is None or _similarity(guide, other) < 0.5 or _similarity(guide, second) < 0.6
                or _similarity(guide, first) < 0.5 or abs(_similarity(guide, piano)) > 0.15):
            return None
        return masked_guitar(other, piano, guide)

    # Both passes can agree on an electric piano buried in 'other', even
    # with bright synths playing over it. Check before making any transfer.
    if expert is not None and _level(piano) < 0.1 * volume:
        keys = expert("keys", mix)
        if _level(keys) >= 0.2 * volume and _similarity(keys, second) > 0.8:
            return None

    return masked_guitar(other, piano, second, first)


def masked_guitar(other, piano, guide, first=None):
    import numpy as np
    from scipy.signal import istft, stft

    # Soft masks share one gain across stereo channels. Only use phase and audio
    # from 'other', never add a second copy of the voice or rhythm section.
    params = dict(nperseg=2048, noverlap=1536)

    def spectrum(x):
        return stft(x, **params)[2]

    def energy(x):
        return np.sum(x.real ** 2 + x.imag ** 2, axis=0)

    source = spectrum(other)

    def support(estimate):
        part = spectrum(estimate)
        power = energy(part)
        return power / (power + energy(source - part) + 1e-18)

    power = energy(source)
    mask = power / (power + 0.5 * energy(spectrum(piano)) + 1e-18)
    if first is None:
        mask *= support(guide)
    else:
        mask *= support(guide) ** 0.75 * support(first) ** 0.15
    candidate = istft(source * mask, **params)[1][:, :other.shape[-1]]
    return candidate if _level(candidate) >= 0.2 * _level(other) else None


def recover_guitar(mixture, estimates, model_path, device, progress, expert=None, resplit=None):
    import numpy as np

    model = None

    def predict(samples):
        nonlocal model
        if model is None:
            model = load_model(model_path)
        return demucs_estimates(model, samples, device, "standard", report=False)["guitar"]

    guitar, other, piano = (estimates[k] for k in ("guitar", "other", "piano"))
    frames = mixture.shape[-1]
    transfer = np.zeros_like(other)
    # Use short local decisions so a guitar elsewhere in a song can't enable a
    # transfer here. Crossfade adjacent decisions, including a rejected neighbour.
    width, overlap = 7 * RATE, RATE // 4
    start = previous_end = 0
    while start < frames:
        end = min(start + width, frames)
        span = slice(start, end)
        # A retry uses the same mix. Cache only its expert predictions for this window.
        probes = {}

        def probe(name, samples):
            if name not in probes:
                probes[name] = expert(name, samples)
            return probes[name]

        part = guitar_candidate(mixture[:, span], guitar[:, span], other[:, span], piano[:, span],
                                predict, probe if expert else None, resplit if frames > width else None)
        if previous_end > start:
            fade = np.linspace(0, 1, previous_end - start, dtype=np.float32)
            transfer[:, start:previous_end] *= 1 - fade
            if part is not None:
                part[:, :len(fade)] *= fade
        if part is not None:
            transfer[:, span] += part
        progress(end / frames)
        if end == frames:
            break
        previous_end = end
        start = min(end - overlap, frames - 3 * RATE)
    if not np.any(transfer):
        if frames > width:
            raise NoGuitar("未补回吉他，已保留原版。可回原曲选约 7 秒做精细分离再试。")
        raise NoGuitar("未找到能单独补回的吉他，已保留原版。")
    # A new peak must never trigger extra group attenuation on the four untouched tracks.
    updated = guitar + transfer, other - transfer
    if max(np.max(np.abs(x)) for x in (guitar, other, *updated)) >= 1:
        raise NoGuitar("补回后音量可能过载，已保留原版。")
    estimates["guitar"], estimates["other"] = updated


def decode(source, ffmpeg, prepared=False):
    import numpy as np

    if prepared:
        # audio_job already cut and converted this internal file. Keep the
        # general decoder for external files and other WAV layouts.
        try:
            import soundfile as sf
            with sf.SoundFile(source) as audio:
                if (audio.channels, audio.samplerate, audio.subtype) == (2, RATE, "FLOAT"):
                    samples = audio.read(dtype="float32")
                    if len(samples) != audio.frames or not len(samples) or not np.isfinite(samples).all():
                        raise ValueError("选段音频不完整或包含异常采样值，请重新选择。")
                    return samples.T.copy()
        except (ImportError, OSError, RuntimeError):
            pass
    result = subprocess.run([ffmpeg, "-hide_banner", "-v", "error", "-nostdin", "-i", str(source),
                             "-map", "0:a:0", "-f", "f32le", "-ac", "2", "-ar", str(RATE), "pipe:1"],
                            check=False, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if result.returncode or len(result.stdout) < 8:
        if result.stderr:
            sys.stderr.buffer.write(result.stderr)
        raise ValueError("无法读取这份音频。请确认文件完整，并尝试重新导入。")
    samples = np.frombuffer(result.stdout, dtype="<f4").reshape(-1, 2).T.copy()
    if not np.isfinite(samples).all():
        raise ValueError("音频包含无法处理的采样值，请先重新保存为 WAV。")
    return samples


def write_stems(output_dir, results, ffmpeg):
    import numpy as np

    if not all(np.isfinite(track).all() for track in results.values()):
        raise RuntimeError("分离结果包含异常采样值。请换一段音频重试。")
    peak = max(float(np.max(np.abs(track))) for track in results.values())
    # All delivered tracks get the same trim if a track or their full mix could clip.
    if len(results) > 1:
        peak = max(peak, float(np.max(np.abs(sum(results.values())))))
    gain = min(1.0, 10 ** (-0.3 / 20) / peak) if peak >= 1.0 else 1.0
    linked = []
    with tempfile.TemporaryDirectory(prefix=".分离暂存-", dir=output_dir) as tmp:
        try:
            for name, track in results.items():
                draft = Path(tmp) / f"{name}.wav"
                interleaved = np.multiply(track.T, gain, dtype="<f4", order="C")
                subprocess.run([ffmpeg, "-hide_banner", "-v", "error", "-nostdin", "-f", "f32le",
                                "-ar", str(RATE), "-ac", "2", "-i", "pipe:0", "-c:a", "pcm_s24le",
                                str(draft)], input=memoryview(interleaved).cast("B"), check=True)
                del interleaved
            for name in results:
                filename = f"{name}.wav"
                target = output_dir / filename
                os.link(Path(tmp) / filename, target)
                linked.append(target)
        except BaseException:
            for target in linked:
                target.unlink(missing_ok=True)
            raise
    return round(20 * math.log10(gain), 3), round(peak, 7)


def run(args, device, initial_progress):
    ffmpeg = os.environ.get("SHISHENG_FFMPEG") or shutil.which("ffmpeg")
    if ffmpeg is None:
        raise ValueError("找不到音频读取工具 FFmpeg，请先安装后重试。")
    source = args.input.resolve()
    destination = args.output_dir.resolve()
    output_names = STEMS[args.mode]
    if not source.is_file():
        raise ValueError("源音频已移动或无法读取，请重新导入。")
    if not destination.is_dir():
        raise ValueError("找不到结果目录，请重新选择。")
    if any((destination / f"{name}.wav").exists() for name in output_names):
        raise ValueError("结果目录里已有同名文件，请换一个空目录。")

    started = time.monotonic()
    manifest = json.loads((ROOT / "模型清单.json").read_text(encoding="utf-8"))
    model_names = separation_models(args.mode, args.quality)
    if os.environ.get("XIANWAIWU_PACKAGED") == "1":
        sys.path.insert(0, str(ROOT.parent))
        from model_store import ensure_files
        ensure_files([manifest[name] for name in model_names], CHECKPOINTS,
                     lambda done, total, name: emit("progress", f"首次准备模型 {done / 1e6:.1f}/{total / 1e6:.1f} MB", min(3, int(3 * done / total)), device))
    uvr_runtime = "onnx" if device == "metal" else "onnxruntime"
    if UVR_INST in model_names and len(model_names) > 1 and find_spec(uvr_runtime) is None:
        raise ValueError("缺少人声分离运行组件，请重新运行引擎安装脚本。")
    if model_names == (UVR_INST,) and (not (CHECKPOINTS / manifest[UVR_INST]["filename"]).is_file()
                                      or find_spec(uvr_runtime) is None):
        model_names = ("htdemucs",)
        emit("fallback", "UVR 尚未准备好，使用 Demucs 研究模型", initial_progress, device)

    model_name = "+".join(model_names)
    if BS_SIX in model_names:
        backend = "mlx-bsroformer-sw" if device == "metal" else "torch-bsroformer-sw"
        if args.quality == "guitar":
            backend += "+demucs-guitar"
    elif BS_VOCALS in model_names:
        backend = "mlx-bsroformer-viperx" if device == "metal" else "torch-bsroformer-viperx"
    elif BS_KARA in model_names:
        backend = "mlx-uvr-bsroformer" if device == "metal" else "torch-uvr-bsroformer"
    elif UVR_INST in model_names:
        backend = "mlx-uvr" if device == "metal" else "onnxruntime-uvr"
    else:
        backend = "mlx-demucs" if device == "metal" else "torch-demucs"
    emit("progress", "检查本地模型", initial_progress, device, model=model_name, backend=backend)
    weights = {name: verified_checkpoint(manifest[name], name) for name in model_names}
    emit("progress", "读取音频", max(12, initial_progress), device)
    mixture = decode(source, ffmpeg, args.prepared_wav)
    if args.quality == "guitar" and mixture.shape[-1] < 3 * RATE:
        raise NoGuitar("找回吉他需要至少 3 秒。请选长一点的片段，已保留原版。")
    cache = os.environ.get("XIANWAIWU_PAIR_CACHE")
    cache_path = None
    instrumental = None
    vocal_job = UVR_INST in weights or BS_VOCALS in weights
    if cache and args.mode in ("pair", "lead3") and vocal_job and mixture.nbytes <= 256 * 1024**2:
        cache_path = Path(cache) / "instrumental.f32"
        key = pair_key(mixture, device, args.quality, first_stage_id(manifest, model_names))
        if args.mode == "lead3":
            instrumental = read_pair(cache_path, key, mixture)
    emit("progress", "准备分离", max(24, initial_progress), device)
    # Reuse model output only within this app session. The exact predictor input
    # includes both channels, the original context and any reflected padding.
    previous = os.environ.get("XIANWAIWU_BLOCK_READ")
    destination_blocks = os.environ.get("XIANWAIWU_BLOCK_WRITE")
    blocks = None
    if device == "metal" and args.quality in ("enhanced", "guitar") and (previous or destination_blocks):
        reserve = mixture.nbytes * (1 + len(output_names))
        blocks = BlockReuse(previous, destination_blocks, reserve)

    def prepare(name, config):
        return roformer_model(weights[name], weights[config], device, blocks=blocks,
                              verified_digest=manifest[name]["sha256"], config_digest=manifest[config]["sha256"])

    infer_start = time.monotonic()
    if BS_SIX in weights:
        phase = "精细分离音乐六轨"
        recover = args.quality == "guitar"
        steps = 32 if recover else 52
        emit("progress", phase, 35, device)
        prepared = prepare(BS_SIX, SIX_CONFIG)

        def split_six(samples, report=lambda _: None):
            return roformer_blocks(prepared, samples, args.quality, report, output_names)

        estimates = split_six(mixture, lambda fraction: emit("progress", phase, 35 + round(steps * fraction), device))
        if recover:
            used = []
            percent = 67

            def report_segment(fraction):
                nonlocal percent
                percent = 67 + round(20 * fraction)
                emit("progress", "分段核对「其他」中的吉他和键盘", percent, device)

            def report_download(done, total, _):
                emit("progress", f"准备吉他与键盘核对模型 {done / 1e6:.1f}/{total / 1e6:.1f} MB", percent, device)

            report_segment(0)
            recover_guitar(mixture, estimates, weights["htdemucs_6s"], device, report_segment,
                           guitar_experts(manifest, device, used, report_download), split_six)
            if used:
                model_name += "+" + "+".join(used)
                backend += "+mega"
    elif vocal_job:
        estimates = uvr_estimates(weights, mixture, device, args.quality, instrumental, prepare)
    else:
        estimates = demucs_estimates(load_model(weights[model_name]), mixture, device, args.quality)
    if blocks is not None and blocks.hits:
        emit("progress", f"已复用精细分离中相同的片段（{blocks.hits}）", 87, device)
    infer_seconds = time.monotonic() - infer_start
    results = {name: estimates[name] for name in output_names}

    emit("progress", "写入分轨文件", 91, device)
    try:
        gain_db, peak = write_stems(destination, results, ffmpeg)
    except (OSError, subprocess.CalledProcessError) as exc:
        print(str(exc), file=sys.stderr)
        raise ValueError("保存失败。请检查目录权限、同名文件和磁盘剩余空间。") from exc
    if args.mode == "pair" and cache_path is not None:
        save_pair(cache_path, key, estimates["instrumental"])
    emit("done", "分离完成", 100, device, model=model_name,
         backend=backend, quality=args.quality,
         elapsed=round(time.monotonic() - started, 3),
         inference=round(infer_seconds, 3), tracks=[f"{name}.wav" for name in results],
         sampleRate=RATE, frames=int(mixture.shape[-1]), gainDB=gain_db, preScalePeak=peak)


def cancel_job(*_):
    raise KeyboardInterrupt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--prepared-wav", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--mode", choices=STEMS, required=True)
    parser.add_argument("--device", choices=("auto", "cpu", "metal"), default="auto")
    parser.add_argument("--quality", choices=(*DEMUCS_QUALITY, "enhanced", "guitar"), default="standard")
    parser.add_argument("--metal-worker", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, cancel_job)
    try:
        if args.device == "auto" and sys.platform == "darwin" and os.uname().machine == "arm64":
            worker = subprocess.Popen([sys.executable, __file__, *sys.argv[1:], "--device", "metal", "--metal-worker"])
            try:
                code = worker.wait()
            except KeyboardInterrupt:
                worker.terminate()
                try:
                    worker.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    worker.kill()
                    worker.wait()
                raise
            if code == 0:
                return 0
            if code == 130:
                return 130
            if code == 2:
                return 2
            emit("fallback", "Mac GPU 这次未能完成，改用处理器重新分离", 0, "cpu")
        device = "cpu" if args.device == "auto" else args.device
        run(args, device, 4)
        return 0
    except KeyboardInterrupt:
        if not args.metal_worker:
            emit("error", "已取消分离", 0)
        return 130
    except NoGuitar as exc:
        emit("error", str(exc), 0, args.device, code="no_guitar")
        return 2
    except Exception as exc:
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        message = str(exc) if isinstance(exc, ValueError) else "本机分离失败。请尝试更短的选区或切换处理器。"
        if not args.metal_worker or isinstance(exc, ValueError):
            emit("error", message, 0, args.device)
        return 2 if isinstance(exc, ValueError) else 1


if __name__ == "__main__":
    sys.exit(main())
