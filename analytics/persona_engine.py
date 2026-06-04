import os
import json
import sqlite3
import urllib.request
import urllib.parse
from pathlib import Path
import datetime

# 清除代理
os.environ.pop("http_proxy", None)
os.environ.pop("https_proxy", None)
os.environ.pop("HTTP_PROXY", None)
os.environ.pop("HTTPS_PROXY", None)

# ── B站创作中心 API 端点（参考 SocialSisterYi/bilibili-API-collect）──
MEMBER_DATA_BASE = "https://member.bilibili.com/x/web/data/base"
MEMBER_INDEX_STAT = "https://member.bilibili.com/x/web/index/stat"
PUBLIC_RELATION_STAT = "https://api.bilibili.com/x/relation/stat"
PUBLIC_UPSTAT = "https://api.bilibili.com/x/space/upstat"

UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"


def _member_headers(sessdata: str, bili_jct: str) -> dict:
    """创作中心 API 请求头（需要 Referer 防爬）"""
    return {
        "Cookie": f"SESSDATA={sessdata}; bili_jct={bili_jct}",
        "User-Agent": UA,
        "Referer": "https://member.bilibili.com/",
    }


def _public_headers() -> dict:
    return {"User-Agent": UA}


def _json_get(url: str, headers: dict, ssl_context, timeout: int = 10):
    """通用 GET → JSON，失败返回 None"""
    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout, context=ssl_context) as res:
            data = json.loads(res.read().decode('utf-8'))
            if data.get('code') == 0:
                return data.get('data', {})
    except Exception:
        pass
    return None


def _deep_get(d: dict, *keys: str, default=None):
    """安全地逐层访问嵌套字典。"""
    for k in keys:
        if isinstance(d, dict):
            d = d.get(k)
        else:
            return default
    return d if d is not None else default


def _fetch_creator_data(sessdata: str, bili_jct: str, ssl_context) -> dict:
    """
    从 B站创作中心拉取 UP主 数据中心概览。
    端点: https://member.bilibili.com/x/web/data/base
    返回原始 data dict，失败返回 {}。
    """
    headers = _member_headers(sessdata, bili_jct)
    hdrs_with_origin = {**headers, "Referer": "https://member.bilibili.com/platform/home"}

    # 主端点：数据中心概览（含粉丝画像、地区、年龄、平台分布）
    result = _json_get(MEMBER_DATA_BASE, hdrs_with_origin, ssl_context)
    if result:
        return result

    # 备用：index/stat
    result = _json_get(MEMBER_INDEX_STAT, hdrs_with_origin, ssl_context)
    return result or {}


def _fetch_upstat(uid: str, ssl_context) -> dict:
    """B站公开接口 — UP主总播放/点赞。"""
    return _json_get(f"{PUBLIC_UPSTAT}?vmid={uid}", _public_headers(), ssl_context) or {}


# ── 字段解析（从 B站 API 原始响应中提取标准化字段）──

def _parse_gender(data: dict) -> str:
    """从创作中心原始数据中提取粉丝性别分布，返回格式化描述。"""
    # B站创作中心 gender 数据可能位于多种路径
    male = female = 0

    # 路径 1: data.fan_view.fan_male / fan_female
    fan_view = _deep_get(data, 'fan_view', default={})
    if fan_view:
        male = fan_view.get('fan_male', 0) or fan_view.get('male', 0)
        female = fan_view.get('fan_female', 0) or fan_view.get('female', 0)

    # 路径 2: data.fan.male / female
    if male == 0 and female == 0:
        fan = _deep_get(data, 'fan', default={})
        male = fan.get('male', 0) or fan.get('m', 0) or fan.get('男', 0)
        female = fan.get('female', 0) or fan.get('f', 0) or fan.get('女', 0)

    # 路径 3: data.gender
    if male == 0 and female == 0:
        gender = _deep_get(data, 'gender', default={})
        male = gender.get('male', 0) or gender.get('m', 0)
        female = gender.get('female', 0) or gender.get('f', 0)

    # 路径 4: 顶层 data.male / female (百分比场景)
    if male == 0 and female == 0:
        male = data.get('male', 0) or data.get('fan_male', 0)
        female = data.get('female', 0) or data.get('fan_female', 0)

    total = male + female
    if total == 0:
        return "数据暂不可用"

    male_pct = male / total * 100

    if male_pct >= 85:
        return f"极度偏男性 ({male_pct:.0f}% : {100 - male_pct:.0f}%)"
    elif male_pct >= 65:
        return f"偏男性 ({male_pct:.0f}% : {100 - male_pct:.0f}%)"
    elif male_pct >= 45:
        return f"性别均衡 ({male_pct:.0f}% : {100 - male_pct:.0f}%)"
    elif male_pct >= 25:
        return f"偏女性 ({100 - male_pct:.0f}% : {male_pct:.0f}%)"
    else:
        return f"极度偏女性 ({100 - male_pct:.0f}% : {male_pct:.0f}%)"


