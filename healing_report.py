#!/usr/bin/env python3
"""
API 自愈分析引擎 — 诊断脚本跑完后自动调用。
对比期望的 API 模式 vs 实际捕获结果，输出精准修复方案。
"""
import json
import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple


# 各平台期望的 API 模式：{逻辑名称: (URL关键词, 期望状态码, 关键响应字段)}
EXPECTED_APIS = {
    "sph": {
        "post_list": {
            "url_kw": "post_list",
            "expected_status": {200, 201},
            "key_fields": ["list", "objectId", "status"],
            "used_in": ["sph_silent_publisher.py", "sph_uploader.py"],
            "code_pattern": 'if "post_list" in url',
        },
        "auth_data": {
            "url_kw": "auth_data",
            "expected_status": {200, 201},
            "key_fields": ["finderUser", "userAttr", "signature"],
            "used_in": ["sph_silent_publisher.py", "sph_uploader.py"],
            "code_pattern": 'if "auth_data" in url',
        },
        "new_post_total_data": {
            "url_kw": "new_post_total_data",
            "expected_status": {200, 201},
            "key_fields": ["dataByTabtype", "totalData"],
            "used_in": ["sph_silent_publisher.py"],
            "code_pattern": 'if "new_post_total_data" in url',
        },
        "fans_trend": {
            "url_kw": "fans_trend",
            "expected_status": {200, 201},
            "key_fields": ["netAdd", "total", "fansDataByTabtype"],
            "used_in": ["sph_silent_publisher.py"],
            "code_pattern": 'if "fans_trend" in url',
        },
        "notification_list": {
            "url_kw": "notification_list",
            "expected_status": {200, 201},
            "key_fields": ["list", "title", "content"],
            "used_in": ["sph_silent_publisher.py", "sph_uploader.py"],
            "code_pattern": 'if "notification_list" in url',
        },
    },
    "douyin": {
        "work_list": {
            "url_kw": "work_list",
            "expected_status": {200},
            "key_fields": ["aweme_list", "items"],
            "used_in": ["douyin_uploader.py"],
            "code_pattern": 'if "work_list" in url',
        },
        "media_user_info": {
            "url_kw": "media/user/info",
            "expected_status": {200},
            "key_fields": ["user", "aweme_count", "follower_count"],
            "used_in": ["douyin_uploader.py"],
            "code_pattern": 'if "media/user/info" in url',
        },
        "creator_user_info": {
            "url_kw": "creator/user/info",
            "expected_status": {200},
            "key_fields": ["douyin_user_verify_info", "uid"],
            "used_in": ["douyin_uploader.py"],
            "code_pattern": 'if "user/info" in url',
        },
    },
}


def _find_best_match(missing_api: dict, captured_endpoints: dict, captured_bodies: dict) -> Optional[str]:
    """在捕获的端点中寻找结构最匹配的替代 API"""
    expected_fields = set(missing_api.get("key_fields", []))
    best_url, best_score = None, 0

    for url, body in captured_bodies.items():
        if not isinstance(body, dict):
            continue
        # 展平 body 的所有 key
        all_keys = set()
        def collect_keys(obj, prefix=""):
            if isinstance(obj, dict):
                for k, v in obj.items():
                    all_keys.add(k)
                    if isinstance(v, (dict, list)):
                        collect_keys(v, k)
            elif isinstance(obj, list) and len(obj) > 0 and isinstance(obj[0], dict):
                for k in obj[0].keys():
                    all_keys.add(k)
        collect_keys(body)

        score = len(expected_fields & all_keys)
        if score > best_score:
            best_score = score
            best_url = url

    if best_score >= len(expected_fields) * 0.5:  # 至少匹配 50% 字段
        return best_url
    return None


