# -*- coding: utf-8 -*-
"""
strategy_helper.py
多平台短视频动态排期与频次控制公共策略模块

PublishStrategyManager 负责：
  1. 加载统一格式的 audience_persona.json（平台 key 隔离）
  2. 动态计算每日最优发帖数量 N（2 ≤ N ≤ 6，抖音最低 3）
  3. 基于 90 分钟最小间距贪心算法筛选 N 个最优时段
  4. 多层降级保护，确保线上发布流绝不中断

所有三个 uploader 复用同一份逻辑，通过 log_provider 注入平台差异的日志函数。
"""

import json
import logging
from pathlib import Path


# ── 时间候选池 ──

# 常规受众池（白日流量为主）
DEFAULT_TIME_POOL = [
    "07:00", "08:30", "10:00", "12:00", "12:30",
    "14:30", "16:30", "18:00", "18:30", "20:30", "21:30", "22:30"
]

# 深夜模式池（Type_B / Type_C 夜猫受众）
NIGHT_TIME_POOL = [
    "10:30", "12:30", "14:30", "16:30", "18:00", "18:30",
    "20:30", "21:30", "22:00", "23:00", "23:30"
]

# 降级兜底默认时段（4 个黄金时段，跨平台通用）
FALLBACK_HOURS = ["08:30", "12:30", "18:30", "21:30"]

# 最小发布间隔（分钟）
MIN_GAP_MINUTES = 90


# ── 工具函数 ──

def _time_to_minutes(t: str) -> int:
    """将 HH:MM 字符串转为从 0:00 起算的分钟数"""
    h, m = map(int, t.split(":"))
    return h * 60 + m


def _minutes_to_time(m: int) -> str:
    """将分钟数转回 HH:MM 字符串，自动处理 1440 环绕"""
    m = m % 1440
    return f"{m // 60:02d}:{m % 60:02d}"


def _circular_diff(t1: str, t2: str) -> int:
    """
    计算两个 HH:MM 时间之间的环形绝对差（分钟）
    处理跨天情况：23:00 与 00:30 相差 90 分钟，而非 1350 分钟
    """
    m1, m2 = _time_to_minutes(t1), _time_to_minutes(t2)
    diff = abs(m1 - m2)
    return min(diff, 1440 - diff)


def _gap_satisfies(all_selected: list[str], candidate: str, min_gap: int) -> bool:
    """检查 candidate 与 all_selected 中所有时间是否满足最小间距"""
    if not all_selected:
        return True
    for selected in all_selected:
        if _circular_diff(candidate, selected) < min_gap:
            return False
    return True


# ── 数据驱动最优时段推断 ──

def infer_optimal_publish_hour(platform: str, log_provider=None) -> str | None:
    """
    从 daily_metrics + videos.upload_time 反向推断最优发布时段。
    使用平台专属评分公式，样本不足时返回 None（由上层 fallback 处理）。

    B站: 互动率优先 → composite = er×300 + views×0.04
    抖音: 天花板播放优先 → composite = views×0.5 + score×0.3
    视频号: 社交分发优先 → composite = views×0.4 + (shares×15+likes×3)×0.006
    """
    try:
        import sqlite3
        from pathlib import Path

        db_path = Path(__file__).resolve().parent.parent / "data" / "analytics.db"
        conn = sqlite3.connect(str(db_path), timeout=10)
        cursor = conn.cursor()

        # 获取每个小时的聚合数据
        cursor.execute("""
            SELECT CAST(strftime('%H', v.upload_time) AS INTEGER) AS hour,
                   COUNT(*) AS n,
                   AVG(m.views) AS avg_views,
                   AVG((m.likes*1.0 + m.coins*3.0 + m.favs*2.0 + m.friend_likes*8.0
                        + COALESCE(m.follow_count,0)*3.0 + COALESCE(m.forward_agg_count,0)*5.0)
                       / (m.views+1)) AS avg_er,
                   AVG(m.shares) AS avg_shares,
                   AVG(m.likes) AS avg_likes
            FROM daily_metrics m
            JOIN (
                SELECT segment_id, MAX(record_date) AS max_date
                FROM daily_metrics GROUP BY segment_id
            ) latest ON m.segment_id = latest.segment_id AND m.record_date = latest.max_date
            JOIN segments s ON m.segment_id = s.segment_id
            JOIN videos v ON s.bvid = v.bvid
            WHERE s.platform_name = ?
              AND v.upload_time IS NOT NULL
              AND m.views > 0
            GROUP BY hour
            ORDER BY hour
        """, (platform,))
        rows = cursor.fetchall()
        conn.close()

        if not rows:
            if log_provider:
                log_provider(f"[时段推断] {platform}: 无可用数据", "info")
            return None

        total_n = sum(r[1] for r in rows)
        # 需要至少 10 个样本且有 2+ 个不同时段才做推断
        unique_hours = len(set(r[0] for r in rows))
        if total_n < 10 or unique_hours < 2:
            if log_provider:
                log_provider(
                    f"[时段推断] {platform}: 样本不足 (n={total_n}, hours={unique_hours})，维持现有 active_time",
                    "info")
            return None

        # 平台专属复合评分
        def _composite(row, plat):
            hour, n, views, er, shares, likes = row
            if n < 2:
                return -1
            if plat == "douyin":
                # 赛马机制：天花板播放 = 播放量×0.5 + 绝对分×0.3
                score = (views or 0) + (likes or 0)*3 + (shares or 0)*15
                return (views or 0) * 0.5 + score * 0.3
            elif plat == "sph":
                # 社交分发：播放×0.4 + 社交信号×0.6
                social = (shares or 0) * 15 + (likes or 0) * 3
                return (views or 0) * 0.4 + social * 0.006
            else:
                # B站：互动率×300 + 播放×0.04 (互动率主导)
                return (er or 0) * 300 + (views or 0) * 0.04

        scored = [(r, _composite(r, platform)) for r in rows]
        scored = [(r, c) for r, c in scored if c > 0]
        scored.sort(key=lambda x: x[1], reverse=True)

        if not scored:
            return None

        best_hour = scored[0][0][0]
        best_n = scored[0][0][1]
        best_views = scored[0][0][2]
        best_er = scored[0][0][3]

        result = f"{best_hour:02d}:00"
        if log_provider:
            log_provider(
                f"[时段推断] {platform}: 最优 = {result} "
                f"(n={best_n}, views={best_views:.0f}, er={best_er:.5f}, "
                f"total_n={total_n}, hours={unique_hours})",
                "ok")
        return result

    except Exception as e:
        if log_provider:
            log_provider(f"[时段推断] {platform}: 异常 {e}", "warn")
        return None


