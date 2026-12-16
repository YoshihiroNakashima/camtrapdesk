"""動画を選んでコピー: 1 行 1 動画の表（csv / Excel）の条件に合う動画を、保存場所（複数）から探して、
階層（Season/Station/ファイル）を保ったまま別の場所へコピーする（切り取りではない）。"""

from __future__ import annotations

import os
import threading
import time
from typing import Callable

from PySide6.QtCore import QTimer, Qt, Signal
from PySide6.QtWidgets import (QAbstractItemView, QCheckBox, QComboBox, QFormLayout, QGroupBox, QHBoxLayout, QLabel,
                               QListWidget, QMessageBox, QPlainTextEdit, QProgressBar, QPushButton, QSpinBox, QSplitter,
                               QVBoxLayout, QWidget)

from ...core import select_copy as S
from ..context import AppContext
from ..widgets import COLORS, PathRow, human_size, make_table, set_row

MAX_DISTINCT = 300     # 条件の値の候補に出す数の上限


class FilterRow(QWidget):
    """「列 ＋ 条件の種類 ＋ 値」の 1 行。"""

    def __init__(self, owner: "FilterList", parent=None):
        super().__init__(parent)
        self.owner = owner
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self.col = QComboBox()
        self.col.setEditable(True)
        self.col.setMinimumWidth(150)
        self.col.setToolTip("表の列名（見出し）")
        self.op = QComboBox()
        for key, label in S.OPS.items():
            self.op.addItem(label, key)
        self.op.setToolTip("条件の種類。「いずれかに等しい」「いずれでもない」はコンマ区切りで複数の値を書けます")
        self.val = QComboBox()
        self.val.setEditable(True)
        self.val.setMinimumWidth(200)
        self.val.setToolTip("値。一覧から選ぶか入力（コンマ区切りで複数）。大文字小文字は区別しません")
        self.rm = QPushButton("×")
        self.rm.setFixedWidth(28)
        self.rm.setToolTip("この条件を外す")
        lay.addWidget(QLabel("列"))
        lay.addWidget(self.col)
        lay.addWidget(self.op)
        lay.addWidget(self.val, 1)
        lay.addWidget(self.rm)
        self.col.currentTextChanged.connect(self._col_changed)
        self.op.currentIndexChanged.connect(self._op_changed)
        self.val.currentTextChanged.connect(lambda _t: self.owner.changed())
        self.rm.clicked.connect(lambda: self.owner.remove_row(self))

    def set_columns(self, columns: list[str]) -> None:
        cur = self.col.currentText()
        self.col.blockSignals(True)
        self.col.clear()
        self.col.addItems(columns)
        self.col.setCurrentText(cur)
        self.col.blockSignals(False)
        self._col_changed(self.col.currentText())

    def _col_changed(self, name: str) -> None:
        cur = self.val.currentText()
        self.val.blockSignals(True)
        self.val.clear()
        self.val.addItems(self.owner.distinct(name))
        self.val.setCurrentText(cur)
        self.val.blockSignals(False)
        self.owner.changed()

    def _op_changed(self, _i: int) -> None:
        self.val.setEnabled(self.condition().op not in ("empty", "not_empty"))
        self.owner.changed()

    def condition(self) -> S.Condition:
        return S.Condition(self.col.currentText().strip(), str(self.op.currentData()), self.val.currentText().strip())

    def set_condition(self, c: S.Condition) -> None:
        self.col.setCurrentText(c.column)
        i = self.op.findData(c.op)
        self.op.setCurrentIndex(i if i >= 0 else 0)
        self.val.setCurrentText(c.value)


