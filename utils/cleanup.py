# -*- coding: utf-8 -*-
"""
cleanup.py — 启动时自动清理过期诊断文件、日志与缓存

只匹配明确 pattern，绝不触碰 .json / .db / .mp4 / 凭证文件。
"""

import json
import logging
import os
import shutil
import time
from pathlib import Path
from typing import Callable, Optional

DIAG_MAX_AGE_DAYS = 7
LOG_MAX_AGE_DAYS = 30


def run_cleanup(
    project_root: Path,
    log_fn: Optional[Callable[[str], None]] = None,
) -> dict:
    """
    启动时清理所有过期/缓存文件。

    Args:
        project_root: 项目根目录绝对路径
        log_fn: 日志回调，默认 logging.info

    Returns:
        {"files_removed": int, "dirs_removed": int, "bytes_freed": int, "errors": int}
    """
    _log = log_fn or logging.info
    stats = {"files_removed": 0, "dirs_removed": 0, "bytes_freed": 0, "errors": 0}
    now = time.time()

    # 1. 诊断目录 — 7 天过期
    diag_dirs = [
        ("videos/sph_diagnostics", ["*.png"]),
        ("videos/publish_diagnostics", ["*.png", "*.html"]),
        ("videos/dy_diagnostics", ["*.png"]),
    ]
    for rel_dir, patterns in diag_dirs:
        _clean_directory(project_root / rel_dir, patterns, DIAG_MAX_AGE_DAYS, now, _log, stats)

    # 2. 日志目录 — 30 天过期
    log_patterns = [
        "*.log",
        "wujie_shadow*.html",
        "sph_failed_dom.html",
        "sph_popover.html",
        "sph_wujie_frame.html",
    ]
    _clean_directory(project_root / "logs", log_patterns, LOG_MAX_AGE_DAYS, now, _log, stats)

    # 3. 单文件错误截图 — 7 天过期
    _clean_single_file(
        project_root / "data" / "sph_error_screenshot.png",
        DIAG_MAX_AGE_DAYS, now, _log, stats,
    )

    # 4. 审核日志 JSONL 截断 — 保留最近 500 行
    _truncate_jsonl(project_root / "data" / "douyin_audit_log.jsonl", 500, _log, stats)

    # 5. analytics_feedback 修剪 — 保留最近 90 天
    _prune_feedback(project_root / "data" / "analytics_feedback.json", 90, _log, stats)

    # 6. Python 缓存 — 始终清理
    _remove_pycache(project_root, _log, stats)

    # 7. macOS .DS_Store — 始终清理
    _remove_ds_store(project_root, _log, stats)

    # 汇总
    if stats["files_removed"] or stats["dirs_removed"]:
        kb = stats["bytes_freed"] / 1024
        _log(f"🧹 Cleanup complete: removed {stats['files_removed']} files, "
             f"{stats['dirs_removed']} dirs, freed ~{kb:.1f} KB")
        if stats["errors"]:
            _log(f"   ⚠️ {stats['errors']} errors during cleanup")

    return stats


# ── helpers ──

def _truncate_jsonl(
    filepath: Path,
    keep_lines: int,
    log_fn: Callable[[str], None],
    stats: dict,
) -> None:
    if not filepath.exists():
        return
    try:
        lines = filepath.read_text(encoding="utf-8").splitlines()
        if len(lines) <= keep_lines:
            return
        trimmed = lines[-keep_lines:]
        filepath.write_text("\n".join(trimmed) + "\n", encoding="utf-8")
        removed = len(lines) - keep_lines
        stats["files_removed"] += 1  # count as one file touched
        log_fn(f"   ✂️ Truncated {filepath.name}: {removed} old lines removed, {keep_lines} kept")
    except OSError:
        stats["errors"] += 1


def _prune_feedback(
    filepath: Path,
    keep_days: int,
    log_fn: Callable[[str], None],
    stats: dict,
) -> None:
    if not filepath.exists():
        return
    try:
        data = json.loads(filepath.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            return
        cutoff = int(time.time()) - (keep_days * 86400)
        # record_date is a string like "2026-05-15"
        filtered = []
        pruned = 0
        for rec in data:
            if not isinstance(rec, dict):
                filtered.append(rec)
                continue
            rd = rec.get("record_date", "")
            if not rd:
                filtered.append(rec)
                continue
            try:
                rt = time.mktime(time.strptime(rd, "%Y-%m-%d"))
                if rt >= cutoff:
                    filtered.append(rec)
                else:
                    pruned += 1
            except ValueError:
                filtered.append(rec)
        if pruned > 0:
            filepath.write_text(json.dumps(filtered, ensure_ascii=False, indent=2), encoding="utf-8")
            stats["files_removed"] += 1
            log_fn(f"   ✂️ Pruned {filepath.name}: {pruned} old records removed, {len(filtered)} kept")
    except (OSError, json.JSONDecodeError):
        stats["errors"] += 1


def _clean_directory(
    directory: Path,
    patterns: list[str],
    max_age_days: int,
    now: float,
    log_fn: Callable[[str], None],
    stats: dict,
) -> None:
    if not directory.exists():
        return
    cutoff = now - (max_age_days * 86400)
    for pat in patterns:
        for fpath in directory.glob(pat):
            _try_remove_file(fpath, cutoff, log_fn, stats)


def _clean_single_file(
    fpath: Path,
    max_age_days: int,
    now: float,
    log_fn: Callable[[str], None],
    stats: dict,
) -> None:
    if not fpath.exists():
        return
    cutoff = now - (max_age_days * 86400)
    _try_remove_file(fpath, cutoff, log_fn, stats)


def _try_remove_file(
    fpath: Path,
    cutoff: float,
    log_fn: Callable[[str], None],
    stats: dict,
) -> None:
    try:
        st = fpath.stat()
        if st.st_mtime >= cutoff:
            return
        size = st.st_size
        fpath.unlink()
        stats["files_removed"] += 1
        stats["bytes_freed"] += size
        log_fn(f"   🗑️ Removed old file: {fpath.relative_to(fpath.parents[2])}")
    except OSError:
        stats["errors"] += 1


def _remove_pycache(
    project_root: Path,
    log_fn: Callable[[str], None],
    stats: dict,
) -> None:
    for cache_dir in project_root.rglob("__pycache__"):
        if not cache_dir.is_dir():
            continue
        try:
            size = sum(
                f.stat().st_size for f in cache_dir.rglob("*") if f.is_file()
            )
            shutil.rmtree(cache_dir)
            stats["dirs_removed"] += 1
            stats["bytes_freed"] += size
        except OSError:
            stats["errors"] += 1


def _remove_ds_store(
    project_root: Path,
    log_fn: Callable[[str], None],
    stats: dict,
) -> None:
    for fpath in project_root.rglob(".DS_Store"):
        if not fpath.is_file():
            continue
        try:
            size = fpath.stat().st_size
            fpath.unlink()
            stats["files_removed"] += 1
            stats["bytes_freed"] += size
        except OSError:
            stats["errors"] += 1
