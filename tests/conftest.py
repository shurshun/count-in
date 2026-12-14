"""Use native Windows font metrics for Qt layout and input tests."""

import os
import sys

# The Windows offscreen plugin can return an empty font database and measure
# every glyph as a square. The native plugin also exercises the real controls.
if sys.platform != "win32":
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