def analyze(platform: str, diag_file: Path) -> dict:
    """
    分析诊断结果，输出修复方案。
    返回: {"healthy": bool, "fixes": [...], "report": str}
    """
    if not diag_file.exists():
        return {"healthy": True, "fixes": [], "report": "诊断文件不存在，跳过分析"}

    with open(diag_file, "r", encoding="utf-8") as f:
        diag = json.load(f)

    expected = EXPECTED_APIS.get(platform, {})
    captured_urls = set(diag.get("endpoints", {}).keys())
    captured_bodies = diag.get("full_bodies", {})
    fixes = []
    lines = []

    for api_name, spec in expected.items():
        kw = spec["url_kw"]
        statuses = spec.get("expected_status", {200})
        used_in = spec.get("used_in", [])

        # 1. 找匹配的端点
        matched_urls = [u for u in captured_urls if kw in u]
        matched_statuses = set()
        for u in matched_urls:
            ep = diag["endpoints"].get(u, {})
            matched_statuses |= set(ep.get("statuses", []))

        if not matched_urls:
            # 端点消失 — 寻找替代
            alt = _find_best_match(spec, diag["endpoints"], captured_bodies)
            if alt:
                fix = {
                    "api": api_name,
                    "type": "url_changed",
                    "severity": "high",
                    "old_pattern": kw,
                    "new_url": alt,
                    "files": used_in,
                    "action": f"将 '{kw}' 替换为 '{alt.rsplit('/', 1)[-1][:40]}'",
                }
                fixes.append(fix)
                lines.append(f"  🔴 [{api_name}] 端点消失 → 疑似迁移到: {alt}")
            else:
                fixes.append({
                    "api": api_name,
                    "type": "endpoint_missing",
                    "severity": "critical",
                    "old_pattern": kw,
                    "files": used_in,
                    "action": f"API '{kw}' 完全消失，需手动排查",
                })
                lines.append(f"  💀 [{api_name}] 端点完全消失，无替代匹配")
        else:
            # 端点存在，检查状态码
            if matched_statuses and not (matched_statuses & statuses):
                new_statuses = matched_statuses - statuses
                fix = {
                    "api": api_name,
                    "type": "status_code_changed",
                    "severity": "medium",
                    "old_status": list(statuses),
                    "new_status": list(matched_statuses),
                    "files": used_in,
                    "action": f"状态码从 {statuses} 变为 {matched_statuses}，需更新 response.status 检查",
                }
                fixes.append(fix)
                lines.append(f"  🟡 [{api_name}] 状态码变更: {statuses} → {matched_statuses}")
            else:
                lines.append(f"  🟢 [{api_name}] 正常 ({len(matched_urls)} 端点, 状态码 {matched_statuses})")

    report = "\n".join(lines) if lines else "所有 API 端点正常"
    return {
        "healthy": len([f for f in fixes if f["severity"] in ("high", "critical")]) == 0,
        "fixes": fixes,
        "report": report,
    }


def print_healing_report(platform: str, diag_file: Path):
    """打印自愈分析报告（供诊断脚本调用）"""
    print("\n" + "=" * 70)
    print("🩺 API 自愈分析报告")
    print("=" * 70)

    result = analyze(platform, diag_file)
    print(f"\n{result['report']}")

    if result["fixes"]:
        print(f"\n  📋 修复方案 ({len(result['fixes'])} 项):")
        for i, fix in enumerate(result["fixes"], 1):
            sev_icon = {"critical": "💀", "high": "🔴", "medium": "🟡", "low": "🔵"}.get(fix["severity"], "⚪")
            print(f"\n  {i}. {sev_icon} [{fix['type']}] {fix['api']}")
            print(f"     影响文件: {', '.join(fix['files'])}")
            print(f"     修复动作: {fix['action']}")
            if "old_pattern" in fix:
                print(f"     搜索替换: '{fix['old_pattern']}' → 新 URL 关键词")

        # 保存修复方案
        heal_file = diag_file.parent / f"{platform}_healing_plan.json"
        with open(heal_file, "w", encoding="utf-8") as f:
            json.dump(result["fixes"], f, ensure_ascii=False, indent=2)
        print(f"\n  💾 修复方案已保存: {heal_file}")

    if result["healthy"]:
        print(f"\n  ✅ 系统健康，无需修复")
    else:
        print(f"\n  ⚠️ 存在需关注的问题，请查看上方详情")

    return result


# ═══════════════════════════════════════════════════════════════
# 自动修复执行引擎
# ═══════════════════════════════════════════════════════════════

def apply_fixes(platform: str, dry_run: bool = False) -> dict:
    """
    读取 healing_plan.json，自动分析并执行修复。
    安全策略：
      status_code_changed → 自动修（只改数字集合，零风险）
      url_changed (相似度≥50%) → 自动修（替换 URL 关键词）
      url_changed (相似度<50%) → 只输出 diff，不自动修
      endpoint_missing → 输出排查指南，不自动修
    """
    import shutil

    plan_file = Path(__file__).resolve().parent / "data" / f"{platform}_healing_plan.json"
    if not plan_file.exists():
        return {"applied": 0, "skipped": 0, "manual": 0, "message": "无修复方案"}

    with open(plan_file, "r", encoding="utf-8") as f:
        fixes = json.load(f)

    results = {"applied": 0, "skipped": 0, "manual": 0, "details": []}
    project_root = Path(__file__).resolve().parent

    for fix in fixes:
        ftype = fix["type"]
        detail = {"api": fix["api"], "type": ftype, "action": "skipped"}

        if ftype == "status_code_changed":
            detail.update(_apply_status_fix(fix, project_root, dry_run))
        elif ftype == "url_changed":
            detail.update(_apply_url_fix(fix, project_root, dry_run))
        elif ftype == "endpoint_missing":
            detail["action"] = "manual"
            detail["reason"] = "端点完全消失，需人工排查新 API"

        results["details"].append(detail)
        if detail["action"] == "applied":
            results["applied"] += 1
        elif detail["action"] == "manual":
            results["manual"] += 1
        else:
            results["skipped"] += 1

    # 输出摘要
    mode = "[预览模式]" if dry_run else "[已执行]"
    print(f"\n🩺 自动修复 {mode}: {results['applied']} 已修 | {results['manual']} 需人工 | {results['skipped']} 跳过")
    for d in results["details"]:
        icon = {"applied": "✅", "manual": "🔍", "skipped": "⚪"}.get(d["action"], "⚪")
        extra = d.get("extra", "")
        print(f"  {icon} [{d['type']}] {d['api']} → {d['action']} {extra}")

    return results


