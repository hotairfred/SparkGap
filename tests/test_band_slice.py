"""band_slice_12k: the 12 kHz baseband cut from one FFT matches mixing + resample_poly."""

import numpy as np
from scipy.signal import resample_poly

import sparkgap

FS, N = 192000, 192000 * 4          # 4 s is enough for the comparison


def _old(fi, fq, off):
    x = fi.astype(np.float64) + 1j * fq.astype(np.float64)
    t = np.arange(len(x)) / FS
    return resample_poly(x * np.exp(-2j * np.pi * off * t), 1, 16)


def _tones(freqs, amps):
    t = np.arange(N) / FS
    x = sum(a * np.exp(2j * np.pi * f * t) for f, a in zip(freqs, amps))
    return x.real.astype(np.float32), x.imag.astype(np.float32)


def test_a_tone_lands_at_its_audio_frequency_with_the_same_level() -> None:
    off = -16000.0                                    # 40m: FT8 dial 16 kHz below the centre
    fi, fq = _tones([off + 1500.0], [1000.0])
    new = sparkgap.band_slice_12k(fi, fq, off)
    spec = np.abs(np.fft.fft(new))
    f = np.fft.fftfreq(len(new), 1 / 12000)
    assert abs(f[np.argmax(spec)] - 1500.0) < 1.0
    mid = slice(len(new) // 4, 3 * len(new) // 4)     # away from resample_poly's edge transients
    assert abs(np.abs(new[mid]).mean() / np.abs(_old(fi, fq, off)[mid]).mean() - 1) < 0.01


def test_it_matches_the_old_path_in_the_ft8_passband() -> None:
    rng = np.random.default_rng(1)
    off = 14074000.0 - 14090000.0
    freqs = off + rng.uniform(200, 3000, 12)          # FT8-like tones above the dial
    fi, fq = _tones(freqs, rng.uniform(100, 2000, 12))
    noise = rng.standard_normal((2, N)).astype(np.float32) * 50
    fi, fq = fi + noise[0], fq + noise[1]
    new, old = sparkgap.band_slice_12k(fi, fq, off), _old(fi, fq, off)
    n = min(len(new), len(old))
    band = lambda x: np.fft.fft(x[:n])[int(200 * n / 12000):int(3000 * n / 12000)]
    a, b = band(new), band(old)
    corr = np.abs(np.vdot(a, b)) / (np.linalg.norm(a) * np.linalg.norm(b))
    assert corr > 0.999


def test_single_and_double_precision_agree() -> None:
    fi, fq = _tones([-15000.0, -14000.0], [3000.0, 20.0])
    s = sparkgap.band_slice_12k(fi, fq, -16000.0, single=True)
    d = sparkgap.band_slice_12k(fi, fq, -16000.0, single=False)
    assert np.abs(s - d).max() < 1e-3 * np.abs(d).max()


def test_an_awkward_snapshot_length_is_padded_and_still_right() -> None:
    n = 1151890                                       # like a live 60 s swap, with a large prime factor (115189)
    t = np.arange(n) / FS
    x = 1000.0 * np.exp(2j * np.pi * (-16000.0 + 1500.0) * t)
    fi, fq = x.real.astype(np.float32), x.imag.astype(np.float32)
    import scipy.fft as sfft
    new = sparkgap.band_slice_12k(fi, fq, -16000.0)
    assert sfft.next_fast_len(n) != n                 # the case: this length needs padding
    assert len(new) == sfft.next_fast_len(n) * 12000 // FS   # cut from the padded transform
    spec = np.abs(np.fft.fft(new))
    assert abs(np.fft.fftfreq(len(new), 1 / 12000)[np.argmax(spec)] - 1500.0) < 1.0


def test_a_shared_minute_fft_gives_the_same_cut() -> None:
    # the FT8 cycle makes minute_fft() once and hands it to both FT8's cut and the RTTY scan
    rng = np.random.default_rng(3)
    fi, fq = rng.standard_normal((2, N - 1234)).astype(np.float32) * 100
    z = sparkgap.minute_fft(fi, fq)
    assert len(z) == sparkgap.band_slice_12k(fi, fq, -16000.0).size * 16
    assert np.array_equal(sparkgap.band_slice_12k(fi, fq, -16000.0, z=z),
                          sparkgap.band_slice_12k(fi, fq, -16000.0))


def test_the_same_signal_at_96_khz_gives_the_same_12_khz_audio() -> None:
    """cdub89/SparkGap#72: a Web-888 at 96 kHz. The tones and noise of a 192 kHz buffer, taken at 96 kHz
    (every other sample: the tones lie well inside 96 kHz), cut to the same audio as at 192 kHz."""
    rng = np.random.default_rng(2)
    off = 7074000.0 - 7038400.0                       # 40m at 96 kHz: the FT8 dial 35.6 kHz above the centre
    fi, fq = _tones(off + rng.uniform(200, 3000, 12), rng.uniform(100, 2000, 12))
    at192 = sparkgap.band_slice_12k(fi, fq, off)
    at96 = sparkgap.band_slice_12k(fi[::2], fq[::2], off, fs=96000)
    n = min(len(at192), len(at96))
    band = lambda x: np.fft.fft(x[:n])[int(200 * n / 12000):int(3000 * n / 12000)]
    a, b = band(at192), band(at96)
    assert abs(np.linalg.norm(b) / np.linalg.norm(a) - 1) < 0.01
    assert np.abs(np.vdot(a, b)) / (np.linalg.norm(a) * np.linalg.norm(b)) > 0.999
