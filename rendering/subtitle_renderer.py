"""
字幕渲染引擎 — ASS 格式生成 + FFmpeg 烧录 + LLM 翻译
支持四种模式: off / zh / en / dual
"""

import os
import subprocess
import tempfile
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()

FONTS_DIR = Path(__file__).resolve().parent.parent / "fonts"

# ── 配置（环境变量覆盖） ──
SUBTITLE_MODE = os.getenv("SUBTITLE_MODE", "off").lower()
SUBTITLE_FONT_CN = os.getenv("SUBTITLE_FONT_CN", "heiti")
SUBTITLE_FONT_EN = os.getenv("SUBTITLE_FONT_EN", "arial")

# 字号
CN_FONT_SIZE = int(os.getenv("SUBTITLE_CN_FONT_SIZE", "48"))
EN_FONT_SIZE = int(os.getenv("SUBTITLE_EN_FONT_SIZE", "36"))

# 中文字幕单行最大字符数（超出自动拆行）
MAX_CN_CHARS_PER_LINE = int(os.getenv("SUBTITLE_MAX_CN_CHARS", "20"))
# 英文单行最大字符数
MAX_EN_CHARS_PER_LINE = int(os.getenv("SUBTITLE_MAX_EN_CHARS", "60"))

# ── 平台字号自适应 ──
PLATFORM_FONT_SCALE = {
    "bilibili": 1.0,   # 1920×1080 横屏
    "douyin":  1.15,   # 1080×1920 竖屏，字稍大
    "sph":     1.15,   # 视频号同竖屏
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
            import json
            with open(config_path, "r") as f:
                config = json.load(f)
            sp = config.get("subtitle_profiles", {}).get(platform_name, {})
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


def _translate_lines(cn_lines: list) -> list:
    """
    通过 DeepSeek 批量翻译中文字幕行到英文。
    返回与 cn_lines 等长的英文行列表，每项 {start, end, text}。
    失败时返回拼音占位，不阻塞流水线。
    """
    if not cn_lines:
        return []

    try:
        from llm_processor import call_llm_with_fallback

        # 构建待翻译文本
        indexed_text = "\n".join(
            f"[{i}] {line['text']}" for i, line in enumerate(cn_lines)
        )

        system_prompt = (
            "You are a professional subtitle translator. "
            "Translate the following Chinese subtitle lines to natural, concise English. "
            "Each line is marked with [index]. "
            "Return a JSON object mapping index to English translation, like: "
            '{"0": "English line 1", "1": "English line 2"}. '
            "Keep translations short enough for subtitles (max 60 chars per line). "
            "Only return the JSON, no other text."
        )

        result = call_llm_with_fallback(
            slot_name="asr_typo_fix",  # 复用现有 slot，走 DeepSeek
            system_prompt=system_prompt,
            user_prompt=indexed_text,
            task_name="字幕英文翻译",
            max_tokens=2048,
        )

        # 构建英文行
        en_lines = []
        for i, cn_line in enumerate(cn_lines):
            en_text = result.get(str(i), cn_line["text"]) if isinstance(result, dict) else cn_line["text"]
            en_lines.append({
                "start": cn_line["start"],
                "end": cn_line["end"],
                "text": str(en_text).strip(),
            })

        return en_lines

    except Exception as e:
        print(f"  ⚠️ [字幕翻译] 翻译失败，回退为中文原文: {e}")
        return [
            {"start": l["start"], "end": l["end"], "text": l["text"]}
            for l in cn_lines
        ]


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


def generate_ass(
    words_data: list,
    segments: list,
    seg_start: float,
    seg_end: float,
    mode: str = "zh",
    platform_name: str = "bilibili",
    video_width: int = 1920,
    video_height: int = 1080,
) -> str:
    """
    生成 ASS 字幕文件内容。
    mode: off | zh | en | dual
    segments: Whisper 句级 segment [{start, end, text}, ...]，每段 = 一条字幕
    """
    # 加载平台字幕配置
    profile = _load_subtitle_profile(platform_name)
    if mode == "off":
        mode = profile.get("mode", mode)

    if mode == "off" or not segments:
        return ""

    max_chars = profile.get("max_chars", MAX_CN_CHARS_PER_LINE)

    # 过滤与当前切片有时间重叠的 Whisper segments
    clip_segments = []
    for seg in segments:
        if seg["end"] > seg_start + 0.1 and seg["start"] < seg_end - 0.1:
            clip_segments.append({
                "start": seg["start"],
                "end": seg["end"],
                "text": seg["text"].strip()
            })
    if not clip_segments:
        return ""

    # 调整为相对于切片起点的偏移时间，并拆分过长句子
    cn_lines = []
    for seg in clip_segments:
        rel_start = max(0, seg["start"] - seg_start)
        rel_end = min(seg_end - seg_start, seg["end"] - seg_start)
        text = seg["text"]

        if len(text) <= max_chars:
            cn_lines.append({"start": rel_start, "end": rel_end, "text": text})
        else:
            n = (len(text) + max_chars - 1) // max_chars
            seg_dur = rel_end - rel_start
            for i in range(n):
                chunk = text[i * max_chars : (i + 1) * max_chars]
                t_start = rel_start + seg_dur * i / n
                t_end = rel_start + seg_dur * (i + 1) / n
                cn_lines.append({"start": t_start, "end": t_end, "text": chunk.strip()})

    # 翻译（如需要）
    en_lines = []
    if mode in ("en", "bilingual", "dual"):
        en_lines = _translate_lines(cn_lines)
    if mode == "en":
        cn_lines = []

    # ── 构建 ASS 文件 ──
    cn_font_name = profile.get("font_cn", SUBTITLE_FONT_CN)
    en_font_name = profile.get("font_en", SUBTITLE_FONT_EN)

    scale = PLATFORM_FONT_SCALE.get(platform_name, 1.0)
    cn_size = int(profile.get("cn_size", CN_FONT_SIZE) * scale)
    en_size = int(profile.get("en_size", EN_FONT_SIZE) * scale)

    cn_margin_v = profile.get("margin_bottom",
        80 if platform_name == "bilibili" else 120)
    en_margin_v = cn_margin_v + cn_size + 10

    ass_lines = [
        "[Script Info]",
        "Title: AI Generated Subtitles",
        "ScriptType: v4.00+",
        f"PlayResX: {video_width}",
        f"PlayResY: {video_height}",
        "WrapStyle: 2",
        "",
        "[V4+ Styles]",
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
        "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, "
        "ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding",
        f"Style: CN,{cn_font_name},{cn_size},&H00FFFFFF,&H00FFFFFF,"
        f"&H00000000,&H80000000,0,0,0,0,100,100,0,0,1,2,1,"
        f"2,10,10,{cn_margin_v},1",
        f"Style: EN,{en_font_name},{en_size},&H00FFFFFF,&H00FFFFFF,"
        f"&H00000000,&H80000000,0,0,0,0,100,100,0,0,1,2,1,"
        f"2,10,10,{en_margin_v},1",
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]

    for line in cn_lines:
        start_ass = _sec_to_ass_time(line["start"])
        end_ass = _sec_to_ass_time(line["end"])
        text = _escape_ass_text(line["text"])
        ass_lines.append(
            f"Dialogue: 0,{start_ass},{end_ass},CN,,0,0,0,,{text}"
        )

    for line in en_lines:
        start_ass = _sec_to_ass_time(line["start"])
        end_ass = _sec_to_ass_time(line["end"])
        text = _escape_ass_text(line["text"])
        ass_lines.append(
            f"Dialogue: 0,{start_ass},{end_ass},EN,,0,0,0,,{text}"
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

        cmd = [
            "ffmpeg", "-y",
            "-i", video_path,
            "-vf", f"ass={ass_path}:fontsdir={fonts_dir}",
            "-c:v", "libx264", "-preset", "fast", "-crf", "18",
            "-c:a", "copy",
            tmp_out,
        ]

        result = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        success = result.returncode == 0

        if success:
            # 替换原文件
            Path(tmp_out).replace(output_path)
            print(f"  ✅ [字幕烧录] 成功: {SUBTITLE_MODE.upper()} 模式")
        else:
            err = result.stderr.decode("utf-8", errors="ignore")[-300:]
            print(f"  ⚠️ [字幕烧录] FFmpeg 失败，跳过字幕: {err}")

        # 清理临时 ASS 文件
        Path(ass_path).unlink(missing_ok=True)

        return success

    except Exception as e:
        print(f"  ⚠️ [字幕烧录] 异常，跳过字幕: {e}")
        return False