class FilterList(QWidget):
    """条件の一覧（すべて満たす行を選ぶ）。"""

    def __init__(self, get_table: Callable[[], S.Table | None], on_change: Callable[[], None] | None = None, parent=None):
        super().__init__(parent)
        self.get_table = get_table
        self.on_change = on_change
        self.rows: list[FilterRow] = []
        self._distinct_cache: dict[str, list[str]] = {}
        self.lay = QVBoxLayout(self)
        self.lay.setContentsMargins(0, 0, 0, 0)
        self.add_btn = QPushButton("条件を足す")
        self.add_btn.clicked.connect(lambda: self.add())
        self.lay.addWidget(self.add_btn, 0, Qt.AlignmentFlag.AlignLeft)

    def columns(self) -> list[str]:
        t = self.get_table()
        return list(t.header) if t else []

    def distinct(self, column: str) -> list[str]:
        t = self.get_table()
        if not t or not column.strip():
            return []
        key = column.strip()
        if key not in self._distinct_cache:
            i = t.col(key)
            vals: list[str] = []
            if i >= 0:
                seen: set[str] = set()
                for r in range(len(t.rows)):
                    v = t.cell(r, i)
                    if v not in seen:
                        seen.add(v)
                        vals.append(v)
                        if len(vals) >= MAX_DISTINCT:
                            break
            self._distinct_cache[key] = sorted(vals, key=lambda s: (s == "", s.lower()))
        return self._distinct_cache[key]

    def add(self, cond: S.Condition | None = None) -> FilterRow:
        row = FilterRow(self)
        row.set_columns(self.columns())
        if cond is not None:
            row.set_condition(cond)
        self.rows.append(row)
        self.lay.insertWidget(self.lay.count() - 1, row)
        self.changed()
        return row

    def remove_row(self, row: FilterRow) -> None:
        if row in self.rows:
            self.rows.remove(row)
            row.setParent(None)
            row.deleteLater()
            self.changed()

    def clear(self) -> None:
        for r in list(self.rows):
            self.rows.remove(r)
            r.setParent(None)
            r.deleteLater()
        self.changed()

    def conditions(self) -> list[S.Condition]:
        return [r.condition() for r in self.rows if r.condition().column]

    def set_conditions(self, conds: list[S.Condition]) -> None:
        for r in list(self.rows):
            self.rows.remove(r)
            r.setParent(None)
            r.deleteLater()
        for c in conds:
            self.add(c)
        self.changed()

    def table_changed(self) -> None:
        self._distinct_cache.clear()
        cols = self.columns()
        for r in self.rows:
            r.set_columns(cols)
        self.changed()

    def changed(self) -> None:
        if self.on_change:
            self.on_change()


