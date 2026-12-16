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
import sys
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
        self._stations: dict[str, dict[str, str]] = {}          # Season フォルダのパス → 小文字の名前 → 実際の Station フォルダ名
        self._files: dict[str, dict[str, tuple[str, int]]] = {} # Station フォルダのパス → stem_key → (実際のファイル名, サイズ)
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

    def stations_in(self, season_dir: str) -> dict[str, str]:
        """Season フォルダの中のフォルダ（小文字の名前 → 実際の名前）。一度読んだら覚える（NAS では一覧が遅いため）。"""
        if season_dir not in self._stations:
            d: dict[str, str] = {}
            try:
                with os.scandir(season_dir) as it:
                    for e in it:
                        if e.is_dir(follow_symlinks=False):
                            d.setdefault(e.name.lower(), e.name)
            except OSError:
                pass
            self._stations[season_dir] = d
        return self._stations[season_dir]

    def files_in(self, station_dir: str) -> dict[str, tuple[str, int]]:
        """Station フォルダの中のファイル（stem_key → (実際の名前, サイズ)）。一度読んだら覚える。"""
        if station_dir not in self._files:
            d: dict[str, tuple[str, int]] = {}
            try:
                with os.scandir(station_dir) as it:
                    for e in it:
                        if e.is_file(follow_symlinks=False) and not e.name.endswith(".part"):
                            try:
                                size = e.stat(follow_symlinks=False).st_size   # Windows では一覧に含まれていて追加の問い合わせは無い
                            except OSError:
                                size = 0
                            d.setdefault(stem_key(e.name), (e.name, size))
            except OSError:
                pass
            self._files[station_dir] = d
        return self._files[station_dir]

    def find(self, season: str, station: str, file: str) -> tuple[str, str, str, int] | None:
        """(保存場所の root, root からの相対パス, フルパス, サイズ) を返す。無ければ None。root の順に探し、最初に見つかったもの。"""
        skey, fkey = season_key(season), stem_key(file)
        st = (station or "").strip()
        if not st or not fkey:
            return None
        for root in self.roots:
            for sdir in self.season_dirs(root).get(skey, []):
                actual = self.stations_in(sdir).get(st.lower())   # Station フォルダ名の大文字小文字の違いを許す
                if not actual:
                    continue
                cand = os.path.join(sdir, actual)
                hit = self.files_in(cand).get(fkey)
                if hit:
                    full = os.path.join(cand, hit[0])
                    return root, os.path.relpath(full, root), full, hit[1]
        return None


class DestIndex:
    """コピー先のフォルダごとに、ある名前（拡張子を除く）の集合を覚える。フォルダの一覧を毎回取り直さないため。"""

    def __init__(self) -> None:
        self._dirs: dict[str, set[str]] = {}
        self._lock = threading.Lock()

    def has(self, dst: str) -> bool:
        d = os.path.dirname(dst)
        key = stem_key(os.path.basename(dst))
        with self._lock:
            s = self._dirs.get(d)
            if s is None:
                s = set()
                try:
                    with os.scandir(d) as it:
                        for e in it:
                            if e.is_file() and not e.name.endswith(".part"):
                                s.add(stem_key(e.name))
                except OSError:
                    pass
                self._dirs[d] = s
            return key in s

    def add(self, dst: str) -> None:
        with self._lock:
            self._dirs.setdefault(os.path.dirname(dst), set()).add(stem_key(os.path.basename(dst)))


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
    seconds: float = 0.0          # コピーにかかった時間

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
    dest_index: DestIndex = field(default_factory=DestIndex, repr=False)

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
        it.root, it.rel, it.src, it.size = found
        if plan.dest_index.has(os.path.join(dest, it.rel)):
            it.status, it.note = "exists", "コピー先に同じ名前のファイルがあります"
    plan.issues.extend(loc.errors)
    return plan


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
        rate = self.bytes_done / 1e6 / self.seconds if self.seconds > 0 else 0.0
        m = f"{head}: {self.n_done} 本コピー（{self.bytes_done / 1e9:.2f} GB、{self.seconds:.0f} 秒、{rate:.0f} MB/s）"
        if self.n_failed:
            m += f"、失敗 {self.n_failed}"
        if self.n_skipped:
            m += f"、飛ばした {self.n_skipped}"
        return m


def _winpath(p: str) -> str:
    """長いパスも通るように \\\\?\\ を付ける（UNC は \\\\?\\UNC\\）。"""
    a = os.path.abspath(p)
    if a.startswith("\\\\?\\"):
        return a
    if a.startswith("\\\\"):
        return "\\\\?\\UNC\\" + a[2:]
    return "\\\\?\\" + a


