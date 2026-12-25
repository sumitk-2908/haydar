"""Test-only GUI entrypoint. Drive the real controller and close through tray Quit."""

import os
from multiprocessing import freeze_support
from pathlib import Path


def run():
    from PySide6.QtCore import QTimer

    from haydar import gui_main
    from haydar.ui.application import GuiApplicationController

    start = GuiApplicationController.start

    def drive(controller):
        start(controller)
        window = controller.search_window
        if window is None:
            raise RuntimeError("Expected a ready profile")
        window.search_input.setText("quartz")
        timer = QTimer(controller)
        stage = 0

        def check():
            nonlocal stage
            if stage == 0 and window.results_list.get_selected_result():
                window.results_list.preview_selected()
                stage = 1
            elif stage == 1 and "quartz" in window.preview_pane.text.toPlainText():
                window.close_preview()
                window.toggle_search_mode()
                stage = 2
            elif stage == 2 and window.search_mode == "keyword" and window.results_list.get_selected_result():
                timer.stop()
                Path(os.environ["HAYDAR_GUI_REPORT"]).write_text("preview and both modes passed")
                if os.environ.get("HAYDAR_TEST_CLEAR") == "1":
                    controller._clear_and_quit()
                else:
                    controller.request_quit()

        timer.timeout.connect(check)
        timer.start(100)
        QTimer.singleShot(60000, controller, controller.request_quit)

    GuiApplicationController.start = drive
    gui_main._show_error_dialog = lambda *_: None
    gui_main.main()


if __name__ == "__main__":
    freeze_support()
    run()
