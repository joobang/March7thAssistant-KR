import sys
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QPoint
from PySide6.QtWidgets import QBoxLayout


@pytest.mark.skipif(sys.platform != "win32", reason="原生设置界面仅在 Windows 验证")
def test_narrow_task_page_keeps_run_button_in_view(qtbot, page_config, content_window):
    from app.task_interface import TaskInterface

    cfg = page_config("{}\n")
    interface = TaskInterface(content_window)
    qtbot.addWidget(interface)
    content_window.resize(820, 740)
    interface.resize(content_window.size())
    content_window.show()
    interface.show()
    assert interface.showTask("universe")

    assert interface.body.direction() == QBoxLayout.Direction.TopToBottom
    page = interface.pages["universe"]
    button = page.header.runButton

    def assert_run_button_fits():
        top_left = button.mapTo(page.viewport(), QPoint(0, 0))
        assert top_left.x() >= 0
        assert top_left.x() + button.width() <= page.viewport().width()
        assert top_left.y() >= 0
        assert top_left.y() + button.height() <= page.viewport().height()

    qtbot.waitUntil(assert_run_button_fits)

    from module.settings_registry import find_setting

    for key, card, value in (
        ("weekly_divergent_type", page.host.weeklyDivergentTypeCard, "normal"),
        ("weekly_divergent_level", page.host.weeklyDivergentLevelCard, 2),
    ):
        assert interface.locate(find_setting(key))
        control = card.comboBox
        qtbot.waitUntil(control.isVisible)
        page.ensureWidgetVisible(control, 0, 0)
        assert page.viewport().rect().contains(control.mapTo(page.viewport(), control.rect().center()))
        index = control.findData(value)
        assert index >= 0
        control.setCurrentIndex(index)
        assert cfg.get_value(key) == value

    stable = page.host.weeklyDivergentStableModeCard
    assert interface.locate(find_setting("weekly_divergent_stable_mode"))
    page.ensureWidgetVisible(stable.switchButton, 0, 0)
    qtbot.waitUntil(stable.switchButton.isVisible)
    assert page.viewport().rect().contains(stable.switchButton.mapTo(page.viewport(), stable.switchButton.rect().center()))

    content_window.resize(1200, 800)
    interface.resize(content_window.size())
    assert interface.body.direction() == QBoxLayout.Direction.LeftToRight
    assert interface.currentTask() == "universe"


@pytest.mark.skipif(sys.platform != "win32", reason="原生设置界面仅在 Windows 验证")
def test_n150_stop_control_remains_reachable(qtbot):
    from app.run.cards import CurrentRunCard

    card = CurrentRunCard()
    qtbot.addWidget(card)
    card.retranslateUi()
    card.setRunning(SimpleNamespace(
        title="차분화 우주", state="running", seconds=0, account=None, accounts=(),
        finish_skipped=False, finish_text="", steps=(), can_pause=True, can_skip=False, can_stop=True,
    ))
    card.resize(820, card.sizeHint().height())
    card.show()
    assert card.stopButton.isVisible()
    assert card.rect().contains(card.stopButton.mapTo(card, card.stopButton.rect().center()))