_fast_copy_ok = True   # Windows の CopyFileExW が（ctypes の問題などで）使えなかったら、以後は Python のコピーにする


def copy_file_fast(src: str, dst: str, stop: threading.Event | None = None,
                   progress: Callable[[int], None] | None = None, fast: bool = True) -> None:
    """src を dst にコピーする。Windows では CopyFileExW（Explorer と同じ経路。大きなファイル向けの読み書きで、
    NAS の中同士なら NAS が直接コピーする。コピー中は Python に戻ってこないので進み具合は 1 本ごと）。
    他の OS と fast=False のときは Python の読み書き（4 MB ごとに progress(転送済みバイト)）。
    stop が立てば途中でやめて書きかけを消し CopyCancelled を投げる。"""
    global _fast_copy_ok
    if fast and sys.platform == "win32" and _fast_copy_ok:
        try:
            _copy_file_winapi(src, dst, stop, progress)
            return
        except (CopyCancelled, OSError):
            raise
        except Exception:
            _fast_copy_ok = False
    done = 0
    with open(src, "rb", buffering=0) as fi, open(dst, "wb", buffering=0) as fo:
        while True:
            if stop is not None and stop.is_set():
                fo.close()
                try:
                    os.remove(dst)
                except OSError:
                    pass
                raise CopyCancelled("停止されました")
            chunk = fi.read(4 << 20)
            if not chunk:
                break
            fo.write(chunk)
            done += len(chunk)
            if progress:
                progress(done)


_cancel_flags: set = set()          # 進行中の CopyFileExW の pbCancel。stop が立ったら run_copy の見張りが True にする
_cancel_lock = threading.Lock()
_k32 = None


def _kernel32():
    """kernel32 の CopyFileExW を一度だけ用意する。"""
    global _k32
    if _k32 is None:
        import ctypes
        from ctypes import wintypes as wt
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CopyFileExW.argtypes = [wt.LPCWSTR, wt.LPCWSTR, ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(wt.BOOL), wt.DWORD]
        k.CopyFileExW.restype = wt.BOOL
        _k32 = k
    return _k32


def cancel_fast_copies() -> None:
    """進行中の CopyFileExW をすべて中止する（次の区切りで止まり、書きかけは Windows が消す）。"""
    with _cancel_lock:
        for flag in _cancel_flags:
            flag.value = True


def _copy_file_winapi(src: str, dst: str, stop: threading.Event | None, progress: Callable[[int], None] | None) -> None:
    """CopyFileExW を、進み具合の callback 無しで呼ぶ。callback があると 64 KB ごとに Python に戻ってきて GIL を取り合い、
    画面のスレッドが止まる（「応答なし」）ことがあるため、コピー中は Python を一切動かさない。中止は pbCancel で伝える。"""
    import ctypes
    from ctypes import wintypes as wt
    ERROR_REQUEST_ABORTED = 1235
    k32 = _kernel32()
    cancel = wt.BOOL(bool(stop is not None and stop.is_set()))
    with _cancel_lock:
        _cancel_flags.add(cancel)
    try:
        ok = k32.CopyFileExW(_winpath(src), _winpath(dst), None, None, ctypes.byref(cancel), 0)
        err = ctypes.get_last_error()
    finally:
        with _cancel_lock:
            _cancel_flags.discard(cancel)
    if not ok:
        try:
            os.remove(dst)
        except OSError:
            pass
        if err == ERROR_REQUEST_ABORTED or (stop is not None and stop.is_set()):
            raise CopyCancelled("停止されました")
        raise ctypes.WinError(err)
    if progress:
        try:
            progress(os.path.getsize(dst))
        except OSError:
            pass


def _copy_one(it: CopyItem, dest: str, verify_hash: bool, stop: threading.Event, index: DestIndex,
              progress: Callable[[int], None] | None = None, fast: bool = True) -> None:
    dst = os.path.join(dest, it.rel)
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    if index.has(dst):
        it.status, it.note = "exists", "コピー先に同じ名前のファイルがあります"
        return
    tmp = dst + ".part"
    t0 = time.time()
    try:
        if verify_hash:
            _n, h_src = copy_with_hash(it.src, dst, progress=progress, should_stop=stop.is_set)
            h_dst = hash_file(dst)
            if h_src != h_dst:
                os.remove(dst)
                raise OSError("ハッシュが一致しません（コピー先を消しました）")
        else:
            copy_file_fast(it.src, tmp, stop=stop, progress=progress, fast=fast)
            st = os.stat(it.src)
            got = os.path.getsize(tmp)
            if got != st.st_size:
                os.remove(tmp)
                raise OSError(f"サイズが合いません（元 {st.st_size} / コピー {got}）")
            os.replace(tmp, dst)
            try:
                os.utime(dst, (st.st_atime, st.st_mtime))
            except OSError:
                pass
        it.status = "done"
        index.add(dst)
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
    finally:
        it.seconds = time.time() - t0


