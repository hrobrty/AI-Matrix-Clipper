"""
字幕渲染引擎 — ASS 格式生成 + FFmpeg 烧录 + LLM 翻译
支持四种模式: off / zh / en / dual
"""

import os
import re
import json
import logging
import typing
import platform
import subprocess
import tempfile
from pathlib import Path
from dotenv import load_dotenv

# 动态适配编码器：与 video_clipper.py 和 add_hooks_to_clips.py 保持一致
_CURRENT_OS = platform.system()
if _CURRENT_OS == "Darwin":
    _V_ENCODER = "h264_videotoolbox"
    _V_BITRATE = "10M"
else:
    _V_ENCODER = os.getenv("VIDEO_ENCODER", "libx264")
    _V_BITRATE = "5M"
# 允许 video_clipper 通过 import 覆盖（子进程直接调用时走上面的自动检测）
try:
    from video_clipper import V_ENCODER as _V_ENCODER, V_BITRATE as _V_BITRATE  # noqa: F811
except ImportError:
    pass

load_dotenv()

FONTS_DIR = Path(__file__).resolve().parent.parent / "fonts"

# antigravity: 模块加载时一次性线程安全加载全局配置，消除多线程运行时检测竞态及并发锁定风险
_SUBTITLE_CONFIG = {}
try:
    _SUBTITLE_CONFIG = json.loads((Path(__file__).resolve().parent.parent / "config.json").read_text(encoding="utf-8"))
except Exception:
    pass

# ── 配置（.env 覆盖 > config.json > 默认值） ──
def _default_mode():
    return _SUBTITLE_CONFIG.get("subtitle_profiles", {}).get("bilibili", {}).get("mode", "off")

SUBTITLE_MODE = os.getenv("SUBTITLE_MODE", _default_mode()).lower()
SUBTITLE_FONT_CN = os.getenv("SUBTITLE_FONT_CN", "heiti")
SUBTITLE_FONT_EN = os.getenv("SUBTITLE_FONT_EN", "arial")

# 字号
CN_FONT_SIZE = int(os.getenv("SUBTITLE_CN_FONT_SIZE", "48"))
EN_FONT_SIZE = int(os.getenv("SUBTITLE_EN_FONT_SIZE", "36"))

# antigravity: 字幕每行字数改为动态计算，不再硬编码
# 兜底默认值（profile 中 max_chars 优先）
MAX_CN_CHARS_PER_LINE = int(os.getenv("SUBTITLE_MAX_CN_CHARS", "20"))
MAX_EN_CHARS_PER_LINE = int(os.getenv("SUBTITLE_MAX_EN_CHARS", "60"))

def _calc_max_chars_by_fontsize(video_width: int, font_size: int, char_width_ratio: float = 1.0) -> int:
    """
    antigravity: 根据视频宽度和字号动态计算单行最大字数，取消硬编码。
    char_width_ratio: 中文=1.0（全角），英文约=0.55（半角）
    保留 10% 安全边距防止撑边。
    """
    if font_size <= 0:
        return MAX_CN_CHARS_PER_LINE
    usable_width = video_width * 0.80  # antigravity: 留 10% 左右各边距，80% 宽度更自然
    return max(4, int(usable_width / (font_size * char_width_ratio)))

# 字幕提前显示量(秒) — 基础值，实际根据前后句间隔动态调整
SUBTITLE_LEAD_BASE = 0.2
SUBTITLE_LEAD_MIN = 0.08   # 密集台词时最小提前量
SUBTITLE_LEAD_MAX = 0.35   # 长停顿后最大提前量
MIN_DISPLAY_DURATION = 0.6  # 字幕最短显示时长(秒)，防止一闪而过

# ── 情绪彩色字幕（ASS 颜色 = BGR 十六进制） ──
EMOTION_COLORS = {
    "neutral": "&H00FFFFFF",    # 白 — 陈述/中性
    "anger":   "&H004444FF",    # 红 — 愤怒/激动
    "sad":     "&H00FF9944",    # 蓝 — 悲伤/低落
    "happy":   "&H0000CCFF",    # 金 — 兴奋/快乐
    "fear":    "&H00FF66BB",    # 紫 — 恐惧/紧张
    "scorn":   "&H000088FF",    # 橙 — 嘲讽/轻蔑
    "highlight": "&H0000FFFF",  # 黄色 — 高能金句
}

