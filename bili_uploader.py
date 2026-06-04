#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
bili_uploader.py
自动化将 clips 文件夹中的切片与封面上传至 B站，支持自动扫码登录与定时发布
依赖项：pip install bilibili-api-python qrcode
"""

import os
from dotenv import load_dotenv

# 加载 .env 环境变量，但 B站 属于国内原生高速服务，强制清空代理以防握手失败
load_dotenv()
os.environ.pop("HTTP_PROXY", None)
os.environ.pop("HTTPS_PROXY", None)
os.environ.pop("ALL_PROXY", None)
os.environ.pop("http_proxy", None)
os.environ.pop("https_proxy", None)
os.environ.pop("all_proxy", None)

import sys
import json
import time
import datetime
import asyncio
import logging
from pathlib import Path
from utils.strategy_helper import get_strategy_manager, FALLBACK_HOURS
from utils.cleanup import run_cleanup

try:
    from bilibili_api import Credential, video_uploader as video_up
    from bilibili_api.login_v2 import QrCodeLogin, QrCodeLoginEvents
    import qrcode
except ImportError:
    print("❌ 缺少依赖库，请先安装：pip install bilibili-api-python qrcode")
    sys.exit(1)

# ================= B站发稿参数配置 =================
CLIPS_DIR = Path(__file__).resolve().parent / "videos" / "clips"
CREDENTIAL_FILE = Path(__file__).resolve().parent / "data" / "bili_credentials.json"
CREDENTIAL_FILE.parent.mkdir(parents=True, exist_ok=True)
UPLOAD_HISTORY_FILE = Path(__file__).resolve().parent / "data" / "upload_history.json" # 自动生成的已上传记录文件
LOG_FILE = Path(__file__).resolve().parent / "logs" / "bili_uploader.log"            # 自动生成的日志文件
LOG_FILE.parent.mkdir(parents=True, exist_ok=True)

# 配置日志记录器
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    handlers=[
        logging.handlers.RotatingFileHandler(LOG_FILE, maxBytes=5*1024*1024, backupCount=3, encoding='utf-8'),
        logging.StreamHandler(sys.stdout)
    ]
)

MAX_UPLOAD_PER_RUN = 4           # 🚨 测试阶段限制：每次运行脚本最多只传 1 个切片，填 0 则全量发车

# ------------------- 审核状态监控 -------------------
AUDIT_FAILURES_FILE = Path(__file__).resolve().parent / "data" / "audit_failures.json"
AUDIT_FAILURES_FILE.parent.mkdir(parents=True, exist_ok=True)

def _extract_bvid(path: str):
    """从文件路径中正则提取 BV 号，不依赖文件名格式。"""
    import re
    m = re.search(r'BV[0-9A-Za-z]{10}', str(path))
    return m.group(0) if m else None


async def check_audit_status(video_path: str, title: str):
    """查询 B 站视频审核状态，若审核失败写入记录用于自动补档"""
    try:
        bvid = _extract_bvid(video_path)
        if bvid is None:
            return
        info = await video_up.VideoInfo(bvid).get_info()
        state = info.get("state")
        if state == -2:  # -2 表示审核失败（实际依据 API）
            await record_audit_failure(video_path, title, "审核失败")
    except Exception as e:
        logging.warning(f"⚠️ 检查审核状态出错: {e}")

async def record_audit_failure(video_path: str, title: str, reason: str):
    """写入 audit_failures.json，记录重试次数供自动补档换标题"""
    try:
        failures = []
        if AUDIT_FAILURES_FILE.exists():
            with open(AUDIT_FAILURES_FILE, "r", encoding="utf-8") as f:
                failures = json.load(f)

        # 检查是否已有该视频的失败记录，递增重试次数
        existing = next((item for item in failures if item["video_path"] == video_path), None)
        if existing:
            existing["retry_count"] = existing.get("retry_count", 1) + 1
            existing["reason"] = reason
            existing["timestamp"] = int(time.time())
            logging.info(f"📋 审核再次失败 (第{existing['retry_count']}次): {title}")
        else:
            failures.append({
                "video_path": video_path,
                "title": title,
                "reason": reason,
                "retry_count": 1,
                "timestamp": int(time.time())
            })
            logging.info(f"📋 记录审核失败视频用于自动补档: {title}")

        with open(AUDIT_FAILURES_FILE, "w", encoding="utf-8") as f:
            json.dump(failures, f, ensure_ascii=False, indent=2)
    except Exception as e:
        logging.error(f"❌ 写入 audit_failures 失败: {e}")

MAX_RETRY_COUNT = 3

async def _generate_alternative_title(original_title: str, reason: str = "审核失败",
                                       transcript: str = "") -> str:
    """通过 Stage 3 合规模块生成替代标题，可传入转录文本辅助诊断违规根因"""
    try:
        from llm.llm_processor import call_llm_with_fallback

        # 读取本地历史风控词作为参考
        banned_words = []
        banned_file = Path(__file__).resolve().parent / "data" / "banned_words_registry.json"
        if banned_file.exists():
            try:
                with open(banned_file, "r") as f:
                    banned_words = json.load(f)
                if isinstance(banned_words, dict):
                    banned_words = list(banned_words.keys())
            except Exception:
                pass

        transcript_hint = ""
        if transcript:
            # 截取前 500 字避免 token 浪费
            transcript_hint = (
                f"\n【视频语音转录文本（前500字）】: {transcript[:500]}\n"
                "请根据转录内容判断：是标题问题还是视频内说了敏感词导致审核失败。"
                "如果是视频内容问题，请生成更中性、更学术化的标题来降低审核风险。"
            )

        system_prompt = (
            "你是一个短视频平台的合规运营专家。\n"
            f"原标题因为「{reason}」被审核打回。\n"
            f"已知历史风控敏感词: {banned_words[:20] if banned_words else '无'}\n"
            f"{transcript_hint}\n"
            "请生成 3 个替换标题，要求：\n"
            "1. 保留原意但更换表达方式，用中性、学术化的词汇平替可能触发的敏感词\n"
            "2. 保持爆款网感，情绪张力不衰减\n"
            "3. 严格遵守平台内容安全规范\n"
            "返回 JSON 格式: {\"titles\": [\"标题1\", \"标题2\", \"标题3\"]}"
        )
        result = call_llm_with_fallback(
            slot_name="stage3_compliance",
            system_prompt=system_prompt,
            user_prompt=f"原标题: {original_title}",
            task_name="补档标题生成",
            max_tokens=1024,
        )
        if isinstance(result, dict) and "titles" in result:
            return result["titles"][0]
        return original_title + "（补档）"
    except Exception as e:
        logging.warning(f"⚠️ 替代标题生成失败，使用默认后缀: {e}")
        return original_title + "（补档）"

async def get_audit_retry_tasks() -> list:
    """检查 audit_failures.json，为每个失败视频生成替代标题并返回补档任务"""
    if not AUDIT_FAILURES_FILE.exists():
        return []
    try:
        with open(AUDIT_FAILURES_FILE, "r", encoding="utf-8") as f:
            failures = json.load(f)
    except Exception:
        return []

    retry_tasks = []
    exceeded = []

    for item in failures:
        retry_count = item.get("retry_count", 1)

        # 超过最大重试次数，标记为需人工介入
        if retry_count > MAX_RETRY_COUNT:
            logging.warning(
                f"🚫 [{Path(item['video_path']).name}] 已重试 {retry_count} 次仍失败，"
                f"请人工检查: {item['title']}"
            )
            exceeded.append(item)
            continue

        # 核心防崩溃补丁：检查物理文件是否已被用户手动删除
        try:
            from utils.matrix_engine_isolation import find_cover_for_video as _fc
        except ImportError:
            _fc = None
        _cover_check = _fc(Path(item["video_path"]), seq_num=item.get("seq")) if _fc else Path(item["video_path"]).with_suffix(".jpg")
        if not Path(item["video_path"]).exists() or (_cover_check is None):
            logging.warning(f"🚫 补档视频或封面已被物理删除，自动废弃补档任务: {item['video_path']}")
            continue

        # 生成替代标题（第2次起换标题），传入转录文本辅助 LLM 诊断
        new_title = item["title"]
        if retry_count > 1:
            transcript = ""
            try:
                clip_dir = Path(item["video_path"]).parent
                analysis_file = clip_dir / "analysis.json"
                if analysis_file.exists():
                    with open(analysis_file, "r") as f:
                        analysis = json.load(f)
                    transcript = analysis.get("transcript", "")
            except Exception:
                pass
            new_title = await _generate_alternative_title(
                item["title"], item.get("reason", "审核失败"), transcript=transcript)
            logging.info(f"🔄 补档换标题 [{retry_count}/{MAX_RETRY_COUNT}]: {item['title']} → {new_title}")

        task = {
            "video_path": item["video_path"],
            "cover_path": str(_cover_check or Path(item["video_path"]).with_suffix(".jpg")),
            "title": new_title,
            "desc": DEFAULT_DESC,
            "tags": TAGS,
            "folder": "audit_retry",
            "priority": -1,
            "folder_birthtime": 0,
            "seq": 0,
            "collection_tag": "",
            "series_theme": "",
            "strategy_type": "Type_A",
            "is_retry": True,
            "retry_count": retry_count,
        }
        retry_tasks.append(task)

    # 把超限的记录写回（保留人工检查线索），清除已完成或未超限的
    if exceeded:
        with open(AUDIT_FAILURES_FILE, "w", encoding="utf-8") as f:
            json.dump(exceeded, f, ensure_ascii=False, indent=2)
    elif retry_tasks:
        # 即将重试，暂时清空文件以免下次重复排队
        AUDIT_FAILURES_FILE.unlink(missing_ok=True)

    return retry_tasks

async def remove_audit_failure(video_path: str):
    """上传成功后，从 audit_failures.json 移除记录"""
    if not AUDIT_FAILURES_FILE.exists():
        return
    try:
        with open(AUDIT_FAILURES_FILE, "r", encoding="utf-8") as f:
            failures = json.load(f)
        remaining = [item for item in failures if item["video_path"] != video_path]
        if len(remaining) != len(failures):
            with open(AUDIT_FAILURES_FILE, "w", encoding="utf-8") as f:
                json.dump(remaining, f, ensure_ascii=False, indent=2)
            logging.info(f"🗑️ 已从补档列表中移除成功上传的视频: {video_path}")
    except Exception as e:
        logging.error(f"❌ 移除 audit_failures 记录失败: {e}")

BILI_TID = 131                   # 分区：131 是生活/情感区 (207:知识区, 201:科普区, 64:日常) 
BILI_COPYRIGHT = 1               # 1: 原创, 2: 转载 (强烈建议选原创，流量更大)
BILI_SOURCE = ""                 # 转载时的来源说明或网址 (若选原创则留空即可)

TAGS = ["社科", "人文", "认知提升", "强者思维", "个人成长"] # 视频默认 Tag，完美卡位B站高知圈大类流量
PUBLISH_HOURS = ["08:30", "12:30", "18:30", "21:30"]  # 每天四个最佳排期发布时段（支持分秒）

# 🌐 动态排期频次控制系统开关
# True: 根据粉丝画像动态计算每日 N 个时段（2 ≤ N ≤ 6），结合 90 分钟间距贪心算法
# False: 回退固定 PUBLISH_HOURS 4 时段模式
ENABLE_DYNAMIC_HOUR_COUNT = True

DEFAULT_DESC = "如果你也想觉醒，关注我，每天分享干货逻辑。\n\n"

# 📂 数据驱动发布自适应优化排期开关 (Scenario C 闭环算法)
# True: 自动计算切片标签的历史共鸣度，挑选最火的 2 个插队首日发布，其余按原顺序顺延
# False: 纯粹按照物理文件夹和切片序号顺序发布
DATA_DRIVEN_PRIORITIZATION = True
# ===================================================

async def do_login() -> Credential:
    """扫码登录并保存凭证"""
    print("⏳ 请求 B站 登录二维码...")
    qr = QrCodeLogin()
    
    # 获取二维码 URL 并在终端打印
    await qr.generate_qrcode()
    
    print("\n" + "="*50)
    print("📱 请使用 B站 APP 扫码登录：")
    print(qr.get_qrcode_terminal())
    print("="*50 + "\n")
    
    while True:
        state = await qr.check_state()
        if state == QrCodeLoginEvents.DONE:
            print("✅ 扫码登录成功！")
            break
        elif state == QrCodeLoginEvents.TIMEOUT:
            print("❌ 二维码已失效，请重新运行脚本。")
            sys.exit(1)
        await asyncio.sleep(2)
        
    credential = qr.get_credential()
    # 将凭证保存到本地
    with open(CREDENTIAL_FILE, "w", encoding="utf-8") as f:
        json.dump(credential.get_cookies(), f)
    print(f"🔒 登录凭证已保存至: {CREDENTIAL_FILE.name}")
    return credential

async def get_credential() -> Credential:
    """获取 B站 登录凭证，支持本地缓存读取与失效自动重登自愈"""
    if CREDENTIAL_FILE.exists():
        try:
            with open(CREDENTIAL_FILE, "r", encoding="utf-8") as f:
                cookies = json.load(f)
            credential = Credential(
                sessdata=cookies.get("sessdata"),
                bili_jct=cookies.get("bili_jct"),
                buvid3=cookies.get("buvid3"),
                dedeuserid=cookies.get("dedeuserid")
            )
            # 校验凭证有效性
            if await credential.check_valid():
                logging.info("🔑 成功从本地缓存加载有效的 B站 登录凭证")
                return credential
            else:
                logging.warning("⚠️ 本地缓存凭证已过期失效，准备重新扫码登录自愈...")
        except Exception as e:
            logging.warning(f"⚠️ 加载缓存凭证失败: {e}，准备重新登录...")
            
    # 本地没有或已失效，扫码登录
    credential = await do_login()
    return credential

def get_folder_creation_time(folder_path: Path) -> float:
    """获取文件夹在 macOS 下的创建时间 (birthtime)，兜底为修改时间"""
    try:
        stat_res = folder_path.stat()
        if hasattr(stat_res, 'st_birthtime'):
            return stat_res.st_birthtime
        return stat_res.st_ctime
    except Exception:
        return 0.0

def load_history() -> dict:
    """加载已上传的文件夹/切片字典历史记录"""
    if UPLOAD_HISTORY_FILE.exists():
        try:
            with open(UPLOAD_HISTORY_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
        except:
            pass
    return {}

def save_history(history: dict):
    """保存字典历史记录"""
    with open(UPLOAD_HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(history, f, ensure_ascii=False, indent=2)

def get_dynamic_publish_hours() -> list[str]:
    """
    根据粉丝画像动态计算每日发布时段。
    由 PublishStrategyManager 统一驱动，结合频次 N 计算与 90 分钟间距贪心算法。
    """
    if not ENABLE_DYNAMIC_HOUR_COUNT:
        return list(PUBLISH_HOURS)
    return get_strategy_manager().get_dynamic_hours("bilibili", log_provider=logging.info)

def load_last_publish_time(platform: str) -> datetime.datetime:
    """加载上一次上传的发布时间记录，防止一天内多次上传时排期时间发生重叠碰撞"""
    schedule_file = Path(__file__).resolve().parent / "data" / "bili_schedule.json"
    now = datetime.datetime.now()
    publish_hours = get_dynamic_publish_hours()

    # 检查今天是否还有剩余时段，有则从当前时间起步（可选中今天剩余时段）
    last_hour_today = publish_hours[-1]
    h_last, m_last = map(int, last_hour_today.split(':'))
    last_slot_today = datetime.datetime.combine(now.date(), datetime.time(hour=h_last, minute=m_last))
    if now < last_slot_today:
        # 今天还有剩余时段，默认起点设为当前时间，让 get_next_publish_slot 选中今天剩余时段
        default_dt = now
    else:
        # 今天所有时段已过，起点设为明天第一个时段前
        tomorrow = now.date() + datetime.timedelta(days=1)
        first_hour = publish_hours[0]
        h, m = map(int, first_hour.split(':'))
        default_dt = datetime.datetime.combine(tomorrow, datetime.time(hour=h, minute=m)) - datetime.timedelta(seconds=1)

    # 迁移旧共享文件
    old_file = Path(__file__).resolve().parent / "data" / "publish_schedule.json"
    if not schedule_file.exists() and old_file.exists():
        try:
            with open(old_file, "r", encoding="utf-8") as f:
                old_data = json.load(f)
            if platform in old_data:
                schedule_file.parent.mkdir(parents=True, exist_ok=True)
                schedule_file.write_text(old_data[platform], encoding="utf-8")
        except Exception:
            pass

    if schedule_file.exists():
        try:
            content = schedule_file.read_text(encoding="utf-8").strip()
            if content:
                last_dt = datetime.datetime.strptime(content, "%Y-%m-%d %H:%M:%S")
                # 只信任当日的排期记录；未来日期说明之前跑过头了，先填满今天剩余时段
                if last_dt > default_dt and last_dt.date() == now.date():
                    return last_dt
        except Exception:
            pass
    return default_dt

def save_last_publish_time(platform: str, publish_dt: datetime.datetime):
    """保存上一次上传的发布时间记录"""
    schedule_file = Path(__file__).resolve().parent / "data" / "bili_schedule.json"
    schedule_file.parent.mkdir(parents=True, exist_ok=True)
    try:
        schedule_file.write_text(publish_dt.strftime("%Y-%m-%d %H:%M:%S"), encoding="utf-8")
    except Exception:
        pass

def get_next_publish_slot(last_dt: datetime.datetime) -> datetime.datetime:
    """自适应计算并返回严格大于 last_dt 的下一个黄金发布时段"""
    publish_hours = get_dynamic_publish_hours()
    current_date = last_dt.date()
    for day_offset in range(30):
        check_date = current_date + datetime.timedelta(days=day_offset)
        for hour_str in publish_hours:
            h, m = map(int, hour_str.split(':'))
            slot_dt = datetime.datetime.combine(check_date, datetime.time(hour=h, minute=m))
            if slot_dt > last_dt:
                return slot_dt
    return last_dt + datetime.timedelta(hours=4)

def auto_sync_analytics_if_stale():
    """如果本地历史数据库缺失或超过 12 小时未更新，自动触发数据拉取，实现完全静默闭环自愈"""
    history_file = Path(__file__).resolve().parent / "data" / "analytics_history.json"
    stale = True
    if history_file.exists():
        try:
            mtime = history_file.stat().st_mtime
            import time
            # 如果更新时间在 12 小时内，视为新鲜数据，无需重复请求以防触发 B站 频率限制
            if (time.time() - mtime) < 12 * 3600:
                stale = False
        except Exception:
            pass
            
    if stale:
        logging.info("⏳ 检测到本地历史数据库缺失或过期，正在自动联动运行 bili_fetch_analytics.py 进行数据静默拉取...")
        try:
            # 动态导入项目内的抓取引擎进行同步，避免 subprocess 进程开销
            from bili_fetch_analytics import run_bilibili_analytics
            run_bilibili_analytics()
            logging.info("✅ 历史流量数据静默拉取完成，已成功补齐本地时序库！")
        except Exception as e:
            logging.warning(f"⚠️ 自动同步大盘数据失败 (可能是 Cookie 过期或网络问题，可通过终端运行 python bili_fetch_analytics.py 排查): {e}")

def get_tag_scores() -> dict:
    """计算历史标签的表现得分以驱动排期算法 (升级版：修正多快照时间衰减、引入贝叶斯平均与动态归一化)"""
    auto_sync_analytics_if_stale()  # 🚨 触发自愈同步机制
    scores = {}
    history_file = Path(__file__).resolve().parent / "data" / "analytics_history.json"
    registry_file = Path(__file__).resolve().parent / "data" / "title_metadata_registry.json"
    if not history_file.exists():
        return scores
    try:
        with open(history_file, "r", encoding="utf-8") as f:
            history = json.load(f)
            
        registry = {}
        if registry_file.exists():
            with open(registry_file, "r", encoding="utf-8") as f:
                registry = json.load(f)
            
        tag_stats = {}
        all_dates = set()
        for info in history.values():
            for s in info.get("snapshots", []):
                all_dates.add(s.get("date"))
        if not all_dates:
            return scores
            
        sorted_dates = sorted(list(all_dates))
        latest_date = sorted_dates[-1]
        
        # 将日期转换为 datetime 以计算时间衰减
        import datetime
        latest_dt = datetime.datetime.strptime(latest_date, "%Y-%m-%d")
        
        all_snapshots = []  # 用于计算全局先验表现
        
        for bvid, info in history.items():
            title = info["title"]
            entry = registry.get(title, {})
            tags = list(entry.get("tags", []))
            series_theme = entry.get("series_theme", "")
            series_theme_clean = ""
            if series_theme:
                series_theme_clean = series_theme.replace("《", "").replace("》", "")
                if series_theme_clean not in tags:
                    tags.append(series_theme_clean)
                    
            # 标签完全由 LLM 在切片时生成并存入 title_metadata_registry，
            # 此处不再做关键词推断。若历史数据确实无标签，使用通用兜底集合。
            if not tags:
                tags = ["个人成长", "干货分享", "知识科普"]
                    
            # 去重
            tags = list(set(tags))
                    
            # 提取历史时间序列快照，进行时间衰减折算
            for s in info.get("snapshots", []):
                s_date = s.get("date")
                s_dt = datetime.datetime.strptime(s_date, "%Y-%m-%d")
                days_diff = (latest_dt - s_dt).days
                decay_weight = 0.5 ** (max(0, days_diff) / 14.0)  # 14天半衰期
                
                views = s.get("views", 0)
                likes = s.get("likes", 0)
                
                # 记录全局快照表现用于计算先验均值
                all_snapshots.append({
                    "weighted_views": views * decay_weight,
                    "weighted_likes": likes * decay_weight,
                    "weight": decay_weight
                })
                
                # 累加各标签的快照表现 (修复只取单一最新快照的Bug)
                for tag in tags:
                    if tag not in tag_stats:
                        tag_stats[tag] = {"weighted_views": 0.0, "weighted_likes": 0.0, "total_weight": 0.0}
                    tag_stats[tag]["weighted_views"] += views * decay_weight
                    tag_stats[tag]["weighted_likes"] += likes * decay_weight
                    tag_stats[tag]["total_weight"] += decay_weight
                    
        if not all_snapshots:
            return scores
            
        # 计算全局先验值 (M_views, M_likes)
        total_global_weighted_views = sum(x["weighted_views"] for x in all_snapshots)
        total_global_weighted_likes = sum(x["weighted_likes"] for x in all_snapshots)
        total_global_weight = sum(x["weight"] for x in all_snapshots)
        
        M_views = total_global_weighted_views / total_global_weight if total_global_weight > 0 else 0.0
        M_likes = total_global_weighted_likes / total_global_weight if total_global_weight > 0 else 0.0
        
        # 贝叶斯平滑置信度参数 (虚拟观测快照数)
        C_views = 20.0
        C_likes = 10.0
        
        bayesian_views_list = []
        bayesian_likes_list = []
        tag_bayesian_scores = {}
        
        # 对每个标签应用贝叶斯平均打分
        for tag, stats in tag_stats.items():
            N_tag = stats["total_weight"]
            W_views = stats["weighted_views"]
            W_likes = stats["weighted_likes"]
            
            b_views = (C_views * M_views + W_views) / (C_views + N_tag)
            b_likes = (C_likes * M_likes + W_likes) / (C_likes + N_tag)
            
            tag_bayesian_scores[tag] = {"views": b_views, "likes": b_likes}
            bayesian_views_list.append(b_views)
            bayesian_likes_list.append(b_likes)
            
        # 动态归一化 (Min-Max 缩放)
        min_views = min(bayesian_views_list) if bayesian_views_list else 0.0
        max_views = max(bayesian_views_list) if bayesian_views_list else 1.0
        min_likes = min(bayesian_likes_list) if bayesian_likes_list else 0.0
        max_likes = max(bayesian_likes_list) if bayesian_likes_list else 1.0
        
        range_views = max_views - min_views if max_views > min_views else 1.0
        range_likes = max_likes - min_likes if max_likes > min_likes else 1.0
        
        for tag, b_stats in tag_bayesian_scores.items():
            norm_views = (b_stats["views"] - min_views) / range_views
            norm_likes = (b_stats["likes"] - min_likes) / range_likes
            # 30% 播放 + 70% 互动点赞
            scores[tag] = norm_views * 0.3 + norm_likes * 0.7
            
    except Exception as e:
        logging.error(f"❌ 计算时序贝叶斯排期得分失败: {e}")
        
    return scores

def prioritize_by_historical_resonance(tasks: list) -> list:
    """根据历史爆款标签相关度与破局效应提升比例，将表现最好的 top 2 个切片提升至队列最前，其余切片保留原相对顺序"""
    if len(tasks) <= 2:
        return tasks
        
    tag_scores = get_tag_scores()
    if not tag_scores:
        logging.info("ℹ️ 历史标签数据库为空或不足，本期排期保持物理顺序不变。")
        return tasks
        
    # 🚨 流量破局自适应因子计算：根据各类 Strategy Type (Type A/B/C) 在 B站 的破局表现动态调节权重
    breakout_ratios = {"Type_A": 1.0, "Type_B": 1.0, "Type_C": 1.0}
    try:
        feedback_file = Path(__file__).resolve().parent / "data" / "analytics_feedback.json"
        if feedback_file.exists():
            with open(feedback_file, "r", encoding="utf-8") as rf:
                feedback_data = json.load(rf)
            
            type_scores = {"Type_A": [], "Type_B": [], "Type_C": []}
            for item in feedback_data:
                st = item.get("strategy_type", "Type_A")
                score = item.get("score", 0.0)
                if st in type_scores:
                    type_scores[st].append(score)
            
            all_scores = [item.get("score", 0.0) for item in feedback_data]
            global_avg = sum(all_scores) / len(all_scores) if all_scores else 0.0
            
            if global_avg > 0:
                for st, scores_list in type_scores.items():
                    if scores_list:
                        avg_score = sum(scores_list) / len(scores_list)
                        # 计算相对于大盘的破局效应比例
                        breakout_ratios[st] = avg_score / global_avg
                logging.info(f"📊 [破局效应动态权重计算完成] Type_A: {breakout_ratios['Type_A']:.2f}x | Type_B: {breakout_ratios['Type_B']:.2f}x | Type_C: {breakout_ratios['Type_C']:.2f}x")
    except Exception as break_e:
        logging.error(f"⚠️ 计算破局效应权重失败: {break_e}")

    # 计算每个未上传切片的预测共鸣指数
    # 标签完全由 LLM 在切片时生成，此处直接使用不再做关键词推断
    for t in tasks:
        tags = list(t.get("tags", []))
        strategy = t.get("strategy_type", "Type_A")

        if not tags:
            tags = ["个人成长", "干货分享", "知识科普"]

        ratio = breakout_ratios.get(strategy, 1.0)
        t["predictive_resonance"] = sum(tag_scores.get(tag, 0.0) for tag in tags) * ratio
        
    # 为任务列表附带原始索引，并以（预测得分降序，原始索引起始升序）进行排序筛选 Top 2
    scored_tasks = list(enumerate(tasks))
    scored_tasks.sort(key=lambda x: (x[1]["predictive_resonance"], -x[0]), reverse=True)
    
    # 选定 Top 2 原始索引位置
    top_2_indices = {scored_tasks[0][0], scored_tasks[1][0]}
    
    # 分解合并任务，保持相对顺序
    top_2_tasks = [tasks[i] for i in sorted(list(top_2_indices))]
    remaining_tasks = [tasks[i] for i in range(len(tasks)) if i not in top_2_indices]
    
    logging.info("🔥 [数据自适应发布排期激活] 挑选出共鸣度最高的前 2 个黄金切片插队首发：")
    for i, t in enumerate(top_2_tasks):
        logging.info(f"   🏆 Top {i+1} 提升发布: 【{t['title']}】 (预测画像共鸣指数: {t['predictive_resonance']:.1f})")
        
    return top_2_tasks + remaining_tasks

def auto_number_folders():
    """扫描 clips 目录下没有编号前缀的文件夹，按创建时间自动分配 'XX_' 格式的编号前缀"""
    if not CLIPS_DIR.exists():
        return
        
    folders = [f for f in CLIPS_DIR.iterdir() if f.is_dir() and not f.name.endswith("✅")]
    
    numbered_folders = []
    unnumbered_folders = []
    
    for f in folders:
        import re
        m = re.match(r"^(\d+)_", f.name)
        if m:
            numbered_folders.append((int(m.group(1)), f))
        else:
            unnumbered_folders.append(f)
            
    if not unnumbered_folders:
        return
        
    # 计算当前已有前缀的最大值，没有文件夹则从 0 开始
    max_num = max([n for n, _ in numbered_folders]) if numbered_folders else 0
    
    # 按照创建时间对无编号文件夹进行由老到新排序
    unnumbered_folders.sort(key=get_folder_creation_time)
    
    # 自动打上前缀重命名
    for f in unnumbered_folders:
        max_num += 1
        new_name = f"{max_num:02d}_{f.name}"
        new_path = f.parent / new_name
        try:
            f.rename(new_path)
            logging.info(f"🏷️ 文件夹已自动编号: {f.name} ➔ {new_name}")
        except Exception as e:
            logging.error(f"❌ 自动重命名失败 {f.name} ➔ {new_name}: {e}")

def get_upload_tasks():
    """扫描 clips 目录，找到所有未上传的 MP4 和对应的封面、标题"""
    # 每次获取任务前，首先触发一次自动编号对齐自愈
    auto_number_folders()
    
    tasks = []
    if not CLIPS_DIR.exists():
        return tasks
        
    for titles_file in CLIPS_DIR.rglob("titles.txt"):
        # 1. 核心过滤：B站 Uploader 绝不扫描抖音切片或已完成的 B站 目录
        if titles_file.parent.name in ["douyin", "douyin✅", "bilibili✅"]:
            continue

        # 兼容双平台嵌套目录与旧版扁平目录结构
        if titles_file.parent.name == "bilibili":
            main_folder = titles_file.parent.parent
        else:
            main_folder = titles_file.parent

        # 2. 核心自愈：如果主文件夹本身已经标记打标完成（以 ✅ 结尾），直接跳过整个主文件夹
        if main_folder.name.endswith("✅"):
            continue
            
        content = titles_file.read_text(encoding="utf-8")
        blocks = content.split("\n\n")
        
        for block in blocks:
            import re
            title_match = re.search(r"(\d+)\.\s*【(.*?)】", block)
            if not title_match: continue
            
            seq_num = title_match.group(1).strip()
            title = title_match.group(2).strip()
            
            # 找到最终的 mp4 文件
            mp4_file = None
            for mp4 in titles_file.parent.glob(f"{seq_num}_*.mp4"):
                mp4_file = mp4
                if "_加片头" not in mp4.name and "tmp" not in mp4.name:
                    break
            
            if not mp4_file: continue
            
            # 3. 核心物理过滤：文件名不带 ✅ 就需要重新上传，完全以物理标记为准！
            if "✅" in mp4_file.name:
                continue
            
            # 找到对应的 jpg 封面文件
            try:
                from utils.matrix_engine_isolation import find_cover_for_video as _fc_get
            except ImportError:
                _fc_get = None
            if _fc_get:
                cover_file = _fc_get(mp4_file, seq_num=seq_num)
            else:
                cover_file = None
                for jpg in titles_file.parent.glob(f"{seq_num}_*.jpg"):
                    cover_file = jpg
                    break

            if not cover_file:
                print(f"⚠️ 未找到 {mp4_file.name} 的对应封面，跳过。")
                continue
                
            # 使用 re.DOTALL 跨行匹配摘要内容
            summary_match = re.search(r"摘要：(.*?)(?=标签：|封面标语：|封面Prompt：|$)", block, re.DOTALL)
            desc = summary_match.group(1).strip() if summary_match else title

            # 从主文件夹名称前缀提取手动序列号优先级 (如 "02_吸引女人" -> Priority 2)
            import re
            m = re.match(r"^(\d+)_", main_folder.name)
            priority = int(m.group(1)) if m else 999999

            # 从 analysis.json 结构化读取 LLM 产出的标签与策略类型（不再从 titles.txt 正则解析）
            analysis_json_file = titles_file.parent / "analysis.json"
            collection_tag = "男性成长"
            series_theme = ""
            strategy_type = "Type_A"
            segment_tags = []
            if analysis_json_file.exists():
                try:
                    with open(analysis_json_file, "r", encoding="utf-8") as af:
                        analysis_data = json.load(af)
                        collection_tag = analysis_data.get("collection_tag", "男性成长")
                        series_theme = analysis_data.get("series_theme", "")
                        for s in analysis_data.get("segments", []):
                            if s.get("title") == title or title in s.get("title", ""):
                                strategy_type = s.get("strategy_type", "Type_A")
                                tags_raw = s.get("tags", [])
                                if isinstance(tags_raw, list):
                                    segment_tags = [t.strip() for t in tags_raw if t and t.strip()]
                                break
                except Exception:
                    pass

            if series_theme:
                series_theme_clean = series_theme.replace("《", "").replace("》", "")
                if series_theme_clean not in segment_tags:
                    segment_tags.append(series_theme_clean)
            
            tasks.append({
                "video_path": str(mp4_file),
                "cover_path": str(cover_file),
                "title": title,
                "desc": desc,  # 纯粹使用大模型生成的摘要文案作为视频简介
                "tags": segment_tags,
                "folder": main_folder.name,
                "priority": priority,
                "folder_birthtime": get_folder_creation_time(main_folder), # 使用稳定的创建时间作为排序依据
                "seq": int(seq_num),
                "collection_tag": collection_tag,
                "series_theme": series_theme,
                "strategy_type": strategy_type
            })
            
    # 【保证有序性】1. 优先按手动配置顺序；2. 其次按创建时间；3. 内部按切片序号升序
    tasks.sort(key=lambda x: (x["priority"], x["folder_birthtime"], x["seq"]))
    
    # 🚨 数据自适应发布排期优化 (将相关度前 2 的切片提到最前面，其余保留原先相对物理顺序)
    if DATA_DRIVEN_PRIORITIZATION:
        tasks = prioritize_by_historical_resonance(tasks)
    
    # 自动保存与同步元数据注册表文件 (title_metadata_registry.json)
    try:
        registry_file = Path(__file__).resolve().parent / "data" / "title_metadata_registry.json"
        registry = {}
        if registry_file.exists():
            with open(registry_file, "r", encoding="utf-8") as rf:
                registry = json.load(rf)
        for t in tasks:
            registry[t["title"]] = {
                "tags": t["tags"],
                "series_theme": t["series_theme"]
            }
        with open(registry_file, "w", encoding="utf-8") as wf:
            json.dump(registry, wf, ensure_ascii=False, indent=2)
    except Exception:
        pass
        
    return tasks

async def upload_videos(tasks, credential: Credential):
    """按队列执行上传，并设置定时发布"""
    if not tasks:
        logging.info("📭 暂无需要上传的切片！")
        return
        
    if MAX_UPLOAD_PER_RUN > 0:
        # 计算补档任务数量，补档不计入正常最大上传数限制内
        retry_count = sum(1 for t in tasks if t.get("is_retry", False))
        limit = MAX_UPLOAD_PER_RUN + retry_count
        tasks = tasks[:limit]
        logging.info(f"🚀 发现待处理视频，当前限量模式 (MAX {MAX_UPLOAD_PER_RUN} + 补档 {retry_count})，本次将排队上传 {len(tasks)} 个...")
    else:
        logging.info(f"🚀 发现 {len(tasks)} 个未上传就绪的视频，开始有序排队上传...")
    
    # 从本地缓存加载上一次发布的最后一个时间指针，实现多次运行自适应顺延
    last_dt = load_last_publish_time("bilibili")
    
    for i, task in enumerate(tasks):
        logging.info(f"[{i+1}/{len(tasks)}] 正在上传: {task['title']}")
        try:
            # 1. 上传封面
            # 2. 构造上传参数（计算排期：严格顺延下一个黄金发布时段）
            target_dt = get_next_publish_slot(last_dt)
            publish_timestamp = int(target_dt.timestamp())
            publish_str = target_dt.strftime('%Y-%m-%d %H:%M:%S')
            
            # 将 AI 生成的网感摘要作为正文放在最前面，底下拼接 SEO 关键词海
            desc_text = f"{task['desc']}\n\n{DEFAULT_DESC}"
            
            # 动态检测 AI 全局定位的合集标签并注入（保证同一视频下的所有切片都带有最高权重的归集标，实现B站自动分类）
            clip_tags = list(TAGS)
            col_tag = task.get("collection_tag", "男性成长")
            if col_tag not in clip_tags:
                clip_tags.insert(0, col_tag) # 插在第一位，获取最高推荐和合集收纳权重！
                logging.info(f"   🏷️ AI 自动分类合集，为切片首位注入核心定位标签：{col_tag}")
            
            # 动态检测并注入 AI 全局生成的专属系列主题，作为自建播单聚合标签 (用于自建连载合集引流)
            series_theme = task.get("series_theme", "")
            if series_theme:
                series_theme_clean = series_theme.replace("《", "").replace("》", "")
                if series_theme_clean not in clip_tags:
                    clip_tags.insert(1, series_theme_clean) # 插在第二位，形成连载专栏引流闭环！
                    logging.info(f"   🏷️ AI 自动生成系列，为切片第二位注入播单标签：{series_theme_clean}")
            
            # 动态检测并注入 AI 针对该切片内容提取的精细特征画像标签，逆序依次插在前面以确保高相关排在最前
            segment_tags = task.get("tags", [])
            for stag in reversed(segment_tags):
                if stag and stag not in clip_tags:
                    clip_tags.insert(0, stag)
            logging.info(f"   🏷️ AI 精细特征画像标签已成功注入（高相关排前）：{', '.join(clip_tags[:6])}...")
            
            # 构造全量上传参数（cover 传本地路径，新版 SDK 内部自动上传）
            video_meta = video_up.VideoMeta(
                title=task["title"],
                desc=desc_text,
                tid=BILI_TID,
                tags=clip_tags,
                cover=task["cover_path"],  # 新版直接传本地路径
                original=True,
                dynamic=f"新视频发布：{task['title']}，快来看看吧！",
                delay_time=publish_timestamp  # 定时发布时间戳
            )
            
            # 3. 上传视频本体
            logging.info("   -> 上传视频本体中...")
            uploader = video_up.VideoUploader(
                [video_up.VideoUploaderPage(task["video_path"], title=task["title"])],
                video_meta,
                credential
            )
            await uploader.start()
            
            logging.info(f"✅ 上传成功！")
            logging.info(f"⏰ 视频将于 【{publish_str}】 自动发布。")
            
            # 成功发布后，更新本地发布记录时间指针，保障下一个视频在此基础上顺延
            last_dt = target_dt
            save_last_publish_time("bilibili", last_dt)
            
            # 检查审稿状态，若审核失败记录到待补档列表
            await check_audit_status(task["video_path"], task["title"])
            
            # 如果是补档任务，成功后移除记录
            if task.get("is_retry"):
                await remove_audit_failure(task["video_path"])
            else:
                # 记录到以文件夹命名的字典历史记录中，显示进度
                history = load_history()
                folder_name = task["folder"]
                if folder_name not in history:
                    history[folder_name] = {
                        "completed_seqs": [],
                        "status": "uploading"
                    }
                completed_seqs = set(history[folder_name].get("completed_seqs", []))
                completed_seqs.add(task["seq"])
                history[folder_name]["completed_seqs"] = sorted(list(completed_seqs))
                save_history(history)
                
                # 【物理打卡】重命名本地视频文件，增加 ✅ 标识
                try:
                    old_path = Path(task["video_path"])
                    new_path = old_path.with_name(f"{old_path.stem}✅{old_path.suffix}")
                    old_path.rename(new_path)
                    logging.info(f"💾 本地文件已标记: {new_path.name}")
                    
                    # 【实时文件夹标记自愈与进度字典更新】
                    parent_dir = old_path.parent
                    if parent_dir.exists():
                        mp4_files = list(parent_dir.glob("*.mp4"))
                        if mp4_files and all("✅" in f.name for f in mp4_files):
                            new_folder_path = parent_dir.parent / f"{parent_dir.name}✅"
                            try:
                                parent_dir.rename(new_folder_path)
                                logging.info(f"📁 文件夹已实时全量完成并打标: {new_folder_path.name}")
                                # 联动更新字典状态为 completed
                                history = load_history()
                                if folder_name in history:
                                    history[folder_name]["status"] = "completed"
                                    save_history(history)
                            except Exception as folder_err:
                                logging.warning(f"⚠️ 文件夹实时重命名失败: {folder_err}")
                except Exception as re_err:
                    logging.warning(f"⚠️ 重命名标记失败 (可能文件被占用): {re_err}")
            
            # 避免触发风控，每次传完休息 10 秒
            time.sleep(10)
            
        except Exception as e:
            logging.error(f"❌ 上传失败: {e}", exc_info=True)
            # 若因审稿失败被阻止，尝试记录状态以便后续补档
            await record_audit_failure(task["video_path"], task["title"], str(e))
    
    # --- 文件夹打标与双缓冲清理逻辑 ---
    process_folder_marking_and_cleanup()
            
    logging.info("🎉 所有队列视频上传完成！你的机器已经开始自动赚钱了。")

def clean_platform_videos(platform_dir: Path, platform_name: str):
    """如果平台目录下的所有视频都被标记 ✅，则物理删除视频节省空间，并将平台目录重命名带 ✅"""
    if not platform_dir.exists():
        return
    mp4s = list(platform_dir.glob("*.mp4"))
    if not mp4s:
        return
    if all("✅" in f.name for f in mp4s):
        for mp4 in mp4s:
            try:
                mp4.unlink()
                logging.info(f"🗑️ [空间释放] 物理删除已完成上传的视频切片: {mp4.name}")
            except Exception as e:
                logging.warning(f"⚠️ 物理删除切片失败: {mp4.name}, 原因: {e}")
        new_platform_dir = platform_dir.parent / f"{platform_name}✅"
        try:
            platform_dir.rename(new_platform_dir)
            logging.info(f"🏷️ [目录升级] 平台目录已完成打标并升格: {new_platform_dir.name}")
        except Exception as e:
            logging.warning(f"⚠️ 平台目录重命名失败: {e}")

def process_folder_marking_and_cleanup():
    """扫描所有切片文件夹，同步物理标记与历史记录字典，并触发双缓冲清理"""
    import shutil
    
    if not CLIPS_DIR.exists():
        return
        
    history = load_history()
    
    # 1. 查找并标记全量完成的文件夹，支持双向自愈
    for folder in CLIPS_DIR.iterdir():
        if folder.is_dir() and not folder.name.endswith("✅"):
            folder_name = folder.name
            
            # 物理删除单平台下已上传的视频切片，并对平台子文件夹打标更名
            bili_dir = folder / "bilibili"
            if bili_dir.exists():
                clean_platform_videos(bili_dir, "bilibili")
            douyin_dir = folder / "douyin"
            if douyin_dir.exists():
                clean_platform_videos(douyin_dir, "douyin")
            
            # 双平台就绪判定（支持已打标更名后的自愈匹配）：
            bili_ok = True
            bili_dir_checked = folder / "bilibili"
            bili_dir_done = folder / "bilibili✅"
            if bili_dir_checked.exists():
                mp4s = list(bili_dir_checked.glob("*.mp4"))
                if mp4s:
                    bili_ok = all("✅" in f.name for f in mp4s)
                else:
                    bili_ok = False
            elif bili_dir_done.exists():
                bili_ok = True

            douyin_ok = True
            douyin_dir_checked = folder / "douyin"
            douyin_dir_done = folder / "douyin✅"
            if douyin_dir_checked.exists():
                mp4s = list(douyin_dir_checked.glob("*.mp4"))
                if mp4s:
                    douyin_ok = all("✅" in f.name for f in mp4s)
                else:
                    douyin_ok = False
            elif douyin_dir_done.exists():
                douyin_ok = True

            # 只有当两个存在平台都全量完成时，整个母文件夹打勾
            has_clips = bili_dir_checked.exists() or bili_dir_done.exists() or \
                        douyin_dir_checked.exists() or douyin_dir_done.exists()

            if has_clips and bili_ok and douyin_ok:
                new_folder_path = folder.parent / f"{folder_name}✅"
                try:
                    folder.rename(new_folder_path)
                    logging.info(f"📁 文件夹已全量完成并打标: {new_folder_path.name}")
                    
                    # 同步字典历史
                    if folder_name not in history:
                        history[folder_name] = {}
                    history[folder_name]["status"] = "completed"
                    
                    # 自愈：从 titles.txt 获取所有切片序号
                    seqs = []
                    # 兼容可能发生的各路径变动查找 titles.txt
                    titles_file = None
                    for candidate in [new_folder_path / "bilibili" / "titles.txt", 
                                      new_folder_path / "bilibili✅" / "titles.txt", 
                                      new_folder_path / "titles.txt"]:
                        if candidate.exists():
                            titles_file = candidate
                            break
                    if titles_file and titles_file.exists():
                        import re
                        content = titles_file.read_text(encoding="utf-8")
                        for block in content.split("\n\n"):
                            title_match = re.search(r"(\d+)\.\s*【", block)
                            if title_match:
                                seqs.append(int(title_match.group(1)))
                    history[folder_name]["completed_seqs"] = sorted(seqs)
                except Exception as e:
                    logging.warning(f"⚠️ 文件夹重命名失败: {e}")
                    
    save_history(history)

    # 2. 双缓冲清理逻辑：只保留最近一个带 ✅ 的文件夹（按创建时间排序，防误删）
    done_folders = [d for d in CLIPS_DIR.iterdir() if d.is_dir() and d.name.endswith("✅")]
    if len(done_folders) >= 2:
        # 按创建时间由老到新排序
        done_folders.sort(key=get_folder_creation_time)
        
        # 删除除了最新创建的那一个之外的所有旧 ✅ 文件夹
        for old_folder in done_folders[:-1]:
            try:
                logging.info(f"🗑️ 检测到双缓冲触发，正在清理旧缓存: {old_folder.name}")
                shutil.rmtree(old_folder)
                logging.info(f"✅ 已物理删除: {old_folder.name}")
            except Exception as e:
                logging.error(f"❌ 物理删除失败: {e}")

async def main():
    # 启动时先进行一次全量扫描自愈（处理上次中断未标记的文件夹）
    process_folder_marking_and_cleanup()

    run_cleanup(Path(__file__).resolve().parent)

    credential = await get_credential()
    
    # 获取需要补档的任务
    retry_tasks = await get_audit_retry_tasks()
    
    # 获取新任务
    new_tasks = get_upload_tasks()
    
    # 合并任务（补档任务优先）
    all_tasks = retry_tasks + new_tasks
    
    await upload_videos(all_tasks, credential)

if __name__ == "__main__":
    # Windows/Mac asyncio 兼容
    if sys.platform == 'win32':
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    asyncio.run(main())
