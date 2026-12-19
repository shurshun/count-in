"""Use native Windows font metrics for Qt layout and input tests."""

import os
import sys
import traceback
from pathlib import Path

import pytest

# The Windows offscreen plugin can return an empty font database and measure
# every glyph as a square. The native plugin also exercises the real controls.
if sys.platform != "win32":
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def pytest_addoption(parser):
    parser.addoption("--timing-report", help="Measure cached open, Play and MP3 export in milliseconds")
    parser.addoption("--button-report", help="Write a Markdown inventory of Qt buttons and their click tests")


@pytest.fixture(autouse=True)
def qt_errors(monkeypatch):
    """Qt signal exceptions otherwise go to stderr without failing the test."""
    errors = []
    monkeypatch.setattr(sys, "excepthook", lambda *exc: errors.extend(traceback.format_exception(*exc)))
    yield
    if errors:
        pytest.fail("".join(errors))


@pytest.fixture(scope="session", autouse=True)
def button_report(request):
    path = request.config.getoption("--button-report")
    if not path:
        yield
        return
    from PySide6.QtCore import QObject, QEvent
    from PySide6.QtWidgets import QApplication, QAbstractButton

    seen = {}

    class Observer(QObject):
        def eventFilter(self, obj, event):
            if event.type() == QEvent.Show and isinstance(obj, QAbstractButton) and not obj.property("observed"):
                label = obj.accessibleName() or obj.text() or obj.toolTip() or obj.objectName()
                if not label or obj.objectName().startswith("qt_"):
                    return False
                name = type(obj.window()).__name__ + " / " + label.splitlines()[0]
                obj.setProperty("observed", True)
                clicks = seen.setdefault(name, set())

                def record(*_):
                    clicks.add(os.environ.get("PYTEST_CURRENT_TEST", "").split("::")[-1].split(" ")[0])

                obj.clicked.connect(record)
                if hasattr(obj, "menu") and obj.menu() is not None:
                    obj.menu().aboutToShow.connect(record)
            return False

    app = QApplication.instance() or QApplication([])
    observer = Observer()
    app.installEventFilter(observer)
    yield
    app.removeEventFilter(observer)
    missing = sorted(k for k, v in seen.items() if not v)
    lines = ["# Qt buttons", "", f"{len(seen) - len(missing)} of {len(seen)} visible button labels clicked.",
             "Repeated labels within a window are grouped. A click alone does not verify the outcome.",
             "", "## No click observed", ""]
    lines.extend(f"- {name}" for name in missing)
    lines.extend(["", "## Clicked", ""])
    lines.extend(f"- {name} — {', '.join(sorted(tests))}" for name, tests in sorted(seen.items()) if tests)
    Path(path).write_text("\n".join(lines) + "\n", encoding="utf-8")
