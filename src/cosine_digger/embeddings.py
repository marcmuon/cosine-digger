"""Acoustic Rosetta Stone: frozen pretrained audio embeddings, CSLS proxy search,
stratified landmark building, and closed-loop hop-2 audio verification.

Base cosine-digger imports and runs cleanly even when the optional ``[audio]``
extra (numpy, onnxruntime, soundfile) is not installed: vector storage, CSLS
scoring, pool auditing, and hop-2 re-ranking fall back to pure Python when
numpy is absent, while ONNX model inference raises ``AudioExtraMissingError``.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import heapq
import importlib.util
import io
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
import struct
import subprocess
import tempfile
import threading
import time
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable
from urllib.parse import unquote, urlparse

import httpx

from . import storage
from .client import CosineAuthError, CosineHTTPError, CosineRequestError
from .config import helper_env, load_config, usable_key
from .models import Track
from .taste import normalize_artist

if TYPE_CHECKING:
    from .client import CosineClient
    from .slice_types import MoveCandidate, Resolution

try:
    import numpy as np  # type: ignore[import-not-found]
except ImportError:  # pragma: no cover - exercised when [audio] is not installed
    np = None  # type: ignore[assignment]


DEFAULT_MODEL_ID = "discogs-effnet"
MERT_MODEL_ID = "mert"
PREPROCESSING_VERSION = "essentia-musicnn-slaney-unit-tri-v1"
DEFAULT_MERT_REVISION = "12af15fef9d0ac838c3f475bfbbf26d2060dd4f5"
DEFAULT_MIN_SIM = 0.72
DEFAULT_MIN_POOL_TRACKS = 1000
DEFAULT_MIN_POOL_ARTISTS = 500
DEFAULT_CSLS_K = 10
FLAT_MARGIN_THRESHOLD = 0.03
BATCH_COLLAPSE_THRESHOLD = 0.30
DEFAULT_WINDOW_SECONDS = 20.0
DEFAULT_NUM_WINDOWS = 5

DISCOGS_EFFNET_URL = (
    "https://essentia.upf.edu/models/feature-extractors/"
    "discogs-effnet/discogs-effnet-bsdynamic-1.onnx"
)
DISCOGS_EFFNET_FILENAME = "discogs-effnet-bsdynamic-1.onnx"

ITUNES_SEARCH_URL = "https://itunes.apple.com/search"
DEEZER_SEARCH_URL = "https://api.deezer.com/search"

# Broad, stratified Discogs style buckets spanning cosine.club's full acoustic
# breadth. Never replace with a hand-picked list of target lookalikes.
STRATIFIED_STYLE_BUCKETS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("ambient", ("ambient", "ambient electronic", "space ambient", "tape ambient")),
    ("dark ambient", ("dark ambient", "ritual ambient", "isolationism")),
    ("drone", ("drone", "minimal drone", "organ drone")),
    ("dub", ("dub", "roots dub", "digital dub", "dub plate")),
    ("dub techno", ("dub techno", "chord dub", "deep dub techno")),
    ("experimental", ("experimental", "experimental electronic", "avant garde")),
    ("electroacoustic", ("electroacoustic", "musique concrete", "acousmatic")),
    ("leftfield", ("leftfield", "leftfield electronic", "outsider house")),
    ("downtempo", ("downtempo", "balearic", "chillout")),
    ("illbient", ("illbient", "abstract hip hop", "trip hop instrumental")),
    ("trip hop", ("trip hop", "bristol sound", "cinematic beats")),
    ("post-punk", ("post-punk", "coldwave", "no wave")),
    ("minimal synth", ("minimal synth", "minimal wave", "cold synth")),
    ("new wave", ("new wave", "synth wave", "art rock")),
    ("synth-pop", ("synth-pop", "italo synth", "electropop")),
    ("modern classical", ("modern classical", "contemporary classical", "neo-classical")),
    ("idm", ("idm", "braindance", "glitch electronic")),
    ("electro", ("electro", "detroit electro", "electro funk")),
    ("krautrock", ("krautrock", "kosmische", "motorik")),
    ("deep house", ("deep house", "detroit house", "jazz house")),
    ("microhouse", ("microhouse", "minimal techno", "clicks and cuts")),
    ("breakbeat", ("breakbeat", "jungle", "uk garage")),
    ("industrial", ("industrial", "ebm", "power electronics")),
    ("jazz fusion", ("jazz fusion", "spiritual jazz", "nu jazz")),
)


class AudioExtraMissingError(RuntimeError):
    """Raised when an audio encoder backend requires optional dependencies."""


class AudioDecodeError(RuntimeError):
    """Raised when an individual audio file or preview cannot be decoded."""


def has_audio_extra() -> bool:
    """Return True when numpy and onnxruntime are importable."""
    return (
        importlib.util.find_spec("numpy") is not None
        and importlib.util.find_spec("onnxruntime") is not None
    )


def has_mert_extra() -> bool:
    """Return True when torch and transformers are importable for MERT hop-2 re-ranking."""
    return (
        importlib.util.find_spec("torch") is not None
        and importlib.util.find_spec("transformers") is not None
    )


def models_cache_dir(home: Path | None = None) -> Path:
    """Return the local directory where cached ONNX/audio models are stored."""
    base = home if home is not None else load_config().home
    return Path(base).expanduser() / "models"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# Vector utilities (numpy fast path + pure-Python fallback)
# ---------------------------------------------------------------------------


def _as_float_list(vec: Any) -> list[float]:
    if np is not None and isinstance(vec, np.ndarray):
        return [float(x) for x in vec.ravel().tolist()]
    return [float(x) for x in vec]


def l2_normalize(vec: Any) -> Any:
    """Return an L2-normalized float32 vector (ndarray if numpy installed, else list[float])."""
    if np is not None:
        arr = np.asarray(vec, dtype=np.float32).ravel()
        if arr.size == 0:
            raise ValueError("Cannot L2-normalize an empty vector")
        norm = float(np.linalg.norm(arr))
        if not math.isfinite(norm) or norm <= 0.0:
            raise ValueError("Cannot L2-normalize a zero-norm or non-finite vector")
        return (arr / np.float32(norm)).astype(np.float32, copy=False)
    vals = _as_float_list(vec)
    if not vals:
        raise ValueError("Cannot L2-normalize an empty vector")
    norm = math.sqrt(sum(v * v for v in vals))
    if not math.isfinite(norm) or norm <= 0.0:
        raise ValueError("Cannot L2-normalize a zero-norm or non-finite vector")
    inv = 1.0 / norm
    return [v * inv for v in vals]


def pack_vector(vec: Any) -> tuple[bytes, int]:
    """L2-normalize and serialize a vector as raw little-endian float32 bytes."""
    normed = l2_normalize(vec)
    if np is not None and isinstance(normed, np.ndarray):
        arr = np.asarray(normed, dtype="<f4")
        return arr.tobytes(), int(arr.size)
    vals = _as_float_list(normed)
    return struct.pack(f"<{len(vals)}f", *vals), len(vals)


def unpack_vector(blob: bytes, dim: int) -> Any:
    """Deserialize little-endian float32 bytes back into a vector."""
    if dim <= 0:
        raise ValueError(f"Vector dim must be positive, got {dim}")
    expected_bytes = dim * 4
    if len(blob) != expected_bytes:
        raise ValueError(f"Expected {expected_bytes} bytes for dim={dim}, got {len(blob)}")
    if np is not None:
        return np.frombuffer(blob, dtype="<f4").copy()
    return list(struct.unpack(f"<{dim}f", blob))


def cosine_sim(a: Any, b: Any) -> float:
    """Cosine similarity between two vectors, clamped to [-1.0, 1.0]."""
    if np is not None:
        va = np.asarray(a, dtype=np.float32).ravel()
        vb = np.asarray(b, dtype=np.float32).ravel()
        if va.shape != vb.shape or va.size == 0:
            raise ValueError(f"Vector shape mismatch: {va.shape} vs {vb.shape}")
        na = float(np.linalg.norm(va))
        nb = float(np.linalg.norm(vb))
        if na <= 0.0 or nb <= 0.0:
            return 0.0
        val = float(np.dot(va, vb)) / (na * nb)
        return max(-1.0, min(1.0, val))
    va_list = _as_float_list(a)
    vb_list = _as_float_list(b)
    if len(va_list) != len(vb_list) or not va_list:
        raise ValueError(f"Vector length mismatch: {len(va_list)} vs {len(vb_list)}")
    dot = sum(x * y for x, y in zip(va_list, vb_list))
    na = math.sqrt(sum(x * x for x in va_list))
    nb = math.sqrt(sum(y * y for y in vb_list))
    if na <= 0.0 or nb <= 0.0:
        return 0.0
    return max(-1.0, min(1.0, dot / (na * nb)))


# ---------------------------------------------------------------------------
# Read-only safety guard & multi-window whole-track pooling
# ---------------------------------------------------------------------------


@contextmanager
def readonly_file_guard(path: Path) -> Iterator[os.stat_result]:
    """Verify a local audio file's mtime_ns is completely unchanged after reading."""
    pre_stat = os.stat(path)
    try:
        yield pre_stat
    finally:
        post_stat = os.stat(path)
        if pre_stat.st_mtime_ns != post_stat.st_mtime_ns:
            raise RuntimeError(
                f"SAFETY VIOLATION: mtime changed after reading {path}. "
                f"Before: {pre_stat.st_mtime_ns}, After: {post_stat.st_mtime_ns}"
            )


def sha256_file_readonly(path: Path) -> str:
    """Compute SHA-256 hex digest of a local file while enforcing read-only mtime safety."""
    digest = hashlib.sha256()
    with readonly_file_guard(path):
        with open(path, "rb") as fh:
            while True:
                chunk = fh.read(65536)
                if not chunk:
                    break
                digest.update(chunk)
    return digest.hexdigest()


def compute_window_offsets(
    duration_s: float,
    *,
    window_s: float = DEFAULT_WINDOW_SECONDS,
    num_windows: int = DEFAULT_NUM_WINDOWS,
    start_frac: float = 0.15,
    end_frac: float = 0.85,
) -> list[tuple[float, float]]:
    """Compute 3-5 evenly spaced (start_s, end_s) windows across 15%-85% of duration.

    Avoids the intro-only trap where only the first 24 seconds of a long track
    are embedded. Tracks shorter than or equal to ``window_s`` return a single
    full-clip window; short tracks slightly longer than ``window_s`` (e.g. 21-30s)
    space overlapping windows evenly across ``[0, duration_s - window_s]``.
    """
    if duration_s <= 0.0:
        return [(0.0, 0.0)]
    if duration_s <= window_s or num_windows <= 1:
        return [(0.0, duration_s)]
    n = max(3, min(5, int(num_windows)))
    w = min(window_s, duration_s)
    span_start = duration_s * start_frac
    span_end = duration_s * end_frac
    max_start = max(0.0, duration_s - w)

    if (span_end - span_start) < w or max_start < w:
        # Short track (> window_s, e.g. 21-30s): evenly space overlapping starts across [0, max_start].
        short_n = min(n, 3) if max_start < 5.0 else n
        windows: list[tuple[float, float]] = []
        for i in range(short_n):
            start = (i * max_start / (short_n - 1)) if short_n > 1 else 0.0
            end = min(duration_s, start + w)
            if not windows or abs(start - windows[-1][0]) >= 1e-3:
                windows.append((round(start, 3), round(end, 3)))
        return windows

    windows = []
    for i in range(n):
        center = span_start + i * (span_end - span_start) / (n - 1)
        start = max(0.0, min(max_start, center - w / 2.0))
        end = min(duration_s, start + w)
        if not windows or abs(start - windows[-1][0]) >= 0.5:
            windows.append((round(start, 3), round(end, 3)))
    return windows


def pool_window_embeddings(window_vecs: Sequence[Any]) -> Any:
    """Mean-pool per-window L2-normalized embeddings and L2-normalize the result."""
    if not window_vecs:
        raise ValueError("Cannot pool an empty sequence of window embeddings")
    normed = [l2_normalize(v) for v in window_vecs]
    if np is not None:
        stacked = np.stack([np.asarray(v, dtype=np.float32) for v in normed], axis=0)
        return l2_normalize(stacked.mean(axis=0))
    dim = len(normed[0])
    mean_vec = [
        sum(float(v[i]) for v in normed) / len(normed)
        for i in range(dim)
    ]
    return l2_normalize(mean_vec)


def window_max_similarity(window_vecs: Sequence[Any], target_vec: Any) -> float:
    """Optional max-match across full-track windows against a 30s preview vector."""
    if not window_vecs:
        raise ValueError("window_vecs must be non-empty")
    return max(cosine_sim(w, target_vec) for w in window_vecs)


# ---------------------------------------------------------------------------
# AudioEncoder protocol, decoding, DiscogsEffNetEncoder & pluggable registry
# ---------------------------------------------------------------------------


@runtime_checkable
class AudioEncoder(Protocol):
    model_id: str
    dim: int

    def embed_file(self, path: Path) -> Any: ...

    def embed_bytes(self, data: bytes, ext: str) -> Any: ...


