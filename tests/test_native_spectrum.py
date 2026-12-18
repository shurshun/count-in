"""Compare native analysis to the portable path on identical PCM."""
import numpy as np
import pytest

from countin import equalizer, player, take_editor
from countin.core import eqmatch, tone

pytestmark = pytest.mark.skipif(tone.native is None, reason="optional Rust extension")


@pytest.mark.parametrize("rate", [44100, 48000, 96000])
def test_guitar_match_and_live_spectrum(monkeypatch, rate):
    signal = np.random.default_rng(rate).normal(0, .1, (2*rate, 2)).astype(np.float32)
    signal[:rate//3] = 0.
    signal[:, 1] = np.convolve(signal[:, 0], [.25, .5, .25], mode="same")

    def analyse():
        bands = eqmatch.bands(signal[:, 0], rate)
        target = bands + np.array([6., 6., 5., 3., *([0.]*13), -3., -6., -8., -8.])
        return (eqmatch.match(signal[:, 0], signal[:, 1], rate), eqmatch.fit(bands, target, rate),
                eqmatch.bands(signal[:200, 0], rate),
                equalizer.analyse(None, 0, [signal[-8000:-500], signal[-500:]], rate, ())[3])

    native = analyse()
    monkeypatch.setattr(tone, "native", None)
    reference = analyse()
    for a, b in zip(native[:2], reference[:2]):
        np.testing.assert_array_equal(a.used, b.used)
        for x, y in zip((a.source_db, a.target_db, a.level_db, a.left_db),
                        (b.source_db, b.target_db, b.level_db, b.left_db)):
            np.testing.assert_allclose(x, y, atol=1e-7)
        for x, y in zip(a.moves, b.moves, strict=True):
            assert (x.kind, x.freq, x.q) == (y.kind, y.freq, y.q)
            assert x.gain_db == pytest.approx(y.gain_db, abs=1e-7)
    for x, y in zip(native[2:], reference[2:]):
        np.testing.assert_allclose(x, y, atol=1e-7)


def test_peak_buckets_and_meters_with_interleaved_di_wet(monkeypatch):
    audio = np.random.default_rng(5).uniform(-1., 1., (541, 3)).astype(np.float32)
    offsets = np.array([0, 0, 1, 36, 99, 540], dtype=np.int64)

    def peaks():
        for x in (audio, audio[:, :1], audio[:, 1:], audio[::-1]):
            yield take_editor._peak_bins(x, offsets)
            yield player.stereo_peak(x)
        yield take_editor.envelope(audio[:, 0])

    native = list(peaks())
    monkeypatch.setattr(tone, "native", None)
    for a, b in zip(native, peaks(), strict=True):
        np.testing.assert_array_equal(a, b)