# ── 情绪样式特性配置 ──
# 格式为: 情绪Key -> (字号缩放比例, 垂直边距偏移量 px, 加粗标记 -1=加粗/0=普通, 描边粗细 px, 静态 ASS 标签)
EMOTION_PROFILES = {
    # (字号缩放比例, 垂直位置上移px, 加粗-1/0, 描边px, 原生ASS特效标签)
    "neutral":  (1.0,  0,   -1, 2.0, r"{\fad(100,100)}"),  # 底层安静字幕，轻微淡入淡出呼吸感
    "anger":    (1.4,  120, -1, 5.0, r"{\fscx60\fscy60\t(0,150,\fscx110\fscy110)\t(150,250,\fscx100\fscy100)}"),  # 上浮爆出回弹（缩比1.4防止超宽）
    "sad":      (0.85, -20, -1, 1.5, r"{\fad(300,300)}"),  # 略微下沉，缓慢渐显，冷色低落
    "happy":    (1.3,  100, -1, 4.0, r"{\fscx60\fscy60\t(0,150,\fscx110\fscy110)\t(150,250,\fscx100\fscy100)}"),  # 上浮爆出回弹（缩比1.3防止超宽）
    "fear":     (0.9,  0,   -1, 1.5, r"{\t(0,50,\fscx95\fscy95)\t(50,100,\fscx105\fscy105)\t(100,150,\fscx100\fscy100)}"),  # 原地高频微缩放模拟发抖
    "scorn":    (1.1,  40,  -1, 2.5, r"{\i1}"),             # 略微上浮，斜体冷嘲
    "highlight": (1.4, 100, -1, 4.0, r"{\fad(150,150)\fscx90\fscy90\t(0,150,\fscx110\fscy110)\t(150,300,\fscx100\fscy100)}"), # 高能金句：平稳膨胀爆出并带光晕感
}


def _load_subtitle_profile(platform_name: str) -> dict:
    """从 config.json 读取平台字幕配置，env var 可覆盖"""
    profile = {
        "mode": "off",
        "font_cn": "heiti",
        "font_en": "arial",
        "cn_size": 48,
        "en_size": 36,
        "max_chars": 20,
        "margin_bottom": 80 if platform_name == "bilibili" else 120,
        "outline": 2.0,
    }
    try:
        config_path = Path(__file__).resolve().parent.parent / "config.json"
        if config_path.exists():
            with open(config_path, "r") as f:
                config = json.load(f)
            # antigravity: 优先加载指定平台的配置，若不存在则回退读取 bilibili 配置作为通用默认值
            sp = config.get("subtitle_profiles", {}).get(platform_name, {})
            if not sp:
                sp = config.get("subtitle_profiles", {}).get("bilibili", {})
            if sp:
                profile.update(sp)
    except Exception:
        pass

    # env var 覆盖（优先级最高）
    if os.getenv("SUBTITLE_MODE"):
        profile["mode"] = os.getenv("SUBTITLE_MODE")
    if os.getenv("SUBTITLE_FONT_CN"):
        profile["font_cn"] = os.getenv("SUBTITLE_FONT_CN")
    if os.getenv("SUBTITLE_FONT_EN"):
        profile["font_en"] = os.getenv("SUBTITLE_FONT_EN")
    if os.getenv("SUBTITLE_CN_FONT_SIZE"):
        profile["cn_size"] = int(os.getenv("SUBTITLE_CN_FONT_SIZE"))
    if os.getenv("SUBTITLE_EN_FONT_SIZE"):
        profile["en_size"] = int(os.getenv("SUBTITLE_EN_FONT_SIZE"))
    if os.getenv("SUBTITLE_MAX_CN_CHARS"):
        profile["max_chars"] = int(os.getenv("SUBTITLE_MAX_CN_CHARS"))
    if os.getenv("SUBTITLE_MARGIN_BOTTOM"):
        profile["margin_bottom"] = int(os.getenv("SUBTITLE_MARGIN_BOTTOM"))

    return profile

