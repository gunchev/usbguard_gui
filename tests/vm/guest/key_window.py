"""A window on the desktop that logs each key it gets.  None may arrive before the password."""

from __future__ import annotations

import sys
import time

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QKeyEvent
from PyQt6.QtWidgets import QApplication, QLabel


class KeyWindow(QLabel):
    def keyPressEvent(self, event: QKeyEvent | None) -> None:
        if event is None:
            return
        self.setText(self.text()[-60:] + event.text())
        with open("/tmp/vmtest-window.log", "a") as out:
            print(f"{time.time():.3f} window key {event.text()!r}", file=out)


app = QApplication(sys.argv)
window = KeyWindow("typed: ")
window.setWindowTitle("Key window")
window.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
window.resize(500, 120)
window.show()
app.exec()
