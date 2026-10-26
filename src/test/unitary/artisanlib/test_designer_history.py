"""Undo/redo and the save shortcuts in the standalone Designer (notes 1.7 and 1.12).

The history lives in DesignerData, so most of it is tested without a window. The
window tests exist for the wiring that is easy to get subtly wrong: a checkbox
updated by undo must not itself record an undo step, a rename must stop undo
rather than restore fields that no longer match the data, and Cmd+S must save
without a dialog once the draft has a file.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from artisanlib.designer import DesignerData


class FakeHistory:
    """DesignerData's history methods read only landmarks and the two stacks."""

    UNDO_LIMIT = DesignerData.UNDO_LIMIT
    checkpoint = DesignerData.checkpoint
    drop_checkpoint_if_unchanged = DesignerData.drop_checkpoint_if_unchanged
    clear_history = DesignerData.clear_history
    undo = DesignerData.undo
    redo = DesignerData.redo
    can_undo = DesignerData.can_undo
    can_redo = DesignerData.can_redo

    def __init__(self) -> None:
        self.landmarks = {'CHARGE': {'time': 0, 'BT': 212.0, 'ET': 240.0, 'enabled': True},
                          'DROP': {'time': 1080, 'BT': 335.0, 'ET': 363.0, 'enabled': True}}
        self._undo: list = []
        self._redo: list = []


def test_undo_restores_the_previous_landmarks() -> None:
    h = FakeHistory()
    h.checkpoint()
    h.landmarks['DROP']['BT'] = 350.0
    assert h.undo()
    assert h.landmarks['DROP']['BT'] == 335.0


def test_redo_reapplies_what_undo_removed() -> None:
    h = FakeHistory()
    h.checkpoint()
    h.landmarks['DROP']['BT'] = 350.0
    h.undo()
    assert h.redo()
    assert h.landmarks['DROP']['BT'] == 350.0


def test_the_snapshot_is_a_copy_not_a_reference() -> None:
    """Mutating after a checkpoint must not reach back into history."""
    h = FakeHistory()
    h.checkpoint()
    h.landmarks['DROP']['time'] = 1500
    h.undo()
    assert h.landmarks['DROP']['time'] == 1080


def test_a_new_change_clears_redo() -> None:
    h = FakeHistory()
    h.checkpoint(); h.landmarks['DROP']['BT'] = 350.0
    h.undo()
    h.checkpoint(); h.landmarks['DROP']['BT'] = 340.0
    assert not h.can_redo


def test_nothing_to_undo_or_redo_is_a_no_op() -> None:
    h = FakeHistory()
    assert not h.undo() and not h.redo()
    assert h.landmarks['DROP']['BT'] == 335.0


def test_an_unchanged_checkpoint_is_dropped() -> None:
    """A click on a point that never moved is not an undo step."""
    h = FakeHistory()
    h.checkpoint()
    h.drop_checkpoint_if_unchanged()
    assert not h.can_undo


def test_a_changed_checkpoint_is_kept() -> None:
    h = FakeHistory()
    h.checkpoint()
    h.landmarks['DROP']['BT'] = 350.0
    h.drop_checkpoint_if_unchanged()
    assert h.can_undo


def test_history_is_capped() -> None:
    h = FakeHistory()
    for i in range(DesignerData.UNDO_LIMIT + 25):
        h.checkpoint()
        h.landmarks['DROP']['time'] = 1000 + i
    assert len(h._undo) == DesignerData.UNDO_LIMIT


# -- the window ------------------------------------------------------------


@pytest.fixture(autouse=True)
def no_modal_dialogs(monkeypatch):
    """A modal QMessageBox under offscreen Qt waits forever for a click that never
    comes -- the suite hung exactly this way once. Any dialog is a test failure
    that names its text instead."""
    try:
        from PyQt6.QtWidgets import QMessageBox
    except Exception:  # pragma: no cover
        return

    def refuse(*args, **_kwargs):
        raise AssertionError(f'unexpected modal dialog: {args[1:3]}')

    for name in ('warning', 'critical', 'information', 'question'):
        monkeypatch.setattr(QMessageBox, name, staticmethod(refuse))


@pytest.fixture(scope='module')
def window():
    os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
    try:
        from PyQt6.QtWidgets import QApplication
        from artisanlib.designer import StandaloneDesignerWindow
    except Exception as e:  # pragma: no cover
        pytest.skip(f'Qt unavailable: {e}')
    if not hasattr(QApplication, 'instance'):
        # Seven upstream test modules (test_main_smoke, test_canvas, test_modbus and
        # the plus tests) replace PyQt6.QtWidgets.QApplication with a mock at import
        # time and never restore it. In a shared-process run the real class is gone,
        # so these run instead in test_window_wiring_in_a_clean_process below.
        pytest.skip('QApplication is mocked by another test module in this process')
    app = QApplication.instance() or QApplication([])
    w = StandaloneDesignerWindow()
    yield w
    w.hide()
    w.deleteLater()
    app.processEvents()


@pytest.fixture
def fresh(window):
    window.data.clear_history()
    window._draft_path = None
    return window


def _first_toggleable(w) -> str:
    return next(iter(w.landmark_checkboxes))