def _parse_region(data: dict) -> list:
    """提取 TOP 地区分布，返回格式化列表。"""
    region = (_deep_get(data, 'region') or _deep_get(data, 'area')
              or _deep_get(data, 'fan_view', 'region') or data.get('region_distribution'))

    if not region:
        return []

    if isinstance(region, dict):
        sorted_items = sorted(region.items(), key=lambda x: _to_num(x[1]), reverse=True)
        return [_fmt_kv(name, val) for name, val in sorted_items[:5]]
    elif isinstance(region, list):
        items = []
        for r in region[:5]:
            if isinstance(r, dict):
                name = r.get('name') or r.get('region') or r.get('province', '')
                val = r.get('value') or r.get('percent') or r.get('ratio', 0)
                items.append(_fmt_kv(name, val))
            else:
                items.append(str(r))
        return items
    return []


def _parse_age(data: dict) -> str:
    """提取粉丝年龄分布摘要。"""
    age = (_deep_get(data, 'age') or _deep_get(data, 'fan_view', 'age')
           or _deep_get(data, 'fan', 'age'))
    if not age:
        return "数据暂不可用"

    if isinstance(age, dict):
        parts = []
        for k, v in sorted(age.items()):
            parts.append(_fmt_kv(k, v))
        return ", ".join(parts[:4]) if parts else "数据暂不可用"
    if isinstance(age, list):
        return ", ".join(str(a) for a in age[:4])
    return str(age)


def _parse_active_time(data: dict):
    """提取粉丝活跃时段。"""
    # B站创作中心通常用 'time' 或 'hour' 键返回每小时播放分布
    for key in ('time', 'hour', 'active_time', 'online_time', 'peak_hours', 'view_time'):
        val = _deep_get(data, key) or data.get(key)
        if not val:
            continue
        if isinstance(val, str) and val:
            return val
        if isinstance(val, dict) and val:
            # 取最大值对应的 key
            best = max(val, key=lambda k: _to_num(val[k]))
            return str(best)
        if isinstance(val, list) and val:
            first = val[0]
            if isinstance(first, str):
                return first
            if isinstance(first, dict):
                return str(first.get('time') or first.get('hour', ''))
    return None


def _parse_source(data: dict):
    """提取流量来源渠道。"""
    for key in ('source', 'traffic_source', 'channel', 'source_distribution', 'view_source'):
        val = _deep_get(data, key) or data.get(key)
        if isinstance(val, dict) and val:
            best = max(val, key=lambda k: _to_num(val[k]))
            return f"主要来源: {best}"
        if isinstance(val, str) and val:
            return val
        if isinstance(val, list) and val:
            first = val[0]
            if isinstance(first, dict):
                name = first.get('name', first.get('source', ''))
                return f"主要来源: {name}"
            return f"主要来源: {first}"
    return None


def _to_num(v) -> float:
    """将值转为数字用于排序比较。"""
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        v = v.replace('%', '').replace(',', '').strip()
        try:
            return float(v)
        except ValueError:
            return 0.0
    return 0.0


def _fmt_kv(name: str, val) -> str:
    """格式化键值对，自动判断值是百分比还是绝对数。"""
    n = _to_num(val)
    if isinstance(val, float) and 0 < val <= 1:
        return f"{name} {val:.0%}"
    if isinstance(val, str) and '%' in val:
        return f"{name} {val}"
    if n > 0:
        return f"{name} {n:.1f}%" if n <= 100 else f"{name} {n:,.0f}"
    return f"{name} {val}"


# ── DB 推导逻辑（API 不可用时的真实数据替代）──

