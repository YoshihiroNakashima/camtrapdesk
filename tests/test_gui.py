"""GUI のスモークテスト（オフスクリーン）。取り込み→NAS→名前変更→削除を画面経由で一巡させる。"""

import os
import time

import pytest

pytest.importorskip("PySide6")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QMessageBox  # noqa: E402

from camtrapdesk.config import save_settings  # noqa: E402
from camtrapdesk.core import ingest as I  # noqa: E402
from camtrapdesk.core import ledger as L  # noqa: E402

from conftest import make_card, nakashima_settings  # noqa: E402
from test_core import make_fieldnote  # noqa: E402


def _pump(app, seconds):
    t0 = time.time()
    while time.time() - t0 < seconds:
        app.processEvents()
        time.sleep(0.02)


def test_gui_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setenv("CAMTRAPDESK_HOME", str(tmp_path / "home"))
    cards = tmp_path / "cards"; cards.mkdir()
    dest = tmp_path / "staging"; dest.mkdir()
    nas = tmp_path / "nas"; nas.mkdir()
    fn_path = tmp_path / "fieldnote.xlsx"
    make_fieldnote(fn_path, [
        {"season": 260710, "station": 592, "inst": 74, "ret": 318},
        {"season": 260710, "station": 735, "inst": 560, "ret": 295},
    ])
    make_card(cards, "318", n_files=2)
    make_card(cards, "295", n_files=2)

    s = nakashima_settings(dest_root=str(dest), nas_root=str(nas), season_folder="N260710", scan_roots=[str(cards)],
                           fieldnote_path=str(fn_path), concurrency=2, poll_interval_sec=0.2)
    save_settings(s)

    app = QApplication.instance() or QApplication([])
    from camtrapdesk.ui.context import AppContext
    from camtrapdesk.ui.main_window import MainWindow
    from camtrapdesk.ui.pages.clear_page import ClearPage
    from camtrapdesk.ui.pages.id_page import IdPage
    from camtrapdesk.ui.pages.ingest_page import IngestPage
    from camtrapdesk.ui.pages.ledger_page import LedgerPage
    from camtrapdesk.ui.pages.rename_page import RenamePage
    from camtrapdesk.ui.pages.settings_page import SettingsPage
    ctx = AppContext()
    win = MainWindow(ctx)
    win.show()
    ctx.start_background()

    # 起動直後は開始待ち。「取り込みを開始」（確認ダイアログで Yes）で始まる
    ingest_page = win.page(IngestPage)
    for _ in range(50):
        _pump(app, 0.2)
        if len(ctx.ingest.jobs) == 2:
            break
    assert all(j.state == I.S_DETECTED for j in ctx.ingest.jobs.values())
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    ingest_page._arm_clicked()
    assert ctx.ingest.armed and ingest_page.arm_btn.text() == "自動開始を止める"

    for _ in range(100):
        _pump(app, 0.2)
        jobs = list(ctx.ingest.jobs.values())
        if len(jobs) == 2 and all(j.state == I.S_DONE for j in jobs):
            break
    assert all(j.state == I.S_DONE for j in ctx.ingest.jobs.values())
    _pump(app, 0.8)   # 表の更新タイマー（0.5秒）を待つ
    assert ingest_page.table.rowCount() == 2
    assert ingest_page.dest_row.text() == str(dest) and "空き" in ingest_page.dest_label.text()
    # NAS 転送が終わるまで
    for _ in range(100):
        _pump(app, 0.2)
        if not ctx.ledger.pending_nas():
            break
    assert all(i.status == L.STATUS_SYNCED for i in ctx.ledger.ingests())
    win.grab().save(str(tmp_path / "ingest.png"))

    # 名前変更
    rename_page = win.page(RenamePage)
    win.show_page(RenamePage)
    rename_page.load_fieldnote()
    # 初期条件: 変更するフォルダ N260710 に合う Season = 260710 が自動で入る
    assert rename_page.conditions() == [("Season", "260710")]
    rename_page.add_condition("Type", "N")
    assert rename_page.conditions() == [("Season", "260710"), ("Type", "N")]
    assert "条件に合う行: 2 / 2" in rename_page.match_label.text()
    rename_page.dry_run()
    assert ctx.settings.rename_filters == [["Season", "260710"], ["Type", "N"]]
    assert rename_page.plan and rename_page.plan.count("rename") == 2
    rename_page.apply()
    # 中継と NAS の両方が地点名になる（中継のコピーは既定で残す）
    assert (dest / "N260710" / "BSN0592").is_dir() and (nas / "N260710" / "BSN0592").is_dir()
    assert (dest / "N260710" / "BSN0735").is_dir() and (nas / "N260710" / "BSN0735").is_dir()
    win.grab().save(str(tmp_path / "rename.png"))

    # 削除: 画面を開くと挿さっているカードを自動で照合し、1 ボタンで消せる分を消す
    clear_page = win.page(ClearPage)
    win.show_page(ClearPage)
    for _ in range(100):
        _pump(app, 0.1)
        if len(clear_page.verdicts) == 2 and not clear_page._checking:
            break
    assert len(clear_page.verdicts) == 2 and all(v.ok for v in clear_page.verdicts)
    assert "まだ消していない 2 枚" in clear_page.pending_label.text()
    shown = []
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: shown.append(a[2]))
    clear_page.delete_all()
    for _ in range(100):
        _pump(app, 0.1)
        if shown:
            break
    assert shown and "2 枚から 4 ファイルを削除しました" in shown[0]
    assert os.listdir(cards / "vol_318" / "DCIM" / "100_BTCF") == []
    assert "すべて消してあります" in clear_page.pending_label.text()
    win.grab().save(str(tmp_path / "clear.png"))

    # 残りの画面も開く（ID付けは挿さっているカードを一覧にする）
    for cls in (LedgerPage, SettingsPage, IdPage):
        win.show_page(cls)
        _pump(app, 0.2)
    win.page(IdPage).scan()
    assert win.page(IdPage).table.rowCount() == 2
    # 設定画面は値を変えるとそのまま保存される
    sp = win.page(SettingsPage)
    sp.conv_crf.setValue(26)
    assert ctx.settings.convert_crf == 26 and "保存しました" in sp.saved_label.text()
    from camtrapdesk.config import load_settings
    assert load_settings().convert_crf == 26
    win.close()
    _pump(app, 0.2)