class SelectCopyPage(QWidget):
    _plan_done = Signal(object)          # CopyPlan（探索スレッドから）
    _plan_progress = Signal(int, int)
    _copy_log = Signal(str)
    _copy_done = Signal(object)          # CopyStats

    def __init__(self, ctx: AppContext, parent=None):
        super().__init__(parent)
        self.ctx = ctx
        self.table_data: S.Table | None = None
        self.plan: S.CopyPlan | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._copying = False
        self._prog: tuple[int, int, int, float] = (0, 0, 0, 0.0)   # (終わった本数, 全体, 転送済みバイト, 時刻)。コピー側のスレッドが書く
        self._samples: list[tuple[float, int]] = []                 # 最近の (時刻, 転送済みバイト)。速さの計算用
        self._loading = True
        s = ctx.settings
        root = QVBoxLayout(self)

        info = QLabel("1 行 1 動画の表（csv / Excel）を読み、条件に合う行の動画を保存場所から探して、別の場所へコピーします（元は残します）。"
                      "動画は Season・Station・ファイル名の列で特定し、Season は「N＋6 桁」だけで照合する（N250102_P01 のような枝付きの"
                      "フォルダも同じ Season）ので、ファイル名は拡張子を無視して合わせます（AVI→mp4 に変換済みでも見つかる）。"
                      "コピー先では階層（Season\\Station\\ファイル）をそのまま保ち、同じ名前のファイルがすでにあれば飛ばします。")
        info.setWordWrap(True)
        root.addWidget(info)

        # --- 表と条件
        box1 = QGroupBox("表と条件")
        f1 = QFormLayout(box1)
        h = QHBoxLayout()
        self.csv_row = PathRow(s.select_copy_table, "file", placeholder=r"例: D:\PRM_N\videos.csv",
                               file_filter="表 (*.csv *.tsv *.txt *.xlsx *.xlsm);;すべて (*)")
        self.csv_row.changed.connect(lambda _p: self.load_table())
        self.load_btn = QPushButton("読み込む")
        self.load_btn.clicked.connect(self.load_table)
        h.addWidget(self.csv_row, 1)
        h.addWidget(self.load_btn)
        f1.addRow("表（csv / Excel）", h)
        self.sheet_combo = QComboBox()
        self.sheet_combo.setToolTip("Excel のときのシート")
        self.sheet_combo.currentTextChanged.connect(self._sheet_changed)
        self.sheet_combo.setVisible(False)
        self.sheet_label = QLabel("シート")
        self.sheet_label.setVisible(False)
        f1.addRow(self.sheet_label, self.sheet_combo)
        self.table_label = QLabel("（まだ読んでいません）")
        f1.addRow("", self.table_label)
        hc = QHBoxLayout()
        self.col_season = QComboBox(); self.col_season.setEditable(True)
        self.col_station = QComboBox(); self.col_station.setEditable(True)
        self.col_file = QComboBox(); self.col_file.setEditable(True)
        for lbl, w, tip in (("Season", self.col_season, "Season（フォルダの 1 段目）の列"),
                            ("Station", self.col_station, "Station（フォルダの 2 段目。例: BSN0482）の列"),
                            ("ファイル名", self.col_file, "動画のファイル名の列（拡張子はあってもなくてもよい）")):
            w.setToolTip(tip)
            w.setMinimumWidth(130)
            w.currentTextChanged.connect(lambda _t: self._filters_changed())
            hc.addWidget(QLabel(lbl))
            hc.addWidget(w)
        hc.addStretch(1)
        f1.addRow("動画を特定する列", hc)
        self.filters = FilterList(lambda: self.table_data, self._filters_changed)
        f1.addRow("条件（すべて満たす行）", self.filters)
        self.match_label = QLabel("")
        f1.addRow("", self.match_label)
        root.addWidget(box1)

        # --- 動画の場所
        box2 = QGroupBox("動画の場所（上から順に探す）")
        v2 = QVBoxLayout(box2)
        h2 = QHBoxLayout()
        self.root_row = PathRow("", "dir", placeholder=r"例: Y:\PRM_N や Z:\BOSO\MOVIE\PRM_N（入れて「追加」。参照で選ぶとそのまま追加）")
        self.root_row.changed.connect(lambda _p: self._add_root())
        self.root_add_btn = QPushButton("追加")
        self.root_add_btn.clicked.connect(lambda: self._add_root())
        self.nas_btn = QPushButton("NASの保存先を追加")
        self.nas_btn.clicked.connect(lambda: self._add_root(self.ctx.settings.nas_root))
        self.root_rm_btn = QPushButton("外す")
        self.root_rm_btn.clicked.connect(self._remove_roots)
        h2.addWidget(self.root_row, 1)
        h2.addWidget(self.root_add_btn)
        h2.addWidget(self.nas_btn)
        h2.addWidget(self.root_rm_btn)
        v2.addLayout(h2)
        self.root_list = QListWidget()
        self.root_list.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.root_list.setMaximumHeight(70)
        for r in s.select_copy_roots:
            self.root_list.addItem(r)
        v2.addWidget(self.root_list)
        root.addWidget(box2)

        # --- コピー先
        box3 = QGroupBox("コピー先")
        f3 = QFormLayout(box3)
        self.dest_row = PathRow(s.select_copy_dest, "dir", placeholder=r"例: D:\Others_check（この下に Season\Station\ファイル を作ります）")
        self.dest_row.changed.connect(lambda _p: self._autosave())
        f3.addRow("コピー先のフォルダ", self.dest_row)
        h3 = QHBoxLayout()
        self.parallel = QSpinBox()
        self.parallel.setRange(1, 8)
        self.parallel.setValue(max(1, min(8, int(s.select_copy_parallel))))
        self.parallel.setToolTip("同時にコピーする本数。NAS から読むときは 2〜4 で速くなることが多い")
        self.parallel.valueChanged.connect(lambda _v: self._autosave())
        self.verify_chk = QCheckBox("ハッシュで照合する（遅くなる。既定はサイズ照合）")
        self.verify_chk.setChecked(bool(s.select_copy_verify))
        self.verify_chk.toggled.connect(lambda _v: self._autosave())
        self.fast_chk = QCheckBox("Windows の高速コピーを使う")
        self.fast_chk.setToolTip("Explorer と同じ経路（CopyFileEx）でコピーします。外すと Python の読み書きでコピーします（遅いが、進まなくなるときの切り分けに）")
        self.fast_chk.setChecked(bool(s.select_copy_fast))
        self.fast_chk.toggled.connect(lambda _v: self._autosave())
        h3.addWidget(QLabel("同時に"))
        h3.addWidget(self.parallel)
        h3.addWidget(QLabel("本"))
        h3.addSpacing(16)
        h3.addWidget(self.verify_chk)
        h3.addSpacing(16)
        h3.addWidget(self.fast_chk)
        h3.addStretch(1)
        f3.addRow("", h3)
        root.addWidget(box3)

        # --- 操作
        ops = QHBoxLayout()
        self.scan_btn = QPushButton("対象を調べる")
        self.scan_btn.setToolTip("条件に合う行の動画を保存場所から探し、コピーするもの・飛ばすもの・見つからないものを一覧にします（まだコピーしません）")
        self.scan_btn.clicked.connect(self.scan)
        self.start_btn = QPushButton("コピーを開始")
        self.start_btn.setEnabled(False)
        self.start_btn.clicked.connect(self.start)
        self.stop_btn = QPushButton("中止")
        self.stop_btn.setEnabled(False)
        self.stop_btn.clicked.connect(self.stop)
        for w in (self.scan_btn, self.start_btn, self.stop_btn):
            ops.addWidget(w)
        ops.addStretch(1)
        self.summary_label = QLabel("")
        ops.addWidget(self.summary_label)
        root.addLayout(ops)
        pl = QHBoxLayout()
        self.status_label = QLabel("")
        self.status_label.setWordWrap(True)
        self.bar = QProgressBar()
        self.bar.setRange(0, 1000)
        self.bar.setTextVisible(True)
        pl.addWidget(self.status_label, 2)
        pl.addWidget(self.bar, 1)
        root.addLayout(pl)

        split = QSplitter(Qt.Orientation.Vertical)
        self.table = make_table(["Season", "Station", "ファイル", "場所", "フォルダ", "容量", "状態", "備考"])
        split.addWidget(self.table)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(5000)
        split.addWidget(self.log)
        split.setSizes([360, 160])
        root.addWidget(split, 1)

        self._plan_done.connect(self._on_plan_done)
        self._plan_progress.connect(lambda i, n: self.status_label.setText(f"保存場所を探しています… {i}/{n}"))
        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self._refresh_copy)
        self._copy_log.connect(self._append_log)
        self._copy_done.connect(self._on_copy_done)

        self.filters.set_conditions([S.Condition(*c) for c in s.select_copy_filters if len(c) == 3])
        self._loading = False
        if s.select_copy_table and os.path.isfile(s.select_copy_table):
            self.load_table()

    # ------------------------------------------------------------------ 表
    def _append_log(self, msg: str) -> None:
        self.log.appendPlainText(time.strftime("%H:%M:%S ") + msg)

    def load_table(self) -> None:
        path = self.csv_row.text()
        if not path:
            return
        if not os.path.isfile(path):
            QMessageBox.warning(self, "表", f"ファイルが見つかりません:\n{path}")
            return
        same = self.table_data is not None and self.table_data.path == path and self.sheet_combo.count() > 0
        sheet = self.sheet_combo.currentText() if same else ""
        try:
            t = S.read_table(path, sheet)
        except Exception as e:
            QMessageBox.warning(self, "表", f"読めません:\n{e}")
            return
        self.table_data = t
        self.sheet_combo.blockSignals(True)
        self.sheet_combo.clear()
        if t.sheets:
            self.sheet_combo.addItems(t.sheets)
            self.sheet_combo.setCurrentText(t.sheet)
        self.sheet_combo.setVisible(bool(t.sheets))
        self.sheet_label.setVisible(bool(t.sheets))
        self.sheet_combo.blockSignals(False)
        self.table_label.setText(f"{len(t.rows)} 行、{len(t.header)} 列: " + ", ".join(t.header[:12]) + ("…" if len(t.header) > 12 else ""))
        s = self.ctx.settings
        was_loading = self._loading
        self._loading = True
        for w, cur, cands in ((self.col_season, s.select_copy_col_season, ("Season", "season", "シーズン")),
                              (self.col_station, s.select_copy_col_station, ("Station", "station", "地点", "StationID")),
                              (self.col_file, s.select_copy_col_file, ("File", "FileName", "file", "Filename", "ファイル名", "ファイル", "Video"))):
            w.blockSignals(True)
            w.clear()
            w.addItems(t.header)
            pick = cur if cur and t.col(cur) >= 0 else S.guess_column(t, cands)
            w.setCurrentText(pick or cur)
            w.blockSignals(False)
        self.filters.table_changed()
        self._loading = was_loading
        if s.select_copy_table != path:
            s.select_copy_table = path
        self._autosave()
        self._append_log(f"表を読みました: {path}（{len(t.rows)} 行）")
        self._filters_changed()

    def _sheet_changed(self, _name: str) -> None:
        if not self._loading:
            self.load_table()

    def _filters_changed(self) -> None:
        self._autosave()
        t = self.table_data
        if not t:
            self.match_label.setText("")
            return
        rows, issues = S.select_rows(t, self.filters.conditions())
        cs, ct, cf = (t.col(w.currentText()) for w in (self.col_season, self.col_station, self.col_file))
        n_videos = len({(S.season_key(t.cell(r, cs)), t.cell(r, ct).lower(), S.stem_key(t.cell(r, cf))) for r in rows}) \
            if min(cs, ct, cf) >= 0 else 0
        msg = f"条件に合う行: {len(rows)} / {len(t.rows)}" + (f"（動画 {n_videos} 本）" if n_videos else "")
        if issues:
            msg += "　注意: " + "; ".join(issues)
        self.match_label.setText(msg)

    # ------------------------------------------------------------- 動画の場所
    def roots(self) -> list[str]:
        return [self.root_list.item(i).text() for i in range(self.root_list.count())]

    def _add_root(self, path: str | None = None) -> None:
        p = (path if isinstance(path, str) else self.root_row.text()).strip()
        if not p:
            return
        key = os.path.normcase(os.path.abspath(p))
        if any(os.path.normcase(os.path.abspath(r)) == key for r in self.roots()):
            self.root_row.setText("")
            return
        if not os.path.isdir(p):
            QMessageBox.warning(self, "動画の場所", f"フォルダが見つかりません:\n{p}\n\nNAS に接続できているか確認してください。")
            return
        self.root_list.addItem(p)
        self.root_row.setText("")
        self._autosave()

    def _remove_roots(self) -> None:
        for it in self.root_list.selectedItems():
            self.root_list.takeItem(self.root_list.row(it))
        self._autosave()

    # ------------------------------------------------------------------ 設定
    def _autosave(self) -> None:
        if self._loading:
            return
        s = self.ctx.settings
        new = dict(select_copy_table=self.csv_row.text(), select_copy_roots=self.roots(), select_copy_dest=self.dest_row.text(),
                   select_copy_parallel=int(self.parallel.value()), select_copy_verify=bool(self.verify_chk.isChecked()),
                   select_copy_fast=bool(self.fast_chk.isChecked()),
                   select_copy_col_season=self.col_season.currentText().strip(),
                   select_copy_col_station=self.col_station.currentText().strip(),
                   select_copy_col_file=self.col_file.currentText().strip(),
                   select_copy_filters=[[c.column, c.op, c.value] for c in self.filters.conditions()])
        if any(getattr(s, k) != v for k, v in new.items()):
            for k, v in new.items():
                setattr(s, k, v)
            self.ctx.save()

    # ------------------------------------------------------------------ 走査
    def scan(self) -> None:
        if self._copying or (self._thread and self._thread.is_alive()):
            return
        if self.root_row.text():
            self._add_root()
        t = self.table_data
        if not t:
            QMessageBox.warning(self, "表", "まず表（csv / Excel）を読み込んでください。")
            return
        roots = self.roots()
        if not roots:
            QMessageBox.warning(self, "動画の場所", "動画の場所を一覧に追加してください。")
            return
        missing = [r for r in roots if not os.path.isdir(r)]
        if missing:
            QMessageBox.warning(self, "動画の場所", "見つからないフォルダがあります（NAS に接続できているか確認してください）:\n" + "\n".join(missing))
            return
        dest = self.dest_row.text()
        if not dest:
            QMessageBox.warning(self, "コピー先", "コピー先のフォルダを指定してください。")
            return
        if any(os.path.normcase(os.path.abspath(dest)) == os.path.normcase(os.path.abspath(r)) for r in roots):
            QMessageBox.warning(self, "コピー先", "コピー先が動画の場所と同じです。別のフォルダにしてください。")
            return
        conds = self.filters.conditions()
        rows, issues = S.select_rows(t, conds)
        for i in issues:
            self._append_log("注意: " + i)
        if not rows:
            QMessageBox.information(self, "条件", "条件に合う行がありません。")
            return
        cols = (self.col_season.currentText().strip(), self.col_station.currentText().strip(), self.col_file.currentText().strip())
        self.plan = None
        self.start_btn.setEnabled(False)
        self.scan_btn.setEnabled(False)
        self.table.setRowCount(0)
        self.summary_label.setText("")
        self.bar.setValue(0)
        self.bar.setFormat("")
        self._stop.clear()
        self._append_log(f"対象を調べます: 条件 " + ("、".join(c.describe() for c in conds) if conds else "なし（全行）")
                         + f" → {len(rows)} 行。場所: {', '.join(roots)}")

        def work() -> None:
            try:
                plan = S.build_plan(t, rows, roots, dest, *cols, stop=self._stop, on_progress=self._plan_progress.emit)
            except Exception as e:  # pragma: no cover
                plan = S.CopyPlan(table=t, dest=dest, selected_rows=rows, items=[], issues=[f"探索でエラー: {e}"])
            self._plan_done.emit(plan)

        self._thread = threading.Thread(target=work, name="select-copy-scan", daemon=True)
        self._thread.start()

    def _on_plan_done(self, plan: S.CopyPlan) -> None:
        self.plan = plan
        self.scan_btn.setEnabled(True)
        for i in plan.issues:
            self._append_log("注意: " + i)
        self._show_plan()
        n_copy, n_exists, n_missing = len(plan.to_copy), plan.count("exists"), plan.count("missing")
        msg = (f"動画 {len(plan.items)} 本のうち、コピーする {n_copy}（{human_size(plan.n_bytes)}）、コピー先にあり {n_exists}、"
               f"見つからない {n_missing}")
        self.status_label.setText(msg + ("。「コピーを開始」で始めます" if n_copy else "。コピーするものはありません"))
        self._append_log(msg)
        self.start_btn.setEnabled(n_copy > 0)

    _STATUS = {"pending": ("コピーする", None), "exists": ("コピー先にあり", "muted"), "missing": ("見つからない", "err"),
               "done": ("コピー済み", "ok"), "failed": ("失敗", "err"), "skipped": ("中止", "warn")}

    def _show_plan(self) -> None:
        plan = self.plan
        if not plan:
            self.table.setRowCount(0)
            return
        self.table.setUpdatesEnabled(False)
        self.table.setSortingEnabled(False)
        self.table.setRowCount(len(plan.items))
        for r, it in enumerate(plan.items):
            label, color = self._STATUS.get(it.status, (it.status, None))
            rel_dir = os.path.dirname(it.rel) if it.rel else ""
            set_row(self.table, r, [it.season, it.station, os.path.basename(it.rel) if it.rel else it.file, it.root, rel_dir,
                                    human_size(it.size) if it.size else "", label, it.note],
                    COLORS[color] if color else None)
        self.table.setSortingEnabled(True)
        self.table.setUpdatesEnabled(True)

    # ------------------------------------------------------------------ コピー
    def start(self) -> None:
        plan = self.plan
        if not plan or not plan.to_copy or self._copying:
            return
        lines = [f"コピー先: {plan.dest}",
                 f"コピーする: {len(plan.to_copy)} 本（{human_size(plan.n_bytes)}）、同時 {int(self.parallel.value())} 本"
                 + ("、ハッシュで照合" if self.verify_chk.isChecked() else ""),
                 "", "元のファイルはそのまま残します。コピー先にはこのフォルダ構造のまま置きます。", "", "始めますか？"]
        if QMessageBox.question(self, "コピーの実行", "\n".join(lines)) != QMessageBox.StandardButton.Yes:
            return
        self._copying = True
        self._copy_t0 = time.time()
        self._prog = (0, len(plan.to_copy), 0, time.time())
        self._samples = []
        self._timer.start()
        self._stop.clear()
        self.start_btn.setEnabled(False)
        self.scan_btn.setEnabled(False)
        self.stop_btn.setEnabled(True)
        self.bar.setValue(0)
        self._append_log(f"コピーを開始: {len(plan.to_copy)} 本（{human_size(plan.n_bytes)}）→ {plan.dest}")
        parallel, verify, fast = int(self.parallel.value()), bool(self.verify_chk.isChecked()), bool(self.fast_chk.isChecked())
        if not fast:
            self._append_log("Windows の高速コピーは使わず、Python の読み書きでコピーします")

        def on_progress(done: int, total: int, nbytes: int) -> None:
            self._prog = (done, total, nbytes, time.time())       # 画面はタイマーで読む（コピー側から画面を触らない）

        def work() -> None:
            try:
                st = S.run_copy(plan, parallel=parallel, verify_hash=verify, stop=self._stop,
                                on_progress=on_progress, on_log=self._copy_log.emit, fast=fast)
            except Exception as e:  # pragma: no cover
                self._copy_log.emit(f"コピーでエラー: {e}")
                st = S.CopyStats(stopped=True)
            self._copy_done.emit(st)

        self._thread = threading.Thread(target=work, name="select-copy", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._copying:
            self._stop.set()
            self.stop_btn.setEnabled(False)
            self._append_log("中止します（いまコピー中のファイルが終わるまで待ちます）")

    def _refresh_copy(self) -> None:
        """1 秒ごとに画面を更新する。速さは直近 10 秒の増え方から出し（Windows の高速コピーでは 1 本終わるごとに増える）、
        30 秒増えていなければその旨を出す。"""
        if not self._copying:
            self._timer.stop()
            return
        done, total, nbytes, _t = self._prog
        plan = self.plan
        total_bytes = plan.n_bytes if plan else 0
        now = time.time()
        self._samples.append((now, nbytes))
        self._samples = [s for s in self._samples if now - s[0] <= 10.0]
        t_old, b_old = self._samples[0]
        rate = (nbytes - b_old) / 1e6 / (now - t_old) if now - t_old >= 1.0 else 0.0
        self.bar.setValue(min(1000, int(1000 * nbytes / total_bytes)) if total_bytes else (int(1000 * done / total) if total else 0))
        self.bar.setFormat(f"{done}/{total} 本（{human_size(nbytes)} / {human_size(total_bytes)}）")
        msg = f"コピー中… {done}/{total} 本、{rate:.0f} MB/s"
        if rate > 0:
            left = (total_bytes - nbytes) / (rate * 1e6)
            if left > 90:
                msg += f"、残り約 {left / 60:.0f} 分"
        else:
            # 進んでいない: 最後に増えてからの秒数
            last_inc = max((s[0] for s in self._samples if s[1] < nbytes), default=None)
            stalled = now - (last_inc if last_inc is not None else self._samples[0][0])
            if stalled >= 30.0:
                msg += f"（{int(stalled)} 秒以上進んでいません）"
        self.status_label.setText(msg)

    def _on_copy_done(self, st: S.CopyStats) -> None:
        self._copying = False
        self._timer.stop()
        self.stop_btn.setEnabled(False)
        self.scan_btn.setEnabled(True)
        self._show_plan()
        self.status_label.setText(st.message)
        self._append_log(st.message)
        for p in st.reports:
            self._append_log(f"報告を書きました: {p}")
        win = self.window()
        if hasattr(win, "notify"):
            win.notify("動画を選んでコピー", st.message)
        # 残りがあれば（中止・失敗）もう一度「対象を調べる」で続きから
        self.start_btn.setEnabled(False)