# ── 字体文件解析 ──
CN_FONT_CANDIDATES = {
    "heiti":    ["heiti.ttf", "heiti.ttc", "heiti.otf"],
    "songti":   ["songti.ttf", "songti.ttc", "songti.otf"],
    "yuanti":   ["yuanti.ttf", "yuanti.ttc", "yuanti.otf"],
    "kaiti":    ["kaiti.ttf", "kaiti.ttc", "kaiti.otf"],
    "fangsong": ["fangsong.ttf", "fangsong.ttc", "fangsong.otf"],
    "lishu":    ["lishu.ttf", "lishu.ttc", "lishu.otf"],
}

EN_FONT_CANDIDATES = {
    "arial":            "arial.ttf",
    "arial-bold":       "arial-bold.ttf",
    "arial-italic":     "arial-italic.ttf",
    "times-new-roman":  "times-new-roman.ttf",
    "courier-new":      "courier-new.ttf",
}


def _resolve_font_file(style: str, is_cn: bool = True) -> str:
    """查找 bundled 字体文件，返回字体名称（非路径，ASS 用 fontname 查找）"""
    candidates = CN_FONT_CANDIDATES if is_cn else {}
    if not is_cn:
        candidates = {style: [EN_FONT_CANDIDATES.get(style, f"{style}.ttf")]}

    if style in candidates:
        for fname in candidates[style]:
            path = FONTS_DIR / fname
            if path.exists():
                return str(path)
    # 兜底
    if is_cn:
        fallback = FONTS_DIR / "heiti.ttf"
        if fallback.exists():
            return str(fallback)
        fallback = FONTS_DIR / "yuanti.ttf"
        if fallback.exists():
            return str(fallback)
    else:
        fallback = FONTS_DIR / "arial.ttf"
        if fallback.exists():
            return str(fallback)
    raise FileNotFoundError(f"Subtitle font not found: {style}")





def _sec_to_ass_time(seconds: float) -> str:
    """秒数 → ASS 时间格式 H:MM:SS.cc"""
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = seconds % 60
    return f"{h}:{m:02d}:{s:05.2f}"


def _escape_ass_text(text: str) -> str:
    """转义 ASS 特殊字符"""
    text = text.replace("\\", "\\\\")
    text = text.replace("{", "\\{")
    text = text.replace("}", "\\}")
    # 处理换行：ASS 用 \N 表示强制换行
    return text




def _split_english_text_by_weights(english_text: str, weights: list) -> list:
    """
    根据给定的权重列表，将英文文本（按单词）拆分为对应的几份。
    """
    words = english_text.strip().split()
    if not words:
        return [""] * len(weights)
    if len(weights) <= 1:
        return [english_text]
        
    total_w = sum(weights)
    if total_w <= 0:
        weights = [1.0] * len(weights)
        total_w = sum(weights)
        
    split_texts = []
    current_word_idx = 0
    total_words = len(words)
    
    for i, w in enumerate(weights):
        # 最后一个子句，把剩下所有的单词都包下来
        if i == len(weights) - 1:
            chunk = words[current_word_idx:]
        else:
            # 算出这部分分到的单词数
            allocated_words_count = max(1, round((w / total_w) * total_words))
            # 确保不会超出边界且为后面的片段留出至少一个单词
            allocated_words_count = min(allocated_words_count, total_words - current_word_idx - (len(weights) - i - 1))
            allocated_words_count = max(1, allocated_words_count)
            
            chunk = words[current_word_idx : current_word_idx + allocated_words_count]
            current_word_idx += allocated_words_count
            
        split_texts.append(" ".join(chunk))
        
    return split_texts


