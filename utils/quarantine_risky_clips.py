#!/usr/bin/env python3
"""
quarantine_risky_clips.py
扫描已生成的 douyin 切片，识别高危内容并移入废片隔离区。
使用场景：上游 prompt 加固后，清理旧 prompt 生成的擦边内容。
"""

import json
import shutil
import sys
from pathlib import Path

CLIPS_DIR = Path(__file__).resolve().parent.parent / "videos" / "clips"
QUARANTINE_DIR = Path(__file__).resolve().parent.parent / "videos" / "quarantine_failed"

# 高危词库（与 douyin_uploader.py 的 build_dynamic_topics 保持同步）
RISKY_PATTERNS = [
    "女模", "商K", "商k", "黄毛", "把妹", "泡妞", "约炮", "绿帽",
    "睡丑女", "得吃", "性压抑", "性暗示", "低俗", "色情",
    "两性博弈", "性别对立", "女拳", "国男",
    "傻逼", "他妈的", "操你", "卧槽尼",
]

# 高危标签
RISKY_TAGS = {
    "两性", "两性心理", "两性关系", "性别博弈", "性别对立",
    "把妹", "泡妞", "撩妹", "PUA", "pua",
    "性压抑", "女模", "商K",
}


def is_risky_title(title: str) -> tuple[bool, str]:
    """检查标题是否含高危词"""
    for p in RISKY_PATTERNS:
        if p.lower() in title.lower():
            return True, p
    return False, ""


def is_risky_tag(tag: str) -> bool:
    return tag.strip() in RISKY_TAGS


def scan_and_quarantine(dry_run: bool = True):
    """扫描并隔离高危切片"""
    if not CLIPS_DIR.exists():
        print("clips 目录不存在")
        return

    quarantine_count = 0
    safe_count = 0
    skipped_count = 0

    for douyin_dir in sorted(CLIPS_DIR.rglob("douyin")):
        if not douyin_dir.is_dir():
            continue
        parent = douyin_dir.parent
        if parent.name.endswith("✅"):
            skipped_count += 1
            continue

        # 读取 analysis.json 检查标签
        analysis_file = douyin_dir / "analysis.json"
        risky_segments = set()

        if analysis_file.exists():
            try:
                with open(analysis_file, "r", encoding="utf-8") as f:
                    analysis = json.load(f)
                for seg in analysis.get("segments", []):
                    title = seg.get("title", "")
                    is_risky, matched = is_risky_title(title)
                    if is_risky:
                        risky_segments.add(seg["index"])
                        print(f"  ⚠️ [{parent.name}] 切片 {seg['index']:02d} 标题含高危词 \"{matched}\": {title[:60]}")

                    for tag in seg.get("tags", []):
                        if is_risky_tag(tag):
                            risky_segments.add(seg["index"])
                            print(f"  ⚠️ [{parent.name}] 切片 {seg['index']:02d} 标签含高危词 \"{tag}\"")
            except Exception as e:
                print(f"  ⚠️ 读取 analysis.json 失败 {analysis_file}: {e}")

        if not risky_segments:
            safe_count += 1
            continue

        # 物理隔离
        mp4_files = list(douyin_dir.glob("*.mp4"))
        for mp4 in mp4_files:
            # 从文件名提取切片编号
            import re
            m = re.match(r"^(\d+)_", mp4.name)
            if not m:
                continue
            seg_idx = int(m.group(1))
            if seg_idx not in risky_segments:
                continue

            # 收集关联文件（封面 jpg）
            related = [mp4]
            for jpg in douyin_dir.glob(f"{m.group(1)}_*.jpg"):
                related.append(jpg)

            if dry_run:
                print(f"  🔍 [DRY RUN] 将隔离: {mp4.name}")
                quarantine_count += 1
            else:
                QUARANTINE_DIR.mkdir(parents=True, exist_ok=True)
                for f in related:
                    try:
                        dest = QUARANTINE_DIR / f.name
                        shutil.move(str(f), str(dest))
                        print(f"  🔥 [已隔离] {f.name}")
                        quarantine_count += 1
                    except Exception as e:
                        print(f"  ❌ 隔离失败 {f.name}: {e}")

    print(f"\n{'='*50}")
    if dry_run:
        print(f"  🔍 DRY RUN — 未实际移动文件")
    print(f"  📊 扫描结果:")
    print(f"     🔥 需隔离: {quarantine_count} 个文件")
    print(f"     ✅ 安全:   {safe_count} 个文件夹")
    print(f"     ⏭️ 已完成: {skipped_count} 个文件夹（已标记 ✅）")
    print(f"  📂 隔离区: {QUARANTINE_DIR}")
    if dry_run:
        print(f"\n  💡 执行: python quarantine_risky_clips.py --execute 以实际移动到隔离区")


def clear_failure_queue():
    """清空补档失败队列，防止上传器尝试重新提交已废弃视频"""
    failures_file = Path(__file__).resolve().parent.parent / "data" / "douyin_failures.json"
    if failures_file.exists():
        backup = failures_file.with_suffix(".json.bak")
        shutil.copy2(str(failures_file), str(backup))
        failures_file.unlink()
        print(f"  🗑️ 已清空补档失败队列（备份: {backup.name}）")
    else:
        print("  📭 补档队列为空，无需清理")


if __name__ == "__main__":
    dry_run = "--execute" not in sys.argv
    if dry_run:
        print("🔍 高危切片扫描模式 (DRY RUN)\n")

    scan_and_quarantine(dry_run=dry_run)

    if not dry_run:
        print()
        clear_failure_queue()
        print(f"\n✅ 清理完成。安全视频可正常上传。")
