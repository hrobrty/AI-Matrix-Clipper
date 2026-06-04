import os
import sys
import json
import sqlite3
import logging
from logging import handlers
import urllib.request
import urllib.parse
from pathlib import Path
from dotenv import load_dotenv
import datetime

load_dotenv()

# 配置日志（同时输出到文件和终端，带时间戳）
_LOG_FILE = Path(__file__).resolve().parent / "logs" / "bili_fetch_analytics.log"
BASE_DIR = Path(__file__).resolve().parent
DB_FILE = BASE_DIR / "data" / "analytics.db"
LAST_FETCH_FILE = BASE_DIR / "data" / "bili_last_fetch_date.json"
CREDENTIAL_FILE = BASE_DIR / "data" / "bili_credentials.json"
FEEDBACK_FILE = BASE_DIR / "data" / "analytics_feedback.json"
_LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S',
    handlers=[
        handlers.RotatingFileHandler(_LOG_FILE, maxBytes=5*1024*1024, backupCount=3, encoding='utf-8'),
        logging.StreamHandler(sys.stdout)
    ]
)
# 替换全局 print 为带时间戳的 logging.info


def _log(msg: str):
    logging.info(msg)


def _check_daily_limit() -> bool:
    """每天最多拉取一次"""
    today = datetime.date.today().isoformat()
    if LAST_FETCH_FILE.exists():
        try:
            data = json.loads(LAST_FETCH_FILE.read_text())
            if data.get("last_fetch_date") == today:
                _log(f"今天({today})已拉取过B站数据，触发单日熔断")
                return False
        except Exception:
            pass
    return True


def _save_fetch_date():
    LAST_FETCH_FILE.parent.mkdir(parents=True, exist_ok=True)
    LAST_FETCH_FILE.write_text(
        json.dumps({"last_fetch_date": datetime.date.today().isoformat()}))


def _write_analytics_feedback():
    """将 B站 数据写入 analytics_feedback.json 供 LLM Few-Shot 使用（合并模式，不覆盖其他平台数据）"""
    try:
        conn = sqlite3.connect(str(DB_FILE), timeout=10)
        cursor = conn.cursor()
        cursor.execute("""
            SELECT dm.segment_id, dm.views, dm.likes, dm.coins, dm.favs, dm.score,
                   s.title, s.genre, s.strategy_type
            FROM daily_metrics dm
            JOIN segments s ON dm.segment_id = s.segment_id
            WHERE dm.record_date = ? AND s.platform_name = 'bilibili'
        """, (datetime.date.today().isoformat(),))
        rows = cursor.fetchall()
        conn.close()

        if not rows:
            return

        feedback = []
        for seg_id, views, likes, coins, favs, score, title, genre, strategy in rows:
            feedback.append({
                "segment_id": seg_id,
                "title": title,
                "genre": genre,
                "strategy_type": strategy,
                "views": views,
                "likes": likes,
                "coins": coins,
                "favs": favs,
                "score": score,
                "platform": "bilibili",
            })

        existing = []
        if FEEDBACK_FILE.exists():
            try:
                existing = json.loads(FEEDBACK_FILE.read_text())
                if not isinstance(existing, list):
                    existing = []
            except Exception:
                existing = []
        # 合并：按 segment_id 去重，保留其他平台数据
        existing_ids = {e.get("segment_id") for e in existing}
        for item in feedback:
            if item["segment_id"] not in existing_ids:
                existing.append(item)
        FEEDBACK_FILE.write_text(json.dumps(existing, ensure_ascii=False, indent=2))
        _log(f"analytics_feedback.json 已更新（+{len(feedback)} 条 B站 记录）")
    except Exception as e:
        _log(f"写入 analytics_feedback.json 失败: {e}")