# ── 核心策略管理类 ──

class PublishStrategyManager:
    """多平台动态排期策略管理器"""

    def __init__(self):
        self._persona_cache: dict | None = None
        self._cache_mtime: float = 0.0

    # ── 数据加载 ──

    def _load_persona(self) -> dict:
        """
        加载 audience_persona.json，支持新旧格式，自带 try-except 降级。
        返回 platform_key → persona 的字典，加载失败返回空 dict。
        """
        persona_file = Path(__file__).resolve().parent.parent / "data" / "audience_persona.json"

        if not persona_file.exists():
            return {}

        try:
            current_mtime = persona_file.stat().st_mtime
            # 缓存命中
            if self._persona_cache is not None and self._cache_mtime == current_mtime:
                return self._persona_cache

            with open(persona_file, "r", encoding="utf-8") as f:
                raw = json.load(f)

            # ── 新旧格式兼容 ──
            # 新格式：{"bilibili": {fans_count, ...}, "douyin": {...}, "sph": {...}}
            # 旧格式：{follower_count, strategy_tilt, active_time, ...} （扁平 bilibili）
            new_keys = {"bilibili", "douyin", "sph"}
            if any(k in raw for k in new_keys):
                persona = {}
                for k in new_keys:
                    if k in raw and isinstance(raw[k], dict):
                        persona[k] = raw[k]
            else:
                # 旧格式 → 仅归入 bilibili
                persona = {}
                if raw:
                    persona["bilibili"] = {
                        "fans_count": raw.get("follower_count", 0),
                        "audience_type": self._normalize_tilt(raw.get("strategy_tilt", "")),
                        "active_time": raw.get("active_time", ""),
                        "fan_to_view_ratio": raw.get("fan_to_view_ratio", 0),
                    }

            self._persona_cache = persona
            self._cache_mtime = current_mtime
            return persona

        except Exception:
            self._persona_cache = {}
            return {}

    @staticmethod
    def _normalize_tilt(tilt: str) -> str:
        """将旧格式 strategy_tilt 归一化为 audience_type"""
        if not tilt:
            return ""
        # Type_B_or_Type_C → Type_B / Type_C / Type_B_or_Type_C
        # 策略模块只关心是否含 Type_B 或 Type_C
        if "Type_B" in tilt and "Type_C" in tilt:
            return "Type_B_or_Type_C"
        if "Type_B" in tilt:
            return "Type_B"
        if "Type_C" in tilt:
            return "Type_C"
        if tilt == "Balanced":
            return "Type_A"  # Balanced = 均衡，按常规处理
        return tilt

    # ── 频次 N 计算 ──

    def _calculate_hour_count(self, platform: str, persona: dict | None) -> int:
        """
        根据受众画像计算最优日发帖数，打印决策链详情。
        返回 [2, 6] 范围内的整数（抖音最低 3）。
        """
        log = getattr(self, "_log", lambda msg, level=None: None)
        log(f"[动态排期] {platform} — 频次 N 计算决策链：", "info")

        base = 4
        log(f"   基准: {base}", "info")

        if persona is None:
            log(f"   无画像数据，回退固定 N={base}", "info")
            return base

        fans_count = persona.get("fans_count", 0)
        audience_type = persona.get("audience_type", "")
        ratio = persona.get("fan_to_view_ratio", 0)

        log(f"   粉丝数: {fans_count} | 受众类型: {audience_type or '未知'} | 粉播比: {ratio:.4f}", "info")

        # 粉丝数修正
        if fans_count < 50:
            base -= 2
            log(f"   粉丝 < 50 → -2 → N={base}", "info")
        elif 50 <= fans_count < 200:
            base -= 1
            log(f"   粉丝 50~199 → -1 → N={base}", "info")
        elif 200 <= fans_count < 1000:
            log(f"   粉丝 200~999 → 不变 → N={base}", "info")
        elif 1000 <= fans_count < 5000:
            base += 1
            log(f"   粉丝 1000~4999 → +1 → N={base}", "info")
        else:  # >= 5000
            base += 2
            log(f"   粉丝 ≥ 5000 → +2 → N={base}", "info")

        # 夜猫模式修正
        if audience_type in ("Type_B", "Type_C", "Type_B_or_Type_C"):
            base -= 1
            log(f"   深夜受众模式({audience_type}) → -1 → N={base}", "info")

        # 粉播比保护
        if ratio < 0.005:
            base -= 1
            log(f"   粉播比 {ratio:.4f} < 0.005（流量虚高风险） → -1 → N={base}", "info")

        # 平台硬约束
        if platform == "douyin":
            floor = 3
        else:
            floor = 2
        ceiling = 6
        clamped = max(floor, min(ceiling, base))
        if clamped != base:
            log(f"   平台约束 [{floor}, {ceiling}] → N={clamped}", "info")

        log(f"   最终 N = {clamped}", "ok")
        return clamped

    # ── 时段贪心选择 ──

    def _select_best_hours(self, n: int, active_time: str, audience_type: str) -> list[str]:
        """
        从候选池中贪心选择 N 个最优时段。
        按距 active_time 环形差排序 → 90 分钟间距贪心 → 不足时降级补齐。
        """
        # 1. 选择候选池
        is_night = audience_type in ("Type_B", "Type_C", "Type_B_or_Type_C")
        pool = NIGHT_TIME_POOL if is_night else DEFAULT_TIME_POOL

        if not active_time:
            # 无活跃时间 → 直接取池中前 N 个
            return sorted(pool[:n])

        # 2. 按环形距离排序
        scored = [(t, _circular_diff(t, active_time)) for t in pool]
        scored.sort(key=lambda x: x[1])  # 距离近的排前

        # 3. 贪心选择 + 90 分钟间距校验
        selected: list[str] = []
        for t, _dist in scored:
            if _gap_satisfies(selected, t, MIN_GAP_MINUTES):
                selected.append(t)
            if len(selected) >= n:
                break

        # 4. 降级：间距约束太严格，强行按优先级补齐
        if len(selected) < n:
            for t, _dist in scored:
                if t not in selected:
                    selected.append(t)
                if len(selected) >= n:
                    break

        return sorted(selected)

    # ── 兜底回退 ──

    def _fallback_hours(self, platform: str) -> list[str]:
        """画像加载失败时的保底时段：返回固定 4 个黄金时段"""
        log = getattr(self, "_log", lambda msg, level=None: None)
        log(f"[动态排期] {platform} — 画像数据不可用，降级为默认 4 时段", "warn")
        return list(FALLBACK_HOURS)

    # ── 公共主入口 ──

    def get_dynamic_hours(self, platform: str, log_provider=None) -> list[str]:
        """
        计算给定平台当次运行的最优发布时段列表。

        Args:
            platform: "bilibili" | "douyin" | "sph"
            log_provider: 可选日志函数，签名 fn(msg, level)
                          level ∈ {"info", "ok", "warn", "error"}
                          若不传则使用 logging.info

        Returns:
            时段字符串列表，如 ["12:00", "18:30", "22:00"]，已升序排列
        """
        # 日志注入
        def _default_log(msg, level="info"):
            logging.info(msg)

        self._log = log_provider or _default_log

        # 1. 加载画像
        all_persona = self._load_persona()
        persona = all_persona.get(platform)

        if persona is None:
            return self._fallback_hours(platform)

        # 2. 计算频次 N
        n = self._calculate_hour_count(platform, persona)

        # 3. 贪心筛选时段
        active_time = persona.get("active_time", "")
        audience_type = persona.get("audience_type", "")
        selected = self._select_best_hours(n, active_time, audience_type)

        log = self._log
        log(f"[动态排期] {platform} — 最终时段({len(selected)}个): {selected}", "ok")
        return selected


# ── 模块级单例（跨文件共享，避免重复加载画像文件） ──

_strategy_instance: PublishStrategyManager | None = None


def get_strategy_manager() -> PublishStrategyManager:
    """获取全局 PublishStrategyManager 单例"""
    global _strategy_instance
    if _strategy_instance is None:
        _strategy_instance = PublishStrategyManager()
    return _strategy_instance