# antigravity: 纯标点呼吸间隔断行，去掉 jieba/物理对半，只在自然停顿点换行
# antigravity: 加入了 jieba 词边界与物理对半做强折行兜底，防止无标点长句文字溢出屏幕
def _break_cn_lines(text: str, max_chars: int) -> str:
    if not text or max_chars <= 0:
        return text
    text = text.replace("\n", "\\N")
    if "\\N" in text:
        return text

    def _split_once(s: str) -> str:
        if len(s) <= max_chars:
            return s
        punc = "，。！？、；：,.!?;:"
        # 1. 优先在 [max_chars//3, max_chars] 范围内找最靠后的标点
        best = -1
        search_start = max(4, max_chars // 3)
        search_end = min(len(s), max_chars)
        for i in range(search_end - 1, search_start - 1, -1):
            if s[i] in punc:
                best = i + 1
                break
        
        # 2. 如果没标点，用 jieba 分词寻找最靠近中点的词边界
        if best == -1:
            try:
                import jieba
                words = list(jieba.cut(s))
                if len(words) > 1:
                    mid = len(s) // 2
                    min_diff = len(s)
                    curr = 0
                    for w in words[:-1]:
                        curr += len(w)
                        diff = abs(curr - mid)
                        if diff < min_diff:
                            min_diff = diff
                            best = curr
            except Exception:
                pass

        # 3. 最终物理对半折行兜底，绝不放任溢出
        if best == -1 or best <= 0 or best >= len(s):
            best = len(s) // 2

        left = s[:best]
        right = s[best:]
        if len(right) <= max_chars:
            return left + "\\N" + right
        return left + "\\N" + _split_once(right)

    # 最多折成两行，只切一刀
    return _split_once(text)


def _strip_animation_tags(tag_string: str) -> str:
    s = re.sub(r"\\t\([^)]*\)", "", tag_string)
    s = re.sub(r"\\fad\([^)]*\)", "", s)
    s = re.sub(r"\\fscx\d+(\.\d+)?", "", s)
    s = re.sub(r"\\fscy\d+(\.\d+)?", "", s)
    return s


# antigravity: 呼吸间隔切段——标点处拆分为独立 Dialogue，时间轴按字数比例估算
# antigravity: 修复 len(split_pos) 限制，只要有至少 1 个标点（即3个节点）就允许拆分
def _breath_split_entries(entries: list) -> list:
    punc = "，。！？、；：,.!?;:"
    result = []
    for e in entries:
        text = e["text"]
        if not text:
            result.append(e)
            continue
        dur = e["end"] - e["start"]
        # 找所有标点位置
        split_pos = [0]
        for i, ch in enumerate(text):
            if ch in punc and i > 0 and i < len(text) - 1:
                split_pos.append(i + 1)
        split_pos.append(len(text))
        if len(split_pos) < 3:  # 只有开头+结尾 → 无标点，不切
            result.append(e)
            continue
        total = len(text)
        for j in range(len(split_pos) - 1):
            sub = text[split_pos[j]:split_pos[j+1]].strip()
            if not sub:
                continue
            ratio_start = split_pos[j] / total
            ratio_end = split_pos[j+1] / total
            result.append({
                **{k: v for k, v in e.items() if k not in ("start", "end", "text")},
                "start": e["start"] + ratio_start * dur,
                "end": e["start"] + ratio_end * dur,
                "text": sub,
            })
    return result





# antigravity: 恢复原始连续插值逻辑，避免 3 段离散阶梯导致中速语速下 lead 跳变
def _compute_dynamic_lead(prev_gap: float) -> float:
    """根据与前一句的间隔动态计算字幕提前量（连续插值）"""
    if prev_gap >= 1.5:
        return SUBTITLE_LEAD_MAX
    elif prev_gap <= 0.3:
        return SUBTITLE_LEAD_MIN
    else:
        ratio = (prev_gap - 0.3) / (1.5 - 0.3)
        return SUBTITLE_LEAD_MIN + ratio * (SUBTITLE_LEAD_MAX - SUBTITLE_LEAD_MIN)


# antigravity: 签名为直接参数而非 dict，video_width/height 由 ffprobe 检测后传入，不再按平台硬编码 1920x1080
def generate_ass(
    words_data,
    full_segments,
    seg_start: float,
    seg_end: float,
    mode: str = "zh",
    platform_name: str = "bilibili",
    video_width: int = 1920,
    video_height: int = 1080,
    subtitle_en: typing.Union[dict, str] = None,
    emotions: dict = None,
    orig_start: float = None,
    orig_end: float = None,
    is_hook: bool = False,
    highlight_words: list = None,
) -> str:
    """
    生成 ASS 字幕文件内容。
    数据源：full_segments（Whisper 句级时间戳 + 情绪/高能打标）+ Stage 3 英文翻译。
    """
    profile = _load_subtitle_profile(platform_name)
    if mode == "off":
        mode = profile.get("mode", mode)
    if mode == "off":
        return ""

    # ── 1. 从 full_segments 过滤切片时间窗内的条目 ──
    # 使用原始未被吸附外扩的时间窗口过滤，确保 index 与大模型翻译端 100% 保持一致
    filter_start = orig_start if orig_start is not None else seg_start
    filter_end = orig_end if orig_end is not None else seg_end
    raw_entries = [e for e in full_segments
                   if e["end"] > filter_start + 0.05 and e["start"] < filter_end - 0.05]
    if not raw_entries:
        return ""

    clip_entries = []
    for i, e in enumerate(raw_entries):
        start_rel = max(0, e["start"] - seg_start)
        end_rel = min(seg_end - seg_start, e["end"] - seg_start)
        
        # 匹配大模型端算出来的情绪和金句高亮
        emotion = e.get("emotion", "neutral")
        highlight = e.get("highlight", False)
        if emotions:
            key = f"{e['start']:.2f}_{e['end']:.2f}"
            if key in emotions:
                emotion = emotions[key].get("emotion", emotion)
                highlight = emotions[key].get("highlight", highlight)

        # 传递绝对 index，以便和 LLM 生成的英文字幕坐标系对齐！
        absolute_idx = full_segments.index(e) + 1 if e in full_segments else i + 1

        clip_entries.append({
            "index": absolute_idx,
            "start": start_rel,
            "end": end_rel,
            "text": e.get("text", "").strip(),
            "emotion": emotion,
            "highlight": highlight,
        })

    # ── 2. 动态字幕节奏：根据间隔计算每行的 lead ──
    for i, e in enumerate(clip_entries):
        prev_gap = clip_entries[i]["start"] - clip_entries[i - 1]["end"] if i > 0 else 5.0
        e["lead"] = _compute_dynamic_lead(prev_gap)
        raw_dur = e["end"] - e["start"]
        if raw_dur < MIN_DISPLAY_DURATION:
            e["end"] = e["start"] + MIN_DISPLAY_DURATION

    # ── 3. 时间轴非交叠修正 ──
    for i in range(len(clip_entries) - 1):
        curr = clip_entries[i]
        nxt = clip_entries[i + 1]
        ideal_end = curr["start"] + max(MIN_DISPLAY_DURATION, curr["end"] - curr["start"])
        if ideal_end > nxt["start"] - 0.02:
            curr["end"] = nxt["start"] - 0.05
            if curr["end"] < curr["start"] + 0.1:
                curr["end"] = curr["start"] + 0.1

    # ── 4. 英文翻译：支持 JSON 字典或旧版字符串，精确映射 ──
    en_lines = []
    if mode in ("en", "bilingual", "dual") and subtitle_en:
        en_map = {}
        if isinstance(subtitle_en, dict):
            # 新版字典模式
            for k, v in subtitle_en.items():
                if isinstance(v, str) and str(k).isdigit():
                    text = re.sub(r"\\[Nn]$", "", v).strip()
                    if text:
                        en_map[int(k)] = text
        elif isinstance(subtitle_en, str):
            # 兼容旧版字符串模式
            for m in re.finditer(r"\[(\d+)\]\s*(.+?)(?=\[\d+\]|\Z)", subtitle_en, re.DOTALL):
                idx = int(m.group(1))
                text = m.group(2).strip()
                text = re.sub(r"\\[Nn]$", "", text).strip()
                if text:
                    en_map[idx] = text

        for e in clip_entries:
            en_idx = e["index"]
            if en_idx in en_map:
                en_lines.append({
                    "start": e["start"],
                    "end": e["end"],
                    "text": en_map[en_idx],
                })

    # antigravity: 呼吸间隔切段开关——标点处拆分独立 Dialogue，时间按字数比例估算，中文独享
    # antigravity: 仅在纯中文模式（zh）下进行物理拆句，避免双语模式下中英文时序脱节
    if _SUBTITLE_CONFIG.get("subtitle_breath_split", False) and mode == "zh":
        clip_entries = _breath_split_entries(clip_entries)

    if mode == "en":
        clip_entries = []

    # ── 7. 构建样式 Styles ──
    cn_font_name = profile.get("font_cn", SUBTITLE_FONT_CN)
    en_font_name = profile.get("font_en", SUBTITLE_FONT_EN)

    # antigravity: 还原 ASS 虚拟画布大小与视频物理分辨率一致，使配置字号直接对应物理像素值，不再写死 1080，
    # 这样在相同的字号配置下，横屏与竖屏中字体的物理像素大小恒定一致，避免横屏字体物理尺寸反而比竖屏小的反逻辑现象。
    canvas_height = video_height
    canvas_width = video_width
    is_vertical = video_height > video_width

    # 字号：宽度驱动，config 作下限（平台可设更高但不可低于宽度比例）
    cn_size_base = profile.get("cn_size", CN_FONT_SIZE)
    cn_size = max(cn_size_base, int(video_width * 0.048))

    en_size_base = profile.get("en_size", EN_FONT_SIZE)
    en_size = max(en_size_base, int(cn_size * 0.62))
    if mode == "off" or mode == "cn":
        en_size = max(10, en_size_base)

    # 底边距：高度驱动，config 作下限
    margin_bottom_base = profile.get("margin_bottom", 80 if platform_name == "bilibili" else 120)
    margin_bottom_base = max(margin_bottom_base, int(video_height * 0.12))
    en_margin_v = margin_bottom_base
    cn_margin_v = en_margin_v + en_size + 10

    ass_lines = [
        "[Script Info]",
        "Title: AI Generated Subtitles",
        "ScriptType: v4.00+",
        f"PlayResX: {canvas_width}",
        f"PlayResY: {canvas_height}",
        "WrapStyle: 2",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
        "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, "
        "ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: CN,{cn_font_name},{cn_size},&H00FFFFFF,&H00FFFFFF,"
        f"&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,2,1,"
        f"2,10,10,{cn_margin_v},1",
        f"Style: EN,{en_font_name},{en_size},&H00FFFFFF,&H00FFFFFF,"
        f"&H00000000,&H80000000,0,0,0,0,100,100,0,0,1,2,1,"
        f"2,10,10,{en_margin_v},1",
        f"Style: CN_HIGHLIGHT,{cn_font_name},{cn_size},&H0000FFFF,&H00FFFFFF,"
        f"&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,2,1,"
        f"2,10,10,{cn_margin_v},1",
    ]

    _emotion_enabled = _SUBTITLE_CONFIG.get("subtitle_emotion_color", False)
    _animations_enabled = _SUBTITLE_CONFIG.get("subtitle_animations", True)
    if _emotion_enabled:
        for emo, color in EMOTION_COLORS.items():
            pf_cfg = EMOTION_PROFILES.get(emo, (1.0, 0, -1, 2.0, ""))
            scale_factor, margin_offset, bold_val, outline_val, _ = pf_cfg
            emo_cn_size = int(cn_size * scale_factor)
            emo_cn_margin = cn_margin_v + margin_offset
            ass_lines.append(
                f"Style: CN_{emo.upper()},{cn_font_name},{emo_cn_size},{color},{color},"
                f"&H00000000,&H80000000,{bold_val},0,0,0,100,100,0,0,1,{outline_val},1,"
                f"2,10,10,{emo_cn_margin},1"
            )

    ass_lines.extend(["", "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text"])

    _cx = canvas_width // 2
    _bottom_cn_y = canvas_height - cn_margin_v
    _bottom_en_y = canvas_height - en_margin_v

    # 屏幕尺寸完全根据字体大小，动态计算最大多少字换行
    fill_ratio = 0.90 if is_vertical else 0.80
    _base_max_chars = max(4, int(canvas_width * fill_ratio / cn_size))

    for i, e in enumerate(clip_entries):
        ideal_start = e["start"] - e["lead"]
        if i > 0:
            prev_end_actual = clip_entries[i - 1]["end"]
            start_t = max(prev_end_actual + 0.02, ideal_start)
        else:
            start_t = max(0, ideal_start)
        end_t = e["end"]
        text = _escape_ass_text(e["text"])
        is_highlight = e.get("highlight", False)
        emo = e.get("emotion", "neutral")

        start_ass = _sec_to_ass_time(start_t)
        end_ass = _sec_to_ass_time(end_t)

        is_high_energy = _emotion_enabled and (
            is_highlight or emo in ("anger", "happy", "fear")
        )
        
        # --- 词级花字弹射与三级变速注入 ---
        def _inject_highlight_tags(raw_text: str, words: list, is_hook_mode: bool, is_high_energy_mode: bool) -> str:
            _words = [w for w in (words or []) if w and w in raw_text]
            if not _words:
                if is_hook_mode:
                    return f"{{\\c&H00D7FF&}}{raw_text}"  # Hook 兜底全黄
                return raw_text
                
            if is_hook_mode:
                result_text = f"{{\\c&H00D7FF&}}{raw_text}"
                pop_color = "{\\c&H0000FF&}" # 大红
                reset_color = "{\\c&H00D7FF&}" # 恢复大黄
            elif is_high_energy_mode:
                result_text = raw_text
                pop_color = "{\\c&H0000FF&}" # 正片高能：大红
                reset_color = "{\\r}" # 恢复预设白
            else:
                result_text = raw_text
                pop_color = "{\\c&H00D7FF&}" # 正片普通：亮黄
                reset_color = "{\\r}" # 恢复预设白
                
            pop_tag = f"{pop_color}{{\\t(0,150,\\fscx150\\fscy150)\\t(150,300,\\fscx100\\fscy100)}}"
            for w in _words:
                result_text = result_text.replace(w, f"{pop_tag}{w}{reset_color}")
            return result_text

        if is_high_energy:
            if emo in ("anger", "happy", "sad", "fear", "scorn"):
                hl_style_name = emo
            else:
                hl_style_name = "highlight"
            hl_style = f"CN_{hl_style_name.upper()}"
            hl_cfg = EMOTION_PROFILES.get(hl_style_name, EMOTION_PROFILES["highlight"])
            hl_y = _bottom_cn_y - hl_cfg[1]
            hl_tag = hl_cfg[4] if _animations_enabled else _strip_animation_tags(hl_cfg[4])
            # antigravity: 情绪字号放大后用实际字号重新计算折行阈值，防止溢出屏幕
            scale_factor = hl_cfg[0]
            emo_font_size = int(cn_size * scale_factor)
            effective_max_chars = max(4, int(canvas_width * fill_ratio / emo_font_size))
            hl_text = _break_cn_lines(text, effective_max_chars)
            # 注入词级花字特效
            hl_text = _inject_highlight_tags(hl_text, highlight_words, is_hook, is_high_energy)
            ass_lines.append(
                f"Dialogue: 0,{start_ass},{end_ass},{hl_style},,0,0,0,,{{\\pos({_cx},{hl_y})}}{hl_tag}{hl_text}"
            )
        else:
            neutral_style = "CN_NEUTRAL" if _emotion_enabled else "CN"
            neutral_cfg = EMOTION_PROFILES.get("neutral", (1.0, 0, -1, 2.0, ""))
            n_y = _bottom_cn_y - neutral_cfg[1]
            n_tag = neutral_cfg[4] if (_emotion_enabled and _animations_enabled) else ""
            n_text = _break_cn_lines(text, _base_max_chars)
            # 注入词级花字特效
            n_text = _inject_highlight_tags(n_text, highlight_words, is_hook, is_high_energy)
            ass_lines.append(
                f"Dialogue: 0,{start_ass},{end_ass},{neutral_style},,0,0,0,,{{\\pos({_cx},{n_y})}}{n_tag}{n_text}"
            )

    # 英文层
    for i, e in enumerate(en_lines):
        prev_gap = e["start"] - en_lines[i - 1]["end"] if i > 0 else 5.0
        lead = _compute_dynamic_lead(prev_gap)
        ideal_start = e["start"] - lead
        if i > 0:
            start_t = max(en_lines[i - 1]["end"] + 0.02, ideal_start)
        else:
            start_t = max(0, ideal_start)
        start_ass = _sec_to_ass_time(start_t)
        end_ass = _sec_to_ass_time(e["end"])
        text = _escape_ass_text(e["text"])
        ass_lines.append(
            f"Dialogue: 0,{start_ass},{end_ass},EN,,0,0,0,,{{\\pos({_cx},{_bottom_en_y})}}{text}"
        )

    return "\n".join(ass_lines)


def burn_subtitles(
    video_path: str,
    ass_content: str,
    output_path: str,
    fonts_dir: str = None,
) -> bool:
    """
    使用 FFmpeg 将 ASS 字幕烧录到视频。
    返回 True 表示成功，False 表示失败（不阻塞流水线）。
    """
    if not ass_content:
        return False

    if fonts_dir is None:
        fonts_dir = str(FONTS_DIR)

    try:
        # 写入临时 ASS 文件
        with tempfile.NamedTemporaryFile(
            mode="w", suffix=".ass", delete=False, encoding="utf-8"
        ) as f:
            f.write(ass_content)
            ass_path = f.name

        # 烧录到临时文件
        tmp_out = output_path + ".subtitle_tmp.mp4"

        def _build_cmd(encoder: str, bitrate: str) -> list:
            cmd = [
                "ffmpeg", "-y",
                "-i", video_path,
                "-vf", f"ass={ass_path}:fontsdir={fonts_dir}",
                "-c:v", encoder, "-b:v", bitrate,
                "-c:a", "copy",
                tmp_out,
            ]
            if encoder == "libx264":
                cmd[-1:-1] = ["-preset", "fast", "-crf", "18"]
            return cmd

        cmd = _build_cmd(_V_ENCODER, _V_BITRATE)
        result = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        success = result.returncode == 0

        # VideoToolbox 并发冲突时自动降级 libx264
        if not success and _V_ENCODER == "h264_videotoolbox":
            print(f"  ⚠️ [字幕烧录降级] VideoToolbox 失败，尝试 libx264 软编码...")
            Path(tmp_out).unlink(missing_ok=True)
            fallback_cmd = _build_cmd("libx264", "5M")
            result = subprocess.run(fallback_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            success = result.returncode == 0
            if success:
                print(f"  ✅ [字幕烧录降级成功] 已使用 libx264 完成字幕烧录")

        if success:
            # 替换原文件
            Path(tmp_out).replace(output_path)
            print(f"  ✅ [字幕烧录] 成功: {SUBTITLE_MODE.upper()} 模式 [{_V_ENCODER}]")
        else:
            err = result.stderr.decode("utf-8", errors="ignore")[-300:]
            print(f"  ⚠️ [字幕烧录] FFmpeg 失败，跳过字幕: {err}")
            Path(tmp_out).unlink(missing_ok=True)

        # 清理临时 ASS 文件
        Path(ass_path).unlink(missing_ok=True)

        return success

    except Exception as e:
        print(f"  ⚠️ [字幕烧录] 异常，跳过字幕: {e}")
        return False


# antigravity: 中文关键词 → 情绪映射（本地规则，零 token 成本，便于后续跟踪）
_EMOTION_KEYWORDS = {
    "anger":  ["操", "他妈的", "气死", "愤怒", "可恶", "混蛋", "去死", "受不了", "忍不了", "滚", "凭什么", "你算老几", "恶心", "烦死了", "烦不烦"],
    "sad":    ["难过", "伤心", "痛苦", "绝望", "孤独", "寂寞", "哭", "眼泪", "悲哀", "心碎", "崩溃", "失落", "无助", "可怜", "悲伤", "想死"],
    "happy":  ["开心", "快乐", "高兴", "太棒了", "爽", "激动", "幸福", "牛逼", "厉害", "绝了", "无敌", "完美", "哈哈哈", "笑死", "牛", "666", "起飞", "爱了"],
    "fear":   ["害怕", "恐怖", "可怕", "吓人", "紧张", "心惊", "慌了", "完了", "死定了", "救命", "危险", "恐惧", "慌", "心虚"],
    "scorn":  ["呵呵", "就这", "就这?", "切", "嗤", "垃圾", "废物", "不配", "你也配", "弱爆", "俩下", "你也行", "so what", "无所谓", "随便"],
}


# antigravity: 关键词匹配情绪分类，无匹配返回 neutral，便于后续跟踪
def _classify_emotion(text: str) -> str:
    text_lower = text.lower()
    for emotion, keywords in _EMOTION_KEYWORDS.items():
        for kw in keywords:
            if kw in text_lower:
                return emotion
    return "neutral"