STALL_WARN_SEC = 60.0   # 1 本のファイルがこの秒数まったく進まなければログに出す（NAS の応答待ちなど）


def run_copy(plan: CopyPlan, parallel: int = 2, verify_hash: bool = False,
             stop: threading.Event | None = None,
             on_progress: Callable[[int, int, int], None] | None = None,
             on_log: Callable[[str], None] | None = None,
             write_reports: bool = True, fast: bool = True) -> CopyStats:
    """計画のうち pending のものをコピーする。on_progress(終わった本数, 全体の本数, 転送済みバイト数（途中の分も含む）)。
    fast=False なら Windows でも Python の読み書きでコピーする（切り分け用）。"""
    stop = stop or threading.Event()
    items = plan.to_copy
    stats = CopyStats()
    t0 = time.time()
    total = len(items)
    done_n = 0
    inflight: dict[int, int] = {}
    last_prog: dict[int, tuple[float, int, str, int]] = {}   # key → (最後に進んだ時刻, そのときのバイト数, 相対パス, サイズ)
    warned: set[int] = set()
    lock = threading.Lock()
    last_emit = [0.0]
    finished = threading.Event()

    def watch() -> None:
        while not finished.wait(0.5):
            if stop.is_set():
                cancel_fast_copies()
            now = time.time()
            with lock:
                # 猶予はファイルの大きさに応じて（20 MB/s でかかる時間＋60 秒）
                stuck = [(k, v) for k, v in last_prog.items() if now - v[0] > STALL_WARN_SEC + v[3] / 20e6 and k not in warned]
                for k, _v in stuck:
                    warned.add(k)
            for k, v in stuck:
                if on_log:
                    on_log(f"{v[2]}: {int(now - v[0])} 秒進んでいません（{v[1] / 1e6:.0f} MB まで）。NAS の応答待ちかもしれません")

    def emit(force: bool = False) -> None:
        if on_progress and (force or time.time() - last_emit[0] > 0.5):
            last_emit[0] = time.time()
            on_progress(done_n, total, stats.bytes_done + sum(inflight.values()))

    def work(it: CopyItem) -> CopyItem:
        if stop.is_set():
            it.status, it.note = "skipped", "中止"
            return it
        key = id(it)
        with lock:
            last_prog[key] = (time.time(), 0, it.rel, it.size)

        def prog(n: int) -> None:
            with lock:
                if inflight.get(key) != n:
                    last_prog[key] = (time.time(), n, it.rel, it.size)
                inflight[key] = n
                emit()

        try:
            _copy_one(it, plan.dest, verify_hash, stop, plan.dest_index, progress=prog, fast=fast)
        except CopyCancelled:
            pass
        finally:
            with lock:
                inflight.pop(key, None)
                last_prog.pop(key, None)
        return it

    watcher = threading.Thread(target=watch, name="select-copy-watch", daemon=True)
    watcher.start()
    try:
        with ThreadPoolExecutor(max_workers=max(1, int(parallel)), thread_name_prefix="select-copy") as ex:
            futs = [ex.submit(work, it) for it in items]
            for f in as_completed(futs):
                it = f.result()
                _account(it, stats, on_log, lock)
                with lock:
                    done_n += 1
                    emit(force=True)
    finally:
        finished.set()
    stats.stopped = stop.is_set()
    stats.seconds = time.time() - t0
    if write_reports:
        try:
            stats.reports = write_reports_to(plan, stats)
        except OSError as e:
            if on_log:
                on_log(f"報告ファイルを書けません: {e}")
    return stats


def _account(it: CopyItem, stats: CopyStats, on_log: Callable[[str], None] | None, lock: threading.Lock) -> None:
    with lock:
        if it.status == "done":
            stats.n_done += 1
            stats.bytes_done += it.size
            if on_log:
                rate = it.size / 1e6 / it.seconds if it.seconds > 0 else 0.0
                on_log(f"{it.rel}（{it.size / 1e6:.0f} MB、{it.seconds:.1f} 秒、{rate:.0f} MB/s）")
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
