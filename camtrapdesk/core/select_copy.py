"""動画を選んでコピー: 1 行 1 動画の表（csv / Excel）から条件に合う行を選び、その動画を保存場所（複数）から探して、
階層（Season/Station/ファイル）を保ったまま別の場所へコピーする（切り取りではない）。

- 表の Season・Station・File 列で動画を特定する。Season はフォルダ名の「N＋6 桁」だけで照合し、N250102_P01 のような
  枝付きのフォルダも同じ Season として探す。ファイルは拡張子と大文字小文字を無視して名前だけで照合する（AVI→mp4 に
  変換済みでも見つかる）
- 1 動画が複数行にまたがっていても、どれか 1 行が条件に合えば 1 回だけコピーする
- コピー先に同じ名前（拡張子は無視）のファイルがあれば飛ばす（途中で止めても続きから）
- コピーは .part に書いてから改名し、更新日時を引き継ぐ。検証はサイズ照合が既定で、ハッシュ照合は任意
"""

from __future__ import annotations

import csv
import os
import re
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable

from .fieldnote import _read_table, _s
from .hashing import CopyCancelled, copy_with_hash, hash_file


# ----------------------------------------------------------------------------
# 表
# ----------------------------------------------------------------------------

@dataclass
class Table:
    path: str
    header: list[str]
    rows: list[list[str]]            # すべて文字列（空欄は ""）
    sheet: str = ""
    sheets: list[str] = field(default_factory=list)

    def col(self, name: str) -> int:
        """列名から番号（大文字小文字・空白の違いは無視）。無ければ -1。"""
        key = _norm_col(name)
        for i, h in enumerate(self.header):
            if _norm_col(h) == key:
                return i
        return -1

    def cell(self, r: int, c: int) -> str:
        row = self.rows[r]
        return row[c] if 0 <= c < len(row) else ""


def _norm_col(s: str) -> str:
    return re.sub(r"[\s_\-]+", "", (s or "")).lower()


