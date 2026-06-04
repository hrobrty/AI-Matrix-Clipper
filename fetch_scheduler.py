#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
OmniMatrix 三平台数据拉取统一调度器
操作手册见: docs/OmniMatrix云端与Gitee联合部署手册.md → 附录
"""

import os
import sys
import json
import time
import datetime
import subprocess
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
STATE_FILE = BASE_DIR / "data" / "fetch_scheduler_state.json"
CONFIG_FILE = BASE_DIR / "config.json"

# ── 平台脚本映射 ──
PLATFORM_SCRIPTS = {
    "bilibili": BASE_DIR / "bili_fetch_analytics.py",
    "douyin": BASE_DIR / "douyin_fetch_analytics.py",
    "sph": BASE_DIR / "sph_fetch_analytics.py",
}

ROTATION_ORDER = ["bilibili", "douyin", "sph"]


def load_scheduler_config() -> dict:
    """从 config.json 读取调度配置，不存在则返回默认值"""
    defaults = {
        "mode": "rotate",        # "all" | "rotate"
        "interval_days": 1,      # 轮转模式下的间隔（1=每天一个平台，3=每3天一个平台）
        "enabled": True,         # 总开关
    }
    try:
        if CONFIG_FILE.exists():
            with open(CONFIG_FILE) as f:
                cfg = json.load(f)
            return cfg.get("fetch_scheduler", defaults)
    except Exception:
        pass
    return defaults


def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text())
        except Exception:
            pass
    return {"last_runs": {}, "current_index": 0}


def save_state(state: dict):
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2))


def run_platform(platform: str) -> bool:
    """调用子进程执行单个平台的数据拉取，返回是否成功"""
    script = PLATFORM_SCRIPTS.get(platform)
    if not script or not script.exists():
        print(f"[调度器] 脚本不存在: {script}")
        return False

    print(f"\n{'='*60}")
    print(f"  [调度器] 启动 {platform.upper()} 数据拉取 — {datetime.datetime.now().strftime('%H:%M:%S')}")
    print(f"{'='*60}")

    try:
        result = subprocess.run(
            [sys.executable, str(script), "--force"],
            cwd=str(BASE_DIR),
            timeout=900,  # 15 分钟超时（SPH/Douyin 需要浏览器交互）
        )
        ok = result.returncode == 0
        print(f"[调度器] {platform} {'✓ 成功' if ok else f'✗ 失败 (exit={result.returncode})'}")
        return ok
    except subprocess.TimeoutExpired:
        print(f"[调度器] {platform} ✗ 超时 (15min)")
        return False
    except Exception as e:
        print(f"[调度器] {platform} ✗ 异常: {e}")
        return False


def run_all_platforms() -> dict:
    """全量模式：同时拉取三个平台"""
    results = {}
    for platform in ROTATION_ORDER:
        results[platform] = run_platform(platform)
        if platform != ROTATION_ORDER[-1]:
            time.sleep(5)  # 平台间隔冷却
    return results


def run_rotate() -> dict:
    """轮转模式：根据日期和配置选择今天拉取哪个平台"""
    config = load_scheduler_config()
    interval = max(1, config.get("interval_days", 1))
    state = load_state()

    # 按日期轮转：day_of_epoch // interval % 3
    today = datetime.date.today()
    day_index = (today.toordinal() // interval) % len(ROTATION_ORDER)
    platform = ROTATION_ORDER[day_index]

    print(f"[调度器] 轮转模式 (间隔={interval}天) → 今日平台: {platform.upper()} "
          f"(day_index={day_index}, date={today.isoformat()})")

    ok = run_platform(platform)
    state["last_runs"][platform] = {
        "date": today.isoformat(),
        "success": ok,
        "time": datetime.datetime.now().strftime("%H:%M:%S"),
    }
    state["current_index"] = day_index
    save_state(state)
    return {platform: ok}


def print_status():
    """打印调度器状态"""
    state = load_state()
    config = load_scheduler_config()

    print(f"\n{'='*50}")
    print(f"  OmniMatrix 数据拉取调度器状态")
    print(f"{'='*50}")
    print(f"  模式: {config.get('mode', 'rotate')}")
    print(f"  轮转间隔: {config.get('interval_days', 1)} 天")
    print(f"  总开关: {'✓ 启用' if config.get('enabled', True) else '✗ 停用'}")
    print(f"\n  上次拉取:")
    for p in ROTATION_ORDER:
        r = state.get("last_runs", {}).get(p, {})
        if r:
            status = "✓" if r.get("success") else "✗"
            print(f"    {p:10s}  {r.get('date', '?')} {r.get('time', '')}  {status}")
        else:
            print(f"    {p:10s}  (从未)")
    print(f"{'='*50}\n")


def main():
    import argparse
    parser = argparse.ArgumentParser(description="OmniMatrix 三平台数据拉取调度器")
    parser.add_argument("--once", action="store_true", help="全量拉取三个平台后退出")
    parser.add_argument("--rotate", action="store_true", help="轮转拉取今日平台后退出 (默认)")
    parser.add_argument("--platform", choices=["bilibili", "douyin", "sph"], help="指定单个平台")
    parser.add_argument("--status", action="store_true", help="仅显示调度器状态")
    parser.add_argument("--daemon", action="store_true", help="守护进程模式 (每 24h 自动执行)")
    args = parser.parse_args()

    config = load_scheduler_config()

    if not config.get("enabled", True):
        print("[调度器] 已在 config.json 中停用 (fetch_scheduler.enabled=false)")
        return

    if args.status:
        print_status()
        return

    if args.platform:
        run_platform(args.platform)
        return

    if args.once:
        results = run_all_platforms()
        ok = sum(results.values())
        print(f"\n[调度器] 全量完成: {ok}/{len(results)} 个平台成功")
        return

    if args.daemon:
        print("[调度器] 守护进程模式启动 (每 24h 执行一次，Ctrl+C 退出)")
        interval_seconds = 86400  # 24h
        try:
            while True:
                if config.get("mode") == "all":
                    run_all_platforms()
                else:
                    run_rotate()
                print(f"[调度器] 下次执行: {(datetime.datetime.now() + datetime.timedelta(seconds=interval_seconds)).strftime('%Y-%m-%d %H:%M:%S')}")
                time.sleep(interval_seconds)
        except KeyboardInterrupt:
            print("\n[调度器] 守护进程已退出")
        return

    # 默认：轮转模式
    run_rotate()


if __name__ == "__main__":
    main()