def _require_audio_deps(*modules: str) -> None:
    missing = [m for m in modules if importlib.util.find_spec(m) is None]
    if missing:
        raise AudioExtraMissingError(
            f"Missing optional audio dependencies: {', '.join(missing)}. "
            "Install with: uv pip install -e '.[audio]' (or pip install 'cosine-digger[audio]')."
        )


def _resample_bandlimited(samples: Any, orig_sr: int, target_sr: int) -> Any:
    """Anti-aliased band-limited resampler using a Blackman-windowed sinc FIR low-pass filter."""
    if orig_sr == target_sr or samples.size == 0:
        return samples.astype(np.float32, copy=False)
    sig = np.asarray(samples, dtype=np.float64)
    if target_sr < orig_sr:
        # Cutoff slightly below new Nyquist to suppress aliasing before decimation.
        cutoff = 0.45 * (target_sr / orig_sr)
        num_taps = 127
        mid = (num_taps - 1) / 2.0
        n = np.arange(num_taps, dtype=np.float64) - mid
        kernel = 2.0 * cutoff * np.sinc(2.0 * cutoff * n) * np.blackman(num_taps)
        kernel /= kernel.sum()
        sig = np.convolve(sig, kernel, mode="same")
    new_len = max(1, int(round(sig.size * (target_sr / orig_sr))))
    x_old = np.linspace(0.0, 1.0, sig.size, endpoint=False)
    x_new = np.linspace(0.0, 1.0, new_len, endpoint=False)
    return np.interp(x_new, x_old, sig).astype(np.float32)


def _decode_with_ffmpeg(input_path: Path, target_sr: int = 16000) -> Any:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise AudioDecodeError(
            "ffmpeg is required to decode or resample this audio format."
        )
    cmd = [
        ffmpeg,
        "-v", "error",
        "-i", str(input_path),
        "-f", "f32le",
        "-acodec", "pcm_f32le",
        "-ac", "1",
        "-ar", str(target_sr),
        "pipe:1",
    ]
    proc = subprocess.run(cmd, env=helper_env(), capture_output=True, check=False)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()[:300]
        raise AudioDecodeError(f"ffmpeg failed to decode {input_path.name}: {err}")
    if not proc.stdout:
        raise AudioDecodeError(f"ffmpeg produced no audio samples for {input_path.name}")
    return np.frombuffer(proc.stdout, dtype="<f4").copy()


def decode_audio_mono_16k(
    path: Path | None = None,
    *,
    data: bytes | None = None,
    ext: str = ".m4a",
    target_sr: int = 16000,
) -> Any:
    """Decode a local audio file or in-memory bytes to mono float32 at ``target_sr``.

    Uses ``soundfile`` when available at matching sample rate, prefers ``ffmpeg``
    band-limited resampling when sample rates differ (falling back to a
    Blackman-windowed sinc FIR resampler), and falls back to ``ffmpeg`` for
    formats ``soundfile`` cannot decode (e.g. .m4a, .opus, .mp3). Local files
    are guarded by ``readonly_file_guard``.
    """
    _require_audio_deps("numpy")
    if (path is None) == (data is None):
        raise ValueError("Provide exactly one of path or data")

    try:
        import soundfile as sf  # type: ignore[import-not-found]
    except ImportError:
        sf = None

    has_ffmpeg = shutil.which("ffmpeg") is not None

    if path is not None:
        p = Path(path)
        with readonly_file_guard(p):
            if sf is not None:
                try:
                    info = sf.info(str(p))
                    if int(info.samplerate) == target_sr or not has_ffmpeg:
                        audio, sr = sf.read(str(p), dtype="float32", always_2d=True)
                        mono = audio.mean(axis=1).astype(np.float32, copy=False)
                        return _resample_bandlimited(mono, int(sr), target_sr)
                except Exception:
                    pass
            return _decode_with_ffmpeg(p, target_sr=target_sr)

    assert data is not None
    if sf is not None:
        try:
            audio, sr = sf.read(io.BytesIO(data), dtype="float32", always_2d=True)
            if int(sr) == target_sr or not has_ffmpeg:
                mono = audio.mean(axis=1).astype(np.float32, copy=False)
                return _resample_bandlimited(mono, int(sr), target_sr)
        except Exception:
            pass

    suffix = ext if ext.startswith(".") else f".{ext}"
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
            tmp.write(data)
            tmp_path = Path(tmp.name)
        return _decode_with_ffmpeg(tmp_path, target_sr=target_sr)
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def _hz_to_slaney_mel(hz: Any) -> Any:
    """Slaney mel scale matching Essentia's ``TensorflowInputMusiCNN``."""
    f = np.asarray(hz, dtype=np.float64)
    f_sp = 200.0 / 3.0
    min_log_hz = 1000.0
    min_log_mel = min_log_hz / f_sp
    logstep = math.log(6.4) / 27.0
    return np.where(
        f >= min_log_hz,
        min_log_mel + np.log(np.maximum(f, min_log_hz) / min_log_hz) / logstep,
        f / f_sp,
    )


def _slaney_mel_to_hz(mel: Any) -> Any:
    """Inverse Slaney mel scale matching Essentia's ``TensorflowInputMusiCNN``."""
    m = np.asarray(mel, dtype=np.float64)
    f_sp = 200.0 / 3.0
    min_log_hz = 1000.0
    min_log_mel = min_log_hz / f_sp
    logstep = math.log(6.4) / 27.0
    return np.where(
        m >= min_log_mel,
        min_log_hz * np.exp(logstep * (m - min_log_mel)),
        f_sp * m,
    )


def _build_mel_filterbank(
    sr: int = 16000, n_fft: int = 512, n_mels: int = 96, fmin: float = 0.0, fmax: float = 8000.0
) -> Any:
    """Build Essentia-compatible Slaney mel filterbank with ``unit_tri`` normalization."""
    n_freqs = n_fft // 2 + 1
    fft_freqs = np.linspace(0.0, sr / 2.0, n_freqs, dtype=np.float64)
    mel_points = np.linspace(_hz_to_slaney_mel(fmin), _hz_to_slaney_mel(fmax), n_mels + 2)
    hz_points = _slaney_mel_to_hz(mel_points)
    fb = np.zeros((n_mels, n_freqs), dtype=np.float64)
    for m in range(n_mels):
        left, center, right = hz_points[m], hz_points[m + 1], hz_points[m + 2]
        if center > left:
            up = (fft_freqs - left) / (center - left)
            fb[m] = np.where((fft_freqs >= left) & (fft_freqs <= center), up, fb[m])
        if right > center:
            down = (right - fft_freqs) / (right - center)
            fb[m] = np.where((fft_freqs > center) & (fft_freqs <= right), down, fb[m])
        if right > left:
            fb[m] *= 2.0 / (right - left)
    return fb.astype(np.float32)