def _trigger_strategy_optimization():
    """拉完数据后触发完整策略引擎（对齐 SPH 模式）"""
    # 1. 焦点品类同步
    try:
        from ab_test_optimizer import ensure_focus_genre
        genre = ensure_focus_genre("bilibili")
        _log(f"焦点品类: {genre}")
    except Exception as e:
        _log(f"焦点品类同步异常: {e}")

    # 2. 历史封面回填
    try:
        from ab_test_optimizer import backfill_historical_covers
        backfill_historical_covers()
        _log("历史封面回填完成")
    except Exception as e:
        _log(f"封面回填异常: {e}")

    # 3. A/B 测试比例优化
    try:
        from ab_test_optimizer import optimize_ab_test_ratio
        optimize_ab_test_ratio()
        _log("A/B 测试比例优化完成")
    except Exception as e:
        _log(f"A/B 优化异常: {e}")

    # 4. MVT 权重演化
    try:
        from ab_test_optimizer import evolve_mvt_weights
        evolve_mvt_weights()
        _log("MVT 权重演化完成")
    except Exception as e:
        _log(f"MVT 演化异常: {e}")

    # 5. 写入时序反馈缓存
    _write_analytics_feedback()

    # 6. 数据驱动时段推断
    try:
        from utils.strategy_helper import infer_optimal_publish_hour
        persona_file = Path(__file__).resolve().parent / "data" / "audience_persona.json"
        existing = {}
        if persona_file.exists():
            try:
                existing = json.loads(persona_file.read_text())
            except Exception:
                pass
        bi_persona = existing.get("bilibili", {}) if isinstance(existing, dict) else {}
        inferred = infer_optimal_publish_hour("bilibili", log_provider=_log)
        if inferred and inferred != bi_persona.get("active_time"):
            bi_persona["active_time"] = inferred
            existing["bilibili"] = bi_persona
            persona_file.write_text(json.dumps(existing, ensure_ascii=False, indent=2))
            _log(f"⏰ active_time 已更新: {inferred}", "ok")
    except Exception as e:
        _log(f"时段推断异常: {e}")


load_dotenv()

# 清除 HTTPX / bilibili_api 默认读取的系统/用户代理，防止 B站 对 API 请求（如发送评论、弹幕等）进行代理风控拦截 (如抛出 -404 错误)
os.environ.pop("http_proxy", None)
os.environ.pop("https_proxy", None)
os.environ.pop("HTTP_PROXY", None)
os.environ.pop("HTTPS_PROXY", None)

# 文件级常量已在模块顶部定义