def _cell_str(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        return str(int(v))        # Excel の 250102.0 → 250102
    return _s(v).strip()


def read_table(path: str, sheet: str = "") -> Table:
    """csv / tsv / Excel を読む。文字コードは UTF-8（BOM 可）→ Shift_JIS の順に試す。"""
    sheet_name, sheets, header, rows = _read_table(path, sheet or None)
    header = [(_cell_str(h) or f"列{i + 1}") for i, h in enumerate(header)]
    out = [[_cell_str(v) for v in r] for r in rows if any(_cell_str(v) for v in r)]
    return Table(path=path, header=header, rows=out, sheet=sheet_name, sheets=sheets)


def guess_column(table: Table, candidates: tuple[str, ...]) -> str:
    """見出しの中から候補名に合うものを返す（無ければ ""）。"""
    for c in candidates:
        i = table.col(c)
        if i >= 0:
            return table.header[i]
    return ""


# ----------------------------------------------------------------------------
# 条件
# ----------------------------------------------------------------------------

OPS: dict[str, str] = {
    "eq": "のいずれかに等しい",
    "ne": "のいずれでもない",
    "contains": "を含む",
    "not_contains": "を含まない",
    "empty": "が空欄",
    "not_empty": "が空欄でない",
}


@dataclass
class Condition:
    column: str
    op: str = "eq"           # OPS のキー
    value: str = ""          # eq / ne / contains / not_contains の値。eq / ne はコンマ区切りで複数（いずれか）

    def values(self) -> list[str]:
        return [v.strip() for v in re.split(r"[,、，]", self.value) if v.strip()]

    def describe(self) -> str:
        if self.op in ("empty", "not_empty"):
            return f"{self.column} {OPS[self.op]}"
        return f"{self.column} が「{self.value}」{OPS[self.op]}"


def _match(cell: str, cond: Condition) -> bool:
    c = cell.strip()
    cl = c.lower()
    if cond.op == "empty":
        return c == "" or cl in ("na", "nan", "null")
    if cond.op == "not_empty":
        return not (c == "" or cl in ("na", "nan", "null"))
    vals = [v.lower() for v in cond.values()]
    if cond.op == "eq":
        return cl in vals
    if cond.op == "ne":
        return cl not in vals
    if cond.op == "contains":
        return any(v in cl for v in vals)
    if cond.op == "not_contains":
        return not any(v in cl for v in vals)
    return False


def select_rows(table: Table, conditions: list[Condition]) -> tuple[list[int], list[str]]:
    """条件（すべて満たす）に合う行番号と、注意（列が無いなど）を返す。条件が無ければ全行。"""
    issues: list[str] = []
    cols: list[tuple[int, Condition]] = []
    for cond in conditions:
        i = table.col(cond.column)
        if i < 0:
            issues.append(f"列「{cond.column}」が表にありません（この条件は無視）")
            continue
        if cond.op in ("eq", "ne", "contains", "not_contains") and not cond.values():
            issues.append(f"条件「{cond.describe()}」の値が空です（この条件は無視）")
            continue
        cols.append((i, cond))
    out = [r for r in range(len(table.rows)) if all(_match(table.cell(r, i), cond) for i, cond in cols)]
    return out, issues


# ----------------------------------------------------------------------------
# 動画の特定
# ----------------------------------------------------------------------------

_SEASON_RE = re.compile(r"(\d{6})")


def season_key(name: str) -> str:
    """Season の照合用の鍵: 最初の 6 桁の数字（N250102_P01 → 250102、250102 → 250102）。無ければ名前そのもの（小文字）。"""
    m = _SEASON_RE.search(name or "")
    return m.group(1) if m else (name or "").strip().lower()


def stem_key(name: str) -> str:
    """ファイル名の照合用の鍵: 拡張子を除き小文字（IMG_0001.AVI → img_0001）。"""
    base = os.path.basename((name or "").strip().replace("\\", "/"))
    return os.path.splitext(base)[0].lower()


class Locator:
    """保存場所（複数）の中から Season・Station・ファイル名で動画を探す。見たフォルダの中身は覚えておく。"""

    def __init__(self, roots: list[str]):
        self.roots = [r for r in roots if r]
        self._seasons: dict[str, dict[str, list[str]]] = {}     # root → season_key → [Season フォルダのパス]
        self._files: dict[str, dict[str, str]] = {}             # Station フォルダのパス → stem_key → 実際のファイル名
        self.errors: list[str] = []

    def season_dirs(self, root: str) -> dict[str, list[str]]:
        if root not in self._seasons:
            d: dict[str, list[str]] = {}
            try:
                with os.scandir(root) as it:
                    for e in it:
                        if e.is_dir(follow_symlinks=False):
                            d.setdefault(season_key(e.name), []).append(e.path)
            except OSError as e:
                self.errors.append(f"{root}: 開けません（{e}）")
            for v in d.values():
                v.sort()
            self._seasons[root] = d
        return self._seasons[root]

    def files_in(self, station_dir: str) -> dict[str, str]:
        if station_dir not in self._files:
            d: dict[str, str] = {}
            try:
                with os.scandir(station_dir) as it:
                    for e in it:
                        if e.is_file(follow_symlinks=False) and not e.name.endswith(".part"):
                            d.setdefault(stem_key(e.name), e.name)
            except OSError:
                pass
            self._files[station_dir] = d
        return self._files[station_dir]

    def find(self, season: str, station: str, file: str) -> tuple[str, str, str] | None:
        """(保存場所の root, root からの相対パス, フルパス) を返す。無ければ None。root の順に探し、最初に見つかったもの。"""
        skey, fkey = season_key(season), stem_key(file)
        st = (station or "").strip()
        if not st or not fkey:
            return None
        for root in self.roots:
            for sdir in self.season_dirs(root).get(skey, []):
                cand = os.path.join(sdir, st)
                if not os.path.isdir(cand):
                    # Station フォルダ名の大文字小文字の違いを許す
                    try:
                        names = {n.lower(): n for n in os.listdir(sdir)}
                    except OSError:
                        continue
                    if st.lower() not in names:
                        continue
                    cand = os.path.join(sdir, names[st.lower()])
                name = self.files_in(cand).get(fkey)
                if name:
                    full = os.path.join(cand, name)
                    return root, os.path.relpath(full, root), full
        return None


# ----------------------------------------------------------------------------
# 計画
# ----------------------------------------------------------------------------

@dataclass
class CopyItem:
    key: tuple[str, str, str]     # (season_key, station 小文字, stem_key)
    season: str
    station: str
    file: str                     # 表に書かれたファイル名
    rows: list[int]               # この動画の行番号（0 始まり）
    root: str = ""                # 見つかった保存場所
    rel: str = ""                 # root からの相対パス（実際のフォルダ名・ファイル名）
    src: str = ""
    size: int = 0
    status: str = "pending"       # pending / exists / missing / done / failed / skipped
    note: str = ""

    @property
    def label(self) -> str:
        return self.rel or os.path.join(self.season, self.station, self.file)


@dataclass
class CopyPlan:
    table: Table
    dest: str
    selected_rows: list[int]
    items: list[CopyItem]
    issues: list[str] = field(default_factory=list)

    @property
    def to_copy(self) -> list[CopyItem]:
        return [i for i in self.items if i.status == "pending"]

    @property
    def n_bytes(self) -> int:
        return sum(i.size for i in self.to_copy)

    def count(self, status: str) -> int:
        return sum(1 for i in self.items if i.status == status)


def build_plan(table: Table, selected: list[int], roots: list[str], dest: str,
               col_season: str, col_station: str, col_file: str,
               stop: threading.Event | None = None,
               on_progress: Callable[[int, int], None] | None = None) -> CopyPlan:
    """選んだ行の動画を保存場所から探し、コピーの計画を作る（まだ何もコピーしない）。"""
    issues: list[str] = []
    cs, ct, cf = table.col(col_season), table.col(col_station), table.col(col_file)
    for name, idx in ((col_season, cs), (col_station, ct), (col_file, cf)):
        if idx < 0:
            issues.append(f"列「{name}」が表にありません")
    plan = CopyPlan(table=table, dest=dest, selected_rows=list(selected), items=[], issues=issues)
    if min(cs, ct, cf) < 0:
        return plan
    # 同じ動画の行をまとめる（表の順）
    by_key: dict[tuple[str, str, str], CopyItem] = {}
    for r in selected:
        season, station, file = table.cell(r, cs), table.cell(r, ct), table.cell(r, cf)
        key = (season_key(season), station.strip().lower(), stem_key(file))
        it = by_key.get(key)
        if it is None:
            it = CopyItem(key=key, season=season, station=station.strip(), file=file, rows=[])
            by_key[key] = it
            plan.items.append(it)
        it.rows.append(r)
    loc = Locator(roots)
    n = len(plan.items)
    for i, it in enumerate(plan.items):
        if stop is not None and stop.is_set():
            break
        if on_progress and (i % 50 == 0 or i == n - 1):
            on_progress(i + 1, n)
        if not it.station or not stem_key(it.file) or not it.season:
            it.status, it.note = "missing", "Season・Station・File のどれかが空欄"
            continue
        found = loc.find(it.season, it.station, it.file)
        if found is None:
            it.status, it.note = "missing", "保存場所に見つかりません"
            continue
        it.root, it.rel, it.src = found
        try:
            it.size = os.path.getsize(it.src)
        except OSError as e:
            it.status, it.note = "missing", f"読めません: {e}"
            continue
        if _exists_by_name(os.path.join(dest, it.rel)):
            it.status, it.note = "exists", "コピー先に同じ名前のファイルがあります"
    plan.issues.extend(loc.errors)
    return plan


def _exists_by_name(dst: str) -> bool:
    """コピー先に同じ名前（拡張子・大文字小文字は無視）のファイルがあるか。"""
    d = os.path.dirname(dst)
    key = stem_key(os.path.basename(dst))
    try:
        with os.scandir(d) as it:
            return any(e.is_file() and not e.name.endswith(".part") and stem_key(e.name) == key for e in it)
    except OSError:
        return False


# ----------------------------------------------------------------------------
# コピー
# ----------------------------------------------------------------------------

@dataclass
class CopyStats:
    n_done: int = 0
    n_failed: int = 0
    n_skipped: int = 0
    bytes_done: int = 0
    stopped: bool = False
    seconds: float = 0.0
    reports: list[str] = field(default_factory=list)   # 書き出した報告ファイル

    @property
    def message(self) -> str:
        head = "中止" if self.stopped else "完了"
        m = f"{head}: {self.n_done} 本コピー（{self.bytes_done / 1e9:.2f} GB、{self.seconds:.0f} 秒）"
        if self.n_failed:
            m += f"、失敗 {self.n_failed}"
        if self.n_skipped:
            m += f"、飛ばした {self.n_skipped}"
        return m


def _copy_one(it: CopyItem, dest: str, verify_hash: bool, stop: threading.Event) -> None:
    dst = os.path.join(dest, it.rel)
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    if _exists_by_name(dst):
        it.status, it.note = "exists", "コピー先に同じ名前のファイルがあります"
        return
    tmp = dst + ".part"
    try:
        if verify_hash:
            _n, h_src = copy_with_hash(it.src, dst, should_stop=stop.is_set)
            h_dst = hash_file(dst)
            if h_src != h_dst:
                os.remove(dst)
                raise OSError("ハッシュが一致しません（コピー先を消しました）")
        else:
            shutil.copyfile(it.src, tmp)
            if stop.is_set():
                os.remove(tmp)
                raise CopyCancelled("停止されました")
            st = os.stat(it.src)
            if os.path.getsize(tmp) != st.st_size:
                os.remove(tmp)
                raise OSError(f"サイズが合いません（元 {st.st_size} / コピー {os.path.getsize(tmp)}）")
            os.replace(tmp, dst)
            try:
                os.utime(dst, (st.st_atime, st.st_mtime))
            except OSError:
                pass
        it.status = "done"
    except CopyCancelled:
        it.status, it.note = "skipped", "中止"
        raise
    except Exception as e:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        it.status, it.note = "failed", str(e)


def run_copy(plan: CopyPlan, parallel: int = 2, verify_hash: bool = False,
             stop: threading.Event | None = None,
             on_progress: Callable[[int, int, int], None] | None = None,
             on_log: Callable[[str], None] | None = None,
             write_reports: bool = True) -> CopyStats:
    """計画のうち pending のものをコピーする。on_progress(終わった本数, 全体の本数, 終わったバイト数)。"""
    stop = stop or threading.Event()
    items = plan.to_copy
    stats = CopyStats()
    t0 = time.time()
    total = len(items)
    done_n = 0
    lock = threading.Lock()

    def work(it: CopyItem) -> CopyItem:
        if stop.is_set():
            it.status, it.note = "skipped", "中止"
            return it
        try:
            _copy_one(it, plan.dest, verify_hash, stop)
        except CopyCancelled:
            pass
        return it

    with ThreadPoolExecutor(max_workers=max(1, int(parallel)), thread_name_prefix="select-copy") as ex:
        futs = [ex.submit(work, it) for it in items]
        for f in as_completed(futs):
            it = f.result()
            with lock:
                if it.status == "done":
                    stats.n_done += 1
                    stats.bytes_done += it.size
                    if on_log:
                        on_log(f"{it.rel}（{it.size / 1e6:.0f} MB）")
                elif it.status == "failed":
                    stats.n_failed += 1
                    if on_log:
                        on_log(f"失敗: {it.rel}: {it.note}")
                elif it.status == "exists":
                    stats.n_skipped += 1
                    if on_log:
                        on_log(f"飛ばした（コピー先にあり）: {it.rel}")
                else:
                    stats.n_skipped += 1
                done_n += 1
                if on_progress:
                    on_progress(done_n, total, stats.bytes_done)
    stats.stopped = stop.is_set()
    stats.seconds = time.time() - t0
    if write_reports:
        try:
            stats.reports = write_reports_to(plan, stats)
        except OSError as e:
            if on_log:
                on_log(f"報告ファイルを書けません: {e}")
    return stats


def write_reports_to(plan: CopyPlan, stats: CopyStats | None = None, when: datetime | None = None) -> list[str]:
    """コピー先に、選んだ行の表・見つからなかった行の表・コピーの記録を書く（UTF-8）。"""
    when = when or datetime.now()
    tag = when.strftime("%Y%m%d-%H%M")
    base = os.path.join(plan.dest, f"_copy_{tag}")
    os.makedirs(plan.dest, exist_ok=True)
    out: list[str] = []
    t = plan.table
    status_of_row: dict[int, CopyItem] = {}
    for it in plan.items:
        for r in it.rows:
            status_of_row[r] = it

    def write(path: str, header: list[str], rows: list[list[str]]) -> None:
        with open(path, "w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(header)
            w.writerows(rows)
        out.append(path)

    write(base + "_selected.csv", t.header, [t.rows[r] for r in plan.selected_rows])
    missing = [r for r in plan.selected_rows if status_of_row.get(r) and status_of_row[r].status == "missing"]
    if missing:
        write(base + "_not_found.csv", t.header + ["Reason"], [t.rows[r] + [status_of_row[r].note] for r in missing])
    log_rows = [[it.season, it.station, it.file, it.root, it.rel, str(it.size) if it.size else "", it.status, it.note,
                 ",".join(str(r + 2) for r in it.rows)] for it in plan.items]
    write(base + "_log.csv", ["Season", "Station", "File", "Root", "RelPath", "Bytes", "Status", "Note", "TableLines"], log_rows)
    return out
