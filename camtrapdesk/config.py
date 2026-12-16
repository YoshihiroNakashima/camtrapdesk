"""設定の読み書き。OSごとの設定ディレクトリに JSON で保存する。"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any

from . import APP_NAME


PORTABLE_DIR_NAME = "camtrapdesk-data"   # アプリの隣にこの名前のフォルダがあれば、設定と台帳をそこに置く（SSD ごと持ち運べる）


def app_root() -> Path:
    """アプリのフォルダ。配布版は exe（Mac は .app）のあるフォルダ、ソースから動かしているときはリポジトリのルート。"""
    if getattr(sys, "frozen", False):
        exe = Path(sys.executable).resolve()
        if sys.platform == "darwin" and ".app/Contents/MacOS" in str(exe):
            return exe.parents[3]   # camtrapdesk.app の隣
        return exe.parent
    return Path(__file__).resolve().parents[1]


def portable_dir() -> Path:
    return app_root() / PORTABLE_DIR_NAME


def is_portable() -> bool:
    """設定と台帳をアプリの隣（camtrapdesk-data）に置く「持ち運び」モードか。"""
    return not os.environ.get("CAMTRAPDESK_HOME") and portable_dir().is_dir()


def default_config_dir() -> Path:
    """OS 標準の置き場所（持ち運びモードでないときの場所）。"""
    if sys.platform == "win32":
        return Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming")) / APP_NAME
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / APP_NAME
    return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / APP_NAME


def config_dir() -> Path:
    """設定・台帳の保存先。環境変数 CAMTRAPDESK_HOME > アプリの隣の camtrapdesk-data（持ち運び） > OS 標準の順。"""
    override = os.environ.get("CAMTRAPDESK_HOME")
    if override:
        p = Path(override)
    elif portable_dir().is_dir():
        p = portable_dir()
    elif sys.platform == "win32":
        p = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming")) / APP_NAME
    elif sys.platform == "darwin":
        p = Path.home() / "Library" / "Application Support" / APP_NAME
    else:
        p = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / APP_NAME
    p.mkdir(parents=True, exist_ok=True)
    return p


def _default_fieldnote_path() -> str:
    return ""   # 野帳の場所は「地点名に変更」画面で選ぶ


@dataclass
class Settings:
    # --- 取り込み先 ---
    dest_root: str = ""
    dest_root_id: str = ""         # dest_root の目印（.camtrapdesk-root.json）の ID。ドライブ文字が変わっても見つけ直すため            # 中継（または直接NAS）の保存先ルート
    nas_root: str = ""             # NASの最終保存先。空ならNAS転送は行わない
    season_folder: str = ""        # 現在の取り込み先フォルダ名（例: N260710）
    # --- SDカード内の対象 ---
    media_subdirs: list[str] = field(default_factory=lambda: ["DCIM/100_BTCF"])
    media_recursive: bool = False
    media_extensions: list[str] = field(default_factory=lambda: ["mp4", "mov", "avi", "jpg", "jpeg", "thm"])
    min_file_size_bytes: int = 1024          # これより小さいファイルは注意として表示する（コピーは行う）
    min_file_count: int = 2                  # 動画がこの枚数未満ならカメラ不調とみなしてエラー（コピーしない）
    id_file_name: str = "id.txt"
    # --- 取り込みの挙動 ---
    concurrency: int = 4
    verify_readback: bool = True
    nas_verify_readback: bool = True
    delete_requires_nas: bool = True     # 削除にNAS検証済みを要求する（nas_root が空なら無視）
    nas_wait_while_ingesting: bool = True  # カードの取り込み中はNAS転送を待たせる（中継HDDの取り合いを避ける）
    staging_cleanup_after_nas: bool = False  # NASで検証済みになったカードは中継のコピーを消す（中継の容量を小さくしたいとき）
    min_free_gb: float = 20.0              # 中継の空きがカード容量＋この余裕を下回るなら、空くまでコピーを待たせる
    poll_interval_sec: float = 3.0
    # --- 動画の変換（任意）: 中継先で AVI などを H.264 の mp4 にしてから NAS へ送る ---
    convert_enabled: bool = False
    convert_extensions: list[str] = field(default_factory=lambda: ["avi"])   # 変換する拡張子（mp4 は対象外）
    convert_crf: int = 23            # 画質（libx264 の CRF 相当。18 高画質〜28 小さい。23 が標準）
    convert_encoder: str = "auto"    # auto / libx264 / h264_nvenc / h264_qsv / h264_amf / h264_videotoolbox
    convert_parallel: int = 2        # 同時に変換する本数
    ffmpeg_path: str = ""            # 空なら自動（アプリ同梱 → imageio-ffmpeg → PATH）
    batch_convert_in_place: bool = True   # 「動画を mp4 に変換」: 同じ場所に置き換える（False なら別フォルダへ保存して元を残す）
    batch_convert_out_root: str = ""      # 別フォルダへ保存するときの保存先
    batch_convert_parallel: int = 4       # 一括変換（保存済みのデータ）で同時に変換する本数。取り込み時の変換とは別
    batch_convert_roots: list[str] = field(default_factory=list)   # 一括変換するフォルダの一覧（この順に）
    # --- 壊れたファイル（電圧低下などで途中までしか書けなかった動画。Windows の「スキャンして修復」が出るカード） ---
    broken_check: bool = True            # コピー後に中継の上で動画・画像が壊れていないか調べる
    broken_action: str = "delete"        # delete: 中継から消す / keep: カードフォルダ内の _破損 に移して残す（NAS には送らない）
    auto_dismiss_scan_dialog: bool = True   # Windows の「スキャンして修復しますか」を自動で「スキャンせずに続行」にする
    repair_after_ingest: bool = True        # 取り込みの一括が終わったとき、読めないファイルのあったカードの修復（chkdsk）を提案する
    suppress_toasts_while_ingesting: bool = True   # 「取り込みを開始」から止めるまで、Windows の通知ポップアップ（右下）を止める
    # --- 動画を選んでコピー（表の条件に合う動画を、階層を保って別の場所へコピー） ---
    select_copy_table: str = ""                   # 1 行 1 動画の表（csv / Excel）
    select_copy_roots: list[str] = field(default_factory=list)   # 動画の場所（この順に探す）
    select_copy_dest: str = ""                    # コピー先
    select_copy_parallel: int = 2                 # 同時にコピーする本数
    select_copy_verify: bool = False              # ハッシュで照合する（既定はサイズ照合）
    select_copy_fast: bool = True                 # Windows では Explorer と同じ経路（CopyFileEx）でコピーする
    select_copy_col_season: str = "Season"
    select_copy_col_station: str = "Station"
    select_copy_col_file: str = "File"
    select_copy_filters: list[list[str]] = field(default_factory=list)   # [[列, 条件の種類, 値], ...]
    # --- カードを消す ---
    clear_mode: str = "ledger"           # ledger: 台帳と照合 / folder: 指定したフォルダの中身と照合（過去のカードなど）
    clear_folder: str = ""               # folder のときの動画の場所
    clear_accept_converted: bool = False # manifest の無いフォルダで、同じ名前の mp4 があれば変換済みとみなす
    # --- 野帳 ---
    fieldnote_path: str = field(default_factory=_default_fieldnote_path)
    fieldnote_sheet: str = ""      # 空なら最初のシート
    col_station: str = "Station"           # 地点名の列
    col_retrieval_sd: str = "RetrievalSD"  # 回収したカードの ID の列
    col_installation_sd: str = "InstallationSD"   # 設置したカードの ID の列（設置記録との照合に使う。任意）
    card_id_match_tail_number: bool = True   # id.txt の "6_650" と野帳の 650 を同一視する
    # 地点名（フォルダ名）の付け方: 接頭辞＋番号をゼロ埋め。例: BSN + 4桁 → 482 → BSN0482。接頭辞が空なら数字だけ（0482）
    station_prefix: str = "BSN"
    station_digits: int = 4                  # 0 ならゼロ埋めしない
    rename_filters: list[list[str]] = field(default_factory=list)   # 「地点名に変更」で前回使った絞り込み [[列, 値], ...]
    # 設置記録との照合（任意）: 設置時の表（csv / Excel。野帳と同じファイルでもよい）の 地点名・設置SD と、回収SD が合うか確かめる
    install_check: bool = False
    install_path: str = ""                 # 空なら野帳と同じファイル
    install_sheet: str = ""
    install_filters: list[list[str]] = field(default_factory=list)   # 設置記録の行の絞り込み（例: [["Season", "260410"]]）
    # --- ボリューム検出 ---
    scan_roots: list[str] = field(default_factory=list)   # 追加の検索ルート（テスト・Linux用）
    exclude_volumes: list[str] = field(default_factory=list)
    volume_label_prefix: str = ""

    # ------------------------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Settings":
        s = cls()
        for k, v in d.items():
            if k == "type_rules" and isinstance(v, dict):
                # 旧形式（Type ごとの規則）からの移行: 最初の規則の接頭辞と桁数を引き継ぐ
                for rule in v.values():
                    if isinstance(rule, dict):
                        s.station_prefix = str(rule.get("station_prefix", s.station_prefix))
                        s.station_digits = int(rule.get("station_pad", s.station_digits) or 0)
                        break
            elif hasattr(s, k) and not k.startswith("_"):
                setattr(s, k, v)
        return s


def settings_path() -> Path:
    return config_dir() / "settings.json"


def load_settings() -> Settings:
    p = settings_path()
    if p.exists():
        try:
            return Settings.from_dict(json.loads(p.read_text(encoding="utf-8")))
        except Exception:
            # 壊れた設定ファイルは退避して既定値で起動する
            p.rename(p.with_suffix(".json.broken"))
    return Settings()


def save_settings(s: Settings) -> None:
    p = settings_path()
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(s.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)