def test_apply_then_undo_restores_data_and_field(fresh) -> None:
    w = fresh
    before = w.data.landmarks['DROP']['BT']
    w.landmark_widgets['DROP']['bt'].setText(f'{before - 5:.1f}')
    w.apply_landmark_changes()
    assert w.data.landmarks['DROP']['BT'] == pytest.approx(before - 5)
    w.undo_landmarks()
    assert w.data.landmarks['DROP']['BT'] == pytest.approx(before)
    assert w.landmark_widgets['DROP']['bt'].text() == f'{before:.1f}'
    w.redo_landmarks()
    assert w.data.landmarks['DROP']['BT'] == pytest.approx(before - 5)
    w.undo_landmarks()


def test_apply_with_nothing_edited_is_not_an_undo_step(fresh) -> None:
    fresh.apply_landmark_changes()
    assert not fresh.data.can_undo


def test_undoing_a_toggle_restores_the_checkbox_without_recording_a_step(fresh) -> None:
    w = fresh
    name = _first_toggleable(w)
    box = w.landmark_checkboxes[name]
    was = box.isChecked()
    box.setChecked(not was)                 # fires toggle_landmark -> one checkpoint
    assert w.data.landmarks[name]['enabled'] is (not was)
    assert len(w.data._undo) == 1
    w.undo_landmarks()
    assert box.isChecked() is was
    assert w.data.landmarks[name]['enabled'] is was
    # had the programmatic setChecked fired toggle_landmark, redo would be gone
    assert w.data.can_redo and not w.data.can_undo


def test_a_rename_stops_undo_and_the_checkbox_follows_the_new_name(fresh) -> None:
    """Renames re-key the widget tables, so undo must not step back across one.
    Before Oct 26, 2026 the checkbox also kept the old name and raised KeyError."""
    w = fresh
    old = next(n for n in w.landmark_checkboxes if n in w.landmark_name_widgets)
    new = old + '_R'
    position = list(w.data.landmarks).index(old)
    w.landmark_widgets['DROP']['bt'].setText(f"{w.data.landmarks['DROP']['BT'] - 1:.1f}")
    w.landmark_name_widgets[old].setText(new)
    w.apply_landmark_changes()
    try:
        assert new in w.data.landmarks and old not in w.data.landmarks
        assert list(w.data.landmarks).index(new) == position     # renamed in place
        assert list(w.landmark_widgets).index(new) == position
        assert not w.data.can_undo                      # the barrier
        w.apply_landmark_changes()                      # used to refuse: "<new> must come after DROP"
        box = w.landmark_checkboxes[new]
        was = box.isChecked()
        box.setChecked(not was)                         # used to raise KeyError
        assert w.data.landmarks[new]['enabled'] is (not was)
        box.setChecked(was)
    finally:                                            # put the shared window back
        w.landmark_name_widgets[new].setText(old)
        w.apply_landmark_changes()
        w.data.clear_history()


def test_shortcuts_are_bound(fresh) -> None:
    from PyQt6.QtGui import QKeySequence, QShortcut
    keys = {s.key() for s in fresh.findChildren(QShortcut)}
    for std in (QKeySequence.StandardKey.Save, QKeySequence.StandardKey.SaveAs,
                QKeySequence.StandardKey.Undo, QKeySequence.StandardKey.Redo):
        assert any(k in keys for k in QKeySequence.keyBindings(std)), std


def test_quick_save_writes_the_current_draft_without_a_dialog(fresh, tmp_path, monkeypatch) -> None:
    from PyQt6.QtWidgets import QFileDialog
    monkeypatch.setattr(QFileDialog, 'getSaveFileName',
                        lambda *a, **k: pytest.fail('Cmd+S asked where to save a draft that has a file'))
    target = tmp_path / 'draft.adsg'
    fresh._draft_path = str(target)
    fresh.save_draft_quick()
    assert target.exists() and target.stat().st_size > 0


def test_quick_save_without_a_file_falls_back_to_save_as(fresh, monkeypatch) -> None:
    from PyQt6.QtWidgets import QFileDialog
    asked = []
    monkeypatch.setattr(QFileDialog, 'getSaveFileName', lambda *a, **k: (asked.append(1), ('', ''))[1])
    fresh.save_draft_quick()
    assert asked == [1]


def test_window_wiring_in_a_clean_process() -> None:
    """The window tests above skip when another module has mocked Qt out of this
    process. Re-run this file in a fresh interpreter so they always run somewhere."""
    if os.environ.get('DESIGNER_HISTORY_ISOLATED'):
        pytest.skip('already the isolated run')
    src = Path(__file__).resolve().parents[3]
    env = dict(os.environ, DESIGNER_HISTORY_ISOLATED='1', QT_QPA_PLATFORM='offscreen')
    r = subprocess.run([sys.executable, '-m', 'pytest', str(Path(__file__).resolve()),
                        '-q', '-p', 'no:cacheprovider', '-rs'],
                       cwd=src, env=env, capture_output=True, text=True, timeout=120, check=False)
    assert r.returncode == 0, r.stdout[-3000:] + r.stderr[-1500:]
    assert 'QApplication is mocked' not in r.stdout, \
        'window tests skipped even in a clean process: ' + r.stdout[-1500:]
    assert ' passed' in r.stdout.splitlines()[-1], r.stdout[-1500:]
