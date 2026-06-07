#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
video_clipper.py
自动将教学/演讲视频按语义切割，并将高潮钩子段拼接到每个切片片头
【终极并联版】：支持一次运行同时输出 B站（横屏深度）与 抖音（竖屏爆款）双平台视频，共享转录缓存。
"""

from llm.prompt_loader import (
    load_prompt_config, load_branding_candidates, load_branding_guidelines
)
from core.media_processor import (
    extract_audio, analyze_audio_features, transcribe,
    compress_transcript, build_transcript_text
)
from dotenv import load_dotenv
from pathlib import Path
import re
import tempfile
import subprocess
import json
import time
import sys
import os
import platform
# macOS anaconda OpenMP 冲突修复
os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")

# 动态注入 standard bin paths 确保 ffmpeg/ffprobe 必然能被寻址
for path in ["/usr/local/bin", "/opt/homebrew/bin"]:
    if path not in os.environ.get("PATH", ""):
        os.environ["PATH"] = f"{path}{os.pathsep}{os.environ.get('PATH', '')}"

# 加载 .env 环境变量
load_dotenv()

# ─────────────────────────────────────────────
# 【运行环境自检】
# ─────────────────────────────────────────────
# antigravity: 引入运行环境自检机制，便于后续跟踪
REQUIRED_CONDA_ENV = "video_clipper"
REQUIREMENTS_FILE = Path(__file__).resolve().parent / "requirements.txt"


def check_environment():
    """启动前校验 conda 环境和依赖版本"""
    import importlib.metadata

    all_ok = True

    # 1. 检查 conda 环境
    conda_env = os.environ.get("CONDA_DEFAULT_ENV", "")
    if conda_env != REQUIRED_CONDA_ENV:
        print(f"💡 建议切换到专用环境以获得最佳性能: conda activate {REQUIRED_CONDA_ENV}")
        all_ok = False

    # 2. 检查依赖版本
    if REQUIREMENTS_FILE.exists():
        missing = []
        mismatch = []
        with open(REQUIREMENTS_FILE, "r", encoding="utf-8") as rf:
            for line in rf:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                pkg, _, ver = line.partition("==")
                pkg_name = pkg.strip()
                required_ver = ver.strip()
                if not required_ver:
                    continue
                try:
                    installed_ver = importlib.metadata.version(pkg_name)
                    if installed_ver != required_ver:
                        mismatch.append(f"{pkg_name}=={installed_ver} (需要 {required_ver})")
                except importlib.metadata.PackageNotFoundError:
                    missing.append(f"{pkg_name}=={required_ver}")

        if missing:
            print(f"❌ [依赖缺失] 以下包未安装:")
            for m in missing:
                print(f"   - {m}")
            all_ok = False
        if mismatch:
            print(f"⚠️  [版本不匹配]:")
            for m in mismatch:
                print(f"   - {m}")
            all_ok = False

    if all_ok:
        print(f"✅ [环境检测] conda={REQUIRED_CONDA_ENV}, 全部依赖版本一致")
    else:
        print()

    return all_ok


# ─────────────────────────────────────────────
# 【全局配置文件自动加载】
# ─────────────────────────────────────────────
CONFIG_FILE = Path(__file__).resolve().parent / "config.json"
if CONFIG_FILE.exists():
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as cf:
            _loaded_config = json.load(cf)
        TARGET_PLATFORMS = _loaded_config.get(
            "target_platforms", ["bilibili", "douyin"])
        # 优先读环境变量，兜底 config.json，最后默认值
        ENABLE_ANTI_BAN = os.getenv("ENABLE_ANTI_BAN", str(_loaded_config.get("enable_anti_ban", True))).lower() in ("true", "1", "yes")
        CACHE_EXPIRATION_DAYS = int(os.getenv("CACHE_EXPIRATION_DAYS", _loaded_config.get("cache_expiration_days", 14)))
        ONLY_TXT_METADATA = os.getenv("ONLY_TXT_METADATA", str(_loaded_config.get("only_txt_metadata", False))).lower() in ("true", "1", "yes")

        _whisper_cfg = _loaded_config.get("whisper", {})
        WHISPER_MODEL = _whisper_cfg.get("model", "small")
        
        # ── 🚀 跨平台 AI 算力自适应 (Whisper 听写引擎加速) ──
        WHISPER_DEVICE = _whisper_cfg.get("device", "auto")
        WHISPER_COMPUTE_TYPE = _whisper_cfg.get("compute_type", "auto")
        
        import platform
        if platform.system() == "Darwin":
            # 修复 Mac 上的 PyTorch 与 CTranslate2 OpenMP 冲突：Mac 不存在 CUDA，直接走纯 CPU
            if WHISPER_DEVICE == "auto":
                WHISPER_DEVICE = "cpu"
            if WHISPER_COMPUTE_TYPE == "auto":
                WHISPER_COMPUTE_TYPE = "int8"
        else:
            # Win/Linux 平台，安全执行 CUDA 硬件侦测
            if WHISPER_DEVICE == "auto" or WHISPER_COMPUTE_TYPE == "auto":
                try:
                    import torch
                    if torch.cuda.is_available():
                        WHISPER_DEVICE = "cuda"
                        WHISPER_COMPUTE_TYPE = "float16"  # NVIDIA 显卡跑 fp16 极速且省显存
                    else:
                        WHISPER_DEVICE = "cpu"
                        WHISPER_COMPUTE_TYPE = "int8"
                except ImportError:
                    WHISPER_DEVICE = "cpu"
                    WHISPER_COMPUTE_TYPE = "int8"

        PLATFORM_CONFIGS = _loaded_config.get("platform_configs", {})
    except Exception as _cfg_err:
        print(f"⚠️ 加载 config.json 失败: {_cfg_err}，使用系统默认配置！")
        TARGET_PLATFORMS = ["bilibili", "douyin", "sph"]
        ENABLE_ANTI_BAN = True
        CACHE_EXPIRATION_DAYS = 14
        ONLY_TXT_METADATA = False
        WHISPER_MODEL = "small"
        WHISPER_DEVICE = "cpu"
        WHISPER_COMPUTE_TYPE = "int8"
        PLATFORM_CONFIGS = {
            "bilibili": {"seg_min": 90, "seg_max": 600, "hook_min": 3, "hook_max": 8, "speed_rate": "1.02", "folder_name": "bilibili"},
            "douyin": {"seg_min": 20, "seg_max": 120, "hook_min": 3, "hook_max": 8, "speed_rate": "1.07", "folder_name": "douyin"},
            "sph": {"seg_min": 45, "seg_max": 180, "hook_min": 3, "hook_max": 8, "speed_rate": "1.03", "folder_name": "sph"}
        }
else:
    TARGET_PLATFORMS = ["bilibili", "douyin", "sph"]
    ENABLE_ANTI_BAN = True
    CACHE_EXPIRATION_DAYS = 14
    ONLY_TXT_METADATA = False
    WHISPER_MODEL = "small"
    WHISPER_DEVICE = "cpu"
    WHISPER_COMPUTE_TYPE = "int8"
    PLATFORM_CONFIGS = {
        "bilibili": {"seg_min": 90, "seg_max": 600, "hook_min": 3, "hook_max": 8, "speed_rate": "1.02", "folder_name": "bilibili"},
        "douyin": {"seg_min": 20, "seg_max": 120, "hook_min": 3, "hook_max": 8, "speed_rate": "1.07", "folder_name": "douyin"},
        "sph": {"seg_min": 45, "seg_max": 180, "hook_min": 3, "hook_max": 8, "speed_rate": "1.03", "folder_name": "sph"}
    }

DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY")
DEEPSEEK_BASE_URL = os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com")
DEEPSEEK_MODEL = os.getenv("DEEPSEEK_MODEL", "deepseek-chat")

VIDEOS_DIR = Path(__file__).resolve().parent / "videos"
PROCESSED_LIST_FILE = VIDEOS_DIR / "processed_videos.txt"
VIDEOS_DIR.mkdir(exist_ok=True)

VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv", ".avi", ".m4v", ".flv", ".webm"}
OUTPUT_ROOT_DIR = VIDEOS_DIR / "clips"  # 统一输出根目录

# 跨平台编码器与网络代理动态适配
CURRENT_OS = platform.system()
# antigravity: 优先读 config.json 的 video_encoder，env 可覆盖，都没有则按平台默认
_default_enc = "h264_videotoolbox" if CURRENT_OS == "Darwin" else "libx264"
try:
    _cfg_enc = _loaded_config.get("video_encoder", _default_enc)
except NameError:
    _cfg_enc = _default_enc
V_ENCODER = os.getenv("VIDEO_ENCODER", _cfg_enc)
_default_br = "10M" if CURRENT_OS == "Darwin" else "5M"
V_BITRATE = os.getenv("VIDEO_BITRATE", _default_br)

GLOBAL_PROXY = os.getenv("GLOBAL_PROXY", None)

# 流派→默认标签兜底映射，当 LLM 未返回切片级 tags 时使用
DERIVED_TAGS = {
    "academic":    ["认知升级", "干货分享", "商业思维"],
    "talkshow":    ["情感共鸣", "人际关系", "个人成长"],
    "interview":   ["深度思考", "认知升级", "个人成长"],
    "ecommerce":   ["好物推荐", "实用干货"],
    "livechat":    ["互动交流", "粉丝福利"],
    "vlog":        ["生活方式", "日常记录"],
}

def _ensure_segment_tags(segments: list[dict], genre: str):
    """当 LLM 未返回切片级 tags 时，根据视频流派填充兜底标签"""
    fallback = DERIVED_TAGS.get(genre, ["个人成长", "干货分享"])
    for seg in segments:
        tags = seg.get("tags")
        if not tags or (isinstance(tags, list) and len(tags) == 0):
            seg["tags"] = fallback
# ─────────────────────────────────────────────


def log(msg, level="info"):
    """彩色日志打印"""
    colors = {
        "info": "\033[34m", "ok": "\033[32m", "warn": "\033[33m", "error": "\033[31m", "debug": "\033[35m"
    }
    reset = "\033[00m"
    icons = {"info": "→", "ok": "✓", "warn": "⚠️", "error": "❌", "debug": "⟳"}
    color = colors.get(level, colors["info"])
    print(f"  {color}{icons.get(level, '·')} {msg}{reset}", flush=True)


def sync_processed_videos():
    """同步已处理视频列表"""
    if not PROCESSED_LIST_FILE.exists():
        return set()
    with open(PROCESSED_LIST_FILE, "r", encoding="utf-8") as f:
        stored_paths = {line.strip() for line in f if line.strip()}
    valid_paths = set()
    for p_str in stored_paths:
        p = Path(p_str)
        if "resource" in p.parts:
            continue
        if p.exists() and "✅" in p.name:
            valid_paths.add(str(p))
    with open(PROCESSED_LIST_FILE, "w", encoding="utf-8") as f:
        for p in sorted(valid_paths):
            f.write(p + "\n")
    return valid_paths


def add_to_processed_list(file_path: Path):
    """记录已处理文件"""
    with open(PROCESSED_LIST_FILE, "a", encoding="utf-8") as f:
        f.write(str(file_path) + "\n")


def build_llm_transcript(segments: list[dict], include_meta: bool = True) -> str:
    """构建高精度、带原秒数时间戳、声能情绪与画面视觉特征的句级转录文本，赋予大模型无与伦比的高能多模态爆点定位力"""
    if not include_meta:
        # 极简模式（大幅节省大模型 Token）：将短小的碎句物理合并，并取整时间戳，降低时间戳密度
        merged_segs = []
        curr_text = ""
        curr_start = -1.0
        curr_end = -1.0

        for seg in segments:
            if curr_start == -1.0:
                curr_start = seg['start']
                curr_end = seg['end']
                curr_text = seg['text']
            else:
                # 尝试合并：如果停顿间隔小于 1.5 秒且当前累计字符串小于 50 字，就拼在一起
                if seg['start'] - curr_end < 1.5 and len(curr_text) < 50:
                    curr_end = seg['end']
                    curr_text += "" + seg['text']
                else:
                    merged_segs.append(
                        f"[{int(curr_start)}-{int(curr_end)}] {curr_text.strip()}")
                    curr_start = seg['start']
                    curr_end = seg['end']
                    curr_text = seg['text']
        if curr_text:
            merged_segs.append(
                f"[{int(curr_start)}-{int(curr_end)}] {curr_text.strip()}")
        return "\n".join(merged_segs)

    # 包含元数据时（原版超精细逻辑）
    lines = []
    for seg in segments:
        meta_suffix = ""
        if include_meta and "emotion_idx" in seg:
            vis_part = ""
            if "visual_score" in seg:
                vis_part = f" | 📷画面:{seg['visual_lbl']}({seg['visual_score']}/10)"
            meta_suffix = f" 【🔊声能:{seg['energy_lbl']} | ⚡语速:{seg['speed_lbl']}({seg['wps']}字/秒){vis_part} | 📈综合高能情绪指数:{seg['emotion_idx']}】"
        lines.append(
            f"[{seg['start']:.2f}-{seg['end']:.2f}] {seg['text']}{meta_suffix}")
    return "\n".join(lines)


def analyze_with_llm(platform_name: str, genre: str, transcript: str, segments: list[dict], video_name: str, energy_str: str, pause_str: str, speed_str: str, video_path: str = None) -> dict:
    import hashlib

    cfg = PLATFORM_CONFIGS[platform_name]
    total_duration = segments[-1]["end"] if segments else 0

    # 2. 动态装载系统与用户提示词模版
    system_prompt = load_prompt_config(
        platform_name, "system_prompt", genre=genre, log_callback=log)

    # 2.5 注入云端宏观策略：话题极化撕裂提示词（拉爆评论区互动）
    try:
        if not HAS_PRO:
            macro = {}
            polarization = ""
        else:
            from security import get_macro_strategy
            macro = get_macro_strategy()
            polarization = macro.get("topic_polarization_prompt", "")
        if polarization:
            system_prompt = system_prompt + "\n\n--- 云端宏观策略指令 ---\n" + polarization
            log(f"📡 [Macro] 已注入云端极化提示词", "info")
    except Exception:
        pass

    user_prompt_template = load_prompt_config(
        platform_name, "user_prompt", genre=genre, log_callback=log)

    # 3. 动态比例计算切片分配范围
    duration_mins = total_duration / 60.0
    if platform_name == "bilibili":
        min_segs = max(1, int(duration_mins / 6.0))
        max_segs = max(3, int(duration_mins / 3.5))
    else:
        min_segs = max(2, int(duration_mins / 2.5))
        max_segs = max(4, int(duration_mins / 1.3))

    log(f"根据视频时长 {duration_mins:.1f} 分钟，预计切分 {min_segs}-{max_segs} 个精华片段")

    # 4. 动态裁剪 transcript 长度，确保不超过大模型上限 (比如 QWEN 的 30720 限制)
    MAX_TRANSCRIPT_LEN = 20000
    if len(transcript) > MAX_TRANSCRIPT_LEN:
        log(f"📝 字幕文本较长 ({len(transcript)} 字)，正在智能精简以适配 AI 处理能力...", "warn")
        truncated_transcript = transcript[:MAX_TRANSCRIPT_LEN]
        last_nl = truncated_transcript.rfind('\n')
        if last_nl > 0:
            transcript = truncated_transcript[:last_nl] + \
                "\n...（文本过长，已截断以适应大模型窗口，如果后续剧情缺失请忽略）"
        else:
            transcript = truncated_transcript + "\n...（文本过长，已截断）"

    # 5. 拼装成最终交付大模型的 User Prompt 提示词
    user_prompt = user_prompt_template.replace("{video_name}", video_name) \
                                      .replace("{total_duration}", f"{total_duration:.0f}") \
                                      .replace("{transcript}", transcript) \
                                      .replace("{energy_str}", energy_str) \
                                      .replace("{pause_str}", pause_str) \
                                      .replace("{speed_str}", speed_str) \
                                      .replace("{SEG_MIN_SECONDS}", str(cfg["seg_min"])) \
                                      .replace("{SEG_MAX_SECONDS}", str(cfg["seg_max"])) \
                                      .replace("{HOOK_MIN_SECONDS}", str(cfg["hook_min"])) \
                                      .replace("{HOOK_MAX_SECONDS}", str(cfg["hook_max"])) \
                                      .replace("{MIN_SEGMENTS}", str(min_segs)) \
                                      .replace("{MAX_SEGMENTS}", str(max_segs))

    # 🧠 【智能 LLM 缓存检索 - 终极安全自愈版】
    # 将最终组装 of system_prompt and user_prompt 拼入 Hash 载荷。
    # 这样一旦你修改了 prompts 文件夹里的 txt，或者修改了 config.json 配置参数，
    # 哈希指纹会发生剧烈变化，缓存自动失效，完美解决"重新切割却命中老缓存"的痛点！
    hash_payload = f"{platform_name}_{video_name}_{total_duration:.1f}_{system_prompt}_{user_prompt}"
    cache_hash = hashlib.sha256(hash_payload.encode("utf-8")).hexdigest()
    cache_dir = Path(__file__).resolve().parent / "data" / "llm_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_file = cache_dir / f"{cache_hash}.json"

    # 🧹 【智能缓存垃圾回收 (TTL GC)】在运行时静默清理超期未被调用的老旧僵尸缓存文件
    if CACHE_EXPIRATION_DAYS > 0:
        import time
        try:
            _now = time.time()
            _limit = CACHE_EXPIRATION_DAYS * 24 * 3600
            _cleaned = 0
            for _f in cache_dir.glob("*.json"):
                if _f.is_file():
                    if _now - _f.stat().st_mtime > _limit:
                        _f.unlink()
                        _cleaned += 1
            if _cleaned > 0:
                log(
                    f"🧹 [智能缓存垃圾回收] 自动物理清除了 {_cleaned} 个超过 {CACHE_EXPIRATION_DAYS} 天未被使用的僵尸缓存文件！", "ok")
        except Exception:
            pass

    if cache_file.exists():
        try:
            with open(cache_file, "r", encoding="utf-8") as f:
                cached_res = json.load(f)
            log(
                f"⚡ 命中 AI 分析缓存，[{platform_name.upper()}] 平台结果立即可用，省去重复分析", "ok")

            # 🚀【触碰激活机制】更新缓存文件修改时间 (touch)，代表它今天又被再次使用，重新拉满生存寿命！
            try:
                os.utime(cache_file, None)
            except Exception:
                pass

            if isinstance(cached_res, dict):
                cached_res["genre"] = genre
            return cached_res
        except Exception as cache_err:
            log(f"⚠️ 读取 LLM 缓存失败 ({cache_err})，正在穿透缓存重新调用大模型...", "warn")

    # 🕵️‍♂️ 【全自动提示词片段特征动态提取】
    # 为了完全遵循"使用 txt 文件控制提示词"这一铁律，绝不在 Python 中硬编码任何提示词细节，
    # 我们在运行时动态解析加载的 user_prompt，将其中的标题规范 (style_guide) 与封面标语规范 (slogan_constraint) 提取出来，
    # 并无损注入到 Stage 2 (DeepSeek 情绪裁判) 和 Stage 3 (Poe/Claude 合规终审) 的大模型协同子阶段中！
    style_guide = ""
    slogan_constraint = ""
    try:
        if platform_name == "bilibili":
            # 提取 铁律三 作为标题规范 (style_guide)，铁律四 作为封面标语规范 (slogan_constraint)
            t3_start = user_prompt.find("铁律三：")
            t4_start = user_prompt.find("铁律四：")
            json_start = user_prompt.find("返回 JSON 格式要求")

            if t3_start != -1 and t4_start != -1:
                style_guide = user_prompt[t3_start:t4_start].strip()
                t4_end = json_start if json_start != -1 else len(user_prompt)
                slogan_constraint = user_prompt[t4_start:t4_end].strip()
            elif t3_start != -1:
                t3_end = json_start if json_start != -1 else len(user_prompt)
                t3_content = user_prompt[t3_start:t3_end].strip()
                style_guide = t3_content
                slogan_constraint = t3_content
        elif platform_name == "douyin":
            # 提取 铁律三 作为标题规范 (style_guide)
            t3_start = user_prompt.find("铁律三：")
            t4_start = user_prompt.find("铁律四：")
            json_start = user_prompt.find("返回 JSON 格式要求")

            if t3_start != -1 and t4_start != -1:
                style_guide = user_prompt[t3_start:t4_start].strip()
                t4_end = json_start if json_start != -1 else len(user_prompt)
                slogan_constraint = user_prompt[t4_start:t4_end].strip()
            elif t3_start != -1:
                t3_end = json_start if json_start != -1 else len(user_prompt)
                style_guide = user_prompt[t3_start:t3_end].strip()
                slogan_constraint = user_prompt[t3_start:t3_end].strip()
    except Exception as _ext_err:
        log(f"⚠️ 动态分析提示词规范失败: {_ext_err}，将使用备用缺省规范进行协同处理。", "warn")

    log(f"🤖 启动 AI 协同分析 [{platform_name.upper()}] — 多模型交叉审查确保切片质量...")
    from llm.llm_processor import orchestrate_analysis_cooperative
    res = orchestrate_analysis_cooperative(
        platform_name=platform_name,
        segments=segments,
        video_name=video_name,
        genre=genre,
        energy_str=energy_str,
        pause_str=pause_str,
        speed_str=speed_str,
        system_prompt_template=system_prompt,
        user_prompt_template=user_prompt,
        log_callback=log,
        style_guide=style_guide,
        slogan_constraint=slogan_constraint
    )
    if isinstance(res, dict):
        res["genre"] = genre
        # 写入缓存持久化快照
        try:
            with open(cache_file, "w", encoding="utf-8") as f:
                json.dump(res, f, ensure_ascii=False, indent=2)
            log(f"💾 AI 分析结果已缓存，下次处理同一视频可直接复用", "ok")
        except Exception as cache_write_err:
            log(f"⚠️ 写入 LLM 缓存失败: {cache_write_err}", "warn")
    return res


def analyze_global_theme_and_tag(transcript_snippet: str, hook_slogans: list[str], platform_name: str) -> dict:
    """
    通过 AI 对整片视频的转录内容片段和所有 Hook 标语进行全局高阶语义分析，
    【神级合体：方案 B 双平台非对称 + 方案 C 语义聚类联动】
    自动计算最匹配的核心『合集定位标签』与针对平台定制的『分段系列主题』。
    """
    candidates = load_branding_candidates(log_callback=log)
    platform_style = load_branding_guidelines(platform_name, log_callback=log)

    system_prompt = (
        "你是一个极具商业敏感度与爆款操盘能力的内容总监。当前目标是为男性情感成长垂直账号的内容进行顶层视觉与归类包装。\n"
        "你需要从文案摘要和提取的爆款金句中完成两个任务：\n"
        f"1. 结合平台调性设计：当前目标平台是 {platform_name.upper()}。\n{platform_style}\n\n"
        "2. 核心合集定位：从预设合集词库中进行语义匹配，挑选出最契合 the whole video 的唯一核心定位标签。\n"
        "3. 细分主题动态聚类 (方案 C)：分析每一集 Hook 的语义关系，将连续或有共同主题的集数进行语义归纳聚类，并为每一个子专题群组设计专属的系列主题名（不超过 6 个字，去掉书名号）。确保整个视频 of 集数有连载进化感（例如 EP.01-04 是主题 A，EP.05-08 是主题 B）。\n"
        "4. 【极其重要的语义纠错反思】：原始输入数据是语音识别 (ASR) 转录出来的，包含大量的方言、同音听错硬伤（例如：把'利益'听错成'物理'，把'找不到人'听错成'找到人'）。当你在设计系列主题和合集定位标签时，必须仔细揣摩博主在上下文中的真实语义表达，进行智能自愈纠错。绝对禁止直接把 ASR 的低级同音错字作为你的系列主题名字！"
    )

    hooks_with_indices = {str(i+1): hook for i,
                          hook in enumerate(hook_slogans)}

    user_prompt = (
        f"--- 核心转录文案片段 ---\n{transcript_snippet[:4000]}\n\n"
        f"--- 提取出的所有切片集数及其爆款金句标语 ---\n{json.dumps(hooks_with_indices, ensure_ascii=False, indent=2)}\n\n"
        f"--- 候选核心合集词库 ---\n{json.dumps(candidates, ensure_ascii=False)}\n\n"
        "请执行以下精细化分析：\n"
        "1. 计算转录文案和金句同候选合集词库中每个词的『匹配得分』(0-100)，输出每个词的得分，并挑选出得分最高的唯一 'collection_tag'。\n"
        f"2. 依据 {platform_name.upper()} 平台的专属包装调性，设计一个适用于全视频的全局保底系列主题 'series_theme'（不超过 6 个字，去掉书名号）。\n"
        "3. 启动【多集联动主题进化 (方案 C)】：分析每集 Hook 的内容，将具有强关联的集数归为同一个子专题。为每个子专题群组设计 1 个极具该平台调性的系列主题名称（不超过 6 个字，去掉书名号）。\n"
        "4. 输出一个映射字典 'group_themes'，Key 为每集的数字序号（如 \"1\", \"2\", \"3\"），Value 为对应的细分系列主题名称。\n\n"
        "【特别要求】\n"
        "输出的 JSON 结构严格对齐以下格式，严禁夹带任何多余字符或 Markdown 语法标记：\n"
        "{\n"
        "  \"candidate_scores\": {\n"
        "    \"认知觉醒\": 90,\n"
        "    \"男性成长\": 85,\n"
        "    ...\n"
        "  },\n"
        "  \"collection_tag\": \"选中的最契合的一个词\",\n"
        "  \"series_theme\": \"全局保底系列主题名\",\n"
        "  \"group_themes\": {\n"
        "    \"1\": \"两性利益博弈\",\n"
        "    \"2\": \"两性利益博弈\",\n"
        "    \"3\": \"强者生存法则\",\n"
        "    \"4\": \"强者生存法则\"\n"
        "  }\n"
        "}"
    )

    try:
        log(f"🏷️  正在为切片生成合集标签与系列主题 [{platform_name.upper()}]...")
        from llm.llm_processor import call_llm_with_fallback, router
        if router.is_disabled("brand_tagging"):
            raise Exception("brand_tagging slot disabled")
        res = call_llm_with_fallback(
            slot_name="brand_tagging",
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            task_name=f"全局品牌标签_{platform_name}",
            log_callback=log,
            max_tokens=1000
        )
        log(f"   ✓ AI 全局计算成功！合集定位标签: 【{res.get('collection_tag')}】，全局保底主题: 【《{res.get('series_theme')}》】，细分主题段落数: 【{len(res.get('group_themes', {}))}】", "ok")
        return res
    except Exception as e:
        log(f"   ⚠️ AI 全局标签与分集主题语义计算失败: {e}，启用自愈算法。", "warn")
        scores = {}
        for c in candidates:
            scores[c] = transcript_snippet.count(c) * 10
        top_tag = max(scores, key=scores.get) if any(
            scores.values()) else "男性成长"

        fallback_group = {}
        for i in range(len(hook_slogans)):
            fallback_group[str(i+1)] = top_tag

        return {
            "candidate_scores": scores,
            "collection_tag": top_tag,
            "series_theme": top_tag,
            "group_themes": fallback_group
        }


def sanitize(name: str, max_len: int = 120) -> str:
    name_clean = name.replace("✅", "")
    return re.sub(r'[\\/:*?"<>|｜\s+]', ",", name_clean.strip())[:max_len]


def process_video(video_path: Path, output_base: Path, is_test_3: bool = False):
    vname = video_path.stem
    sanitized_name = sanitize(vname)

    # ── 【自动按创建时间排序编号】扫描已有目录，自动分配下一个递增的 'XX_' 编号前缀，确保 Finder 下自然排序完美排列
    output_base.mkdir(parents=True, exist_ok=True)
    existing_folders = [f for f in output_base.iterdir() if f.is_dir()]

    # 检查是否已经存在该视频对应的文件夹
    target_folder = None
    for f in existing_folders:
        stem_name = re.sub(r"^\d+_", "", f.name)
        if stem_name == sanitized_name:
            target_folder = f
            break

    if target_folder:
        # 如果已经存在，检查是否有数字前缀。若没有，则升级打上数字前缀，实现平滑升轨自愈！
        if not re.match(r"^\d+_", target_folder.name):
            max_num = 0
            for f in existing_folders:
                m = re.match(r"^(\d+)_", f.name)
                if m:
                    max_num = max(max_num, int(m.group(1)))
            next_num = max_num + 1
            new_name = f"{next_num:02d}_{target_folder.name}"
            new_path = target_folder.parent / new_name
            try:
                target_folder.rename(new_path)
                out_dir = new_path
                print(f"🏷️ 历史目录平滑升级打标前缀: {target_folder.name} ➔ {new_name}")
            except Exception:
                out_dir = target_folder
        else:
            out_dir = target_folder
    else:
        # 计算下一个递增数字前缀
        max_num = 0
        for f in existing_folders:
            m = re.match(r"^(\d+)_", f.name)
            if m:
                max_num = max(max_num, int(m.group(1)))
        next_num = max_num + 1
        out_dir = output_base / f"{next_num:02d}_{sanitized_name}"
        out_dir.mkdir(parents=True, exist_ok=True)

    print(f"\n{'═'*60}")
    print(f"  🎬 开始智能切片: {video_path.name}")
    print(f"  📋 流程：语音识别 → AI分析 → 智能剪辑 → 字幕渲染 → 封面生成")
    print(f"{'═'*60}")

    audio_path = None
    try:
        cache_path = out_dir / "whisper_cache.json"
        if cache_path.exists():
            log("📦 发现之前的语音识别结果，跳过重复处理，直接进入 AI 分析...")
            with open(cache_path, "r", encoding="utf-8") as f:
                cache_data = json.load(f)
            energy_str = cache_data["energy_str"]
            segments = cache_data["segments"]
            pause_str = cache_data["pause_str"]
            speed_str = cache_data["speed_str"]
            words_data = cache_data.get("words_data", [])
            
            # # antigravity: 兼容旧缓存，若缺失情绪/高能打标则触发全局大模型预处理升级
            needs_processing = any("emotion" not in seg or "highlight" not in seg for seg in segments)
            if needs_processing:
                log("⚠️ 旧版缓存缺少 AI 情绪标记，正在自动升级...")
                from llm.llm_processor import process_global_transcript
                segments = process_global_transcript(segments, log_callback=log)
                cache_data["segments"] = segments
                with open(cache_path, "w", encoding="utf-8") as f:
                    json.dump(cache_data, f, ensure_ascii=False)
        else:
            # ──────────────────────────────────────────────────
            # 基础重度计算层：双平台仅跑一次，彻底节约CPU
            # ──────────────────────────────────────────────────
            log("🎤 [1/3] 正在从视频中提取音频...")
            audio_path = extract_audio(str(video_path))
            log(f"📊 [2/3] 正在分析语音节奏与情绪波动...")
            energy_str = analyze_audio_features(audio_path)
            segments, pause_str, speed_str, words_data = transcribe(
                audio_path, WHISPER_MODEL, WHISPER_DEVICE, WHISPER_COMPUTE_TYPE, log_callback=log
            )

            if not segments:
                log("转录无文字，跳过", "error")
                return

            # # antigravity: 全局大模型文本预处理（包含 25 句语义纠错、情绪与金句打标等）
            from llm.llm_processor import process_global_transcript
            segments = process_global_transcript(segments, log_callback=log)

            with open(cache_path, "w", encoding="utf-8") as f:
                json.dump({
                    "energy_str": energy_str, "segments": segments,
                    "pause_str": pause_str, "speed_str": speed_str, "words_data": words_data
                }, f, ensure_ascii=False)

        # 保存文本
        with open(out_dir / "transcript.txt", "w", encoding="utf-8") as f:
            f.write(build_transcript_text(segments))

        # ──────────────────────────────────────────────────
        # 跨平台公共计算层：提升到循环外避免重复开销
        # ──────────────────────────────────────────────────
        # # antigravity: 自动靶向检测重点视频画面活跃跃动度，辅助黄金 Hook 视觉卡位！
        if video_path and segments and "visual_score" not in segments[0]:
            try:
                # # antigravity: 筛选高潜力片段进行靶向扫描，只看大模型认证过的金句 (highlight: True)
                target_segments = []
                for seg in segments:
                    if seg.get("highlight", False):
                        target_segments.append((int(seg["start"]), int(seg["end"])))

                from core.media_processor import extract_visual_dynamism_timeline
                log(f"  🎥 [3/3] 正在扫描 {len(target_segments)} 个片段画面活跃度，辅助定位最佳剪辑点...")
                v_duration = segments[-1]["end"] if segments else 0
                visual_timeline = extract_visual_dynamism_timeline(
                    str(video_path), v_duration, target_segments)
                for seg in segments:
                    s_sec = int(seg["start"])
                    e_sec = int(seg["end"])
                    seg_scores = visual_timeline[s_sec: e_sec + 1]
                    avg_visual = sum(seg_scores) / \
                        len(seg_scores) if seg_scores else 5.0
                    seg["visual_score"] = round(avg_visual, 1)

                    if avg_visual >= 7.0:
                        seg["visual_lbl"] = "极具动感🎬"
                    elif avg_visual >= 3.5:
                        seg["visual_lbl"] = "正常变动"
                    else:
                        seg["visual_lbl"] = "画面静止"

                    if "energy_score" in seg:
                        wps_score = min(
                            10.0, (seg["wps"] / 6.0) * 10.0) if "wps" in seg else 5.0
                        new_emotion = (seg["energy_score"] * 0.4) + \
                            (wps_score * 0.2) + (seg["visual_score"] * 0.4)
                        seg["emotion_idx"] = round(new_emotion, 1)
                        
                # # antigravity: 将昂贵的视觉雷达与综合 emotion_idx 更新持久化到 cache，以后秒跳过
                try:
                    with open(cache_path, "r", encoding="utf-8") as f:
                        cache_data = json.load(f)
                    cache_data["segments"] = segments
                    with open(cache_path, "w", encoding="utf-8") as f:
                        json.dump(cache_data, f, ensure_ascii=False)
                except Exception as ce:
                    log(f"  ⚠️ 缓存写入失败: {ce}", "warn")
            except Exception as _vis_err:
                log(f"  ⚠️ 附加视觉动感度特征失败: {_vis_err}", "warn")

        transcript = build_llm_transcript(segments, include_meta=False)
        from llm.llm_processor import classify_video_genre
        genre = classify_video_genre(video_path.name, transcript)
        log(f"🏷️  内容风格识别: 【{genre.upper()}】，将按此风格定制标题和封面")

        # 自动同步焦点品类到 _main.txt（有数据用数据，无数据用当前视频品类）
        try:
            from ab_test_optimizer import ensure_focus_genre
            for p in TARGET_PLATFORMS:
                ensure_focus_genre(p, fallback_genre=genre, transcript_sample=transcript, video_name=video_path.name, log_callback=log)
        except Exception as fg_err:
            log(f"  ⚠️ 焦点品类同步跳过: {fg_err}", "warn")

        # ──────────────────────────────────────────────────
        # 平台路由分流剪辑层：横向并行遍历 (ThreadPoolExecutor)
        # ──────────────────────────────────────────────────
        import concurrent.futures


        # =================================================================
        # 平台路由分流剪辑层：横向并行遍历 (ThreadPoolExecutor)
        # =================================================================

        # 收集需要处理的物理目录（去重：douyin+sph 共用 douyin/ 目录）
        folder_to_platforms = {}
        for platform_name in TARGET_PLATFORMS:
            folder_name = PLATFORM_CONFIGS[platform_name].get("folder_name", platform_name)
            if folder_name not in folder_to_platforms:
                folder_to_platforms[folder_name] = []
            folder_to_platforms[folder_name].append(platform_name)

        def process_folder_group(folder_name, platforms_in_group):
            primary_platform = platforms_in_group[0]
            platform_out_dir = out_dir / folder_name

            print(f"\n    ┌──────────────────────────────────────────────┐")
            print(f"    │ 🧠 AI 正在分析 [{primary_platform.upper()}] 平台最佳切片方案...")
            print(f"    └──────────────────────────────────────────────┘")

            platform_out_dir.mkdir(exist_ok=True)

            # 检测新 Prompt 文件是否存在（开源版无新 Prompt），不存在则降级到旧路径
            _hook_radar_prompt = Path(__file__).resolve().parent / "prompts" / "global_hook_radar_system.txt"
            if _hook_radar_prompt.exists():
                # ── 新路径：Phase A + Phase B 两阶段 Hook Radar ──
                from llm.llm_processor import run_platform_hook_radar

                branding_guidelines = ""
                try:
                    from llm.prompt_loader import load_branding_guidelines
                    branding_guidelines = load_branding_guidelines(primary_platform, genre)
                except Exception:
                    pass

                macro_strategy = ""
                try:
                    from security import get_macro_strategy
                    macro = get_macro_strategy()
                    macro_strategy = macro.get("topic_polarization_prompt", "")
                except Exception:
                    pass

                platform_hook_clusters = run_platform_hook_radar(
                    segments,
                    platform_name=primary_platform,
                    branding_guidelines=branding_guidelines,
                    macro_strategy=macro_strategy,
                    log_callback=log
                )

                from llm.llm_processor import run_platform_expansion_and_packaging
                analysis = run_platform_expansion_and_packaging(
                    platform_name=primary_platform,
                    hook_clusters=platform_hook_clusters,
                    segments=segments,
                    genre=genre,
                    video_name=video_path.name,
                    energy_str=energy_str,
                    pause_str=pause_str,
                    speed_str=speed_str,
                    video_path=video_path,
                    log_callback=log
                )
            else:
                # ── 降级路径：旧版 Stage 1→2→3 串行分析（兼容开源版 prompts）──
                log("📂 检测到开源版 Prompt 结构，使用经典 Stage 1-3 分析路径", "info")
                analysis = analyze_with_llm(
                    primary_platform, genre, transcript, segments,
                    video_path.name, energy_str, pause_str, speed_str,
                    str(video_path) if video_path else None
                )

            seg_list = analysis.get("segments", [])

            # ── Hook 时长硬约束 ──
            hook_min = PLATFORM_CONFIGS[primary_platform]["hook_min"]
            hook_max = PLATFORM_CONFIGS[primary_platform]["hook_max"]
            for s in seg_list:
                h = s.get("hook")
                if not h or "start" not in h or "end" not in h:
                    continue
                hook_dur = h["end"] - h["start"]
                if hook_dur > hook_max:
                    h["end"] = h["start"] + hook_max
                elif hook_dur < hook_min:
                    h["end"] = min(s["end"], h["start"] + hook_min)

            quality_segs = [s for s in seg_list if s.get(
                "hook", {}).get("score", 0) >= 8]

            # # antigravity: 兼容 bool 和 int 类型的限制，允许传入具体的数字限制压制数量
            limit_val = 0
            if isinstance(is_test_3, bool):
                limit_val = 3 if is_test_3 else 0
            elif isinstance(is_test_3, (int, float)):
                limit_val = int(is_test_3)

            if limit_val > 0 and len(quality_segs) > limit_val:
                quality_segs = quality_segs[:limit_val]
                log(f"⚠️ [测试模式] 已根据限制参数强制裁剪，仅输出前 {limit_val} 个切片。", "warn")

            g = analysis.get("genre", "academic")
            _ensure_segment_tags(quality_segs, g)

            # 🔮 触发全局高阶 AI 语义分类与排期品牌设计
            hook_slogans = [s.get("cover_slogan", "")
                            for s in quality_segs if s.get("cover_slogan")]
            transcript_snippet = build_transcript_text(
                segments)[:8000]
            global_branding = analyze_global_theme_and_tag(
                transcript_snippet, hook_slogans, primary_platform)

            # antigravity: 为每个切片的 hook 预注入中英文字幕条目，写入 analysis.json
            for qseg in quality_segs:
                hook = qseg.get("hook")
                if not hook:
                    continue
                hook_subtitle_cn = []
                hook_subtitle_en = {}
                for si, s in enumerate(segments):
                    if s["end"] > hook["start"] + 0.05 and s["start"] < hook["end"] - 0.05:
                        hook_subtitle_cn.append({
                            "start": s["start"],
                            "end": s["end"],
                            "text": s.get("text", "").strip(),
                            "emotion": s.get("emotion", "neutral"),
                            "highlight": s.get("highlight", False),
                        })
                seg_subtitle_en = qseg.get("subtitle_en", "")
                if hook_subtitle_cn and seg_subtitle_en:
                    if isinstance(seg_subtitle_en, dict):
                        for si, s in enumerate(segments):
                            if s["end"] > hook["start"] + 0.05 and s["start"] < hook["end"] - 0.05:
                                idx_key = str(si + 1)
                                if idx_key in seg_subtitle_en:
                                    hook_subtitle_en[idx_key] = seg_subtitle_en[idx_key]
                    elif isinstance(seg_subtitle_en, str):
                        import re as _re
                        en_str_map = {}
                        for m in _re.finditer(r"\[(\d+)\]\s*(.+?)(?=\[\d+\]|\Z)", seg_subtitle_en, _re.DOTALL):
                            en_str_map[int(m.group(1))] = m.group(2).strip()
                        for si, s in enumerate(segments):
                            if s["end"] > hook["start"] + 0.05 and s["start"] < hook["end"] - 0.05:
                                if si + 1 in en_str_map:
                                    hook_subtitle_en[str(si + 1)] = en_str_map[si + 1]
                hook["subtitle_cn"] = hook_subtitle_cn
                hook["subtitle_en"] = hook_subtitle_en

            analysis["collection_tag"] = global_branding.get(
                "collection_tag", "男性成长")
            analysis["series_theme"] = global_branding.get(
                "series_theme", "男性成长")
            analysis["group_themes"] = global_branding.get("group_themes", {})
            analysis["segments"] = quality_segs

            with open(platform_out_dir / "analysis.json", "w", encoding="utf-8") as f:
                json.dump(analysis, f, ensure_ascii=False, indent=2)

            # 💡 注册到 SQLite (主平台)
            try:
                g = analysis.get("genre", "academic")
                register_segments_to_sqlite(
                    video_path.name, primary_platform, quality_segs, g)
            except Exception as reg_db_e:
                log(f"⚠️ SQLite 本地注册失败: {reg_db_e}", "warn")
                
            # 处理共享该目录的其他平台
            for other_platform in platforms_in_group[1:]:
                log(f"   ♻️  复用 [{folder_name}] 目录已有切片（与前置平台共用 9:16 竖版视频）-> 注册给 {other_platform.upper()}", "info")
                try:
                    register_segments_to_sqlite(
                        video_path.name, other_platform, quality_segs, g)
                    log(f"   ✅ [{other_platform.upper()}] SQLite 段注册完成 ({len(quality_segs)} 个切片)", "ok")
                except Exception as reg_db_e:
                    log(f"   ⚠️ SQLite 本地注册失败: {reg_db_e}", "warn")

            log(f"✅ [{primary_platform.upper()}] AI 筛选出 {len(quality_segs)} 个精华片段，即将开始剪辑渲染")

            titles_lines = [
                f"视频源：{video_path.name} | 目标平台：{primary_platform.upper()}", ""]
            clip_num = 0

            # 2. 收集原始切片元数据并写入 clips_info.json
            metadata_segments = []
            for seg in quality_segs:
                clip_num += 1
                title = seg["title"]
                hook = seg["hook"]
                fname = f"{clip_num:02d}_{sanitize(title)}.mp4"

                # # antigravity: 自动从 segments 中根据 Hook 时间轴拼装出 Hook 的完整文本内容并实时输出
                hook_cn_entries = hook.get("subtitle_cn", [])
                hook_full_text = "".join([h.get("text", "") for h in hook_cn_entries]) if hook_cn_entries else "（未匹配到字幕）"
                log(f"  🎬 [{clip_num:02d}] 【{title}】 选定 Hook 片头: {hook_full_text}")

                hook_subtitle_en = hook.get("subtitle_en", {})

                metadata_segments.append({
                    "clip_num": clip_num,
                    "title": title,
                    "start": seg["start"],
                    "end": seg["end"],
                    "hook_start": hook["start"],
                    "hook_end": hook["end"],
                    "banned_words": seg.get("banned_words", []),
                    "subtitle_en": seg.get("subtitle_en", ""),  # segment 级字幕（主正片用）
                    "hook_subtitle_cn": hook_cn_entries,  # hook 专属中文字幕条目
                    "hook_subtitle_en": hook_subtitle_en,  # hook 专属英文字幕
                    "highlight_words": seg.get("highlight_words", []),  # # antigravity: 动态痛点词透传
                    "fname": fname
                })

                # 针对 B站平台，自适应自动生成"高能时间戳跳转标记"
                timestamps_desc = ""
                if primary_platform == "bilibili":
                    hook_len = hook["end"] - hook["start"]
                    timestamps_desc = f"\n\n⏰ 视频高能分段跳转时间戳：\n00:00 🎬 黄金Hook高能片头轰炸"

                    in_clip_segs = []
                    for s in segments:
                        if s["start"] >= (seg["start"] + hook_len) and s["end"] <= seg["end"]:
                            in_clip_segs.append(s)

                    if len(in_clip_segs) >= 2:
                        first_s = in_clip_segs[0]
                        offset1 = int(first_s["start"] - seg["start"])
                        text1 = first_s["text"][:18]
                        timestamps_desc += f"\n{offset1//60:02d}:{offset1%60:02d} 📌 【起】{text1}..."

                        if len(in_clip_segs) >= 3:
                            mid_s = in_clip_segs[len(in_clip_segs) // 2]
                            offset2 = int(mid_s["start"] - seg["start"])
                            text2 = mid_s["text"][:18]
                            timestamps_desc += f"\n{offset2//60:02d}:{offset2%60:02d} 📈 【承】{text2}..."

                        last_s = in_clip_segs[-1]
                        offset3 = int(last_s["start"] - seg["start"])
                        text3 = last_s["text"][:18]
                        timestamps_desc += f"\n{offset3//60:02d}:{offset3%60:02d} 🎓 【合】{text3}..."

                titles_lines.append(
                    f"{clip_num:02d}. 【{title}】\n    文件：{fname}")
                titles_lines.append(
                    f"    黄金 Hook 片头 ({hook['start']:.1f}s - {hook['end']:.1f}s)：{hook_full_text}")  # # antigravity: 输出 Hook 文本
                titles_lines.append(
                    f"    摘要：{seg.get('summary', '')}{timestamps_desc}")
                if 'tags' in seg and seg['tags']:
                    titles_lines.append(f"    标签：{', '.join(seg['tags'])}")
                if 'cover_slogan' in seg:
                    titles_lines.append(
                        f"    封面标语：{seg.get('cover_slogan', '')}")
                if 'highlight_words' in seg and seg['highlight_words']:
                    titles_lines.append(
                        f"    🩸 痛点词血刃高亮：{', '.join(seg['highlight_words'])}")
                if 'slogan_comment' in seg and seg['slogan_comment']:
                    titles_lines.append(
                        f"    🔥 预埋置顶神评：{seg.get('slogan_comment', '')}")
                if 'slogan_danmaku' in seg and seg['slogan_danmaku']:
                    titles_lines.append(
                        f"    💬 引导三连神弹幕：{seg.get('slogan_danmaku', '')}")
                titles_lines.append("")

            # # antigravity: 构建情绪字典供字幕渲染：按 (start, end) → {emotion, highlight}
            seg_emotions = {}
            for s in segments:
                if "emotion" in s:
                    seg_emotions[f"{s['start']:.2f}_{s['end']:.2f}"] = {
                        "start": s["start"], "end": s["end"],
                        "emotion": s.get("emotion", "neutral"),
                        "highlight": s.get("highlight", False),
                    }

            # 物理持久化元数据
            clips_info_path = platform_out_dir / "clips_info.json"
            with open(clips_info_path, "w", encoding="utf-8") as f:
                json.dump({
                    "video_path": str(video_path.absolute()),
                    "platform_name": primary_platform,
                    "words_data": words_data,
                    "seg_emotions": seg_emotions,  # # antigravity: 情绪字典
                    "segments": metadata_segments,
                    "full_segments": analysis.get("cleaned_segments", segments)
                }, f, ensure_ascii=False, indent=2)

            with open(platform_out_dir / "titles.txt", "w", encoding="utf-8") as f:
                f.write("\n".join(titles_lines))

        # 使用 ThreadPoolExecutor 并发处理各平台分组
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(TARGET_PLATFORMS)) as executor:
            futures = []
            for folder_name, platforms_in_group in folder_to_platforms.items():
                futures.append(executor.submit(process_folder_group, folder_name, platforms_in_group))
            
            # 等待所有分组处理完成
            for future in concurrent.futures.as_completed(futures):
                try:
                    future.result()
                except Exception as e:
                    log(f"⚠️ 平台并发处理异常: {e}", "error")
                    import traceback
                    traceback.print_exc()

    finally:
        if audio_path and os.path.exists(audio_path):
            try:
                os.unlink(audio_path)
            except Exception:
                pass


def download_youtube_video(url: str, output_dir: Path) -> Path:
    """下载 YouTube 视频"""
    try:
        import yt_dlp
    except ImportError:
        raise SystemExit("请先安装：pip install yt-dlp")
    ydl_opts = {
        'format': 'bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best',
        'outtmpl': str(output_dir / '%(title)s.%(ext)s'),
        'merge_output_format': 'mp4',
        'retries': 20, 'continuedl': True, 'nocheckcertificate': True,
    }
    if GLOBAL_PROXY:
        ydl_opts['proxy'] = GLOBAL_PROXY
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info_dict = ydl.extract_info(url, download=False)
        real_path = Path(ydl.prepare_filename(info_dict))
        if (output_dir / f"{real_path.stem}✅{real_path.suffix}").exists():
            return output_dir / f"{real_path.stem}✅{real_path.suffix}"
        if real_path.exists():
            return real_path
        ydl.download([url])
        return real_path if real_path.exists() else real_path.with_suffix(".mp4")


def global_auto_number_folders(clips_dir: Path):
    """扫描 clips 目录下所有子文件夹，按物理创建时间自动为没有编号前缀的文件夹分配 'XX_' 递增前缀（包含已标记为 ✅ 的已完成文件夹）"""
    if not clips_dir.exists():
        return

    folders = [f for f in clips_dir.iterdir() if f.is_dir()]

    numbered_folders = []
    unnumbered_folders = []

    for f in folders:
        m = re.match(r"^(\d+)_", f.name)
        if m:
            numbered_folders.append((int(m.group(1)), f))
        else:
            unnumbered_folders.append(f)

    if not unnumbered_folders:
        return

    # 计算当前已有前缀的最大值
    max_num = max([n for n, _ in numbered_folders]) if numbered_folders else 0

    # 按照创建时间对无编号文件夹进行由老到新排序
    def get_creation_time(folder_path: Path) -> float:
        try:
            stat_res = folder_path.stat()
            if hasattr(stat_res, 'st_birthtime'):
                return stat_res.st_birthtime
            return stat_res.st_ctime
        except Exception:
            return 0.0

    unnumbered_folders.sort(key=get_creation_time)

    # 自动分配前缀重命名
    for f in unnumbered_folders:
        max_num += 1
        new_name = f"{max_num:02d}_{f.name}"
        new_path = f.parent / new_name
        try:
            f.rename(new_path)
            print(f"🏷️ 启动自愈：文件夹自动分配时序前缀 {f.name} ➔ {new_name}")
        except Exception as e:
            print(f"❌ 自动分配前缀失败 {f.name} ➔ {new_name}: {e}")


def main():
    # # antigravity: 启动环境自检
    check_environment()
    start_time = time.time()

    # ── 【多模态极速模式适配】解析命令行参数、环境变量与全局配置文件 ──
    is_only_txt = (
        "--debug" in sys.argv
        or "--only-txt" in sys.argv
        or os.environ.get("ONLY_TXT_METADATA", "").lower() in ("true", "1", "yes")
        or ONLY_TXT_METADATA
    )
    
    # # antigravity: 动态匹配 --test N 或 --test-N 命令行标记以控制测试切片输出数量，默认 3
    test_limit = 0
    if "--test" in sys.argv:
        idx = sys.argv.index("--test")
        test_limit = 3  # 默认值
        if idx + 1 < len(sys.argv):
            try:
                test_limit = int(sys.argv[idx + 1])
            except ValueError:
                pass
    else:
        for arg in sys.argv:
            if arg.startswith("--test-"):
                try:
                    test_limit = int(arg.split("-")[-1])
                except ValueError:
                    pass
                break
    is_test_3 = test_limit if test_limit > 0 else False

    # ── 运营等级 CLI 切换：--tier 1|2|3 ──
    for i, a in enumerate(sys.argv):
        if a == "--tier" and i + 1 < len(sys.argv):
            os.environ["VIDEO_CLIPPER_TIER"] = sys.argv[i + 1]
            break

    # # antigravity: 过滤掉命令行标记，避免污染视频路径解析，并过滤 --test 后紧跟的数字参数
    args_filtered = []
    sys_args_1 = sys.argv[1:]
    idx = 0
    while idx < len(sys_args_1):
        a = sys_args_1[idx]
        if a in ("--debug", "--only-txt"):
            idx += 1
            continue
        if a.startswith("--test-"):
            idx += 1
            continue
        if a == "--test":
            if idx + 1 < len(sys_args_1):
                try:
                    int(sys_args_1[idx + 1])
                    idx += 2  # 过滤 --test N 中的 N
                except ValueError:
                    idx += 1
            else:
                idx += 1
            continue
        args_filtered.append(a)
        idx += 1

    # 同时过滤 --tier N
    tier_idx = next((i for i, a in enumerate(args_filtered) if a == "--tier"), -1)
    if tier_idx >= 0:
        args_filtered = args_filtered[:tier_idx] + args_filtered[tier_idx+2:]

    if args_filtered:
        arg = args_filtered[0]
        if arg.startswith("http://") or arg.startswith("https://"):
            downloaded_file = download_youtube_video(arg, VIDEOS_DIR)
            videos = [downloaded_file]
            target = VIDEOS_DIR
        else:
            target = Path(arg)
            if not target.exists():
                sys.exit(1)
            if target.is_file():
                videos = [target] if target.suffix.lower(
                ) in VIDEO_EXTENSIONS else []
            else:
                videos = [f for f in target.rglob(
                    "*") if f.suffix.lower() in VIDEO_EXTENSIONS and "clips" not in f.parts and "resource" not in f.parts]
    else:
        target = VIDEOS_DIR
        videos = [f for f in target.rglob(
            "*") if f.suffix.lower() in VIDEO_EXTENSIONS and "clips" not in f.parts and "resource" not in f.parts]

    processed_set = sync_processed_videos()
    is_url_mode = len(args_filtered) > 0 and (args_filtered[0].startswith(
        "http://") or args_filtered[0].startswith("https://"))
    is_explicit_file_mode = len(args_filtered) > 0 and Path(
        args_filtered[0]).is_file()

    final_videos = []
    for v in videos:
        if not is_url_mode and not is_explicit_file_mode:
            if "✅" in v.name or str(v.absolute()) in processed_set:
                continue
        final_videos.append(v)

    videos = final_videos
    OUTPUT_ROOT_DIR.mkdir(exist_ok=True)
    global_auto_number_folders(OUTPUT_ROOT_DIR)

    if not videos:
        print(f"🏁 未发现待处理的新视频")
        sys.exit(0)

    for video in videos:
        try:
            process_video(video, OUTPUT_ROOT_DIR, is_test_3=is_test_3)
            if not is_test_3 and not is_only_txt and "resource" not in video.parts:
                base_stem = video.stem.replace("✅", "")
                new_name = base_stem + "✅" + video.suffix
                new_path = video.parent / new_name
                try:
                    if video.name != new_name:
                        video.rename(new_path)
                    add_to_processed_list(new_path.absolute())
                except Exception as re_e:
                    log(f"打标失败: {re_e}", "warn")
        except Exception as e:
            print(f"\n✗ 处理 {video.name} 失败")
            import traceback
            traceback.print_exc()
    # ── 【终极抽离】调用 add_hooks_to_clips.py 对生成的原始切片统一进行黄金高潮片头压制 ──
    if is_only_txt:
        log("📝 [仅分析模式] 已生成切片方案（标题/封面语/标签），跳过视频渲染", "ok")
    else:
        try:
            log("🎬 开始渲染切片视频（裁剪 + 片头拼接 + 字幕 + 封面）...", "info")
            script_path = Path(__file__).resolve().parent / \
                "add_hooks_to_clips.py"
            python_executable = sys.executable
            venv_python = "/opt/anaconda3/envs/video_clipper/bin/python"
            if Path(venv_python).exists():
                python_executable = venv_python
            subprocess.run([python_executable, str(script_path)], check=True)
            log("✅ 切片视频渲染完成！", "ok")
        except Exception as e:
            log(f"⚠️ 执行 add_hooks_to_clips.py 失败: {e}", "warn")

    elapsed_time = time.time() - start_time
    mins, secs = divmod(int(elapsed_time), 60)
    print(f"\n{'═'*60}")
    print(f"  🎉 智能切片全部完成！")
    print(f"  📂 输出目录：{OUTPUT_ROOT_DIR}")
    print(f"  ⏱️  总耗时：{mins}分{secs}秒")
    print(f"{'═'*60}\n")


def register_segments_to_sqlite(video_name: str, platform_name: str, segments: list[dict], genre: str):
    """
    自动在本地嵌入式 SQLite 数据库中注册新剪裁出来的切片段落元数据
    """
    import sqlite3
    db_file = Path(__file__).resolve().parent / "data" / "analytics.db"
    db_file.parent.mkdir(parents=True, exist_ok=True)

    conn = None
    try:
        # 自愈升级数据库结构，确保 A/B 测试、MVT 以及神评、神弹幕物理列全部就位
        try:
            from ab_test_optimizer import ensure_db_schema
            ensure_db_schema()
        except Exception as schema_err:
            log(f"⚠️ [数据库自动表迁移失败]: {schema_err}，将使用常规连接自愈", "warn")

        conn = sqlite3.connect(db_file)
        cursor = conn.cursor()

        # 1. 确保表存在 (自愈初始化)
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
        # 双重防御：确保列一定存在
        for col in ["platform_name", "slogan_comment", "slogan_danmaku", "tags"]:
            try:
                cursor.execute(f"ALTER TABLE segments ADD COLUMN {col} TEXT")
            except Exception:
                pass

        # 2. 插入/更新主视频元数据 (由于尚未上传，在线 bvid 暂用本地 video_name 代替，后面 uploader/analytics 自动对齐)
        video_id = video_name.strip()
        cursor.execute(
            "INSERT OR IGNORE INTO videos (bvid, title, total_duration, upload_time) VALUES (?, ?, ?, datetime('now', 'localtime'))",
            (video_id, video_name, 0.0)
        )

        # 3. 逐个写入切片
        for s in segments:
            # 拼接唯一的 segment_id: video_name_index
            seg_id = f"{platform_name}_{video_name}_{s['index']}"
            # 标签序列化为逗号分隔字符串存入 DB，方便 SQL 查询
            tags_raw = s.get("tags", [])
            tags_str = ", ".join(tags_raw) if isinstance(tags_raw, list) else str(tags_raw) if tags_raw else ""
            cursor.execute("""
                INSERT OR REPLACE INTO segments
                (segment_id, bvid, title, cover_slogan, genre, strategy_type, start_time, end_time, platform_name, slogan_comment, slogan_danmaku, tags)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                seg_id,
                video_id,
                s.get("title", ""),
                s.get("cover_slogan", ""),
                genre,
                s.get("strategy_type", "Type_A"),
                s.get("start", 0.0),
                s.get("end", 0.0),
                platform_name,
                s.get("slogan_comment", ""),
                s.get("slogan_danmaku", ""),
                tags_str
            ))

        conn.commit()
        log(f"💾 [SQLite 本地注册完成] -> 成功为本视频登记了 {len(segments)} 个流派切片元数据！", "ok")
    except Exception as e:
        log(f"⚠️ [SQLite 本地注册失败] 错误: {e}", "warn")
    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                pass


if __name__ == "__main__":
    main()
