import multiprocessing
import os
import sys

if __name__ == "__main__":
    # A windowed build on Windows has no console; anything printed after this goes nowhere. Errors go to the log.
    if sys.stderr is None:
        sys.stdout = sys.stderr = open(os.devnull, "w")
    multiprocessing.freeze_support()
    # Frozen spawn children must enter multiprocessing before importing Qt or the GUI.
    from countin.gui import main

    sys.exit(main())