def test_gui_batch_convert_page(tmp_path, monkeypatch):
    """「動画を mp4 に変換」画面: 複数のフォルダを並べて調べ、確認ダイアログの Yes で上から順に変換し、終わると表が更新される。"""
    from camtrapdesk.core.ffmpeg import find_ffmpeg
    from test_core import make_avi
    if not find_ffmpeg():
        pytest.skip("ffmpeg が無い")
    monkeypatch.setenv("CAMTRAPDESK_HOME", str(tmp_path / "home"))
    nas = tmp_path / "nas"
    d = nas / "N250101" / "BSN0007"
    d.mkdir(parents=True)
    assert make_avi(d / "IMG_0001.AVI") and make_avi(d / "IMG_0002.AVI")
    (d / "IMG_0003.MP4").write_bytes(b"m" * 2000)
    other = tmp_path / "other" / "PRM_N"
    other.mkdir(parents=True)
    assert make_avi(other / "IMG_0101.AVI")
    s = nakashima_settings(dest_root=str(tmp_path / "staging"), nas_root=str(nas), convert_encoder="libx264",
                           scan_roots=[str(tmp_path / "cards")], poll_interval_sec=0.2)
    (tmp_path / "staging").mkdir(); (tmp_path / "cards").mkdir()
    save_settings(s)

    app = QApplication.instance() or QApplication([])
    from camtrapdesk.ui.context import AppContext
    from camtrapdesk.ui.main_window import MainWindow
    from camtrapdesk.ui.pages.batch_convert_page import BatchConvertPage
    ctx = AppContext()
    win = MainWindow(ctx)
    win.show()
    page = win.page(BatchConvertPage)
    win.show_page(BatchConvertPage)
    assert page.folders() == []
    page.nas_btn.click()                          # 設定の NAS の保存先を一覧へ
    page.path_row.setText(str(other))
    page.add_btn.click()
    page.nas_btn.click()                          # 同じものは二重に入らない
    assert page.folders() == [str(nas), str(other)]
    assert ctx.settings.batch_convert_roots == [str(nas), str(other)]   # 自動保存
    page.scan()
    for _ in range(100):
        _pump(app, 0.1)
        if page.plans:
            break
    assert [p.n_files for p in page.plans] == [2, 1]
    assert page.table.rowCount() == 2 and page.table.item(0, 1).text() == "2" and page.table.item(1, 1).text() == "1"
    assert page.table.item(0, 0).text().startswith("nas / ")   # 複数のときはフォルダ名を頭に付ける
    assert page.start_btn.isEnabled()
    win.grab().save(str(tmp_path / "batch_scan.png"))

    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    page.start()
    assert ctx.batch.running or ctx.batch.snapshot().finished_at
    for _ in range(300):
        _pump(app, 0.2)
        if not ctx.batch.running:
            break
    _pump(app, 1.2)   # 完了シグナルと表の更新
    assert not ctx.batch.running
    assert sorted(os.listdir(d)) == ["IMG_0001.mp4", "IMG_0002.mp4", "IMG_0003.MP4"]
    assert sorted(os.listdir(other)) == ["IMG_0101.mp4"]       # 2 つ目のフォルダも続けて変換された
    assert page.table.item(0, 3).text() == "2" and page.table.item(1, 3).text() == "1" and not page.start_btn.isEnabled()
    assert "完了" in page.status_label.text()
    assert "2 フォルダ、3 ファイル" in page.log.toPlainText()
    win.grab().save(str(tmp_path / "batch_done.png"))
    win.close()
    _pump(app, 0.2)