def _log_mel_patches(
    samples_16k: Any,
    *,
    sr: int = 16000,
    n_fft: int = 512,
    hop: int = 256,
    n_mels: int = 96,
    patch_frames: int = 128,
) -> Any:
    """Compute Essentia TensorflowInputMusiCNN log-mel patches of shape (N, 128, 96)."""
    if samples_16k.size < n_fft:
        samples_16k = np.pad(samples_16k, (0, n_fft - samples_16k.size))
    num_frames = 1 + (samples_16k.size - n_fft) // hop
    idx = np.arange(n_fft)[None, :] + (np.arange(num_frames) * hop)[:, None]
    frames = samples_16k[idx].astype(np.float64) * np.hanning(n_fft)[None, :]
    spec = (np.abs(np.fft.rfft(frames, n=n_fft, axis=1)) ** 2).astype(np.float32)
    fb = _build_mel_filterbank(sr=sr, n_fft=n_fft, n_mels=n_mels)
    mel = np.matmul(spec, fb.T)
    log_mel = np.log10(1.0 + 10000.0 * np.maximum(mel, 0.0)).astype(np.float32)

    if log_mel.shape[0] < patch_frames:
        pad = patch_frames - log_mel.shape[0]
        log_mel = np.pad(log_mel, ((0, pad), (0, 0)))
    n_patches = max(1, log_mel.shape[0] // patch_frames)
    trimmed = log_mel[: n_patches * patch_frames]
    return trimmed.reshape(n_patches, patch_frames, n_mels).astype(np.float32)


def _download_model_atomic(url: str, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest.with_suffix(dest.suffix + ".part")
    try:
        with httpx.stream("GET", url, follow_redirects=True, timeout=120.0) as resp:
            resp.raise_for_status()
            with open(tmp_path, "wb") as fh:
                for chunk in resp.iter_bytes(chunk_size=131072):
                    if chunk:
                        fh.write(chunk)
        tmp_path.replace(dest)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _select_embedding_output(outputs: Sequence[Any], *, expected_dim: int | None = None) -> Any:
    """Select the embedding tensor output strictly.

    When ``expected_dim`` is specified (e.g. 1280 for Discogs-EffNet), requires
    an output with static last dim == ``expected_dim`` or an explicit embedding-named
    dynamic output; refuses models whose static outputs do not include ``expected_dim``.
    """
    if not outputs:
        raise RuntimeError("ONNX model has no outputs")

    def _last_dim(out: Any) -> int:
        shape = getattr(out, "shape", None)
        if shape and isinstance(shape[-1], int) and shape[-1] > 0:
            return int(shape[-1])
        return -1

    if expected_dim is not None:
        exact = [out for out in outputs if _last_dim(out) == expected_dim]
        if exact:
            for out in exact:
                if "embed" in (getattr(out, "name", "") or "").lower():
                    return out
            return exact[0]
        dynamic_embed = [
            out for out in outputs
            if _last_dim(out) < 0 and "embed" in (getattr(out, "name", "") or "").lower()
        ]
        if dynamic_embed:
            return dynamic_embed[0]
        dynamic_any = [out for out in outputs if _last_dim(out) < 0]
        if len(dynamic_any) == 1:
            return dynamic_any[0]
        dims = [_last_dim(out) for out in outputs]
        raise RuntimeError(
            f"ONNX model has no {expected_dim}-d embedding output (found output dims: {dims})"
        )

    for out in outputs:
        name = (getattr(out, "name", "") or "").lower()
        ld = _last_dim(out)
        if "embed" in name and (ld < 0 or ld >= 512):
            return out
    large = [out for out in outputs if _last_dim(out) >= 512]
    if large:
        return max(large, key=_last_dim)
    known = [out for out in outputs if _last_dim(out) > 0]
    if known:
        return max(known, key=_last_dim)
    return outputs[0]


class DiscogsEffNetEncoder:
    """Frozen Essentia discogs-effnet ONNX encoder with multi-window whole-track pooling."""

    model_id: str = DEFAULT_MODEL_ID
    dim: int = 1280

    def __init__(
        self,
        *,
        model_path: Path | None = None,
        download: bool = False,
        num_windows: int = DEFAULT_NUM_WINDOWS,
        window_s: float = DEFAULT_WINDOW_SECONDS,
        home: Path | None = None,
    ) -> None:
        _require_audio_deps("numpy", "onnxruntime")
        import onnxruntime as ort  # type: ignore[import-not-found]

        self.num_windows = num_windows
        self.window_s = window_s
        self.model_path = (
            Path(model_path).expanduser()
            if model_path is not None
            else models_cache_dir(home) / DISCOGS_EFFNET_FILENAME
        )
        if not self.model_path.exists():
            if not download:
                raise FileNotFoundError(
                    f"Model weights not found at {self.model_path}. "
                    "Run `cosine-digger embed scan` to download them."
                )
            _download_model_atomic(DISCOGS_EFFNET_URL, self.model_path)

        self._session = ort.InferenceSession(
            str(self.model_path), providers=["CPUExecutionProvider"]
        )
        inp = self._session.get_inputs()[0]
        self._input_name = inp.name
        dim0 = inp.shape[0] if getattr(inp, "shape", None) else None
        self._fixed_batch_size: int | None = int(dim0) if isinstance(dim0, int) and dim0 > 0 else None

        outputs = self._session.get_outputs()
        chosen = _select_embedding_output(outputs, expected_dim=1280)
        self._output_name = chosen.name
        if chosen.shape and isinstance(chosen.shape[-1], int) and chosen.shape[-1] > 0:
            self.dim = int(chosen.shape[-1])

    def _embed_samples_window(self, window_samples: Any) -> Any:
        patches = _log_mel_patches(window_samples)
        chunk_size = self._fixed_batch_size or 64
        vecs = []
        for start in range(0, patches.shape[0], chunk_size):
            batch = patches[start : start + chunk_size]
            orig_len = batch.shape[0]
            if self._fixed_batch_size is not None and orig_len < self._fixed_batch_size:
                pad_rows = self._fixed_batch_size - orig_len
                batch = np.pad(batch, ((0, pad_rows), (0, 0), (0, 0)), mode="constant")
            out = self._session.run([self._output_name], {self._input_name: batch})[0]
            vecs.append(np.asarray(out[:orig_len], dtype=np.float32))
        merged = np.concatenate(vecs, axis=0)
        return l2_normalize(merged.mean(axis=0))

    def _embed_samples_multi_window(self, samples_16k: Any) -> list[Any]:
        duration_s = float(samples_16k.size) / 16000.0
        offsets = compute_window_offsets(
            duration_s, window_s=self.window_s, num_windows=self.num_windows
        )
        window_vecs = []
        for start_s, end_s in offsets:
            i0 = max(0, int(round(start_s * 16000)))
            i1 = min(samples_16k.size, int(round(end_s * 16000)))
            segment = samples_16k[i0:i1] if i1 > i0 else samples_16k
            window_vecs.append(self._embed_samples_window(segment))
        return window_vecs

    def embed_file_windows(self, path: Path) -> list[Any]:
        """Return per-window L2-normalized embeddings across 15%-85% of the track."""
        samples = decode_audio_mono_16k(path=Path(path), target_sr=16000)
        return self._embed_samples_multi_window(samples)

    def embed_file(self, path: Path) -> Any:
        """Embed a local audio file with multi-window whole-track pooling (strictly read-only)."""
        return pool_window_embeddings(self.embed_file_windows(path))

    def embed_bytes(self, data: bytes, ext: str = ".m4a") -> Any:
        """Embed in-memory audio bytes (e.g. a 30s iTunes preview) without saving audio."""
        samples = decode_audio_mono_16k(data=data, ext=ext, target_sr=16000)
        return pool_window_embeddings(self._embed_samples_multi_window(samples))


class MERTEncoder:
    """Pluggable MERT musical-character encoder adapter for hop-2 direct re-ranking."""

    model_id: str = "mert"
    dim: int = 768

    def __init__(
        self,
        *,
        hf_model: str = "m-a-p/MERT-v1-95M",
        revision: str = DEFAULT_MERT_REVISION,
        download: bool = False,
        num_windows: int = DEFAULT_NUM_WINDOWS,
        window_s: float = DEFAULT_WINDOW_SECONDS,
        **_kwargs: Any,
    ) -> None:
        if not revision or len(revision) != 40 or any(c not in "0123456789abcdefABCDEF" for c in revision):
            raise ValueError(
                "MERTEncoder requires a pinned 40-character git commit SHA for revision "
                "when loading HuggingFace remote code."
            )
        _require_audio_deps("numpy", "torch", "transformers")
        import torch  # type: ignore[import-not-found]
        from transformers import AutoModel, Wav2Vec2FeatureExtractor  # type: ignore[import-not-found]

        self._torch = torch
        self._infer_lock = threading.Lock()
        self.num_windows = num_windows
        self.window_s = window_s
        try:
            self._processor = Wav2Vec2FeatureExtractor.from_pretrained(
                hf_model, revision=revision, trust_remote_code=True, local_files_only=True
            )
            self._model = AutoModel.from_pretrained(
                hf_model,
                revision=revision,
                trust_remote_code=True,
                local_files_only=True,
                use_safetensors=False,
            )
        except OSError:
            if not download:
                raise
            self._processor = Wav2Vec2FeatureExtractor.from_pretrained(
                hf_model, revision=revision, trust_remote_code=True, local_files_only=False
            )
            self._model = AutoModel.from_pretrained(
                hf_model,
                revision=revision,
                trust_remote_code=True,
                local_files_only=False,
                use_safetensors=False,
            )
        self._model.eval()
        self._device = "cpu"
        if getattr(torch.backends, "mps", None) is not None and torch.backends.mps.is_available():
            try:
                self._model = self._model.to("mps")
                self._device = "mps"
            except Exception:
                self._model = self._model.to("cpu")
                self._device = "cpu"
        self.dim = int(getattr(self._model.config, "hidden_size", 768))

    def _embed_samples(self, samples_24k: Any) -> Any:
        duration_s = float(samples_24k.size) / 24000.0
        offsets = compute_window_offsets(
            duration_s, window_s=self.window_s, num_windows=self.num_windows
        )
        vecs = []
        with self._infer_lock, self._torch.no_grad():
            for start_s, end_s in offsets:
                i0 = max(0, int(round(start_s * 24000)))
                i1 = min(samples_24k.size, int(round(end_s * 24000)))
                seg = samples_24k[i0:i1] if i1 > i0 else samples_24k
                inputs = self._processor(seg, sampling_rate=24000, return_tensors="pt")
                if self._device != "cpu":
                    try:
                        dev_inputs = {k: v.to(self._device) for k, v in inputs.items()}
                        out = self._model(**dev_inputs, output_hidden_states=True)
                    except Exception:
                        self._model = self._model.to("cpu")
                        self._device = "cpu"
                        out = self._model(**inputs, output_hidden_states=True)
                else:
                    out = self._model(**inputs, output_hidden_states=True)
                hidden_states = getattr(out, "hidden_states", None)
                if hidden_states and len(hidden_states) > 1:
                    pooled_layers = self._torch.stack(hidden_states[1:], dim=0).mean(dim=0)
                else:
                    pooled_layers = out.last_hidden_state
                vecs.append(l2_normalize(pooled_layers.mean(dim=1).squeeze(0).detach().cpu().float().numpy()))
        return pool_window_embeddings(vecs)

    def embed_file(self, path: Path) -> Any:
        samples = decode_audio_mono_16k(path=Path(path), target_sr=24000)
        return self._embed_samples(samples)

    def embed_bytes(self, data: bytes, ext: str = ".m4a") -> Any:
        samples = decode_audio_mono_16k(data=data, ext=ext, target_sr=24000)
        return self._embed_samples(samples)


class LAIONCLAPEncoder:
    """Pluggable LAION-CLAP musical-character encoder adapter for hop-2 direct re-ranking."""

    model_id: str = "laion-clap"
    dim: int = 512

    def __init__(
        self,
        *,
        hf_model: str = "laion/larger_clap_music",
        revision: str | None = None,
        download: bool = False,
        num_windows: int = DEFAULT_NUM_WINDOWS,
        window_s: float = DEFAULT_WINDOW_SECONDS,
        **_kwargs: Any,
    ) -> None:
        _require_audio_deps("numpy", "torch", "transformers")
        import torch  # type: ignore[import-not-found]
        from transformers import ClapModel, ClapProcessor  # type: ignore[import-not-found]

        self._torch = torch
        self._infer_lock = threading.Lock()
        self.num_windows = num_windows
        self.window_s = window_s
        local_only = not download
        load_kwargs: dict[str, Any] = {"local_files_only": local_only}
        if revision is not None:
            load_kwargs["revision"] = revision
        self._processor = ClapProcessor.from_pretrained(hf_model, **load_kwargs)
        self._model = ClapModel.from_pretrained(hf_model, **load_kwargs)
        self._model.eval()
        self.dim = int(getattr(self._model.config, "projection_dim", 512))

    def _embed_samples(self, samples_48k: Any) -> Any:
        duration_s = float(samples_48k.size) / 48000.0
        offsets = compute_window_offsets(
            duration_s, window_s=self.window_s, num_windows=self.num_windows
        )
        vecs = []
        with self._infer_lock, self._torch.no_grad():
            for start_s, end_s in offsets:
                i0 = max(0, int(round(start_s * 48000)))
                i1 = min(samples_48k.size, int(round(end_s * 48000)))
                seg = samples_48k[i0:i1] if i1 > i0 else samples_48k
                inputs = self._processor(audios=seg, sampling_rate=48000, return_tensors="pt")
                feat = self._model.get_audio_features(**inputs)
                vecs.append(l2_normalize(feat.squeeze(0).cpu().numpy()))
        return pool_window_embeddings(vecs)

    def embed_file(self, path: Path) -> Any:
        samples = decode_audio_mono_16k(path=Path(path), target_sr=48000)
        return self._embed_samples(samples)

    def embed_bytes(self, data: bytes, ext: str = ".m4a") -> Any:
        samples = decode_audio_mono_16k(data=data, ext=ext, target_sr=48000)
        return self._embed_samples(samples)


_ENCODER_REGISTRY: dict[str, Callable[..., AudioEncoder]] = {
    DEFAULT_MODEL_ID: DiscogsEffNetEncoder,
    "mert": MERTEncoder,
    "laion-clap": LAIONCLAPEncoder,
}
_ENCODER_CACHE: dict[str, AudioEncoder] = {}
_ENCODER_LOCK = threading.Lock()
MAX_PLEX_AUDIO_BYTES = 512 * 1024 * 1024
_PLEX_RATING_KEY_RE = re.compile(r"^[0-9]+$")


def register_encoder(model_id: str, factory: Callable[..., AudioEncoder]) -> None:
    """Register a custom AudioEncoder factory under ``model_id``."""
    if not model_id or not model_id.strip():
        raise ValueError("model_id must be non-empty")
    key = model_id.strip()
    _ENCODER_REGISTRY[key] = factory
    with _ENCODER_LOCK:
        _ENCODER_CACHE.pop(key, None)


def get_encoder(model_id: str = DEFAULT_MODEL_ID, **kwargs: Any) -> AudioEncoder:
    """Instantiate a registered AudioEncoder by ``model_id``."""
    factory = _ENCODER_REGISTRY.get(model_id)
    if factory is None:
        known = ", ".join(sorted(_ENCODER_REGISTRY))
        raise ValueError(f"Unknown audio encoder {model_id!r}. Available: {known}")
    return factory(**kwargs)


def get_cached_encoder(model_id: str = DEFAULT_MODEL_ID, *, download: bool = False) -> AudioEncoder:
    """Return a process-wide cached AudioEncoder so weights stay warm across moves."""
    with _ENCODER_LOCK:
        cached = _ENCODER_CACHE.get(model_id)
        if cached is not None:
            return cached
        inst = get_encoder(model_id, download=download)
        _ENCODER_CACHE[model_id] = inst
        return inst


def _validate_plex_base(plex_url: str) -> str | None:
    raw = (plex_url or "").strip().rstrip("/")
    if not raw:
        return None
    try:
        parsed = urlparse(raw)
    except ValueError:
        return None
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return None
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        return None
    try:
        _ = parsed.port
    except ValueError:
        return None
    return raw


def fetch_plex_audio_bytes(
    rating_key: str,
    *,
    plex_url: str,
    plex_token: str,
    client: httpx.Client | None = None,
    max_bytes: int = MAX_PLEX_AUDIO_BYTES,
) -> tuple[bytes, str] | None:
    """Read a Plex track's audio stream into memory (read-only, never follows redirects).

    Sends ``X-Plex-Token`` strictly in request headers (never in URLs), validates
    that ``rating_key`` is numeric and the returned part key is under
    ``/library/parts/`` with no traversal, and caps downloaded size at ``max_bytes``.
    """
    rk = (rating_key or "").strip()
    if not _PLEX_RATING_KEY_RE.fullmatch(rk):
        return None
    base = _validate_plex_base(plex_url)
    if base is None:
        return None
    try:
        token = usable_key(plex_token, "PLEX_TOKEN")
    except ValueError:
        return None
    if not token:
        return None

    own_client = client is None
    http = client or httpx.Client(timeout=30.0, follow_redirects=False, trust_env=False)
    try:
        meta_resp = http.get(
            f"{base}/library/metadata/{rk}",
            headers={"X-Plex-Token": token, "Accept": "application/json"},
            follow_redirects=False,
        )
        if meta_resp.status_code != 200:
            return None
        payload = meta_resp.json() or {}
        meta_list = (payload.get("MediaContainer") or {}).get("Metadata") or []
        if not meta_list or not isinstance(meta_list[0], dict):
            return None
        media_list = meta_list[0].get("Media") or []
        if not media_list or not isinstance(media_list[0], dict):
            return None
        part_list = media_list[0].get("Part") or []
        if not part_list or not isinstance(part_list[0], dict):
            return None
        part_key = str(part_list[0].get("key") or "").strip()
        parsed_part = urlparse(part_key)
        decoded_parts = unquote(parsed_part.path).split("/")
        if (
            not part_key.startswith("/library/parts/")
            or parsed_part.scheme
            or parsed_part.netloc
            or parsed_part.query
            or parsed_part.fragment
            or ".." in decoded_parts
            or "\\" in unquote(parsed_part.path)
        ):
            return None

        buf = bytearray()
        with http.stream(
            "GET",
            f"{base}{part_key}",
            headers={"X-Plex-Token": token},
            follow_redirects=False,
            timeout=120.0,
        ) as stream_resp:
            if stream_resp.status_code != 200:
                return None
            for chunk in stream_resp.iter_bytes(chunk_size=131072):
                if not chunk:
                    continue
                if len(buf) + len(chunk) > max_bytes:
                    return None
                buf.extend(chunk)
        if not buf:
            return None
        ext = Path(parsed_part.path).suffix.lower() or ".mp3"
        return bytes(buf), ext
    except (httpx.HTTPError, ValueError):
        return None
    finally:
        if own_client:
            http.close()


def embed_library_track_on_demand(
    conn: sqlite3.Connection,
    library_id: int,
    encoder: AudioEncoder,
    *,
    plex_url: str | None = None,
    plex_token: str | None = None,
    http_client: httpx.Client | None = None,
) -> Any | None:
    """Embed a single library track on demand (local file or Plex stream) and cache in SQLite."""
    cached = load_embedding(conn, "library", str(library_id), encoder.model_id)
    if cached is not None:
        return cached
    row = conn.execute("SELECT path FROM tracks WHERE id = ?", (int(library_id),)).fetchone()
    if row is None or not row[0]:
        return None
    raw_path = str(row[0])
    if raw_path.startswith("plex:"):
        if not plex_url or not plex_token:
            return None
        fetched = fetch_plex_audio_bytes(
            raw_path.split(":", 1)[1],
            plex_url=plex_url,
            plex_token=plex_token,
            client=http_client,
        )
        if fetched is None:
            return None
        audio_bytes, ext = fetched
        try:
            vec = encoder.embed_bytes(audio_bytes, ext)
        except AudioDecodeError:
            return None
        finally:
            del audio_bytes
        save_embedding(conn, "library", str(library_id), encoder.model_id, vec, commit=True)
        return vec

    if ":" in raw_path.split("/", 1)[0]:
        return None
    file_path = Path(raw_path)
    if not file_path.is_file():
        return None
    try:
        with readonly_file_guard(file_path):
            sha = sha256_file_readonly(file_path)
            vec = encoder.embed_file(file_path)
    except AudioDecodeError:
        return None
    save_embedding(
        conn, "library", str(library_id), encoder.model_id, vec, audio_sha256=sha, commit=True
    )
    return vec


def audio_rerank_status(db_path: Path | str) -> dict[str, Any]:
    """Return a read-only summary of installed audio encoders and cached embeddings."""
    mert_ok = has_mert_extra()
    audio_ok = has_audio_extra()
    active: str | None = MERT_MODEL_ID if mert_ok else (DEFAULT_MODEL_ID if audio_ok else None)
    counts = {"library": 0, "catalog": 0, "landmark": 0}
    db_file = Path(db_path).expanduser()
    if db_file.exists():
        try:
            with closing(sqlite3.connect(db_file.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
                has_table = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='track_embeddings'"
                ).fetchone()
                if has_table:
                    for kind, cnt in conn.execute(
                        "SELECT entity_kind, COUNT(DISTINCT entity_id) FROM track_embeddings GROUP BY entity_kind"
                    ).fetchall():
                        if kind in counts:
                            counts[str(kind)] = int(cnt)
        except (sqlite3.Error, OSError):
            pass
    return {
        "mert_installed": mert_ok,
        "audio_installed": audio_ok,
        "active_model": active,
        "embedded_library": counts["library"],
        "embedded_catalog": counts["catalog"],
        "landmarks": counts["landmark"],
    }


# ---------------------------------------------------------------------------
# SQLite embedding & landmark storage
# ---------------------------------------------------------------------------


def save_embedding(
    conn: sqlite3.Connection,
    entity_kind: str,
    entity_id: str,
    model_id: str,
    vec: Any,
    *,
    audio_sha256: str | None = None,
    commit: bool = True,
) -> None:
    """Upsert an L2-normalized float32 embedding into ``track_embeddings``."""
    if entity_kind not in ("library", "landmark", "catalog"):
        raise ValueError(f"Invalid entity_kind: {entity_kind!r}")
    blob, dim = pack_vector(vec)
    conn.execute(
        """INSERT INTO track_embeddings
           (entity_kind, entity_id, model_id, dim, vector, audio_sha256, embedded_at)
           VALUES (?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(entity_kind, entity_id, model_id) DO UPDATE SET
             dim = excluded.dim,
             vector = excluded.vector,
             audio_sha256 = COALESCE(excluded.audio_sha256, audio_sha256),
             embedded_at = excluded.embedded_at""",
        (entity_kind, str(entity_id), model_id, dim, blob, audio_sha256, _now_iso()),
    )
    if commit:
        conn.commit()


def load_embedding(
    conn: sqlite3.Connection,
    entity_kind: str,
    entity_id: str,
    model_id: str = DEFAULT_MODEL_ID,
) -> Any | None:
    """Load an embedding vector from ``track_embeddings``, or None if absent."""
    row = conn.execute(
        "SELECT dim, vector FROM track_embeddings WHERE entity_kind = ? AND entity_id = ? AND model_id = ?",
        (entity_kind, str(entity_id), model_id),
    ).fetchone()
    if row is None:
        return None
    return unpack_vector(row[1], int(row[0]))


def save_landmark(
    conn: sqlite3.Connection,
    *,
    cosine_id: str,
    artist: str,
    title: str,
    video_id: str | None = None,
    preview_url: str | None = None,
    source_seed: str | None = None,
    style_bucket: str | None = None,
    commit: bool = True,
) -> None:
    """Upsert metadata for a cosine.club landmark track in ``ambient_landmarks``."""
    conn.execute(
        """INSERT INTO ambient_landmarks
           (cosine_id, artist, title, video_id, preview_url, source_seed, style_bucket, added_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(cosine_id) DO UPDATE SET
             artist = excluded.artist,
             title = excluded.title,
             video_id = COALESCE(excluded.video_id, video_id),
             preview_url = COALESCE(excluded.preview_url, preview_url),
             source_seed = COALESCE(excluded.source_seed, source_seed),
             style_bucket = COALESCE(excluded.style_bucket, style_bucket)""",
        (cosine_id, artist, title, video_id, preview_url, source_seed, style_bucket, _now_iso()),
    )
    if commit:
        conn.commit()


@dataclass(frozen=True)
class PoolEntry:
    cosine_id: str
    artist: str
    title: str
    video_id: str | None
    entity_kind: str
    entity_id: str
    vector: Any
    style_bucket: str | None = None


def load_indexed_pool(
    conn: sqlite3.Connection,
    *,
    model_id: str = DEFAULT_MODEL_ID,
    exclude_library_id: int | str | None = None,
    exclude_cosine_ids: set[str] | None = None,
    exclude_recording_keys: set[str] | None = None,
) -> list[PoolEntry]:
    """Load all stored embeddings that map to a verified cosine.club track ID.

    Combines:
      1. ``library`` rows in ``tracks`` with ``cosine_verified = 1`` and ``cosine_track_id IS NOT NULL``
      2. ``landmark`` rows in ``ambient_landmarks``
    Deduplicates by ``cosine_id`` and excludes matching IDs or recording keys.
    """
    from .api import _key as _recording_key

    excluded_cosines = set(exclude_cosine_ids or ())
    excluded_keys = {k for k in (exclude_recording_keys or ()) if k and k != "|"}
    exclude_lib_str = str(exclude_library_id) if exclude_library_id is not None else None
    if exclude_lib_str is not None:
        row = conn.execute(
            "SELECT cosine_track_id, artist, title FROM tracks WHERE CAST(id AS TEXT) = ?",
            (exclude_lib_str,),
        ).fetchone()
        if row:
            if row[0]:
                excluded_cosines.add(str(row[0]))
            if row[1] and row[2]:
                rk = _recording_key(row[1], row[2])
                if rk != "|":
                    excluded_keys.add(rk)

    entries: list[PoolEntry] = []
    seen_cosines: set[str] = set()

    lib_rows = conn.execute(
        """SELECT te.entity_id, te.dim, te.vector, t.cosine_track_id, t.artist, t.title
           FROM track_embeddings te
           JOIN tracks t ON CAST(t.id AS TEXT) = te.entity_id
           WHERE te.entity_kind = 'library'
             AND te.model_id = ?
             AND t.cosine_verified = 1
             AND t.cosine_track_id IS NOT NULL
             AND trim(t.cosine_track_id) != ''
           ORDER BY te.entity_id""",
        (model_id,),
    ).fetchall()
    for entity_id, dim, blob, cosine_id, artist, title in lib_rows:
        cid = str(cosine_id).strip()
        if exclude_lib_str is not None and str(entity_id) == exclude_lib_str:
            continue
        if not cid or cid in excluded_cosines or cid in seen_cosines:
            continue
        if excluded_keys and artist and title and _recording_key(artist, title) in excluded_keys:
            continue
        seen_cosines.add(cid)
        entries.append(
            PoolEntry(
                cosine_id=cid,
                artist=artist or "",
                title=title or "",
                video_id=None,
                entity_kind="library",
                entity_id=str(entity_id),
                vector=unpack_vector(blob, int(dim)),
                style_bucket=None,
            )
        )

    lm_rows = conn.execute(
        """SELECT te.entity_id, te.dim, te.vector, l.cosine_id, l.artist, l.title, l.video_id, l.style_bucket
           FROM track_embeddings te
           JOIN ambient_landmarks l ON l.cosine_id = te.entity_id
           WHERE te.entity_kind = 'landmark'
             AND te.model_id = ?
           ORDER BY l.cosine_id""",
        (model_id,),
    ).fetchall()
    for entity_id, dim, blob, cosine_id, artist, title, video_id, style_bucket in lm_rows:
        cid = str(cosine_id).strip()
        if not cid or cid in excluded_cosines or cid in seen_cosines:
            continue
        if excluded_keys and artist and title and _recording_key(artist, title) in excluded_keys:
            continue
        seen_cosines.add(cid)
        entries.append(
            PoolEntry(
                cosine_id=cid,
                artist=artist or "",
                title=title or "",
                video_id=video_id,
                entity_kind="landmark",
                entity_id=str(entity_id),
                vector=unpack_vector(blob, int(dim)),
                style_bucket=style_bucket,
            )
        )

    return entries


# ---------------------------------------------------------------------------
# CSLS hubness correction, hard pool guard, flat-margin & collapse diagnostics
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ProxyMatch:
    cosine_id: str
    artist: str
    title: str
    video_id: str | None
    entity_kind: str
    entity_id: str
    raw_sim: float
    csls_score: float
    style_bucket: str | None = None


@dataclass(frozen=True)
class ProxySearchResult:
    proxies: list[ProxyMatch]
    pool_tracks: int
    pool_artists: int
    pool_too_small: bool = False
    flat_margin: bool = False
    rank_1_sim: float | None = None
    rank_50_sim: float | None = None
    margin_1_50: float | None = None
    warnings: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class BatchCollapseReport:
    collapsed: bool
    total_seeds: int
    matched_seeds: int
    top_proxy_id: str | None
    top_proxy_label: str | None
    top_proxy_count: int
    collapse_rate: float
    warning: str | None = None


@dataclass(frozen=True)
class HubStat:
    cosine_id: str
    artist: str
    title: str
    nn_count: int
    mean_rk: float


@dataclass(frozen=True)
class PoolAudit:
    model_id: str
    total_library: int
    embedded_library: int
    indexed_library: int
    landmarks: int
    pool_tracks: int
    pool_artists: int
    min_pool_tracks: int
    min_pool_artists: int
    passes_gate: bool
    style_buckets: dict[str, int]
    top_hubs: list[HubStat]


_RK_CACHE: dict[tuple[str, int, str], list[float]] = {}
_RK_CACHE_MAX = 16


def _pool_fingerprint(entries: Sequence[PoolEntry]) -> str:
    h = hashlib.sha256()
    for e in entries:
        h.update(e.cosine_id.encode("utf-8"))
        h.update(b"|")
        if np is not None and isinstance(e.vector, np.ndarray):
            arr = np.asarray(e.vector, dtype="<f4").ravel()
            h.update(struct.pack("<I", int(arr.size)))
            h.update(arr.tobytes())
        else:
            vals = _as_float_list(e.vector)
            h.update(struct.pack("<I", len(vals)))
            h.update(struct.pack(f"<{len(vals)}f", *vals))
    return h.hexdigest()


def _pool_similarity_neighbors(
    vectors: Sequence[Any], k: int
) -> tuple[list[float], list[list[int]]]:
    """Compute per-item mean top-k similarity ``r_k(x)`` and top-k neighbor indices."""
    n = len(vectors)
    if n <= 1 or k <= 0:
        return [0.0] * n, [[] for _ in range(n)]
    eff_k = min(k, n - 1)

    if np is not None:
        mat = np.stack([np.asarray(l2_normalize(v), dtype=np.float32) for v in vectors], axis=0)
        sim_mat = np.matmul(mat, mat.T)
        np.fill_diagonal(sim_mat, -np.inf)
        # argpartition for top-k indices per row
        top_idx = np.argpartition(sim_mat, -eff_k, axis=1)[:, -eff_k:]
        rows = np.arange(n)[:, None]
        top_vals = sim_mat[rows, top_idx]
        r_k = top_vals.mean(axis=1).astype(np.float64).tolist()
        neighbors = top_idx.tolist()
        return r_k, neighbors

    normed = [tuple(l2_normalize(v)) for v in vectors]
    heaps: list[list[tuple[float, int]]] = [[] for _ in range(n)]
    for i in range(n):
        vi = normed[i]
        hi = heaps[i]
        for j in range(i + 1, n):
            vj = normed[j]
            sim = sum(a * b for a, b in zip(vi, vj))
            if len(hi) < eff_k:
                heapq.heappush(hi, (sim, j))
            elif sim > hi[0][0]:
                heapq.heapreplace(hi, (sim, j))
            hj = heaps[j]
            if len(hj) < eff_k:
                heapq.heappush(hj, (sim, i))
            elif sim > hj[0][0]:
                heapq.heapreplace(hj, (sim, i))

    r_k = [
        (sum(sim for sim, _ in h) / len(h)) if h else 0.0
        for h in heaps
    ]
    neighbors = [[idx for _, idx in h] for h in heaps]
    return r_k, neighbors


def compute_pool_r_k(
    vectors: Sequence[Any],
    *,
    k: int = DEFAULT_CSLS_K,
    cache_key: tuple[str, int, str] | None = None,
) -> list[float]:
    """Compute ``r_k(x)`` (mean similarity to k nearest neighbors in the pool)."""
    if cache_key is not None and cache_key in _RK_CACHE:
        return _RK_CACHE[cache_key]
    r_k, _ = _pool_similarity_neighbors(vectors, k)
    if cache_key is not None:
        if len(_RK_CACHE) >= _RK_CACHE_MAX:
            _RK_CACHE.pop(next(iter(_RK_CACHE)))
        _RK_CACHE[cache_key] = r_k
    return r_k


def nearest_indexed_proxies(
    conn: sqlite3.Connection,
    query_vec: Any,
    *,
    model_id: str = DEFAULT_MODEL_ID,
    exclude_library_id: int | str | None = None,
    exclude_cosine_ids: set[str] | None = None,
    exclude_recording_keys: set[str] | None = None,
    top_k: int = 5,
    min_sim: float = DEFAULT_MIN_SIM,
    max_per_artist: int = 1,
    min_pool_tracks: int = DEFAULT_MIN_POOL_TRACKS,
    min_pool_artists: int = DEFAULT_MIN_POOL_ARTISTS,
    allow_small_pool: bool = False,
    csls_k: int = DEFAULT_CSLS_K,
) -> ProxySearchResult:
    """Find top-k CSLS-corrected indexed proxies in the combined library + landmark pool.

    Enforces a hard minimum pool diversity gate (default >= 1,000 tracks and >= 500
    distinct artists) unless ``allow_small_pool=True``.
    """
    pool = load_indexed_pool(
        conn,
        model_id=model_id,
        exclude_library_id=exclude_library_id,
        exclude_cosine_ids=exclude_cosine_ids,
        exclude_recording_keys=exclude_recording_keys,
    )
    pool_tracks = len(pool)
    pool_artists = len({normalize_artist(e.artist) for e in pool if normalize_artist(e.artist)})

    eff_min_tracks = (
        int(min_pool_tracks)
        if allow_small_pool
        else max(DEFAULT_MIN_POOL_TRACKS, int(min_pool_tracks))
    )
    eff_min_artists = (
        int(min_pool_artists)
        if allow_small_pool
        else max(DEFAULT_MIN_POOL_ARTISTS, int(min_pool_artists))
    )

    if (pool_tracks < eff_min_tracks or pool_artists < eff_min_artists) and not allow_small_pool:
        msg = (
            f"pool_too_small: indexed pool has {pool_tracks} tracks / {pool_artists} artists "
            f"(minimum {eff_min_tracks} tracks and {eff_min_artists} artists required). "
            "Run `cosine-digger embed landmarks --stratified` to build a broad pool."
        )
        return ProxySearchResult(
            proxies=[],
            pool_tracks=pool_tracks,
            pool_artists=pool_artists,
            pool_too_small=True,
            warnings=[msg],
        )

    if not pool:
        return ProxySearchResult(
            proxies=[],
            pool_tracks=0,
            pool_artists=0,
            pool_too_small=False,
            warnings=["Indexed embedding pool is empty."],
        )

    q_norm = l2_normalize(query_vec)
    vectors = [entry.vector for entry in pool]

    if np is not None:
        mat = np.stack([np.asarray(l2_normalize(v), dtype=np.float32) for v in vectors], axis=0)
        q_arr = np.asarray(q_norm, dtype=np.float32)
        if mat.shape[1] != q_arr.shape[0]:
            raise ValueError(f"Query dim {q_arr.shape[0]} does not match pool dim {mat.shape[1]}")
        raw_sims = np.clip(np.matmul(mat, q_arr), -1.0, 1.0).astype(np.float64).tolist()
    else:
        q_tuple = tuple(q_norm)
        raw_sims = [cosine_sim(q_tuple, v) for v in vectors]

    # CSLS: csls(q, x) = 2 * cos(q, x) - r_k(q) - r_k(x)
    eff_k = min(csls_k, len(pool))
    top_q_sims = heapq.nlargest(eff_k, raw_sims)
    r_k_q = sum(top_q_sims) / len(top_q_sims) if top_q_sims else 0.0

    cache_key = (model_id, csls_k, _pool_fingerprint(pool))
    r_k_pool = compute_pool_r_k(vectors, k=csls_k, cache_key=cache_key)
    csls_list = [2.0 * sim - r_k_q - rk for sim, rk in zip(raw_sims, r_k_pool)]

    warnings_list: list[str] = []
    sorted_raw = sorted(raw_sims, reverse=True)
    rank_1_sim = sorted_raw[0]
    rank_50_idx = min(49, len(sorted_raw) - 1)
    rank_50_sim = sorted_raw[rank_50_idx] if len(sorted_raw) >= 2 else None
    margin_1_50 = round(float(rank_1_sim - rank_50_sim), 3) if rank_50_sim is not None else None
    flat_margin = bool(margin_1_50 is not None and margin_1_50 < FLAT_MARGIN_THRESHOLD)
    if flat_margin and margin_1_50 is not None and rank_50_sim is not None:
        warnings_list.append(
            f"flat_margin: rank #1 ({rank_1_sim:.3f}) vs rank #{rank_50_idx + 1} ({rank_50_sim:.3f}) "
            f"margin is {margin_1_50:.3f} (< {FLAT_MARGIN_THRESHOLD:.2f}) — landmark pool may not cover this sound."
        )

    order = sorted(
        range(len(pool)),
        key=lambda idx: (-csls_list[idx], -raw_sims[idx], pool[idx].cosine_id),
    )

    proxies: list[ProxyMatch] = []
    artist_counts: Counter[str] = Counter()
    for idx in order:
        if len(proxies) >= top_k:
            break
        raw_sim = raw_sims[idx]
        if raw_sim < min_sim:
            continue
        entry = pool[idx]
        artist_key = normalize_artist(entry.artist) or entry.cosine_id
        if max_per_artist > 0 and artist_counts[artist_key] >= max_per_artist:
            continue
        artist_counts[artist_key] += 1
        proxies.append(
            ProxyMatch(
                cosine_id=entry.cosine_id,
                artist=entry.artist,
                title=entry.title,
                video_id=entry.video_id,
                entity_kind=entry.entity_kind,
                entity_id=entry.entity_id,
                raw_sim=round(float(raw_sim), 6),
                csls_score=round(float(csls_list[idx]), 6),
                style_bucket=entry.style_bucket,
            )
        )

    return ProxySearchResult(
        proxies=proxies,
        pool_tracks=pool_tracks,
        pool_artists=pool_artists,
        pool_too_small=False,
        flat_margin=flat_margin,
        rank_1_sim=round(float(rank_1_sim), 6),
        rank_50_sim=round(float(rank_50_sim), 6) if rank_50_sim is not None else None,
        margin_1_50=round(float(margin_1_50), 6) if margin_1_50 is not None else None,
        warnings=warnings_list,
    )


def check_batch_collapse(
    results_by_seed: Mapping[str, ProxySearchResult] | Sequence[ProxySearchResult],
    *,
    threshold: float = BATCH_COLLAPSE_THRESHOLD,
) -> BatchCollapseReport:
    """Detect hub collapse when >30% of seeds in a batch map to the same top proxy."""
    results = list(results_by_seed.values()) if isinstance(results_by_seed, Mapping) else list(results_by_seed)
    total_seeds = len(results)
    top_counts: Counter[str] = Counter()
    labels: dict[str, str] = {}
    matched_seeds = 0

    for res in results:
        if res.proxies:
            matched_seeds += 1
            top = res.proxies[0]
            top_counts[top.cosine_id] += 1
            labels[top.cosine_id] = f"{top.artist} - {top.title}" if top.artist else top.title

    if matched_seeds == 0 or not top_counts:
        return BatchCollapseReport(
            collapsed=False,
            total_seeds=total_seeds,
            matched_seeds=0,
            top_proxy_id=None,
            top_proxy_label=None,
            top_proxy_count=0,
            collapse_rate=0.0,
            warning=None,
        )

    top_id, top_count = top_counts.most_common(1)[0]
    collapse_rate = top_count / matched_seeds
    collapsed = matched_seeds >= 2 and top_count >= 2 and collapse_rate > threshold
    top_label = labels[top_id]
    warning = (
        f"Hub collapse detected: {top_count}/{matched_seeds} seeds ({collapse_rate:.0%}) "
        f"mapped to the same top proxy '{top_label}' ({top_id})."
        if collapsed
        else None
    )
    return BatchCollapseReport(
        collapsed=collapsed,
        total_seeds=total_seeds,
        matched_seeds=matched_seeds,
        top_proxy_id=top_id,
        top_proxy_label=top_label,
        top_proxy_count=top_count,
        collapse_rate=round(collapse_rate, 4),
        warning=warning,
    )


def audit_embedding_pool(
    conn: sqlite3.Connection,
    *,
    model_id: str = DEFAULT_MODEL_ID,
    min_pool_tracks: int = DEFAULT_MIN_POOL_TRACKS,
    min_pool_artists: int = DEFAULT_MIN_POOL_ARTISTS,
    csls_k: int = DEFAULT_CSLS_K,
    top_hubs: int = 10,
) -> PoolAudit:
    """Audit library embeddings, stratified landmarks, diversity gate, and hubness stats."""
    has_tables = (
        conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name IN ('track_embeddings', 'ambient_landmarks')"
        ).fetchone()[0]
        == 2
    )
    total_library = (
        conn.execute("SELECT COUNT(*) FROM tracks").fetchone()[0]
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='tracks'").fetchone()
        else 0
    )
    if not has_tables:
        return PoolAudit(
            model_id=model_id,
            total_library=total_library,
            embedded_library=0,
            indexed_library=0,
            landmarks=0,
            pool_tracks=0,
            pool_artists=0,
            min_pool_tracks=min_pool_tracks,
            min_pool_artists=min_pool_artists,
            passes_gate=False,
            style_buckets={},
            top_hubs=[],
        )

    embedded_library = conn.execute(
        "SELECT COUNT(*) FROM track_embeddings WHERE entity_kind = 'library' AND model_id = ?",
        (model_id,),
    ).fetchone()[0]
    indexed_library = conn.execute(
        """SELECT COUNT(*) FROM track_embeddings te
           JOIN tracks t ON CAST(t.id AS TEXT) = te.entity_id
           WHERE te.entity_kind = 'library'
             AND te.model_id = ?
             AND t.cosine_verified = 1
             AND t.cosine_track_id IS NOT NULL
             AND trim(t.cosine_track_id) != ''""",
        (model_id,),
    ).fetchone()[0]
    landmarks = conn.execute(
        """SELECT COUNT(*) FROM track_embeddings te
           JOIN ambient_landmarks l ON l.cosine_id = te.entity_id
           WHERE te.entity_kind = 'landmark' AND te.model_id = ?""",
        (model_id,),
    ).fetchone()[0]

    bucket_rows = conn.execute(
        """SELECT COALESCE(NULLIF(trim(l.style_bucket), ''), 'unclassified'), COUNT(*)
           FROM ambient_landmarks l
           JOIN track_embeddings te ON te.entity_kind = 'landmark' AND te.entity_id = l.cosine_id
           WHERE te.model_id = ?
           GROUP BY 1 ORDER BY 2 DESC, 1""",
        (model_id,),
    ).fetchall()
    style_buckets = {str(bucket): int(count) for bucket, count in bucket_rows}

    pool = load_indexed_pool(conn, model_id=model_id)
    pool_tracks = len(pool)
    pool_artists = len({normalize_artist(e.artist) for e in pool if normalize_artist(e.artist)})
    passes_gate = pool_tracks >= min_pool_tracks and pool_artists >= min_pool_artists

    hub_stats: list[HubStat] = []
    if len(pool) >= 2:
        vectors = [e.vector for e in pool]
        r_k, neighbors = _pool_similarity_neighbors(vectors, csls_k)
        nn_counts: Counter[int] = Counter()
        for nbrs in neighbors:
            for idx in nbrs:
                nn_counts[idx] += 1
        ranked_hubs = sorted(
            range(len(pool)),
            key=lambda idx: (-nn_counts[idx], -r_k[idx], pool[idx].cosine_id),
        )[:top_hubs]
        for idx in ranked_hubs:
            entry = pool[idx]
            hub_stats.append(
                HubStat(
                    cosine_id=entry.cosine_id,
                    artist=entry.artist,
                    title=entry.title,
                    nn_count=int(nn_counts[idx]),
                    mean_rk=round(float(r_k[idx]), 4),
                )
            )

    return PoolAudit(
        model_id=model_id,
        total_library=int(total_library),
        embedded_library=int(embedded_library),
        indexed_library=int(indexed_library),
        landmarks=int(landmarks),
        pool_tracks=pool_tracks,
        pool_artists=pool_artists,
        min_pool_tracks=min_pool_tracks,
        min_pool_artists=min_pool_artists,
        passes_gate=passes_gate,
        style_buckets=style_buckets,
        top_hubs=hub_stats,
    )


# ---------------------------------------------------------------------------
# Incremental library scan, iTunes previews & stratified landmark builder
# ---------------------------------------------------------------------------


def _parse_iso_ts(value: str | None) -> float | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def scan_library_embeddings(
    conn: sqlite3.Connection,
    encoder: AudioEncoder,
    *,
    limit: int | None = None,
    batch_size: int = 20,
    track_ids: Sequence[int] | None = None,
    on_progress: Callable[[int, int, str], None] | None = None,
) -> dict[str, int]:
    """Incrementally embed local library files in ``tracks`` (read-only, resumable).

    - Re-embeds files whose on-disk content/SHA-256 changed since the last scan.
    - When ``track_ids`` is provided, restricts scanning strictly to those track IDs.
    - Applies ``limit`` to eligible files needing embedding (never stalls on skipped rows).
    - Buffers each batch in memory and writes inside a single short SQLite transaction
      so no write lock is held across slow audio decoding.
    - Propagates safety violations and model-wide errors immediately; skips only
      individual unreadable/corrupt audio files.
    """
    if track_ids is not None:
        id_list = [int(i) for i in dict.fromkeys(track_ids)]
        if not id_list:
            return {
                "embedded": 0,
                "already_embedded": 0,
                "skipped": 0,
                "errors": 0,
                "total_tracks": 0,
            }
        placeholders = ",".join("?" for _ in id_list)
        rows = conn.execute(
            f"""SELECT t.id, t.path, t.artist, t.title, t.size_bytes,
                       te.audio_sha256, te.embedded_at
                FROM tracks t
                LEFT JOIN track_embeddings te
                  ON te.entity_kind = 'library'
                 AND te.entity_id = CAST(t.id AS TEXT)
                 AND te.model_id = ?
                WHERE t.id IN ({placeholders})
                ORDER BY t.id""",
            (encoder.model_id, *id_list),
        ).fetchall()
    else:
        rows = conn.execute(
            """SELECT t.id, t.path, t.artist, t.title, t.size_bytes,
                      te.audio_sha256, te.embedded_at
               FROM tracks t
               LEFT JOIN track_embeddings te
                 ON te.entity_kind = 'library'
                AND te.entity_id = CAST(t.id AS TEXT)
                AND te.model_id = ?
               ORDER BY t.id""",
            (encoder.model_id,),
        ).fetchall()
    total_tracks = len(rows)

    already_embedded = 0
    skipped = 0
    work_items: list[tuple[int, Path, str, str | None]] = []

    for track_id, raw_path, artist, title, stored_size, existing_sha, existing_at in rows:
        label = f"{artist} - {title}" if artist and title else str(raw_path or track_id)
        if not raw_path or ":" in str(raw_path).split("/", 1)[0]:
            skipped += 1
            continue
        file_path = Path(str(raw_path))
        if not file_path.is_file():
            skipped += 1
            continue

        precomputed_sha: str | None = None
        if existing_at is not None:
            try:
                precomputed_sha = sha256_file_readonly(file_path)
            except RuntimeError as exc:
                if "SAFETY VIOLATION" in str(exc):
                    raise
                skipped += 1
                continue
            except OSError:
                skipped += 1
                continue
            if existing_sha is not None and precomputed_sha == existing_sha:
                already_embedded += 1
                continue

        work_items.append((int(track_id), file_path, label, precomputed_sha))

    embedded = 0
    errors = 0
    total_pending = len(work_items) if limit is None else min(len(work_items), int(limit))
    pending_batch: list[tuple[int, Any, str]] = []

    def _flush_batch() -> None:
        if not pending_batch:
            return
        with conn:
            for tid, vec, sha in pending_batch:
                save_embedding(
                    conn,
                    "library",
                    str(tid),
                    encoder.model_id,
                    vec,
                    audio_sha256=sha,
                    commit=False,
                )
        pending_batch.clear()

    for idx, (track_id, file_path, label, precomputed_sha) in enumerate(work_items, start=1):
        if limit is not None and embedded >= int(limit):
            break
        try:
            with readonly_file_guard(file_path):
                audio_sha = precomputed_sha or sha256_file_readonly(file_path)
                vec = encoder.embed_file(file_path)
        except AudioDecodeError:
            errors += 1
            if on_progress:
                on_progress(min(embedded, total_pending), total_pending, label)
            continue

        # Validate vector before batching so non-finite / zero-norm model bugs fail immediately.
        l2_normalize(vec)
        pending_batch.append((track_id, vec, audio_sha))
        embedded += 1
        if len(pending_batch) >= max(1, batch_size):
            _flush_batch()
        if on_progress:
            on_progress(min(embedded, total_pending), total_pending, label)

    _flush_batch()

    return {
        "embedded": embedded,
        "already_embedded": already_embedded,
        "skipped": skipped,
        "errors": errors,
        "total_tracks": total_tracks,
    }


def _select_preview_match(
    artist: str,
    title: str,
    candidates: Sequence[tuple[str, str, str]],
) -> str | None:
    """Apply recording-level matching to preview candidates (rejecting remixes/prefix mismatches)."""
    from .seeds import _artist_matches_strict, _title_matches, track_recording_matches

    strict_matches: list[str] = []
    relaxed_matches: list[str] = []
    for found_artist, found_title, preview in candidates:
        if not preview:
            continue
        fa = found_artist.strip()
        ft = found_title.strip()
        if _artist_matches_strict(artist, fa) and _title_matches(title, ft):
            strict_matches.append(str(preview))
        elif track_recording_matches(artist, title, fa, ft):
            relaxed_matches.append(str(preview))
    if strict_matches:
        return strict_matches[0]
    if len(relaxed_matches) == 1:
        return relaxed_matches[0]
    return None


def fetch_deezer_preview_url(
    artist: str,
    title: str,
    *,
    client: httpx.Client | None = None,
) -> str | None:
    """Resolve a 30-second MP3 preview URL from Deezer's unauthenticated public Search API."""
    query = f"{artist} {title}".strip()
    if not query:
        return None
    own_client = client is None
    http = client or httpx.Client(timeout=15.0)
    try:
        results: list[dict[str, Any]] = []
        for attempt in range(2):
            resp = http.get(DEEZER_SEARCH_URL, params={"q": query, "limit": 5})
            if resp.status_code == 429:
                if attempt == 0:
                    time.sleep(1.5)
                    continue
                return None
            if resp.status_code != 200:
                return None
            payload = resp.json() or {}
            err = payload.get("error")
            if isinstance(err, dict) and err.get("code") == 4:
                if attempt == 0:
                    time.sleep(1.5)
                    continue
                return None
            results = payload.get("data") or []
            break
    except (httpx.HTTPError, ValueError):
        return None
    finally:
        if own_client:
            http.close()

    candidates = [
        (
            str((item.get("artist") or {}).get("name") or ""),
            str(item.get("title") or ""),
            str(item.get("preview") or ""),
        )
        for item in results
        if isinstance(item, dict) and item.get("preview")
    ]
    return _select_preview_match(artist, title, candidates)


def fetch_itunes_preview_url(
    artist: str,
    title: str,
    *,
    client: httpx.Client | None = None,
    rate_limit_state: dict[str, float] | None = None,
    rate_limit_lock: threading.Lock | None = None,
) -> str | None:
    """Resolve a 30-second audio preview URL from the unauthenticated iTunes Search API.

    Requires recording-level match (rejecting remixes and unrelated artist prefixes)
    before returning a preview URL to embed/cache. Honors ``rate_limit_state``
    cooldown when iTunes returns HTTP 403/429.
    """
    query = f"{artist} {title}".strip()
    if not query:
        return None
    if rate_limit_state is not None:
        if rate_limit_lock is not None:
            with rate_limit_lock:
                cooldown_until = rate_limit_state.get("cooldown_until", 0.0)
        else:
            cooldown_until = rate_limit_state.get("cooldown_until", 0.0)
        if time.monotonic() < cooldown_until:
            return None
    own_client = client is None
    http = client or httpx.Client(timeout=15.0)
    try:
        resp = http.get(
            ITUNES_SEARCH_URL,
            params={"term": query, "media": "music", "entity": "song", "limit": 5},
        )
        if resp.status_code in (403, 429):
            if rate_limit_state is not None:
                if rate_limit_lock is not None:
                    with rate_limit_lock:
                        backoff = min(120.0, max(30.0, rate_limit_state.get("backoff_s", 15.0) * 2.0))
                        rate_limit_state["backoff_s"] = backoff
                        rate_limit_state["cooldown_until"] = time.monotonic() + backoff
                else:
                    backoff = min(120.0, max(30.0, rate_limit_state.get("backoff_s", 15.0) * 2.0))
                    rate_limit_state["backoff_s"] = backoff
                    rate_limit_state["cooldown_until"] = time.monotonic() + backoff
            return None
        if resp.status_code != 200:
            return None
        if rate_limit_state is not None:
            if rate_limit_lock is not None:
                with rate_limit_lock:
                    rate_limit_state["backoff_s"] = 0.0
            else:
                rate_limit_state["backoff_s"] = 0.0
        results = (resp.json() or {}).get("results") or []
    except (httpx.HTTPError, ValueError):
        return None
    finally:
        if own_client:
            http.close()

    candidates = [
        (
            str(item.get("artistName") or ""),
            str(item.get("trackName") or ""),
            str(item.get("previewUrl") or ""),
        )
        for item in results
        if isinstance(item, dict) and item.get("previewUrl")
    ]
    return _select_preview_match(artist, title, candidates)


def fetch_preview_url(
    artist: str,
    title: str,
    *,
    client: httpx.Client | None = None,
    itunes_state: dict[str, float] | None = None,
    itunes_lock: threading.Lock | None = None,
) -> str | None:
    """Resolve a 30s preview URL: Deezer public API first, iTunes with 429 cooldown fallback."""
    url = fetch_deezer_preview_url(artist, title, client=client)
    if url:
        return url
    return fetch_itunes_preview_url(
        artist, title, client=client, rate_limit_state=itunes_state, rate_limit_lock=itunes_lock
    )


def embed_preview_url(
    preview_url: str,
    encoder: AudioEncoder,
    *,
    client: httpx.Client | None = None,
) -> Any | None:
    """Download a 30s preview into memory, embed it, and discard the audio bytes."""
    own_client = client is None
    http = client or httpx.Client(timeout=20.0, follow_redirects=True)
    try:
        resp = http.get(preview_url)
        if resp.status_code != 200 or not resp.content:
            return None
        path_ext = Path(urlparse(preview_url).path).suffix.lower() or ".m4a"
        return encoder.embed_bytes(resp.content, path_ext)
    except (httpx.HTTPError, AudioDecodeError):
        return None
    finally:
        if own_client:
            http.close()


def get_or_embed_catalog_track(
    conn: sqlite3.Connection,
    track: Track,
    encoder: AudioEncoder | None = None,
    *,
    model_id: str | None = None,
    http_client: httpx.Client | None = None,
    preview_resolver: Callable[[str, str], str | None] | None = None,
    rate_limit_s: float = 0.0,
    cancelled: Callable[[], bool] | None = None,
) -> Any | None:
    """Return a cached or newly embedded vector for a cosine.club catalog track."""
    effective_model = encoder.model_id if encoder is not None else (model_id or DEFAULT_MODEL_ID)
    for kind in ("catalog", "landmark"):
        cached = load_embedding(conn, kind, track.id, effective_model)
        if cached is not None:
            return cached

    lib_row = conn.execute(
        """SELECT te.dim, te.vector
           FROM track_embeddings te
           JOIN tracks t ON CAST(t.id AS TEXT) = te.entity_id
           WHERE te.entity_kind = 'library'
             AND te.model_id = ?
             AND t.cosine_track_id = ?
           LIMIT 1""",
        (effective_model, track.id),
    ).fetchone()
    if lib_row is not None:
        return unpack_vector(lib_row[1], int(lib_row[0]))

    if encoder is None:
        return None
    if cancelled is not None and cancelled():
        return None

    title = track.track or track.name
    if rate_limit_s > 0.0:
        time.sleep(rate_limit_s)
    if cancelled is not None and cancelled():
        return None
    preview_url = (
        preview_resolver(track.artist, title)
        if preview_resolver is not None
        else fetch_preview_url(track.artist, title, client=http_client)
    )
    if not preview_url:
        return None
    if cancelled is not None and cancelled():
        return None
    vec = embed_preview_url(preview_url, encoder, client=http_client)
    if vec is None:
        return None
    save_embedding(conn, "catalog", track.id, effective_model, vec, commit=True)
    return vec


def build_stratified_landmarks(
    conn: sqlite3.Connection,
    cosine_client: CosineClient,
    encoder: AudioEncoder,
    *,
    target: int = 3000,
    max_per_artist: int = 2,
    itunes_delay_s: float = 0.12,
    batch_size: int = 20,
    concurrency: int | None = None,
    buckets: Sequence[tuple[str, Sequence[str]]] = STRATIFIED_STYLE_BUCKETS,
    http_client: httpx.Client | None = None,
    preview_resolver: Callable[[str, str], str | None] | None = None,
    on_progress: Callable[[int, int, str], None] | None = None,
) -> dict[str, Any]:
    """Build a broad, stratified, resumable landmark pool across diverse style buckets.

    Samples cosine.club across non-overlapping style buckets + 1-hop diversity
    expansion, resolves 30s previews (Deezer first, iTunes cooldown fallback),
    embeds in memory (never saves audio files), and buffers writes into short
    SQLite transactions. Propagates authentication and model-wide errors immediately.
    """
    existing_ids = {
        str(row[0])
        for row in conn.execute(
            "SELECT entity_id FROM track_embeddings WHERE entity_kind = 'landmark' AND model_id = ?",
            (encoder.model_id,),
        ).fetchall()
    }
    artist_counts: Counter[str] = Counter()
    for (artist,) in conn.execute(
        """SELECT l.artist FROM ambient_landmarks l
           JOIN track_embeddings te ON te.entity_kind = 'landmark' AND te.entity_id = l.cosine_id
           WHERE te.model_id = ?""",
        (encoder.model_id,),
    ).fetchall():
        norm = normalize_artist(artist or "")
        if norm:
            artist_counts[norm] += 1

    bucket_counts: Counter[str] = Counter()
    for bucket, count in conn.execute(
        """SELECT COALESCE(l.style_bucket, ''), COUNT(*) FROM ambient_landmarks l
           JOIN track_embeddings te ON te.entity_kind = 'landmark' AND te.entity_id = l.cosine_id
           WHERE te.model_id = ? GROUP BY 1""",
        (encoder.model_id,),
    ).fetchall():
        if bucket:
            bucket_counts[str(bucket)] = int(count)

    added = 0
    skipped_no_preview = 0
    errors = 0
    total_count = len(existing_ids)
    per_bucket_quota = max(1, math.ceil(target / max(1, len(buckets))))
    pending_batch: list[tuple[dict[str, Any], Any]] = []
    workers = (
        max(1, int(concurrency))
        if concurrency is not None
        else (8 if (http_client is None and preview_resolver is None) else 1)
    )

    def _flush_batch() -> None:
        if not pending_batch:
            return
        with conn:
            for meta, vec in pending_batch:
                save_landmark(conn, commit=False, **meta)
                save_embedding(
                    conn,
                    "landmark",
                    meta["cosine_id"],
                    encoder.model_id,
                    vec,
                    commit=False,
                )
        pending_batch.clear()

    own_http = http_client is None
    http = http_client or httpx.Client(
        timeout=20.0,
        follow_redirects=True,
        limits=httpx.Limits(
            max_connections=max(16, workers * 3),
            max_keepalive_connections=max(10, workers * 2),
        ),
    )
    itunes_state: dict[str, float] = {}
    itunes_lock = threading.Lock()

    def _resolve_and_embed(track: Track, source_seed: str) -> tuple[Track, str, str, str | None, Any | None]:
        title = track.track or track.name
        preview_url = (
            preview_resolver(track.artist, title)
            if preview_resolver is not None
            else fetch_preview_url(
                track.artist, title, client=http, itunes_state=itunes_state, itunes_lock=itunes_lock
            )
        )
        if not preview_url:
            return track, source_seed, title, None, None
        vec = embed_preview_url(preview_url, encoder, client=http)
        return track, source_seed, title, preview_url, vec

    def _record_hit(bucket_name: str, track: Track, source_seed: str, title: str, preview_url: str, vec: Any) -> None:
        nonlocal added, total_count
        norm_art = normalize_artist(track.artist)
        if total_count >= target or bucket_counts[bucket_name] >= per_bucket_quota:
            return
        if track.id in existing_ids:
            return
        if norm_art and artist_counts[norm_art] >= max_per_artist:
            return
        pending_batch.append((
            {
                "cosine_id": track.id,
                "artist": track.artist,
                "title": title,
                "video_id": track.video_id,
                "preview_url": preview_url,
                "source_seed": source_seed,
                "style_bucket": bucket_name,
            },
            vec,
        ))
        existing_ids.add(track.id)
        if norm_art:
            artist_counts[norm_art] += 1
        bucket_counts[bucket_name] += 1
        added += 1
        total_count += 1
        if len(pending_batch) >= max(1, batch_size):
            _flush_batch()
        if on_progress:
            on_progress(total_count, target, f"[{bucket_name}] {track.artist} - {title}")

    try:
        for bucket_name, queries in buckets:
            if total_count >= target:
                break
            if bucket_counts[bucket_name] >= per_bucket_quota:
                continue

            candidates: list[tuple[Track, str]] = []
            seen_bucket: set[str] = set()
            for q in queries:
                try:
                    hits = cosine_client.search(q, limit=100)
                except CosineAuthError:
                    raise
                except (CosineHTTPError, CosineRequestError):
                    continue
                for hit in hits:
                    if hit.id not in existing_ids and hit.id not in seen_bucket:
                        seen_bucket.add(hit.id)
                        candidates.append((hit, f"search:{q}"))
                # Shallow 1-hop diversity sampling from up to 3 distinct hits per query
                for seed_hit in hits[:3]:
                    if len(candidates) >= per_bucket_quota * 4:
                        break
                    try:
                        sim_data = cosine_client.similar(seed_hit.id, limit=50)
                    except CosineAuthError:
                        raise
                    except (CosineHTTPError, CosineRequestError):
                        continue
                    for sim_track in sim_data.similar_tracks:
                        if sim_track.id not in existing_ids and sim_track.id not in seen_bucket:
                            seen_bucket.add(sim_track.id)
                            candidates.append((sim_track, f"similar:{seed_hit.id}"))

            if workers == 1:
                for track, source_seed in candidates:
                    if total_count >= target or bucket_counts[bucket_name] >= per_bucket_quota:
                        break
                    if track.id in existing_ids:
                        continue
                    norm_art = normalize_artist(track.artist)
                    if norm_art and artist_counts[norm_art] >= max_per_artist:
                        continue
                    if itunes_delay_s > 0.0:
                        time.sleep(itunes_delay_s)
                    track_out, seed_out, title, preview_url, vec = _resolve_and_embed(track, source_seed)
                    if not preview_url:
                        skipped_no_preview += 1
                        continue
                    if vec is None:
                        errors += 1
                        continue
                    _record_hit(bucket_name, track_out, seed_out, title, preview_url, vec)
            else:
                # Pre-filter to avoid wasting network calls on already-saturated artists
                filtered: list[tuple[Track, str]] = []
                queued_per_artist: Counter[str] = Counter()
                for track, source_seed in candidates:
                    if track.id in existing_ids:
                        continue
                    norm_art = normalize_artist(track.artist)
                    if norm_art:
                        rem_slots = max_per_artist - artist_counts[norm_art]
                        if rem_slots <= 0 or queued_per_artist[norm_art] >= rem_slots * 2:
                            continue
                        queued_per_artist[norm_art] += 1
                    filtered.append((track, source_seed))

                offset = 0
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    while (
                        offset < len(filtered)
                        and total_count < target
                        and bucket_counts[bucket_name] < per_bucket_quota
                    ):
                        needed = min(target - total_count, per_bucket_quota - bucket_counts[bucket_name])
                        wave_len = max(workers * 3, min(len(filtered) - offset, needed * 2))
                        wave = filtered[offset : offset + wave_len]
                        offset += len(wave)
                        futs = [pool.submit(_resolve_and_embed, tr, ss) for tr, ss in wave]
                        for fut in as_completed(futs):
                            track_out, seed_out, title, preview_url, vec = fut.result()
                            if not preview_url:
                                skipped_no_preview += 1
                            elif vec is None:
                                errors += 1
                            else:
                                _record_hit(bucket_name, track_out, seed_out, title, preview_url, vec)
                            if total_count >= target or bucket_counts[bucket_name] >= per_bucket_quota:
                                for pending_fut in futs:
                                    pending_fut.cancel()
                                break

        _flush_batch()
    finally:
        if own_http:
            http.close()

    return {
        "added": added,
        "total_landmarks": total_count,
        "target": target,
        "skipped_no_preview": skipped_no_preview,
        "errors": errors,
        "style_buckets": dict(bucket_counts),
    }


# ---------------------------------------------------------------------------
# Closed-loop hop-2 direct audio verification / re-ranking & runtime factories
# ---------------------------------------------------------------------------


def rerank_candidates_by_seed_audio(
    candidates: list[MoveCandidate],
    seed_vecs_by_origin: Mapping[str, Any],
    candidate_vecs: Mapping[Any, Any],
    *,
    proxy_sims_by_origin: Mapping[str, float] | None = None,
    model_id: str = DEFAULT_MODEL_ID,
    seed_models_by_origin: Mapping[str, str] | None = None,
    top_n: int = 75,
    blend_alpha: float = 0.55,
    drift_floor: float = 0.50,
) -> tuple[list[MoveCandidate], list[dict]]:
    """Re-rank acoustic-origin candidates directly against their original unindexed seed audio.

    In mixed moves (exact + acoustic seeds), candidates supplied solely by exact
    origins are left untouched (no unrelated ``proxy_sim``, no ``direct_audio_sim``,
    and no score penalty). Drift diagnostics are computed independently per
    acoustic origin over only candidates supported by that origin.
    """
    from .api import track_key

    if not candidates or not seed_vecs_by_origin:
        return candidates, []

    copied = [c.model_copy(deep=True) for c in candidates]
    proxy_sims = proxy_sims_by_origin or {}
    origin_models = seed_models_by_origin or {}

    window = copied[:top_n]
    tail = copied[top_n:]

    def _supporting_acoustic_origin(route: dict[str, Any]) -> str | None:
        seed_scores = route.get("seed_scores")
        if isinstance(seed_scores, dict) and seed_scores:
            supported = [
                oid for oid in seed_vecs_by_origin
                if seed_scores.get(oid) is not None
            ]
            if not supported:
                return None
            return max(supported, key=lambda oid: float(seed_scores[oid]))
        for key in ("nearest_seed", "layout_seed"):
            oid = route.get(key)
            if oid in seed_vecs_by_origin:
                return str(oid)
        return None

    def _lookup_cand_vec(oid: str, tid: str, seed_vec: Any) -> Any | None:
        m = origin_models.get(oid, model_id)
        vec = candidate_vecs.get((m, tid))
        if vec is None:
            vec = candidate_vecs.get(tid)
        if vec is None:
            return None
        if len(vec) != len(seed_vec):
            return None
        return vec

    measured_sims: dict[int, float] = {}
    origin_for_idx: dict[int, str] = {}
    for idx, cand in enumerate(window):
        route = cand.route
        origin = _supporting_acoustic_origin(route)
        if origin is None:
            continue
        origin_for_idx[idx] = origin
        eff_model = origin_models.get(origin, model_id)
        if origin in proxy_sims:
            route["proxy_sim"] = round(float(proxy_sims[origin]), 4)
        route["hop2_model_id"] = eff_model
        route["acoustic_origin_id"] = origin

        cand_vec = _lookup_cand_vec(origin, cand.ranked.track.id, seed_vecs_by_origin[origin])
        if cand_vec is not None:
            d_sim = cosine_sim(seed_vecs_by_origin[origin], cand_vec)
            measured_sims[idx] = d_sim
            route["direct_audio_sim"] = round(float(d_sim), 4)
        else:
            route["direct_audio_sim"] = None

    if not origin_for_idx:
        return copied, []

    if measured_sims:
        pos_vals = sorted(max(0.0, min(1.0, s)) for s in measured_sims.values())
        mid = len(pos_vals) // 2
        median_d = (
            pos_vals[mid]
            if len(pos_vals) % 2 == 1
            else 0.5 * (pos_vals[mid - 1] + pos_vals[mid])
        )
    else:
        median_d = 0.5

    has_untouched = len(origin_for_idx) < len(window)
    combined_scores: list[float] = []
    for idx, cand in enumerate(window):
        base = float(cand.ranked.final_score)
        if idx not in origin_for_idx:
            # Untouched candidate from exact / non-acoustic origin keeps its score intact.
            combined_scores.append(max(0.0, base))
            continue
        if idx in measured_sims:
            d_sim = measured_sims[idx]
            d_pos = max(0.0, min(1.0, d_sim))
            combined = (1.0 - blend_alpha) * base + blend_alpha * d_pos
            if d_sim < drift_floor:
                combined *= 0.5
        else:
            combined = (1.0 - blend_alpha) * base + blend_alpha * (0.9 * median_d)
        combined_scores.append(max(0.0, combined))

    window_order = sorted(
        range(len(window)),
        key=lambda i: (
            -combined_scores[i],
            track_key(window[i].ranked.track),
            window[i].ranked.track.id,
        ),
    )
    reranked_window = [window[i] for i in window_order]
    reranked_scores = [combined_scores[i] for i in window_order]

    all_candidates = reranked_window + tail
    min_window_score = min(reranked_scores) if reranked_scores else 1.0
    tail_scores: list[float] = []
    for c in tail:
        if _supporting_acoustic_origin(c.route) is None:
            # Preserve exact-only candidates' scores untouched even in the tail.
            has_untouched = True
            tail_scores.append(max(0.0, float(c.ranked.final_score)))
        else:
            tail_scores.append(max(0.0, float(c.ranked.final_score) * min_window_score * 0.9))
    all_scores = reranked_scores + tail_scores
    max_score = max(all_scores, default=0.0)

    # In mixed moves where exact candidates are untouched, preserve their [0, 1] scale
    # unless max_score exceeds 1.0; in all-acoustic moves normalize top score to 1.0.
    scale = max_score if (not has_untouched or max_score > 1.0) else 1.0
    for cand, raw in zip(all_candidates, all_scores):
        norm = min(1.0, max(0.0, raw / scale)) if scale > 0.0 else 0.0
        cand.ranked = cand.ranked.model_copy(update={"final_score": norm})
    all_candidates.sort(
        key=lambda c: (-c.ranked.final_score, track_key(c.ranked.track), c.ranked.track.id)
    )

    # Compute drift independently per acoustic origin over only its supported candidates.
    notes: list[dict] = []
    for origin_id, p_sim in proxy_sims.items():
        if p_sim < 0.75:
            continue
        origin_direct = [
            float(c.route["direct_audio_sim"])
            for c in all_candidates
            if c.route.get("acoustic_origin_id") == origin_id
            and c.route.get("direct_audio_sim") is not None
        ][:10]
        if not origin_direct:
            continue
        mean_direct = sum(origin_direct) / len(origin_direct)
        if (p_sim - mean_direct >= 0.15) or (mean_direct < 0.65):
            notes.append(
                {
                    "code": "S-N-ACOUSTIC-DRIFT",
                    "params": {
                        "proxy_sim": f"{p_sim:.2f}",
                        "direct_sim": f"{mean_direct:.2f}",
                    },
                    "message": (
                        f"Proxy sim {p_sim:.2f} → direct seed match {mean_direct:.2f}: "
                        "cosine.club's catalog may be thin for this sound."
                    ),
                    "phase": "near",
                }
            )

    return all_candidates, notes


def make_acoustic_proxy_lookup(
    db_path: Path | str,
    *,
    model_id: str = DEFAULT_MODEL_ID,
    top_k: int = 5,
    min_sim: float = DEFAULT_MIN_SIM,
    min_pool_tracks: int = DEFAULT_MIN_POOL_TRACKS,
    min_pool_artists: int = DEFAULT_MIN_POOL_ARTISTS,
    allow_small_pool: bool = False,
) -> Callable[[int], ProxySearchResult | None]:
    """Create a DB-backed acoustic proxy lookup callable for ``resolve_move_origins``."""
    db_file = Path(db_path)

    def lookup(library_id: int) -> ProxySearchResult | None:
        if not db_file.exists():
            return None
        with closing(storage.connect(db_file)) as conn:
            has_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='track_embeddings'"
            ).fetchone()
            if not has_table:
                return None
            vec = load_embedding(conn, "library", str(library_id), model_id)
            if vec is None:
                return None
            return nearest_indexed_proxies(
                conn,
                vec,
                model_id=model_id,
                exclude_library_id=library_id,
                top_k=top_k,
                min_sim=min_sim,
                min_pool_tracks=min_pool_tracks,
                min_pool_artists=min_pool_artists,
                allow_small_pool=allow_small_pool,
            )

    return lookup


def make_hop2_reranker(
    db_path: Path | str,
    *,
    model_id: str = DEFAULT_MODEL_ID,
    hop2_model_id: str | None = None,
    encoder: AudioEncoder | None = None,
    preview_resolver: Callable[[str, str], str | None] | None = None,
    allow_live_previews: bool = False,
    cancelled: Callable[[], bool] | None = None,
    max_live_lookups: int = 20,
    concurrency: int = 8,
    plex_url: str | None = None,
    plex_token: str | None = None,
    on_progress: Callable[[str], None] | None = None,
    top_n: int = 75,
    blend_alpha: float = 0.55,
) -> Callable[[Resolution, list[MoveCandidate]], tuple[list[MoveCandidate], list[dict]]]:
    """Create a DB-backed closed-loop hop-2 re-ranker for ``iter_move_batches``.

    Cache-only by default (``allow_live_previews=False``). When live previews are
    explicitly enabled, embeds missing seed tracks on demand (local file or Plex
    stream), fetches up to ``max_live_lookups`` uncached candidate previews
    concurrently (never touching SQLite from worker threads), honors ``cancelled``
    at every boundary, and writes all new vectors on the main thread.
    """
    db_file = Path(db_path)
    target_model = hop2_model_id or (encoder.model_id if encoder is not None else MERT_MODEL_ID)

    def rerank(
        resolution: Resolution, candidates: list[MoveCandidate]
    ) -> tuple[list[MoveCandidate], list[dict]]:
        if not candidates or not resolution.acoustic_origins or not db_file.exists():
            return candidates, []
        if cancelled is not None and cancelled():
            return candidates, []

        active_encoder = encoder

        seed_vecs: dict[str, Any] = {}
        seed_models: dict[str, str] = {}
        proxy_sims: dict[str, float] = {}
        candidate_vecs: dict[tuple[str, str], Any] = {}
        to_fetch: list[tuple[Track, str]] = []

        with closing(storage.connect(db_file)) as conn:
            has_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='track_embeddings'"
            ).fetchone()
            if not has_table:
                return candidates, []

            if active_encoder is None and allow_live_previews:
                has_usable_source = False
                for info in resolution.acoustic_origins.values():
                    lib_id = info.get("library_id")
                    if lib_id is None:
                        continue
                    has_cached = conn.execute(
                        "SELECT 1 FROM track_embeddings WHERE entity_kind='library' AND entity_id=? LIMIT 1",
                        (str(lib_id),),
                    ).fetchone()
                    if has_cached is not None:
                        has_usable_source = True
                        break
                    row = conn.execute(
                        "SELECT path FROM tracks WHERE id = ?", (int(lib_id),)
                    ).fetchone()
                    raw_path = str(row[0] or "") if row is not None else ""
                    if raw_path.startswith("plex:"):
                        if plex_url and plex_token:
                            has_usable_source = True
                            break
                    elif raw_path and Path(raw_path).is_file():
                        has_usable_source = True
                        break
                if not has_usable_source:
                    return candidates, []
                if target_model == MERT_MODEL_ID and has_mert_extra():
                    try:
                        active_encoder = get_cached_encoder(MERT_MODEL_ID, download=True)
                    except Exception:
                        active_encoder = None
                if active_encoder is None and has_audio_extra():
                    cached_model = models_cache_dir() / DISCOGS_EFFNET_FILENAME
                    if cached_model.exists():
                        try:
                            active_encoder = get_cached_encoder(DEFAULT_MODEL_ID, download=False)
                        except Exception:
                            active_encoder = None

            for origin_id, info in resolution.acoustic_origins.items():
                if cancelled is not None and cancelled():
                    return candidates, []
                lib_id = info.get("library_id")
                if lib_id is None:
                    continue
                vec = load_embedding(conn, "library", str(lib_id), target_model)
                origin_model = target_model
                if vec is None and allow_live_previews and active_encoder is not None and active_encoder.model_id == target_model:
                    if on_progress is not None:
                        seed_label = info.get("seed_name") or f"track {lib_id}"
                        on_progress(f"Listening to your file '{seed_label}' for audio re-ranking...")
                    if cancelled is not None and cancelled():
                        return candidates, []
                    vec = embed_library_track_on_demand(
                        conn,
                        int(lib_id),
                        active_encoder,
                        plex_url=plex_url,
                        plex_token=plex_token,
                    )
                if vec is None and target_model != model_id:
                    vec = load_embedding(conn, "library", str(lib_id), model_id)
                    if vec is not None:
                        origin_model = model_id
                    elif allow_live_previews and active_encoder is not None and active_encoder.model_id == model_id:
                        vec = embed_library_track_on_demand(
                            conn,
                            int(lib_id),
                            active_encoder,
                            plex_url=plex_url,
                            plex_token=plex_token,
                        )
                        if vec is not None:
                            origin_model = model_id
                if vec is not None:
                    seed_vecs[origin_id] = vec
                    seed_models[origin_id] = origin_model
                    if info.get("proxy_sim") is not None:
                        proxy_sims[origin_id] = float(info["proxy_sim"])

            if not seed_vecs:
                return candidates, []

            models_needed = sorted(set(seed_models.values()))
            seen_fetch: set[tuple[str, str]] = set()
            for cand in candidates[:top_n]:
                if cancelled is not None and cancelled():
                    break
                seed_scores = cand.route.get("seed_scores")
                if isinstance(seed_scores, dict) and seed_scores:
                    if not any(seed_scores.get(oid) is not None for oid in seed_vecs):
                        continue
                for m in models_needed:
                    cached_vec = get_or_embed_catalog_track(
                        conn,
                        cand.ranked.track,
                        None,
                        model_id=m,
                    )
                    if cached_vec is not None:
                        candidate_vecs[(m, cand.ranked.track.id)] = cached_vec
                        continue
                    if (
                        allow_live_previews
                        and active_encoder is not None
                        and active_encoder.model_id == m
                        and len(to_fetch) < max_live_lookups
                        and (m, cand.ranked.track.id) not in seen_fetch
                    ):
                        seen_fetch.add((m, cand.ranked.track.id))
                        to_fetch.append((cand.ranked.track, m))

            if to_fetch and active_encoder is not None and not (cancelled is not None and cancelled()):
                if on_progress is not None:
                    on_progress(f"Listening to {len(to_fetch)} candidate previews to re-rank picks...")
                workers = (
                    max(1, min(int(concurrency), len(to_fetch)))
                    if preview_resolver is None
                    else 1
                )
                itunes_state: dict[str, float] = {}
                itunes_lock = threading.Lock()
                newly_embedded: list[tuple[str, str, Any]] = []

                with httpx.Client(
                    timeout=20.0,
                    follow_redirects=True,
                    limits=httpx.Limits(
                        max_connections=max(16, workers * 3),
                        max_keepalive_connections=max(8, workers * 2),
                    ),
                ) as http:
                    def _fetch_one(tr: Track, m_id: str) -> tuple[str, str, Any | None]:
                        if cancelled is not None and cancelled():
                            return tr.id, m_id, None
                        title = tr.track or tr.name
                        url = (
                            preview_resolver(tr.artist, title)
                            if preview_resolver is not None
                            else fetch_preview_url(
                                tr.artist, title, client=http, itunes_state=itunes_state, itunes_lock=itunes_lock
                            )
                        )
                        if not url or (cancelled is not None and cancelled()):
                            return tr.id, m_id, None
                        vec = embed_preview_url(url, active_encoder, client=http)
                        return tr.id, m_id, vec

                    if workers == 1:
                        for tr, m_id in to_fetch:
                            if cancelled is not None and cancelled():
                                break
                            tid, mid, vec = _fetch_one(tr, m_id)
                            if vec is not None:
                                newly_embedded.append((tid, mid, vec))
                    else:
                        with ThreadPoolExecutor(max_workers=workers) as pool:
                            futs = [pool.submit(_fetch_one, tr, m_id) for tr, m_id in to_fetch]
                            for fut in as_completed(futs):
                                if cancelled is not None and cancelled():
                                    for pending_fut in futs:
                                        pending_fut.cancel()
                                    break
                                tid, mid, vec = fut.result()
                                if vec is not None:
                                    newly_embedded.append((tid, mid, vec))

                if newly_embedded and not (cancelled is not None and cancelled()):
                    with conn:
                        for tid, mid, vec in newly_embedded:
                            save_embedding(conn, "catalog", tid, mid, vec, commit=False)
                            candidate_vecs[(mid, tid)] = vec

        if not candidate_vecs:
            copied = [c.model_copy(deep=True) for c in candidates]
            for cand in copied:
                seed_scores = cand.route.get("seed_scores")
                if isinstance(seed_scores, dict) and seed_scores:
                    supported = [oid for oid in proxy_sims if seed_scores.get(oid) is not None]
                    if supported:
                        best_oid = max(supported, key=lambda oid: float(seed_scores[oid]))
                        cand.route["proxy_sim"] = round(float(proxy_sims[best_oid]), 4)
            return copied, []

        return rerank_candidates_by_seed_audio(
            candidates,
            seed_vecs,
            candidate_vecs,
            proxy_sims_by_origin=proxy_sims,
            model_id=target_model,
            seed_models_by_origin=seed_models,
            top_n=top_n,
            blend_alpha=blend_alpha,
        )

    return rerank
