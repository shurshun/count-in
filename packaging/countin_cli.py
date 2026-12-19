import multiprocessing
import os
import sys

from countin.cli import main

if __name__ == "__main__":
    multiprocessing.freeze_support()
    if os.environ.get("GITHUB_ACTIONS") == "true":
        import faulthandler

        faulthandler.enable()
        sys.stdout.reconfigure(line_buffering=True)
    if sys.argv[1:] == ["--check-dsp"]:
        # Exercise the extension and its NumPy ABI inside the frozen application.
        import numpy as np
        from countin.core import tone

        if tone.native is None:
            sys.exit("Rust DSP unavailable")
        signal = np.zeros((256, 2), np.float32)
        signal[128] = (.25, -.5)
        filtered = tone.parametric(signal, 48000, (("peaking", 1000., 0., 1.),), 0, len(signal))
        left, right, bad = tone.native.finish(filtered, .5)
        if bad or (left, right) != (.125, .25) or not np.allclose(filtered, signal * .5, atol=1e-7):
            sys.exit("Rust DSP output mismatch")
        print("Rust DSP OK")
        sys.exit(0)
    sys.exit(main())