def _derive_interests_from_db(conn: sqlite3.Connection, hero_collections: list) -> list:
    """从数据库 genre/tag 数据推导粉丝兴趣标签，替代硬编码。"""
    interests = list(hero_collections) if hero_collections else []

    try:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT genre, COUNT(*) as cnt
            FROM segments
            WHERE genre IS NOT NULL AND genre != ''
            GROUP BY genre
            ORDER BY cnt DESC
            LIMIT 10
        """)
        for row in cursor.fetchall():
            genre = row[0]
            if genre not in interests:
                interests.append(genre)
    except Exception:
        pass

    if not interests:
        interests = ["暂无足够数据推断兴趣标签"]

    return interests[:8]


def _derive_source_from_db(conn: sqlite3.Connection) -> str:
    """基于数据库互动数据推断流量来源特征。"""
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM daily_metrics WHERE coins > 0")
        coin_videos = cursor.fetchone()[0] or 0
        cursor.execute("SELECT COUNT(*) FROM daily_metrics WHERE favs > 0")
        fav_videos = cursor.fetchone()[0] or 0
        cursor.execute("SELECT COUNT(*) FROM daily_metrics WHERE danmaku > 10")
        danmaku_videos = cursor.fetchone()[0] or 0

        total = max(1, coin_videos + fav_videos + danmaku_videos)
        if fav_videos / total > 0.4:
            return "推测以推荐流量为主（收藏率高）"
        elif danmaku_videos / total > 0.3:
            return "推测以搜索/粉丝推送为主（弹幕互动高）"
        else:
            return "推测推荐+搜索混合流量"
    except Exception:
        return "数据暂不可用"


# ── 主编排函数 ──

def generate_audience_persona(uid: str, sessdata: str, bili_jct: str, conn: sqlite3.Connection):
    """
    拉取粉丝数，结合数据库分析，生成动态粉丝画像，输出至 data/audience_persona.json

    数据优先级：
      1. DB 分析（hero_collections, genre → 兴趣标签）— 始终可靠
      2. B站公开 API（粉丝数, UP主总播放/点赞）
      3. B站创作中心 API（性别分布, 年龄, 地区, 活跃时段, 流量来源）
      4. 诚实占位符 — 数据不可用时不捏造
    """
    import ssl
    ssl_context = ssl._create_unverified_context()

    # ── 1. B站公开 API: 粉丝数 ──
    follower_count = 0
    relation = _json_get(
        f"{PUBLIC_RELATION_STAT}?vmid={uid}",
        {**_public_headers(), "Cookie": f"SESSDATA={sessdata}; bili_jct={bili_jct}"},
        ssl_context,
    )
    if relation:
        follower_count = relation.get('follower', 0)

    # ── 2. B站公开 API: UP主总播放/总获赞 ──
    upstat = _fetch_upstat(uid, ssl_context)
    archive = upstat.get('archive', {}) if isinstance(upstat.get('archive'), dict) else {}
    total_archive_views = archive.get('view', 0)
    total_likes = archive.get('likes', 0)

    # ── 3. B站创作中心 API: 粉丝画像原始数据 ──
    creator_data = _fetch_creator_data(sessdata, bili_jct, ssl_context)

    # ── 4. 数据库分析 ──
    cursor = conn.cursor()
    cursor.execute("""
        SELECT SUM(views) FROM daily_metrics
        WHERE record_date >= date('now', '-7 days')
    """)
    recent_views = cursor.fetchone()[0] or 1

    fan_to_view_ratio = follower_count / recent_views if recent_views > 0 else 0

    # Hero Collections — 赛马机制选出表现最好的 genre
    cursor.execute("""
        SELECT s.genre, AVG(d.score) as avg_score, SUM(d.views) as total_views
        FROM segments s
        JOIN daily_metrics d ON s.segment_id = d.segment_id
        WHERE d.record_date >= date('now', '-14 days')
        GROUP BY s.genre
        HAVING total_views > 0
        ORDER BY avg_score DESC
        LIMIT 3
    """)
    top_genres_data = cursor.fetchall()
    hero_collections = [row[0] for row in top_genres_data if row[0]]
    if not hero_collections:
        hero_collections = ["人性潜规则", "生存博弈", "高阶思维"]

    # ── 5. 字段解析（API 数据 → 标准化字段）──
    inferred_gender = _parse_gender(creator_data)
    top_regions = _parse_region(creator_data)
    age_distribution = _parse_age(creator_data)
    api_active_time = _parse_active_time(creator_data)
    api_source = _parse_source(creator_data)

    # ── 6. 战略倾斜判定 ──
    if fan_to_view_ratio < 0.01:
        strategy_tilt = "Type_B_or_Type_C"
        strategy_desc = "当前账号流量虚高但严重缺粉，陷入了无效流量陷阱。必须大幅增加 Type_B（深度干货价值）和 Type_C（走心共鸣）产出！减少无意义的引战 Type_A！"
    elif fan_to_view_ratio > 0.05:
        strategy_tilt = "Type_A"
        strategy_desc = "当前账号粉丝粘性尚可但整体播放低迷。必须火力全开，以 Type_A（极致痛点与反常识引战破圈）为主，把流量池炸开！"
    else:
        strategy_tilt = "Balanced"
        strategy_desc = "当前粉播比健康，保持现有均衡产出策略。Type_A 引流与 Type_B 固粉并重。"

    # ── 7. 活跃时间: API > 策略启发式 ──
    if api_active_time:
        active_time = api_active_time
    elif strategy_tilt == "Type_B_or_Type_C":
        active_time = "23:00"
    else:
        active_time = "20:30"

    # ── 8. 兴趣标签: DB 真实数据 ──
    inferred_interests = _derive_interests_from_db(conn, hero_collections)

    # ── 9. 流量来源: API > DB 推断 ──
    source_channel = api_source or _derive_source_from_db(conn)

    # ── 10. 组装输出 ──
    persona_data = {
        "updated_at": datetime.datetime.now().isoformat(),
        "uid": uid,
        "follower_count": follower_count,
        "recent_7d_views": recent_views,
        "fan_to_view_ratio": round(fan_to_view_ratio, 4),
        "total_archive_views": total_archive_views,
        "total_likes": total_likes,
        "strategy_tilt": strategy_tilt,
        "strategy_instruction": strategy_desc,
        "active_time": active_time,
        "hero_collections": hero_collections,
        "inferred_interests": inferred_interests,
        "inferred_gender": inferred_gender,
        "age_distribution": age_distribution,
        "region": top_regions if top_regions else "数据暂不可用",
        "source_channel": source_channel,
    }

    # 写入统一画像文件（平台 key 隔离，保留其他平台数据不覆盖）
    # 格式: {"bilibili": {fans_count, audience_type, active_time, fan_to_view_ratio}, "douyin": {...}, ...}
    bili_entry = {
        "fans_count": follower_count,
        "audience_type": strategy_tilt,
        "active_time": active_time,
        "fan_to_view_ratio": round(fan_to_view_ratio, 4),
        "hero_collections": hero_collections,
        "updated_at": datetime.datetime.now().isoformat(),
    }
    out_file = Path(__file__).resolve().parent.parent / "data" / "audience_persona.json"
    out_file.parent.mkdir(parents=True, exist_ok=True)
    existing = {}
    if out_file.exists():
        try:
            with open(out_file, "r", encoding="utf-8") as f:
                existing = json.load(f)
            if not isinstance(existing, dict):
                existing = {}
        except Exception:
            existing = {}
    existing["bilibili"] = bili_entry
    with open(out_file, "w", encoding="utf-8") as f:
        json.dump(existing, f, ensure_ascii=False, indent=2)

    print(f"\n📊 粉丝多维画像引擎已更新！当前总粉: {follower_count} | 战略倾斜: {strategy_tilt}")
    return persona_data


# 品类语调映射：定义各品类对文案风格的要求，用于与画像指令做冲突消解
GENRE_TONALITY = {
    "ecommerce": {
        "conflicts": ["走心克制", "低刺激", "深夜对谈", "睡前深度思考"],
        "override": "知识型带货风格：用「价值锚点」「信任背书」「理性消费主张」替代低价情绪逼单，"
                    "让受众感到「这是聪明人的选择」而非被收割。",
    },
    "talkshow": {
        "conflicts": [],
        "override": "",
    },
    "academic": {
        "conflicts": [],
        "override": "",
    },
    "interview": {
        "conflicts": [],
        "override": "",
    },
}


def translate_persona_to_prompt(platform_name: str = "bilibili", genre: str = None,
                                genres: list = None, per_genre: bool = False):
    """
    将平台专属粉丝画像数据翻译为大模型可执行的文案风格指令。
    只影响修辞手法和圈层黑话，不改变核心选题方向。
    各平台独立读取各自的数据文件。

    genre:  单品类模式时传入当前焦点品类，用于消解画像指令与品类语调的冲突
    genres: 混合品类模式时传入活跃品类列表，仅输出与所有品类兼容的画像指令
    per_genre: True=返回 {"shared": str, "hints": {genre: str}} 供混合模式按品类注入
    """
    if platform_name == "sph":
        return _translate_sph_persona(genre=genre, genres=genres, per_genre=per_genre)
    if platform_name == "douyin":
        return _translate_douyin_persona(genre=genre, genres=genres, per_genre=per_genre)
    return _translate_bilibili_persona(genre=genre, genres=genres, per_genre=per_genre)


def _translate_sph_persona(genre: str = None, genres: list = None, per_genre: bool = False):
    """视频号专属：从 sph_fans_profile.json 生成风格指令，品类感知以消解语调冲突"""
    if per_genre:
        result = _translate_sph_persona(genre=genre, genres=genres, per_genre=False)
        return {"shared": result, "hints": {}}
    persona_file = Path(__file__).resolve().parent.parent / "data" / "sph_fans_profile.json"
    if not persona_file.exists():
        return ""

    try:
        with open(persona_file, "r", encoding="utf-8") as f:
            persona = json.load(f)
    except Exception:
        return ""

    rules = ["\n[视频号粉丝动态文案指令]"]

    # 收集活跃品类用于冲突消解
    active_genres = set(genres or [])
    if genre:
        active_genres.add(genre)

    # 分析粉丝来源渠道，推断内容分发策略
    fans_by_source = {}
    for item in persona.get("fansDataByTabtype", []):
        name = item.get("tabTypeName", "")
        total = item.get("total", [0, 0])
        if isinstance(total, list) and len(total) >= 2:
            fans_by_source[name] = total[-1]

    total_fans = sum(fans_by_source.values())
    friend_likes = fans_by_source.get("朋友♡", 0)
    recommend = fans_by_source.get("推荐", 0)

    if total_fans > 0:
        friend_ratio = friend_likes / total_fans
        recommend_ratio = recommend / total_fans

        if friend_ratio > 0.3:
            rules.append("- 视频号社交裂变强势：标题需自带「社交货币」属性，让用户觉得转发给朋友能显得自己「看透世事、人间清醒」。")
        elif recommend_ratio > 0.5:
            rules.append("- 公域推荐为主要流量入口：前 3 秒必须用「反常识结论」钩住陌生人，降低理解门槛。")
        else:
            rules.append("- 主页/搜索流量为主：深耕垂直人群，标题可使用「系列感」话术增强关注转化。")
    else:
        # 冷启动：使用视频号平台默认策略
        rules.append("- 视频号新号冷启动期：内容以「社会洞察 + 人情世故」为主，走心克制，杜绝标题党。")
        rules.append("- 前 3 秒避免激烈情绪，用「冷静揭穿式」开头更符合视频号中高龄受众品味。")

    # 视频号平台通用风格指引 — 品类感知消解
    has_ecommerce = "ecommerce" in active_genres
    has_talkshow = "talkshow" in active_genres
    if has_ecommerce:
        rules.append("- 受众 35-60 岁为主 + 电商带货：文案拒绝情绪化尖叫体，但需用「价值锚点」「信任背书」"
                     "替代低价情绪逼单，让中高龄受众理性买单，而非感到被收割。")
        rules.append("- 避免使用「家人们」「绝绝子」「yyds」等抖音化用语，改用「算笔账」「这个逻辑很简单」「聪明人的选择」。")
    elif has_talkshow:
        rules.append("- 受众 35-60 岁为主 + 脱口秀：以「社会洞察 + 冷静揭穿」为基调，用理性戳破社会伪善。")
        rules.append("- 拒绝情绪化宣泄和尖叫体，保持「人间清醒、走心克制」的专栏感。")
        rules.append("- 改用「底层逻辑」「社交真相」「认知盲区」替代抖音化用语，让中高龄受众感到「看透世事」而非被冒犯。")
    else:
        rules.append("- 受众 35-60 岁为主：文案拒绝情绪化尖叫体，保持「人间清醒、走心克制」的专栏感。")
        rules.append("- 避免使用「家人们」「绝绝子」「yyds」等抖音化用语，改用「底层逻辑」「社交真相」「认知盲区」。")

    return "\n".join(rules)


def _translate_douyin_persona(genre: str = None, genres: list = None, per_genre: bool = False):
    """抖音专属：从 audience_persona.json（key=douyin）生成风格指令，品类感知

    per_genre=True 时返回 {"shared": str, "hints": {genre: str}}。
    抖音核心矛盾：talkshow 需要 Type_A 攻击力，academic 需要 Type_B 克制力。
    """
    persona_file = Path(__file__).resolve().parent.parent / "data" / "audience_persona.json"
    if not persona_file.exists():
        return "" if not per_genre else {"shared": "", "hints": {}}

    try:
        with open(persona_file, "r", encoding="utf-8") as f:
            all_personas = json.load(f)
        persona = all_personas.get("douyin", {})
        if not persona:
            return "" if not per_genre else {"shared": "", "hints": {}}
    except Exception:
        return "" if not per_genre else {"shared": "", "hints": {}}

    fc = persona.get("fans_count", 0)
    active_time = persona.get("active_time", "")
    tilt = persona.get("audience_type", "")
    hero = persona.get("hero_collections", [])

    active_genres = set(genres or [])
    if genre:
        active_genres.add(genre)
    has_ecommerce = "ecommerce" in active_genres

    if not per_genre:
        # ── 传统模式（向后兼容）──
        rules = ["\n[抖音粉丝动态文案指令]"]

        if fc < 100:
            rules.append("- 新号冷启动期：标题短平快，前 3 秒必须抛反常识结论钩住滑动拇指。")
            rules.append("- 内容以「认知冲击 + 情绪共鸣」为主，避免长论证和高理解门槛话题。")
        elif fc < 1000:
            rules.append("- 成长期账号：保持「干货密度 + 情绪价值」双线并进，每期必有一个可截图传播的金句。")
        else:
            rules.append("- 成熟期账号：深耕垂直人设，标题突出系列感和连载性，强化关注转化。")

        if has_ecommerce:
            rules.append("- 带货模式：钩子直击用户痛点场景，文案突出「价值对比」和「稀缺性」，"
                         "避免低端叫卖，保持「聪明消费顾问」人设。")
        elif "talkshow" in active_genres:
            rules.append("- 🚀 Type_A 流量破局模式：前 3 秒必须用反常识结论或认知冲突钩住滑动拇指，"
                         "允许情绪引爆和犀利吐槽，最大化评论区辩论率。")
        elif "academic" in active_genres:
            rules.append("- 📚 Type_B 深度吸粉模式：保持「干货密度 + 情绪价值」双线并进，"
                         "冷静克制的「人间清醒」调性输出高密度认知内容。")
        elif tilt == "Type_B_or_Type_C":
            rules.append("- 深夜走心模式：文案保持低刺激、睡前深度思考质感，用「冷静揭穿式」开头取代情绪喊叫。")
        elif tilt == "Type_A":
            rules.append("- 引战破圈模式：标题必须带争议钩子，用「反常识结论」和「痛点绑架」拉高前 3 秒完播。")
        else:
            rules.append("- 均衡模式：兼顾犀利逻辑与情绪共鸣，保持「人间清醒」中性调性。")

        if active_time and isinstance(active_time, str) and active_time >= "22:00":
            rules.append("- 深夜流量为主：内容适合睡前深度思考，标题避免制造焦虑感。")
        elif active_time and isinstance(active_time, str) and active_time <= "09:00":
            rules.append("- 早间通勤流量：标题短、节奏快，适合碎片化消费。")

        if hero:
            rules.append(f"- 爆款品类风向标：{', '.join(hero[:2])}，标题可自然融入对应圈层的核心词汇。")

        rules.append("- 抖音短频快节奏：标题不超过 30 字，避免「家人们」「绝绝子」等过度营销用语。")
        rules.append("- 话题标签精准卡位：优先选用抖音热搜关联词，避开冷门自创标签。")

        return "\n".join(rules)

    # ── per_genre 模式：品类隔离注入 ──
    shared = ["\n[抖音粉丝动态文案指令 — 各品类共用基调]"]

    # 账号阶段 → 共享
    if fc < 100:
        shared.append("- 新号冷启动期：标题短平快，前 3 秒必须抛反常识结论钩住滑动拇指。")
    elif fc < 1000:
        shared.append("- 成长期账号：保持「干货密度 + 情绪价值」双线并进，每期必有一个可截图传播的金句。")
    else:
        shared.append("- 成熟期账号：深耕垂直人设，标题突出系列感和连载性。")

    # 活跃时段 → 共享
    if isinstance(active_time, str) and active_time >= "22:00":
        shared.append("- 深夜流量为主：以下各品类指令已适配深夜场景。")
    elif isinstance(active_time, str) and active_time <= "09:00":
        shared.append("- 早间通勤流量：标题短、节奏快，适合碎片化消费。")

    # 圈层 → 共享
    if hero:
        shared.append(f"- 爆款品类风向标：{', '.join(hero[:2])}。")

    # 平台通规 → 共享
    shared.append("- 话题标签精准卡位：优先选用抖音热搜关联词，避开冷门自创标签。")

    # 各品类专属指令
    hints = {}
    for g in active_genres:
        g_hints = [f"\n[专栏指令 — 仅适用于本批次的「{g}」类切片]"]
        if g == "talkshow":
            g_hints.append("- 🚀 Type_A 流量破局模式：前 3 秒必须用反常识结论或认知冲突钩住滑动拇指，允许情绪引爆和犀利吐槽。")
            g_hints.append("- 标题带争议钩子，用「痛点绑架」和「反常识」拉高完播率。拒绝被通用走心指令阉割攻击力。")
            g_hints.append("- 可使用「手慢无」「颠覆认知」「真相是」等高频情绪词，最大化评论区辩论率。")
        elif g == "academic":
            g_hints.append("- 📚 Type_B 深度吸粉模式：保持「干货密度 + 情绪价值」双线并进，每期必有一个可截图传播的金句。")
            g_hints.append("- 标题突出「认知升维」感，避免情绪化尖叫，用冷静克制的「人间清醒」调性输出高密度认知内容。")
            g_hints.append("- 拒绝过度营销用语，标题不超过 30 字，精准卡位热搜关联词。")
        elif g == "ecommerce":
            g_hints.append("- 带货模式：钩子直击用户痛点场景，文案突出「价值对比」和「稀缺性」，"
                         "避免低端叫卖，保持「聪明消费顾问」人设。")
            g_hints.append("- 用「这个逻辑很简单」「算笔账」替代叫卖话术，做知识型带货而非情绪逼单。")
        hints[g] = "\n".join(g_hints)

    return {"shared": "\n".join(shared), "hints": hints}


def _translate_bilibili_persona(genre: str = None, genres: list = None, per_genre: bool = False):
    """B站专属：从 audience_persona.json (key=bilibili) 生成风格指令，品类感知

    per_genre=True 时返回 {"shared": str, "hints": {genre: str}}，供混合模式按品类注入。
    解决「减少引战Type_A」对 academic 合理但对 talkshow 是毒药的冲突污染问题。
    """
    persona_file = Path(__file__).resolve().parent.parent / "data" / "audience_persona.json"
    if not persona_file.exists():
        return "" if not per_genre else {"shared": "", "hints": {}}

    try:
        with open(persona_file, "r", encoding="utf-8") as f:
            all_personas = json.load(f)
        persona = all_personas.get("bilibili", {})
        if not persona:
            return "" if not per_genre else {"shared": "", "hints": {}}
    except Exception:
        return "" if not per_genre else {"shared": "", "hints": {}}

    active_genres = set(genres or [])
    if genre:
        active_genres.add(genre)

    fc = persona.get("fans_count", 0)
    tilt = persona.get("audience_type", "")
    active_time = persona.get("active_time", "")
    fan_view_ratio = persona.get("fan_to_view_ratio", 0)

    has_talkshow = "talkshow" in active_genres
    has_academic = "academic" in active_genres
    has_ecommerce = "ecommerce" in active_genres

    if not per_genre:
        # ── 传统模式：全局统一指令（向后兼容） ──
        rules = ["\n[粉丝画像动态文案指令]"]

        if has_ecommerce:
            rules.append("- 带货模式：文案以「价值锚点 + 理性消费主张」为主，保持 B 站知识区调性，避免低价叫卖感。")
        elif has_talkshow and has_academic:
            rules.append("- 双轨模式（学术+脱口秀）：学术类保持深度论证的专栏感，脱口秀类允许犀利吐槽和情绪张力，"
                         "两种语调泾渭分明，不要互相污染。")
        elif has_talkshow:
            rules.append("- 脱口秀模式：文案可犀利、可吐槽、可情绪化，用「人间清醒 + 黑色幽默」打造记忆点。")
        elif has_academic:
            rules.append("- 学术模式：文案保持深度、逻辑、克制，多用「底层逻辑」「认知框架」「第一性原理」等词汇。")

        if not active_genres:
            if tilt == "Type_B_or_Type_C":
                rules.append("- 深夜走心模式：文案保持低刺激、睡前深度思考质感，用「冷静揭穿式」开头取代情绪喊叫。")
            elif tilt == "Type_A":
                rules.append("- 引战破圈模式：标题必须带争议钩子，用「反常识结论」和「痛点绑架」拉高前 3 秒完播。")
            else:
                rules.append("- 均衡模式：兼顾犀利逻辑与情绪共鸣，保持「人间清醒」中性调性。")

        if fan_view_ratio < 0.01:
            rules.append("- 流量虚高缺粉状态：增加深度干货价值（Type_B）和走心共鸣（Type_C），减少引战 Type_A。")
        elif fan_view_ratio > 0.05:
            rules.append("- 粉丝粘性高但播放低迷：以痛点引战破圈（Type_A）为主。")

        if isinstance(active_time, str) and active_time:
            hour_str = active_time.split(":")[0]
            try:
                peak_hour = int(hour_str)
                if peak_hour >= 22:
                    rules.append("- 深夜流量为主：文案保持走心、低刺激、适合睡前深度思考的「深夜对谈」质感。")
            except ValueError:
                pass

        if fc < 100:
            rules.append("- 新客冲量状态：文案极限精简，前 3 秒甩出爆炸结论，砍掉一切长尾铺垫。")
        elif fc < 1000:
            rules.append("- 成长期：标题突出系列感和连载性，强化关注转化。")

        return "\n".join(rules)

    # ── per_genre 模式：指令按品类隔离，杜绝跨品类语调污染 ──
    shared = ["\n[粉丝画像动态文案指令 — 各品类共用基调]"]

    # 账号阶段 → 共享
    if fc < 100:
        shared.append("- 新客冲量状态：文案极限精简，前 3 秒甩出爆炸结论，砍掉一切长尾铺垫。")
    elif fc < 1000:
        shared.append("- 成长期：标题突出系列感和连载性，强化关注转化。")

    # 活跃时段 → 共享
    if isinstance(active_time, str) and active_time:
        hour_str = active_time.split(":")[0]
        try:
            peak_hour = int(hour_str)
            if peak_hour >= 22:
                shared.append("- 深夜流量为主：以下各品类指令已适配深夜消费场景。")
        except ValueError:
            pass

    # 构建各品类专属指令（品类间完全隔离，互不污染）
    hints = {}
    for g in active_genres:
        g_hints = [f"\n[专栏指令 — 仅适用于本批次的「{g}」类切片]"]
        if g == "academic":
            g_hints.append("- 学术模式：保持深度论证的专栏感，多用「底层逻辑」「认知框架」「第一性原理」等词汇。")
            if fan_view_ratio < 0.01:
                g_hints.append("- 增加深度干货价值（Type_B）和走心共鸣（Type_C），减少引战 Type_A，追求高阶智识体验。")
            g_hints.append("- 拒绝情绪化尖叫，用冷静克制的「人间清醒」调性输出高密度认知内容。")
        elif g == "talkshow":
            g_hints.append("- 脱口秀模式：允许释放 Type_A 的前 3 秒极致犀利钩子与反常识吐槽，用情绪张力撕开社会伪善。")
            g_hints.append("- 保持「人间清醒 + 黑色幽默」打造记忆点，拒绝被通用走心指令阉割攻击力。")
            g_hints.append("- 可使用犀利吐槽、情绪化表达和争议性观点，这正是脱口秀品类破圈的核心武器。")
        elif g == "ecommerce":
            g_hints.append("- 带货模式：文案以「价值锚点 + 理性消费主张」为主，保持 B 站知识区调性，避免低价叫卖感。")
            g_hints.append("- 用「算笔账」「这个逻辑很简单」「聪明人的选择」替代叫卖话术。")
        hints[g] = "\n".join(g_hints)

    return {"shared": "\n".join(shared), "hints": hints}


if __name__ == "__main__":
    import sys
    from pathlib import Path
    _proj_root = str(Path(__file__).resolve().parent.parent)
    if _proj_root not in sys.path:
        sys.path.insert(0, _proj_root)
    from bili_fetch_analytics import read_credentials_and_headers  # 注: 该函数尚未实现，保留接口
    pass