def init_db(conn: sqlite3.Connection):
    """确保 SQLite 表结构完整自愈"""
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS videos (
            bvid TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            total_duration REAL,
            upload_time TEXT
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS segments (
            segment_id TEXT PRIMARY KEY,
            bvid TEXT,
            title TEXT,
            cover_slogan TEXT,
            genre TEXT,
            strategy_type TEXT,
            start_time REAL,
            end_time REAL,
            platform_name TEXT,
            FOREIGN KEY (bvid) REFERENCES videos(bvid)
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS daily_metrics (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            segment_id TEXT,
            record_date TEXT NOT NULL,
            views INTEGER,
            likes INTEGER,
            coins INTEGER,
            favs INTEGER,
            danmaku INTEGER,
            score INTEGER,
            FOREIGN KEY (segment_id) REFERENCES segments(segment_id),
            UNIQUE(segment_id, record_date)
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS retention_curves (
            segment_id TEXT PRIMARY KEY,
            bvid TEXT NOT NULL,
            retention_data TEXT, -- 存储秒级存活率百分比 JSON 数组
            three_sec_retention REAL, -- 3秒留存率 %
            full_completion REAL, -- 完播率 %
            max_drop_start REAL, -- 最大流失起点秒数
            max_drop_end REAL, -- 最大流失终点秒数
            max_drop_rate REAL, -- 最大流失比例 %
            FOREIGN KEY (segment_id) REFERENCES segments(segment_id)
        )
    """)

    # 动态扩增现有 videos 表的列（如果不存在的话，保障老数据库自愈平滑升级）
    try:
        cursor.execute(
            "ALTER TABLE videos ADD COLUMN comment_pinned INTEGER DEFAULT 0")
    except Exception:
        pass
    try:
        cursor.execute(
            "ALTER TABLE videos ADD COLUMN danmaku_sent INTEGER DEFAULT 0")
    except Exception:
        pass
    # 动态保障 segments 表的黄金收割列存在
    try:
        from ab_test_optimizer import ensure_db_schema
        ensure_db_schema()
    except Exception:
        for col in ["platform_name", "slogan_comment", "slogan_danmaku", "tags"]:
            try:
                cursor.execute(f"ALTER TABLE segments ADD COLUMN {col} TEXT")
            except Exception:
                pass

    # 建立索引以提升时序查询与数据分析计算效率
    try:
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_metrics_seg_date ON daily_metrics(segment_id, record_date)")
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_retention_bvid ON retention_curves(bvid)")
    except Exception:
        pass

    conn.commit()


def fetch_single_retention(bvid, sessdata, bili_jct, ssl_context, global_proxy=None) -> list[float]:
    """
    拉取单视频秒级观众留存曲线
    """
    url = f"https://member.bilibili.com/x/web/archive/stat/retention?bvid={bvid}"
    headers = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Referer": "https://member.bilibili.com/platform/home",
        "Cookie": f"SESSDATA={sessdata}; bili_jct={bili_jct}"
    }

    req = urllib.request.Request(url, headers=headers)

    try:
        # 复用全局安装的代理 opener，与主函数模式一致（避免 HTTPSHandler+ProxyHandler 冲突）
        with urllib.request.urlopen(req, timeout=5, context=ssl_context) as response:
            res = json.loads(response.read().decode('utf-8'))

        if res.get("code") == 0:
            data = res.get("data", {})
            points = data.get("points") or data.get("list") or []
            if isinstance(points, list):
                processed_points = []
                for p in points:
                    try:
                        val = float(p)
                        if val > 100.0:  # 兼容 B站 千分比格式，自动转换为百分比
                            val = val / 10.0
                        processed_points.append(round(val, 2))
                    except Exception:
                        pass
                return processed_points
        else:
            logging.warning(f"  ⚠️ [{bvid}] 留存 API 返回异常: code={res.get('code')} msg={res.get('message', '')}")
    except Exception as e:
        logging.warning(f"  ⚠️ [{bvid}] 留存曲线拉取失败: {type(e).__name__}: {e}")
        pass
    return []


def analyze_retention_curve(points: list[float]) -> dict:
    """
    分析秒级留存率曲线点，计算核心商业指标：
    1. 3秒留存率 (three_sec_retention)
    2. 完播率 (full_completion)
    3. 找出跌幅最惨烈的 3 秒滑动流失窗口 (max_drop_start, max_drop_end, max_drop_rate)
    """
    if not points or len(points) == 0:
        return {
            "three_sec": 0.0,
            "completion": 0.0,
            "drop_start": 0.0,
            "drop_end": 0.0,
            "drop_rate": 0.0
        }

    three_sec = points[3] if len(points) > 3 else points[-1]
    completion = points[-1]

    max_drop = 0.0
    drop_start = 0
    drop_end = 0

    window_size = 3
    if len(points) > window_size:
        for i in range(len(points) - window_size):
            start_val = points[i]
            end_val = points[i + window_size]
            drop = start_val - end_val
            if drop > max_drop:
                max_drop = drop
                drop_start = i
                drop_end = i + window_size

    return {
        "three_sec": float(three_sec),
        "completion": float(completion),
        "drop_start": float(drop_start),
        "drop_end": float(drop_end),
        "drop_rate": float(max_drop)
    }


def register_dropout_words(title: str, drop_start: float, drop_end: float):
    """
    扫描 clips/ 目录下的元数据，定位该切片高流失区间内的具体转录词汇，
    并将其实时增量注册进 data/banned_words_registry.json，用于未来剪辑时物理消音
    """
    clips_dir = Path(__file__).resolve().parent / "clips"
    if not clips_dir.exists():
        return

    registry_file = Path(__file__).resolve().parent / \
        "data" / "banned_words_registry.json"
    registry_file.parent.mkdir(parents=True, exist_ok=True)

    # 扫描所有 clips_info.json
    for info_file in clips_dir.rglob("clips_info.json"):
        try:
            with open(info_file, "r", encoding="utf-8") as f:
                metadata = json.load(f)

            segments = metadata.get("segments", [])
            words_data = metadata.get("words_data", [])

            # 定位标题匹配 hometown segment 原始物理起点
            matched_seg = None
            for seg in segments:
                if seg.get("title") == title or title in seg.get("title", ""):
                    matched_seg = seg
                    break

            if matched_seg and words_data:
                seg_start = matched_seg.get("start", 0.0)
                # 计算高流失区间的绝对秒数边界
                abs_drop_start = seg_start + drop_start
                abs_drop_end = seg_start + drop_end

                # 筛选落入流失区间内的具体转录词
                dropout_words = []
                for w in words_data:
                    w_start = w.get("start", 0.0)
                    w_end = w.get("end", 0.0)
                    word = w.get("word", "").strip()

                    if w_start >= abs_drop_start and w_end <= abs_drop_end:
                        if len(word) >= 2 and len(word) <= 6:
                            dropout_words.append(word)

                if dropout_words:
                    # 增量读取与合并注册表
                    banned_list = []
                    if registry_file.exists():
                        try:
                            with open(registry_file, "r", encoding="utf-8") as rf:
                                banned_list = json.load(rf)
                        except Exception:
                            pass

                    # 合并去重
                    updated_banned = list(set(banned_list + dropout_words))
                    with open(registry_file, "w", encoding="utf-8") as wf:
                        json.dump(updated_banned, wf,
                                  ensure_ascii=False, indent=2)
                    logging.info(
                        f"  🎯 [物理流失自愈激活] 抓取到爆跌 3 秒区间 ({int(drop_start)}s-{int(drop_end)}s)，已自动将流失热词 {dropout_words} 注册进 banned_words_registry.json！")
                    return
        except Exception:
            pass


def run_async_task(coro):
    """同步环境下安全驱动异步事件循环助手（线程隔离避免 loop already running）"""
    import asyncio
    import threading

    result = None
    exception = None

    def _runner():
        nonlocal result, exception
        try:
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            result = loop.run_until_complete(coro)
        except Exception as e:
            exception = e
        finally:
            loop.close()

    t = threading.Thread(target=_runner)
    t.start()
    t.join()

    if exception:
        raise exception
    return result


def auto_post_interaction(bvid: str, title: str, sessdata: str, bili_jct: str, conn: sqlite3.Connection):
    """
    V6.0 全自动交互收割机：
    1. 为新发布上线视频自动抢发一条诱导性的置顶评论（一键三连+关注引导）
    2. 为新发布上线视频在第 3.0 秒自动发射一条官方高亮弹幕（长按点赞三连引导）
    """
    cursor = conn.cursor()

    # 检查交互状态，避免对已收割视频重复刷接口引发风控
    cursor.execute(
        "SELECT comment_pinned, danmaku_sent FROM videos WHERE bvid = ?", (bvid,))
    row = cursor.fetchone()
    comment_pinned = row[0] if row and row[0] is not None else 0
    danmaku_sent = row[1] if row and row[1] is not None else 0

    if comment_pinned and danmaku_sent:
        return

    try:
        from bilibili_api import Credential, comment, Danmaku
        from bilibili_api.video import Video, bvid2aid

        credential = Credential(sessdata=sessdata, bili_jct=bili_jct)
        aid = bvid2aid(bvid)

        # 查询 segments 表中是否有本集专属预生成的黄金收割内容（slogan_comment, slogan_danmaku）
        cursor.execute(
            "SELECT slogan_comment, slogan_danmaku FROM segments WHERE bvid = ?", (bvid,))
        s_row = cursor.fetchone()
        db_comment = s_row[0] if s_row and s_row[0] else None
        db_danmaku = s_row[1] if s_row and s_row[1] else None

        # 1. 抢发并置顶诱导性评论
        if not comment_pinned:
            logging.info(f"   🚀 [自动交互激活] 正在为 [{title[:8]}...] 抢发首位高转化置顶评论...")
            if db_comment:
                comment_text = db_comment
                logging.info(
                    "   🔥 [神评锁定] 检测到 SQLite 离线预生成的黄金置顶神评，启动高纯度性价比收割方案！")
            else:
                comment_text = (
                    f"💡 一键三连+关注，UP主下期给你带来关于《{title}》更深度的两性吸引底层解构！\n"
                    "如果你正深受做题家精神内耗的折磨，或者想彻底拿捏高段位两性吸引，请持续锁定本系列！"
                )

            async def do_comment():
                res = await comment.send_comment(
                    text=comment_text,
                    oid=aid,
                    type_=comment.CommentResourceType.VIDEO,
                    credential=credential
                )
                rpid = res.get("rpid")
                if rpid:
                    c_obj = comment.Comment(
                        oid=aid,
                        type_=comment.CommentResourceType.VIDEO,
                        rpid=rpid,
                        credential=credential
                    )
                    await c_obj.pin(status=True)
                    return True
                return False

            try:
                success = run_async_task(do_comment())
                if success:
                    logging.info(f"   📌 [置顶评论完成] 成功锁定首发置顶位置！")
            except Exception as comment_err:
                logging.info(f"   ❌ [置顶评论失败] 错误信息: {comment_err}")
            finally:
                # 无论成功或遭遇任何接口异常，均立即强制标记为已执行，确保单次幂等性，绝不重复调用评论API
                cursor.execute(
                    "UPDATE videos SET comment_pinned = 1 WHERE bvid = ?", (bvid,))
                conn.commit()

        # 2. 精确发射黄金 3.0s 官方引导弹幕
        if not danmaku_sent:
            logging.info(
                f"   🚀 [自动交互激活] 正在为 [{title[:8]}...] 抢打 3.0s 官方引导弹幕...")

            if db_danmaku:
                danmaku_text = db_danmaku
                logging.info("   🔥 [弹幕锁定] 检测到 SQLite 离线预生成的黄金共鸣弹幕，极高共鸣诱导三连！")
            else:
                danmaku_text = f"💡 长按点赞三连支持UP，解锁《{title[:10]}...》的后续干货！"

            async def do_danmaku():
                video_obj = Video(bvid=bvid, credential=credential)
                cid = await video_obj.get_cid(0)
                if cid:
                    dm = Danmaku(
                        text=danmaku_text,
                        dm_time=3.0,
                        color="ff0000",
                        font_size=25
                    )
                    await video_obj.send_danmaku(danmaku=dm, cid=cid)
                    return True
                return False

            try:
                success = run_async_task(do_danmaku())
                if success:
                    logging.info(f"   🎯 [黄金弹幕发射成功] 精确对齐 3.0s 黄金节奏点！")
            except Exception as dm_err:
                logging.info(f"   ❌ [黄金弹幕发射失败] 错误信息: {dm_err}")
            finally:
                # 无论成功或遭遇 any 接口异常，均强制标记为已执行，避免重复调用弹幕 API
                cursor.execute(
                    "UPDATE videos SET danmaku_sent = 1 WHERE bvid = ?", (bvid,))
                conn.commit()

    except Exception as e:
        logging.info(f"   ❌ [自动交互收割全局异常] bvid={bvid}: {e}")


def calculate_trend_metrics(cursor, seg_id: str, today_views: int, today_score: float, pub_date_str: str) -> dict:
    """
    根据 SQLite daily_metrics 快照时序库与发布时间，计算中长期时序趋势指标：
    1. 7日滚动播放增量 (delta_views_7d)
    2. 14日滚动播放增量 (delta_views_14d)
    3. 新片曝光平滑补偿（以实际发布天数为分母折算 7 日均值，防止新片被老片累积优势压死）
    4. 导出中长期综合趋势得分 (trend_score)
    """
    # 查找历史最早的快照记录
    cursor.execute("""
        SELECT views, score, record_date 
        FROM daily_metrics 
        WHERE segment_id = ? 
        ORDER BY record_date ASC 
        LIMIT 1
    """, (seg_id,))
    earliest = cursor.fetchone()

    # 计算当前从发布到今天的天数差
    from datetime import datetime
    today_dt = datetime.now()
    try:
        pub_dt = datetime.strptime(pub_date_str, "%Y-%m-%d")
    except Exception:
        pub_dt = today_dt

    days_online = max(1, (today_dt - pub_dt).days)

    # 查找 7 天前（即 record_date <= today - 7）最近的一条记录
    cursor.execute("""
        SELECT views, score 
        FROM daily_metrics 
        WHERE segment_id = ? 
          AND record_date <= date('now', 'localtime', '-7 days')
        ORDER BY record_date DESC 
        LIMIT 1
    """, (seg_id,))
    row_7d = cursor.fetchone()

    # 查找 14 天前最近的一条记录
    cursor.execute("""
        SELECT views, score 
        FROM daily_metrics 
        WHERE segment_id = ? 
          AND record_date <= date('now', 'localtime', '-14 days')
        ORDER BY record_date DESC 
        LIMIT 1
    """, (seg_id,))
    row_14d = cursor.fetchone()

    import math

    # 对数衰减平滑补偿系数
    log_damp = 1.0 / math.log(days_online + 1.5)

    # 7日增长算力
    if row_7d:
        v_7d = max(0, today_views - row_7d[0])
        s_7d = max(0.0, today_score - row_7d[1])
    else:
        # 新片或首日跑数无前序快照，采用“对数衰减平滑补偿算法”映射到 7 天等效值，防止冷启动数值脉冲尖峰
        v_7d = max(0, int((today_views / days_online * 7) * log_damp))
        s_7d = max(0.0, (today_score / days_online * 7) * log_damp)

    # 14日增长算力
    if row_14d:
        v_14d = max(0, today_views - row_14d[0])
        s_14d = max(0.0, today_score - row_14d[1])
    else:
        v_14d = max(0, int((today_views / days_online * 14) * log_damp))
        s_14d = max(0.0, (today_score / days_online * 14) * log_damp)

    # 中长期综合趋势得分 (结合 7日增速 60% 与 14日增速 40%)
    trend_score = s_7d * 0.6 + s_14d * 0.4

    return {
        "views_7d": v_7d,
        "views_14d": v_14d,
        "trend_score": round(trend_score, 1),
        "days_online": days_online
    }


def run_bilibili_analytics():
    if not _check_daily_limit():
        return

    today_str = datetime.date.today().isoformat()

    logging.info("⏳ 正在读取 B站 登录凭证...")
    if not CREDENTIAL_FILE.exists():
        logging.info(
            "❌ 未找到 B站 凭证文件 bili_credentials.json，请先运行 bili_uploader.py 进行登录！")
        return

    try:
        with open(CREDENTIAL_FILE, "r", encoding="utf-8") as f:
            cookies = json.load(f)
    except Exception as e:
        logging.info(f"❌ 读取凭证文件失败: {e}")
        return

    sessdata = cookies.get("sessdata")
    bili_jct = cookies.get("bili_jct")

    if not sessdata or not bili_jct:
        logging.info("❌ 凭证中缺少 sessdata 或 bili_jct，请重新登录！")
        return

    # 初始化本地 SQLite 数据库
    DB_FILE.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_FILE)
    init_db(conn)
    cursor = conn.cursor()

    # 构造请求
    url = "https://member.bilibili.com/x/web/archives?status=pubed&pn=1&ps=30&coop=1"
    headers = {
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Referer": "https://member.bilibili.com/platform/upload-manager/depot",
        "Cookie": f"SESSDATA={sessdata}; bili_jct={bili_jct}"
    }

    global_proxy = os.getenv("GLOBAL_PROXY")
    req = urllib.request.Request(url, headers=headers)

    import ssl
    ssl_context = ssl._create_unverified_context()

    res_data = None

    if global_proxy:
        logging.info(f"🌐 尝试使用全局代理连接: {global_proxy}")
        try:
            proxy_handler = urllib.request.ProxyHandler(
                {'http': global_proxy, 'https': global_proxy})
            opener = urllib.request.build_opener(proxy_handler)
            urllib.request.install_opener(opener)
            with urllib.request.urlopen(req, timeout=10, context=ssl_context) as response:
                res_data = json.loads(response.read().decode('utf-8'))
            logging.info("✓ 代理连接成功！")
        except Exception as e:
            logging.info(f"⚠️ 代理连接失败 ({e})，正在自动切换为【直连模式】重试...")

    if res_data is None:
        try:
            opener = urllib.request.build_opener()
            urllib.request.install_opener(opener)
            with urllib.request.urlopen(req, timeout=10, context=ssl_context) as response:
                res_data = json.loads(response.read().decode('utf-8'))
            logging.info("✓ 直连模式连接成功！")
        except Exception as e:
            logging.info(f"❌ 终端直连连接亦失败: {e}")
            conn.close()
            return

    try:
        if res_data.get("code") != 0:
            logging.info(
                f"❌ 接口请求失败，B站错误代码: {res_data.get('code')}, 消息: {res_data.get('message')}")
            conn.close()
            return

        archives = res_data.get("data", {}).get("arc_audits", [])
        if not archives:
            logging.info("📭 创作者中心暂未发现已发布视频的数据。")
            conn.close()
            return

        today_str = datetime.date.today().isoformat()
        analytics_list = []

        for arc in archives:
            stat = arc.get("stat", {})
            archive_info = arc.get("Archive") or arc.get("archive") or {}
            title = archive_info.get("title", "").strip()
            bvid = archive_info.get("bvid", "")

            # 数据指标
            # B站 API 字段更新：原来是 click，现在改成了 view
            views = stat.get("view", stat.get("click", 0))
            likes = stat.get("like", 0)
            coins = stat.get("coin", 0)
            favs = stat.get("fav", 0)
            danmaku = stat.get("dm", 0)
            comments = stat.get("reply", 0)
            shares = stat.get("share", 0)

            # V6.0 情感共鸣综合得分：转发乘15，收藏乘8，评论乘5，点赞乘3，打造强社交裂变指数
            engagement_score = views + likes * 3 + comments * 5 + favs * 8 + shares * 15

            # 解析实际发布日期 (ctime / pubdate UNIX 时间戳转换)
            pub_timestamp = archive_info.get("pubdate") or archive_info.get(
                "ctime") or archive_info.get("senddate") or archive_info.get("pub_time")
            pub_date_str = None
            if pub_timestamp:
                try:
                    import datetime as dt_module
                    pub_date_str = dt_module.datetime.fromtimestamp(
                        int(pub_timestamp)).strftime("%Y-%m-%d")
                except Exception:
                    pass
            if not pub_date_str:
                pub_date_str = today_str

            # 1. 查找并匹配本地 segment
            cursor.execute("""
                SELECT segment_id, genre, strategy_type 
                FROM segments 
                WHERE title = ? 
                   OR ? LIKE '%' || title || '%' 
                   OR title LIKE '%' || ? || '%'
                LIMIT 1
            """, (title, title, title))
            row = cursor.fetchone()

            if row:
                seg_id, genre, strategy_type = row
                cursor.execute(
                    "UPDATE segments SET bvid = ? WHERE segment_id = ?", (bvid, seg_id))
            else:
                seg_id = f"auto_{bvid}"
                genre = "academic"
                strategy_type = "Type_A"
                cursor.execute("""
                    INSERT OR IGNORE INTO segments 
                    (segment_id, bvid, title, cover_slogan, genre, strategy_type, start_time, end_time)
                    VALUES (?, ?, ?, ?, ?, ?, 0.0, 0.0)
                """, (seg_id, bvid, title, "", genre, strategy_type))

            # 2. 确保在 videos 表中建立主入口并记录真实发布日期
            cursor.execute("""
                INSERT OR REPLACE INTO videos (bvid, title, total_duration, upload_time)
                VALUES (?, ?, ?, ?)
            """, (bvid, title, 0.0, pub_date_str))

            # 3. 记录今日快照数据到 daily_metrics 表
            cursor.execute(
                "DELETE FROM daily_metrics WHERE segment_id = ? AND record_date = ?", (seg_id, today_str))
            cursor.execute("""
                INSERT INTO daily_metrics 
                (segment_id, record_date, views, likes, coins, favs, danmaku, score)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (seg_id, today_str, views, likes, coins, favs, danmaku, engagement_score))

            # 3.5 计算中长期时序趋势指标与平滑趋势得分
            trend_info = calculate_trend_metrics(
                cursor, seg_id, views, engagement_score, pub_date_str)

            # 4. 实时抓取秒级留存率曲线并分析
            retention_points = []
            if bvid:
                logging.info(f"  ⏱️ 正在获取 [{title[:12]}...] 的秒级观众完播留存曲线...")
                retention_points = fetch_single_retention(
                    bvid, sessdata, bili_jct, ssl_context, global_proxy)

            three_sec_ret = None
            full_comp = None
            drop_start = None
            drop_end = None
            drop_rate = None

            if retention_points:
                analysis_res = analyze_retention_curve(retention_points)
                three_sec_ret = analysis_res["three_sec"]
                full_comp = analysis_res["completion"]
                drop_start = analysis_res["drop_start"]
                drop_end = analysis_res["drop_end"]
                drop_rate = analysis_res["drop_rate"]

                # 写入 retention_curves 表
                cursor.execute("""
                    INSERT OR REPLACE INTO retention_curves 
                    (segment_id, bvid, retention_data, three_sec_retention, full_completion, max_drop_start, max_drop_end, max_drop_rate)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    seg_id,
                    bvid,
                    json.dumps(retention_points),
                    three_sec_ret,
                    full_comp,
                    drop_start,
                    drop_end,
                    drop_rate
                ))

                # 🚨 静音物理规避算法自愈闭环：当秒级流失率 >= 10% 时，自动提取高流失区间的转录词汇，注入消音列表
                if drop_rate >= 10.0:
                    try:
                        register_dropout_words(title, drop_start, drop_end)
                    except Exception as drop_e:
                        logging.info(f"  ⚠️ 提取流失词汇失败: {drop_e}")

            analytics_list.append({
                "bvid": bvid,
                "title": title,
                "views": views,
                "likes": likes,
                "coins": coins,
                "favs": favs,
                "danmaku": danmaku,
                "score": engagement_score,
                "trend_score": trend_info["trend_score"],
                "views_growth_7d": trend_info["views_7d"],
                "views_growth_14d": trend_info["views_14d"],
                "days_online": trend_info["days_online"],
                "genre": genre,
                "strategy_type": strategy_type,
                "retention": {
                    "three_sec_retention": f"{three_sec_ret:.1f}%" if three_sec_ret is not None else "暂无数据",
                    "full_completion": f"{full_comp:.1f}%" if full_comp is not None else "暂无数据",
                    "max_drop_interval": f"{int(drop_start)}s-{int(drop_end)}s" if drop_start is not None else "暂无数据",
                    "max_drop_rate": f"{drop_rate:.1f}%" if drop_rate is not None else "暂无数据"
                } if retention_points else None
            })

        conn.commit()

        # 🚨 时序战略升级：按中长期综合趋势得分排序，实现对近期增长和中长线红利的精准捕获
        analytics_list.sort(key=lambda x: x["trend_score"], reverse=True)

        # 🚨 V6.0 交互收割引擎：仅针对中长线趋势热度最高的 Top 5 切片执行评论与弹幕操作，杜绝批量接口调用被判定为刷屏并触发现网风控
        logging.info("\n⚡ [黄金收割引擎] 正在为中长期综合趋势 Top 5 的高热度切片自动部署黄金互动组件...")
        import time
        # 只取前 5 个最高热度公开视频
        for a in analytics_list[:5]:
            bvid = a["bvid"]
            title = a["title"]
            if bvid:
                # 执行首发置顶评论与弹幕
                auto_post_interaction(bvid, title, sessdata, bili_jct, conn)
                # 留出 10 秒防频防刷时间间隔，规避 B站 WBI 动态签名及批量投稿频率限制
                time.sleep(10)

        # 5. 生成轻量化 JSON 物理缓存 (Materialized View)，供大模型 Few-Shot 秒速载入
        _write_analytics_feedback()

        logging.info(f"\n🎉 成功拉取并分析 {len(analytics_list)} 个切片的数据反馈！")
        logging.info(f"💾 数据已成功同步至本地 SQLite 数据库: {DB_FILE.name}")
        logging.info(f"💾 高效 Few-Shot 提示词缓存已导出: {FEEDBACK_FILE.name}")

        # 联动更新历史时序备用库
        update_history_database(analytics_list)

        # 生成动态粉丝画像引擎（每 7 天更新一次，平台数据按周刷新）
        try:
            persona_file = Path(__file__).resolve().parent / "data" / "audience_persona.json"
            should_fetch = True
            if persona_file.exists():
                try:
                    mtime = persona_file.stat().st_mtime
                    if (time.time() - mtime) < 7 * 24 * 3600:
                        should_fetch = False
                        logging.info("⚡ 粉丝画像在7天保鲜期内，跳过拉取。")
                except Exception:
                    pass
            if should_fetch:
                from analytics.persona_engine import generate_audience_persona
                import ssl as _ssl
                nav_req = urllib.request.Request(
                    "https://api.bilibili.com/x/web-interface/nav", headers=headers)
                nav_ctx = _ssl._create_unverified_context()
                with urllib.request.urlopen(nav_req, timeout=10, context=nav_ctx) as nav_res:
                    nav_data = json.loads(nav_res.read().decode('utf-8'))
                    uid = str(nav_data['data']['mid'])
                    generate_audience_persona(uid, sessdata, bili_jct, conn)
        except Exception as e:
            logging.info(f"⚠️ 动态粉丝画像生成失败: {e}")

        # 记录今天成功拉取的时间戳，防止单日多次重复运行触发风控
        _save_fetch_date()

        # 打印爆款与扑街前三预览
        logging.info("\n📈 【中长线趋势爆款切片 Top 3】")
        for i, a in enumerate(analytics_list[:3]):
            ret_str = ""
            if a.get("retention"):
                ret_str = f" | 3秒留存: {a['retention']['three_sec_retention']} | 完播: {a['retention']['full_completion']}"
            logging.info(
                f"  {i+1}. {a['title']} [{a['strategy_type']}] (7天新增播放: {a['views_growth_7d']} | 趋势得分: {a['trend_score']} | 累计总播放: {a['views']}{ret_str})")
        if len(analytics_list) > 3:
            logging.info("\n📉 【表现平淡 Bottom 3】")
            for i, a in enumerate(analytics_list[-3:]):
                ret_str = ""
                if a.get("retention"):
                    ret_str = f" | 3秒留存: {a['retention']['three_sec_retention']} | 完播: {a['retention']['full_completion']}"
                logging.info(
                    f"  {i+1}. {a['title']} [{a['strategy_type']}] (7天新增播放: {a['views_growth_7d']} | 趋势得分: {a['trend_score']} | 累计总播放: {a['views']}{ret_str})")

    except Exception as e:
        logging.info(f"❌ 拉取反馈数据发生异常: {e}")
        import traceback
        traceback.print_exc()
    finally:
        conn.close()

    # 🚨 [闭环自适应 A/B 测试与 MVT 优化器挂载点 + 焦点品类同步]
    _trigger_strategy_optimization()


def update_history_database(current_analytics: list):
    """更新 YYYY-MM-DD 历史时间序列数据库，保留最近 90 天"""
    history_file = Path(__file__).resolve().parent / "data" / "analytics_history.json"
    history_file.parent.mkdir(parents=True, exist_ok=True)
    history = {}

    if history_file.exists():
        try:
            with open(history_file, "r", encoding="utf-8") as f:
                history = json.load(f)
        except Exception:
            pass

    today_str = datetime.date.today().isoformat()

    for item in current_analytics:
        bvid = item["bvid"]
        if bvid not in history:
            history[bvid] = {
                "title": item["title"],
                "snapshots": []
            }

        snapshots = history[bvid]["snapshots"]
        history[bvid]["snapshots"] = [
            s for s in snapshots if s.get("date") != today_str]

        history[bvid]["snapshots"].append({
            "date": today_str,
            "views": item["views"],
            "likes": item["likes"],
            "coins": item["coins"],
            "favs": item["favs"],
            "danmaku": item["danmaku"],
            "score": item["score"]
        })

        history[bvid]["snapshots"] = history[bvid]["snapshots"][-90:]

    try:
        with open(history_file, "w", encoding="utf-8") as f:
            json.dump(history, f, ensure_ascii=False, indent=2)
        logging.info(f"💾 时间序列历史 JSON 已同步更新: {history_file.name}")
    except Exception as e:
        logging.info(f"⚠️ 历史 JSON 更新失败: {e}")


if __name__ == "__main__":
    run_bilibili_analytics()