def test_gui_select_copy_page(tmp_path, monkeypatch):
    """「動画を選んでコピー」画面: 表を読み、条件を付け、動画の場所とコピー先を指定して調べ、Yes でコピーする。設定は自動保存。"""
    from test_core import _make_video_tree, _write_csv
    monkeypatch.setenv("CAMTRAPDESK_HOME", str(tmp_path / "home"))
    y, z, dest = tmp_path / "Y" / "PRM_N", tmp_path / "Z" / "PRM_N", tmp_path / "out"
    _make_video_tree(y, {"N250102_P01/BSN0482": ["IMG_0001.mp4", "IMG_0002.AVI"]})
    _make_video_tree(z, {"N250102/BSN0484": ["IMG_0004.AVI"]})
    csvp = tmp_path / "videos.csv"
    _write_csv(csvp, ["Season", "Station", "File", "Species"], [
        ["N250102", "BSN0482", "IMG_0001.AVI", "Others"], ["N250102", "BSN0482", "IMG_0001.AVI", "Deer"],
        ["N250102", "BSN0482", "IMG_0002.AVI", "Deer"], ["N250102", "BSN0484", "IMG_0004.AVI", "Others"],
        ["N250102", "BSN0484", "IMG_0005.AVI", "Others"]])
    s = nakashima_settings(dest_root=str(tmp_path / "staging"), nas_root=str(z), scan_roots=[str(tmp_path / "cards")],
                           poll_interval_sec=0.2)
    (tmp_path / "staging").mkdir(); (tmp_path / "cards").mkdir()
    save_settings(s)

    app = QApplication.instance() or QApplication([])
    from camtrapdesk.ui.context import AppContext
    from camtrapdesk.ui.main_window import MainWindow
    from camtrapdesk.ui.pages.select_copy_page import SelectCopyPage
    ctx = AppContext()
    win = MainWindow(ctx)
    win.show()
    page = win.page(SelectCopyPage)
    win.show_page(SelectCopyPage)
    page.csv_row.setText(str(csvp))
    page.load_btn.click()
    assert page.table_data is not None and len(page.table_data.rows) == 5
    assert page.col_season.currentText() == "Season" and page.col_file.currentText() == "File"
    row = page.filters.add()
    row.col.setCurrentText("Species")
    row.val.setCurrentText("Others")
    _pump(app, 0.1)
    assert "条件に合う行: 3 / 5" in page.match_label.text() and "動画 3 本" in page.match_label.text()
    assert ctx.settings.select_copy_filters == [["Species", "eq", "Others"]] and ctx.settings.select_copy_table == str(csvp)
    page.root_row.setText(str(y))
    page.root_add_btn.click()
    page.nas_btn.click()
    assert page.roots() == [str(y), str(z)] and ctx.settings.select_copy_roots == [str(y), str(z)]
    page.dest_row.setText(str(dest))
    page.scan()
    for _ in range(100):
        _pump(app, 0.1)
        if page.plan is not None:
            break
    assert page.plan is not None and len(page.plan.items) == 3
    assert [it.status for it in page.plan.items] == ["pending", "pending", "missing"]
    assert page.table.rowCount() == 3 and page.table.item(2, 6).text() == "見つからない"
    assert page.start_btn.isEnabled()
    win.grab().save(str(tmp_path / "select_copy_scan.png"))

    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    page.start()
    for _ in range(100):
        _pump(app, 0.1)
        if not page._copying:
            break
    _pump(app, 0.3)
    assert not page._copying
    assert (dest / "N250102_P01" / "BSN0482" / "IMG_0001.mp4").is_file() and (dest / "N250102" / "BSN0484" / "IMG_0004.AVI").is_file()
    assert not (dest / "N250102_P01" / "BSN0482" / "IMG_0002.AVI").exists()
    assert (y / "N250102_P01" / "BSN0482" / "IMG_0001.mp4").is_file()      # 元は残る
    assert page.table.item(0, 6).text() == "コピー済み" and "完了: 2 本" in page.status_label.text()
    assert any(n.endswith("_selected.csv") for n in os.listdir(dest))
    win.grab().save(str(tmp_path / "select_copy_done.png"))
    win.close()
    _pump(app, 0.2)
