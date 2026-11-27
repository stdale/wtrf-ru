"""1090 MHz Mode S demodulator for 2 MS/s I/Q samples (RTL-SDR).

Requires numpy.  The algorithm follows the classic dump1090 approach:
find the 8 us preamble pattern in the magnitude signal, then slice
PPM bits by comparing the two half-bit samples.
"""

from __future__ import annotations

import numpy as np

from .. import modes

SAMPLE_RATE = 2_000_000
PREAMBLE_SAMPLES = 16
LONG_MSG_SAMPLES = 112 * 2
FULL_LEN = PREAMBLE_SAMPLES + LONG_MSG_SAMPLES

_BIT_OFFSETS = PREAMBLE_SAMPLES + 2 * np.arange(112)


def iq_to_magnitude(raw: np.ndarray) -> np.ndarray:
    """Convert interleaved unsigned 8-bit I/Q (rtl_sdr format) to magnitude."""
    iq = raw.astype(np.float32) - 127.5
    i = iq[0::2]
    q = iq[1::2]
    return np.sqrt(i * i + q * q)


def _signal_dbfs(mag: np.ndarray, start: int, nbits: int) -> float:
    idx = start + PREAMBLE_SAMPLES + 2 * np.arange(nbits)
    hi = np.maximum(mag[idx], mag[idx + 1])
    power = float(np.mean(hi * hi)) / (127.5 * 127.5)
    return round(10 * np.log10(max(power, 1e-12)), 1)


class Demodulator:
    """Stateful demodulator: feed magnitude blocks, get (hex, rssi, sample_index) back."""

    def __init__(self) -> None:
        self._tail = np.zeros(0, dtype=np.float32)
        self.samples_seen = 0
        self.stats = {"candidates": 0, "good": 0}

    def feed_iq_bytes(self, raw: bytes | np.ndarray) -> list[tuple[str, float, int]]:
        arr = np.frombuffer(raw, dtype=np.uint8) if isinstance(raw, (bytes, bytearray, memoryview)) else raw
        return self.feed_magnitude(iq_to_magnitude(arr))

    def feed_magnitude(self, mag: np.ndarray) -> list[tuple[str, float, int]]:
        base = self.samples_seen - len(self._tail)
        m = np.concatenate([self._tail, mag.astype(np.float32, copy=False)])
        self.samples_seen += len(mag)
        n = len(m)
        if n < FULL_LEN:
            self._tail = m
            return []
        limit = n - FULL_LEN
        results = self._scan(m, limit, base)
        self._tail = m[limit:].copy()
        return results

    def _scan(self, m: np.ndarray, limit: int, base: int) -> list[tuple[str, float, int]]:
        j = np.arange(limit)
        p = [m[k: k + limit] for k in range(16)]
        cond = (
            (p[0] > p[1]) & (p[1] < p[2]) & (p[2] > p[3]) & (p[3] < p[0])
            & (p[4] < p[0]) & (p[5] < p[0]) & (p[6] < p[0])
            & (p[7] > p[8]) & (p[8] < p[9]) & (p[9] > p[6])
        )
        high = (p[0] + p[2] + p[7] + p[9]) / 6.0
        cond &= (p[4] < high) & (p[5] < high)
        cond &= (p[11] < high) & (p[12] < high) & (p[13] < high) & (p[14] < high)
        # Ignore pure noise: require preamble well above the noise floor.
        noise = float(np.median(m)) if len(m) else 0.0
        cond &= high > noise * 2.0
        cands = j[cond]
        self.stats["candidates"] += len(cands)
        if len(cands) == 0:
            return []

        idx = cands[:, None] + _BIT_OFFSETS[None, :]
        bits = m[idx] > m[idx + 1]
        packed = np.packbits(bits, axis=1)  # (n, 14)

        out = []
        skip_until = -1
        for row, start in enumerate(cands):
            if start < skip_until:
                continue
            data = packed[row].tobytes()
            df = data[0] >> 3
            if df in (17, 18, 19, 20, 21, 16, 24):
                frame = data
            elif df in (0, 4, 5, 11):
                frame = data[:7]
            else:
                continue
            rem = modes.crc_remainder(frame)
            if df in (17, 18):
                if rem != 0:
                    continue
            elif df == 11:
                if rem & ~0x7F:
                    continue
            elif df not in (0, 4, 5, 16, 20, 21):
                continue
            nbits = len(frame) * 8
            rssi = _signal_dbfs(m, int(start), nbits)
            out.append((frame.hex().upper(), rssi, base + int(start)))
            self.stats["good"] += 1
            skip_until = start + PREAMBLE_SAMPLES + nbits * 2
        return out


# --------------------------------------------------------------------------- synthesis


def modulate(messages: list[str], gap_samples: int = 400, amplitude: float = 100.0,
             noise: float = 3.0, seed: int | None = 0) -> np.ndarray:
    """Produce interleaved uint8 I/Q containing the given Mode S frames.

    Used to test the demodulator without hardware.
    """
    rng = np.random.default_rng(seed)
    chunks = []
    for msg in messages:
        data = bytes.fromhex(msg)
        bitarr = np.unpackbits(np.frombuffer(data, dtype=np.uint8))
        env = np.zeros(PREAMBLE_SAMPLES + 2 * len(bitarr), dtype=np.float32)
        env[[0, 2, 7, 9]] = 1.0
        env[PREAMBLE_SAMPLES + 2 * np.nonzero(bitarr)[0]] = 1.0
        env[PREAMBLE_SAMPLES + 2 * np.nonzero(bitarr == 0)[0] + 1] = 1.0
        chunks.append(np.zeros(gap_samples, dtype=np.float32))
        chunks.append(env)
    chunks.append(np.zeros(gap_samples, dtype=np.float32))
    env = np.concatenate(chunks) * amplitude
    phase = rng.uniform(0, 2 * np.pi, len(env))
    i = env * np.cos(phase) + rng.normal(0, noise, len(env))
    q = env * np.sin(phase) + rng.normal(0, noise, len(env))
    out = np.empty(2 * len(env), dtype=np.uint8)
    out[0::2] = np.clip(np.round(i + 127.5), 0, 255).astype(np.uint8)
    out[1::2] = np.clip(np.round(q + 127.5), 0, 255).astype(np.uint8)
    return out