def _apply_status_fix(fix: dict, root: Path, dry_run: bool) -> dict:
    """自动修复状态码变更"""
    old_set = set(fix["old_status"])
    new_set = set(fix["new_status"])

    changes = []
    for fname in fix["files"]:
        fpath = root / fname
        if not fpath.exists():
            continue
        content = fpath.read_text(encoding="utf-8")

        # 匹配 response.status in (200, 201) 或 response.status == 200
        old_sorted = sorted(old_set)
        new_sorted = sorted(new_set)
        old_in = f'response.status in ({", ".join(str(s) for s in old_sorted)})'
        new_in = f'response.status in ({", ".join(str(s) for s in new_sorted)})'

        if old_in in content:
            changes.append((fname, old_in, new_in))
            if not dry_run:
                content = content.replace(old_in, new_in)
                fpath.write_text(content, encoding="utf-8")

    if changes:
        desc = ", ".join(f"{fn}" for fn, _, _ in changes)
        return {"action": "applied", "extra": f"({len(changes)} 处: {desc})"}
    return {"action": "skipped", "extra": "未找到匹配的状态码模式"}


def _apply_url_fix(fix: dict, root: Path, dry_run: bool) -> dict:
    """自动修复 URL 关键词变更"""
    old_kw = fix["old_pattern"]
    new_url = fix["new_url"]
    parts = [p for p in new_url.split("/") if p]
    new_kw = parts[-1] if parts else ""

    # 相似度计算
    common = len(set(old_kw) & set(new_kw))
    similarity = common / max(len(old_kw), len(new_kw)) if max(len(old_kw), len(new_kw)) > 0 else 0

    if similarity < 0.5:
        # 不安全：输出精确位置
        for fname in fix["files"]:
            fpath = root / fname
            if not fpath.exists():
                continue
            for i, line in enumerate(fpath.read_text(encoding="utf-8").split("\n"), 1):
                if old_kw in line:
                    print(f"     📍 {fname}:{i}: {line.strip()[:100]}")
        return {"action": "manual", "extra": f"相似度仅 {similarity:.0%}，需人工确认 (建议替换为 '{new_kw}')"}

    # 安全：直接替换
    changes = []
    for fname in fix["files"]:
        fpath = root / fname
        if not fpath.exists():
            continue
        content = fpath.read_text(encoding="utf-8")
        replaced = 0
        for quote in ('"', "'"):
            old_pat = f'{quote}{old_kw}{quote}'
            new_pat = f'{quote}{new_kw}{quote}'
            if old_pat in content:
                replaced += content.count(old_pat)
                if not dry_run:
                    content = content.replace(old_pat, new_pat)
        if replaced > 0:
            changes.append((fname, old_kw, new_kw, replaced))
            if not dry_run:
                fpath.write_text(content, encoding="utf-8")

    if changes:
        desc = ", ".join(f"{fn}({n}处)" for fn, _, _, n in changes)
        return {"action": "applied", "extra": f"'{old_kw}' → '{new_kw}' (相似度 {similarity:.0%}, {desc})"}
    return {"action": "skipped", "extra": f"未找到 '{old_kw}' 引用"}


if __name__ == "__main__":
    """
    用法:
      python3 healing_report.py sph              # 仅分析，不修
      python3 healing_report.py sph --fix        # 分析 + 自动修复安全项
      python3 healing_report.py sph --dry-run    # 预览修复，不实际修改
      python3 healing_report.py douyin --fix     # 抖音同样
    """
    import sys

    platform = sys.argv[1] if len(sys.argv) > 1 else "sph"
    do_fix = "--fix" in sys.argv
    dry_run = "--dry-run" in sys.argv

    diag_file = Path(__file__).resolve().parent / "data" / f"{platform}_api_diag.json"
    result = print_healing_report(platform, diag_file)

    if do_fix or dry_run:
        print("\n" + "=" * 70)
        print("🔧 自动修复执行" + (" [预览模式]" if dry_run else ""))
        print("=" * 70)
        apply_fixes(platform, dry_run=dry_run)
