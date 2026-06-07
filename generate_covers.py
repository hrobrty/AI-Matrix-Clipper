import random
import json
import sys
import jieba
import jieba.posseg as pseg
from PIL import Image, ImageDraw, ImageFont, ImageFilter
from pathlib import Path
import itertools
import subprocess
import re
import os
from dotenv import load_dotenv
load_dotenv()
# 动态注入 standard bin paths 确保 ffmpeg/ffprobe 必然能被寻址
for path in ["/usr/local/bin", "/opt/homebrew/bin"]:
    if path not in os.environ.get("PATH", ""):
        os.environ["PATH"] = f"{path}{os.pathsep}{os.environ.get('PATH', '')}"

# =================配置区=================
# 使用 resolve() 确保在不同运行环境下路径解析的一致性
CLIPS_DIR_DEFAULT = Path(__file__).resolve().parent / "videos" / "clips"
FONTS_DIR = Path(__file__).resolve().parent / "fonts"
# =======================================


# =================跨平台字体注册表=================
# 中文：6 种风格 | 英文：3 个家族（Sans/Serif/Mono）

CN_FONT_MAP = {
    "heiti":    ["heiti.ttf", "heiti.ttc", "heiti.otf"],
    "songti":   ["songti.ttf", "songti.ttc", "songti.otf"],
    "kaiti":    ["kaiti.ttf", "kaiti.ttc", "kaiti.otf"],
    "fangsong": ["fangsong.ttf", "fangsong.ttc", "fangsong.otf"],
    "lishu":    ["lishu.ttf", "lishu.ttc", "lishu.otf"],
}

EN_FONT_FAMILIES = {
    "sans": {
        "regular":     "arial.ttf",
        "bold":        "arial-bold.ttf",
        "italic":      "arial-italic.ttf",
        "bold_italic": "arial-bold-italic.ttf",
    },
    "serif": {
        "regular":     "times-new-roman.ttf",
        "bold":        "times-new-roman-bold.ttf",
        "italic":      "times-new-roman-italic.ttf",
        "bold_italic": "times-new-roman-bold-italic.ttf",
    },
    "mono": {
        "regular":     "courier-new.ttf",
        "bold":        "courier-new-bold.ttf",
        "italic":      "courier-new-italic.ttf",
        "bold_italic": "courier-new-bold-italic.ttf",
    },
}


def resolve_font_path(style: str) -> str:
    """查找 bundled 中文字体，返回存在的路径，找不到抛 FileNotFoundError"""
    if style not in CN_FONT_MAP:
        raise KeyError(f"未知中文字体风格: {style}，可选: {list(CN_FONT_MAP.keys())}")
    for fname in CN_FONT_MAP[style]:
        candidate = FONTS_DIR / fname
        if candidate.exists():
            return str(candidate)
    raise FileNotFoundError(f"bundled 字体缺失: {style}，请将字体文件放入 {FONTS_DIR}")


def resolve_en_font_path(family: str, weight: str = "regular") -> str:
    """查找 bundled 英文字体，family∈{sans,serif,mono}, weight∈{regular,bold,italic,bold_italic}"""
    if family not in EN_FONT_FAMILIES:
        raise KeyError(f"未知英文字体家族: {family}，可选: {list(EN_FONT_FAMILIES.keys())}")
    if weight not in EN_FONT_FAMILIES[family]:
        raise KeyError(f"未知字重: {weight}，可选: {list(EN_FONT_FAMILIES[family].keys())}")
    fname = EN_FONT_FAMILIES[family][weight]
    candidate = FONTS_DIR / fname
    if candidate.exists():
        return str(candidate)
    # 回退到 Regular
    fallback = FONTS_DIR / EN_FONT_FAMILIES[family]["regular"]
    if fallback.exists():
        return str(fallback)
    raise FileNotFoundError(f"bundled 英文字体缺失: {family}/{weight}，请将字体文件放入 {FONTS_DIR}")
# ================================================


def generate_ai_cover_background(summary: str, cover_text: str, out_img_path: str, is_horizontal: bool = True) -> tuple:
    """
    使用 SiliconFlow 托管的开源天花板 FLUX 根据切片简介与核心 Slogan 自动绘制高网感封面背景图
    已完全剔除旧的 DALL-E 3 接口，转为纯净、极致性价比的 FLUX 生图流。
    """
    try:
        from llm.llm_processor import call_llm_with_fallback, router

        sf_client, _ = router.get_client("siliconflow")
        sf_key = os.getenv("SILICONFLOW_API_KEY")
        if not sf_key:
            return False, ""

        # 1. 大模型设计英文绘图 Prompt (基于 DeepSeek/Poe 设计)
        system_prompt = (
            "You are a master AI art prompt designer for FLUX.\n"
            "Your task is to design a highly visual, symbolic, and high-concept cinematic background prompt "
            "based on the video summary and core title provided. The image will be used as a background "
            "for a high-end personal development or business video cover.\n\n"
            "Requirements:\n"
            "- Genre: Modern minimalist conceptual photography, dark cinematic lighting, highly symbolic (e.g. chess board, lonely door, glowing key, hourglass, silhouette of a thinker).\n"
            "- Tone: Solitude, struggle, power, enlightenment, high-vibe, slightly dramatic.\n"
            "- Composition: Clean center or slightly off-center subject with ample negative space around the bottom and sides for large text overlays.\n"
            "- Style: Highly professional digital art or realistic photography, depth of field, 8k resolution.\n"
            "- IMPORTANT: Output the prompt directly in plain English. NEVER include any markdown formatting, quotes, or preambles."
        )
        user_prompt = f"Video Title: {cover_text}\nVideo Summary: {summary}"

        if router.is_disabled("ai_cover_design"):
            raise Exception("ai_cover_design slot disabled")
        print("🚀 [AI 绘图] 正在调用大模型为封面量身设计视觉艺术 Prompt...")
        flux_prompt = call_llm_with_fallback(
            slot_name="ai_cover_design",
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            task_name="FLUX 封面创意 Prompt 设计"
        )
        if isinstance(flux_prompt, dict):
            flux_prompt = flux_prompt.get("prompt", str(flux_prompt))

        sf_model = os.getenv("SILICONFLOW_MODEL",
                             "black-forest-labs/FLUX.1-schnell")
        print(f"🎨 [FLUX 渲染] 正在使用硅基流动 {sf_model} 模型绘制高品质底图...")

        # 通过 router 获取 SiliconFlow 客户端，支持热插拔
        response = sf_client.images.generate(
            model=sf_model,
            prompt=flux_prompt,
            size="1024x1024",
            n=1
        )

        image_data = response.data[0]

        if image_data.url:
            # URL 格式响应：直接下载
            import urllib.request
            proxy = os.getenv("GLOBAL_PROXY")
            if proxy:
                proxy_handler = urllib.request.ProxyHandler(
                    {"http": proxy, "https": proxy})
                opener = urllib.request.build_opener(proxy_handler)
            else:
                opener = urllib.request.build_opener()
            opener.addheaders = [('User-Agent', 'Mozilla/5.0')]
            urllib.request.install_opener(opener)
            # 引入 3 次重试下载机制，防止由于网络波动导致图片下载不完整 (retrieval incomplete)
            max_download_retries = 3
            for attempt in range(1, max_download_retries + 1):
                try:
                    urllib.request.urlretrieve(image_data.url, out_img_path)
                    break
                except Exception as download_err:
                    if attempt == max_download_retries:
                        raise download_err
                    print(
                        f"  ⚠️ [网络波动] 封面背景图下载第 {attempt} 次失败: {download_err}，正在重试...")
        elif image_data.b64_json:
            # Base64 格式响应：直接解码写盘
            import base64
            img_bytes = base64.b64decode(image_data.b64_json)
            with open(out_img_path, "wb") as f:
                f.write(img_bytes)
        else:
            raise ValueError("FLUX 返回了空的图像数据（既没有 URL 也没有 b64_json）")

        print(f"🎉 [FLUX 成功] 原画背景图下载完成！-> {Path(out_img_path).name}")
        return True, flux_prompt

    except Exception as e:
        print(f"⚠️ [FLUX 绘图失败，降级截图]: {e}")
        return False, ""


def extract_frame(video_path: str, out_img_path: str, time_sec=2.0):
    """从视频中截取指定秒数的帧作为封面底图"""
    print(f"正在截取高潮画面：{Path(video_path).name} (时间点: {time_sec}s)")
    try:
        subprocess.run([
            "ffmpeg", "-y", "-ss", str(time_sec), "-i", video_path,
            "-vframes", "1", "-q:v", "2", out_img_path
        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
        return True
    except subprocess.CalledProcessError:
        print(f"❌ 截帧失败: {video_path}")
        return False


def sanitize_filename(name: str) -> str:
    """过滤掉操作系统不允许的文件名非法字符，防止脚本崩溃"""
    return re.sub(r'[\\/:*?"<>|]', '_', name)


def clean_line(line: str) -> str:
    """清洗每一行：保留汉字、字母、数字、常用标点"""
    return re.sub(r'[^\w\u4e00-\u9fff\s!?！？，。：；“”‘’（）]', '', line)


def split_title(title: str, max_lines: int = 3, is_horizontal: bool = True) -> list:
    """
    【大师级分行核心】基于权重惩罚矩阵的排版分行算法，对齐横竖屏安全宽度。
    预合并无意义助词削减组合数，超长句自动退化为标点优先贪婪切分。
    """
    raw_words = list(jieba.cut(title))
    words = [w.strip() for w in raw_words if w.strip()]

    if not words:
        return [title]

    total_len = len(title)

    # 针对竖屏和横屏动态设定单行不切分的最大阈值
    single_line_limit = 8 if is_horizontal else 7
    if total_len <= single_line_limit:
        return [title]

    # ── 预合并无意义助词，削减组合搜索空间 ──
    _PARTICLES = frozenset({
        '的', '了', '呢', '吗', '吧', '啊', '呀', '嘛', '哦',
        '地', '得', '着', '过', '啦', '哈', '哇', '么', '呗', '哩',
    })
    merged = []
    for w in words:
        if w in _PARTICLES and merged:
            merged[-1] += w
        else:
            merged.append(w)
    words = merged

    n = len(words)
    best_lines = [title]
    best_score = float('inf')

    # 内部评估函数：给每一种分行组合打分（分数越低越完美）
    def evaluate_layout(test_lines, partitions):
        penalty = 0
        semantic_flaw = False  # 语义硬伤标记
        for i, line in enumerate(test_lines):
            length = len(line)
            if length == 0:
                return float('inf')

            max_len_limit = 14 if is_horizontal else 7
            if length > max_len_limit:
                penalty += (length - max_len_limit) * 40

            if length < 3:
                if i != 0 and i != len(test_lines) - 1:
                    penalty += 100
                    semantic_flaw = True
                else:
                    penalty += 15

            if line[0] in ['，', '、', '；', '：', '！', '？', ',', ':', '!', '?']:
                penalty += 150
                semantic_flaw = True

        for p in partitions:
            word_before = words[p-1]
            if word_before not in ['，', '、', '；', '：', '！', '？', ',', ':', '!', '?']:
                penalty += 20

        penalty += max(len(l) for l in test_lines) * 2
        penalty += len(test_lines) * 5

        # ── 金字塔视觉奖励：仅当无语义硬伤时，鼓励行长递增/递减的对称排版 ──
        if not semantic_flaw and len(test_lines) >= 2:
            lens = [len(l) for l in test_lines]
            ascending = all(lens[i] <= lens[i+1] for i in range(len(lens)-1))
            descending = all(lens[i] >= lens[i+1] for i in range(len(lens)-1))
            if ascending or descending:
                step = abs(lens[-1] - lens[0]) / max(1, len(lens) - 1)
                penalty -= step * 8

        return penalty

    # ── 超长句 (>15 词) 退化为标点优先贪婪搜索，避免组合爆炸 ──
    _MAX_COMB_WORDS = 15
    if n > _MAX_COMB_WORDS:
        # 收集候选切分点：标点位置 > 等分点
        cand_positions = set()
        for i, w in enumerate(words):
            if i == 0:
                continue
            if w in ['，', '、', '；', '：', '！', '？', ',', ':', '!', '?']:
                cand_positions.add(i)  # 标点后切分
        # 补充等分点
        for k in range(1, max_lines):
            eq = n * k // max_lines
            if eq > 0 and eq < n:
                cand_positions.add(eq)
        cand_positions.discard(0)
        cand_positions.discard(n)
        candidates = sorted(cand_positions)[:20]  # 上限 20 个候选点

        # 枚举候选点的 k-1 组合
        for k in range(1, min(max_lines, len(candidates) + 1) + 1):
            if k == 1:
                score = evaluate_layout([title], [])
                if score < best_score:
                    best_score = score
                    best_lines = [title]
                continue
            for partitions in itertools.combinations(candidates, k - 1):
                lines_list = []
                start = 0
                for p in partitions:
                    lines_list.append("".join(words[start:p]))
                    start = p
                lines_list.append("".join(words[start:]))
                score = evaluate_layout(lines_list, partitions)
                if score < best_score:
                    best_score = score
                    best_lines = lines_list
    else:
        # 标准网格搜索
        for k in range(1, max_lines + 1):
            if k == 1:
                score = evaluate_layout([title], [])
                if score < best_score:
                    best_score = score
                    best_lines = [title]
                continue

            for partitions in itertools.combinations(range(1, n), k - 1):
                lines_list = []
                start = 0
                for p in partitions:
                    lines_list.append("".join(words[start:p]))
                    start = p
                lines_list.append("".join(words[start:]))

                score = evaluate_layout(lines_list, partitions)
                if score < best_score:
                    best_score = score
                    best_lines = lines_list

    return [l.strip() for l in best_lines if l.strip()]


def match_premium_theme(title: str, cover_text: str = "") -> str:
    """
    【高阶语义分组匹配引擎】
    基于金句标语和切片标题，综合计算五大爆款标签的分值，智能匹配最契合的连载专栏系列主题。
    """
    combined_text = f"{title} {cover_text}"

    # 定义精细化分类词库与匹配权重
    categories = {
        "吸引力": {
            "keywords": ["吸引", "女人", "把妹", "恋爱", "魅力", "性欲", "约会", "情感", "女生", "男女", "妹子", "社交", "高价值", "阿尔法"],
            "themes": ["吸引力法则", "两性底层逻辑", "社交博弈"]
        },
        "认知觉醒": {
            "keywords": ["认知", "觉醒", "真话", "极端", "客观", "理性", "版本", "后现代", "价值观", "逻辑", "怀疑", "思考", "社会", "本质", "清醒"],
            "themes": ["认知破局", "底层逻辑", "思维重构"]
        },
        "强者思维": {
            "keywords": ["强者", "思维", "牛人", "有用", "利益", "战争", "成功", "野心", "搞钱", "赚钱", "当爹", "当皇帝", "斗争", "博弈", "爬行", "利益分配"],
            "themes": ["强者思维", "强者生存法则", "博弈论"]
        },
        "心性重塑": {
            "keywords": ["心性", "降智", "大山", "误区", "痛苦", "情绪", "内心", "心态", "自我", "独立", "重塑", "修炼", "关怀", "命运", "悲剧"],
            "themes": ["心性重塑", "心性觉醒", "心流掌控"]
        },
        "男性成长": {
            "keywords": ["男性", "男人", "成长", "男的", "独立", "进步", "上班", "搞事业"],
            "themes": ["男性成长", "男性觉醒", "自我成长"]
        }
    }

    scores = {}
    for cat_name, cat_data in categories.items():
        score = 0
        for kw in cat_data["keywords"]:
            score += combined_text.count(kw) * 10
        scores[cat_name] = score

    best_cat = max(scores, key=scores.get) if any(scores.values()) else "男性成长"

    import hashlib
    text_hash = int(hashlib.md5(combined_text.encode('utf-8')).hexdigest(), 16)
    theme_options = categories[best_cat]["themes"]
    selected_theme = theme_options[text_hash % len(theme_options)]

    return selected_theme


# ── 模块级 5 色情绪关键词库（供 match_emotional_color 与 get_final_absolute_layout 共用）──
_CONFLICT_KEYWORDS = [
    "极端", "极端性", "毁掉", "收割", "惨", "失败", "烂人", "痛", "危机",
    "冲突", "怪", "脑子不好", "扯淡", "穷", "动物", "出事", "底层", "负能量",
]

_WEALTH_KEYWORDS = [
    "利益", "钱", "赚钱", "金钱", "财富", "巅峰", "赢", "野心", "搞钱",
    "搞事业", "分配", "皇帝", "生存", "商k", "展示面", "资源", "高价值",
]

_MINDSET_KEYWORDS = [
    "觉醒", "认知", "破局", "重构", "清醒", "魅力", "主体性", "心性",
    "理性", "思维", "思考", "真相", "独立", "底层逻辑", "哲学", "修行",
]

_URGENCY_KEYWORDS = [
    "崩盘", "断崖", "血亏", "出局", "警惕", "爆雷", "赶紧", "小心",
    "暴跌", "逃顶", "清仓", "危机", "紧急", "倒计时", "来不及", "泡沫",
]

_REBELLION_KEYWORDS = [
    "颠覆", "打破", "重构", "掀桌", "凭什么", "撕开", "造反", "不服",
    "反杀", "翻盘", "逆袭", "翻桌", "重塑", "革命", "改写", "掀翻",
]

# 合并全量词库供视觉锤锚点评分使用（去重）
_ALL_EMOTION_KEYWORDS = list(dict.fromkeys(
    _CONFLICT_KEYWORDS + _WEALTH_KEYWORDS + _MINDSET_KEYWORDS +
    _URGENCY_KEYWORDS + _REBELLION_KEYWORDS
))


def match_emotional_color(text: str, summary: str = "") -> tuple:
    """
    【自适应情感配色自愈引擎 - 混合动力模式】
    1. 优先本地关键词语义分类判定 (零耗时，极速响应)
    2. 本地无法判定 (全为0分) 或分值完全相同时，优雅回退到大模型多模态语义审核 (100% 精准识别)
    """
    text_lower = text.lower()

    conflict_score = sum(text_lower.count(kw) * 10 for kw in _CONFLICT_KEYWORDS)
    wealth_score = sum(text_lower.count(kw) * 10 for kw in _WEALTH_KEYWORDS)
    mindset_score = sum(text_lower.count(kw) * 10 for kw in _MINDSET_KEYWORDS)
    urgency_score = sum(text_lower.count(kw) * 10 for kw in _URGENCY_KEYWORDS)
    rebellion_score = sum(text_lower.count(kw) * 10 for kw in _REBELLION_KEYWORDS)

    scores = {
        "conflict": conflict_score,
        "wealth": wealth_score,
        "mindset": mindset_score,
        "urgency": urgency_score,
        "rebellion": rebellion_score,
    }

    # 本地规则有得分且非平局时，直接输出
    if any(scores.values()) and len(set(scores.values())) > 1:
        best_emotion = max(scores, key=scores.get)
        print(f"  [情感配色] 本地语义匹配成功 -> {best_emotion.upper()} ({scores})")
        color_map = {
            "conflict": (255, 60, 48, 255),
            "wealth": (57, 255, 20, 255),
            "mindset": (0, 240, 255, 255),
            "urgency": (255, 160, 20, 255),
            "rebellion": (220, 40, 220, 255),
        }
        return color_map[best_emotion], best_emotion

    # 如果本地判定模糊，调用大模型精准语义识别 (方法二)
    try:
        from llm.llm_processor import call_llm_with_fallback
        print("  [情感配色] 本地判定模糊，优雅回退至大模型语义审核...")
        system_prompt = (
            "You are a master of social media visual design.\n"
            "Analyze the emotional tone of the short video title and classify it into one of these color schemes:\n"
            "- RED: Warning, conflict, critique, pain point, severe, negative-vibe.\n"
            "- GREEN: Money, wealth, ambition, business, greed, success, action.\n"
            "- CYAN: Wisdom, intelligence, mindset shift, self-realization, independent thinking.\n"
            "- ORANGE: Urgency, crisis, crash, panic, time pressure, imminent danger.\n"
            "- PURPLE: Rebellion, disruption, defiance, challenging authority, flipping the table.\n\n"
            "You must return a valid JSON object with the key 'color' containing one of: 'RED', 'GREEN', 'CYAN', 'ORANGE', or 'PURPLE'."
        )
        user_prompt = f"Title: {text}\nSummary: {summary}"
        from llm.llm_processor import router
        if router.is_disabled("emotional_color"):
            best = max(scores, key=scores.get)
            color_map = {
                "conflict": (255, 60, 48, 255),
                "wealth": (57, 255, 20, 255),
                "mindset": (0, 240, 255, 255),
                "urgency": (255, 160, 20, 255),
                "rebellion": (220, 40, 220, 255),
            }
            return color_map.get(best, (255, 60, 48, 255)), best
        res_dict = call_llm_with_fallback(
            slot_name="emotional_color",
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            task_name="封面文本情感色彩匹配"
        )
        res_color = res_dict.get("color", "RED").strip().upper()

        print(f"  [情感配色] 大模型判决结果: {res_color}")
        if "GREEN" in res_color:
            return (57, 255, 20, 255), "wealth"
        elif "CYAN" in res_color:
            return (0, 240, 255, 255), "mindset"
        elif "ORANGE" in res_color:
            return (255, 160, 20, 255), "urgency"
        elif "PURPLE" in res_color:
            return (220, 40, 220, 255), "rebellion"
        else:
            return (255, 60, 48, 255), "conflict"
    except Exception as e:
        print(f"  ⚠️ [情感配色] 大模型调用失败，自动降级为爆款红: {e}")
        return (255, 60, 48, 255), "conflict"


def get_final_absolute_layout(lines, emotional_color, gold, white, color_strategy, top_keywords=None):
    """
    【视觉锤色彩引擎】多行空间感知 — 唯一视觉锚点 + 磁吸吞并 + 同行禁杂色。
    返回 [(words, colors), ...]，每行 words 与 colors 等长，colors 中每个元素为 RGB(A) 元组。
    """
    if top_keywords is None:
        top_keywords = []

    line_count = len(lines)
    output_layout = []
    global_best_char_range = None
    global_best_line_idx = -1
    max_global_score = -1
    adsorb_tags = ('v', 'a', 'd', 'm', 'q')

    # ==========================================
    # Step 1: 滑动窗口扫描 — 1~2 词窗口 + 语法结构加分 + 5 色词库全量匹配
    # ==========================================
    for line_idx, line_text in enumerate(lines):
        # 三行及以上排版：前 N-1 行强制跳过扫描，锁死白色，仅最后一行引爆
        if line_count >= 3 and line_idx < (line_count - 1):
            continue

        words, flags, ranges = [], [], []
        curr_idx = 0
        for w, f in pseg.cut(line_text):
            w = w.strip()
            if not w:
                continue
            words.append(w)
            flags.append(f if f else '')
            ranges.append((curr_idx, curr_idx + len(w)))
            curr_idx += len(w)

        if not words:
            words = [line_text]
            flags = ['']
            ranges = [(0, len(line_text))]

        # 滑动窗口：宽度 1~2 词，扫描所有连续区间
        for i in range(len(words)):
            for win_size in (1, 2):
                j = i + win_size - 1
                if j >= len(words):
                    continue

                window_text = "".join(words[i:j + 1])
                score = 0

                # 上游标签注入（+50/词）
                for tk in top_keywords:
                    if tk in window_text:
                        score += 50
                # 5 色词库全量扫描（+40/词）
                for ek in _ALL_EMOTION_KEYWORDS:
                    if ek in window_text:
                        score += 40

                # 语法结构加分：动宾(v+n) 或 偏正(a+n) → +20
                if win_size == 2:
                    f0, f1 = flags[i][:1] if flags[i] else '', flags[j][:1] if flags[j] else ''
                    if f0 in ('v', 'a') and f1 == 'n':
                        score += 20

                if score > max_global_score and score >= 40:
                    max_global_score = score
                    global_best_line_idx = line_idx

                    # 向左磁吸：动词/形容词/副词/数词/量词
                    left_bound = i
                    while left_bound > 0 and flags[left_bound - 1] and flags[left_bound - 1][0] in adsorb_tags:
                        left_bound -= 1

                    # 向右磁吸：同行标点焊接 + 行尾 ≤2 字全包吞并
                    right_bound = j
                    while right_bound < len(words) - 1:
                        if re.match(r'^[\W_]+$', words[right_bound + 1]):
                            right_bound += 1
                        elif ranges[-1][1] - ranges[right_bound][1] <= 2:
                            right_bound = len(words) - 1
                            break
                        else:
                            break

                    global_best_char_range = (ranges[left_bound][0], ranges[right_bound][1])

    # ==========================================
    # Step 2: 色盘分派 + 空间地理学底色退化矩阵
    # ==========================================
    any_emotional_anywhere = False
    for line_idx, line_text in enumerate(lines):
        words, ranges = [], []
        curr_idx = 0
        for w, _ in pseg.cut(line_text):
            w = w.strip()
            if not w:
                continue
            words.append(w)
            ranges.append((curr_idx, curr_idx + len(w)))
            curr_idx += len(w)

        if not words:
            words = [line_text]
            ranges = [(0, len(line_text))]

        total_words = len(words)
        has_emotional_word = False
        line_colors = []

        for idx, (s_c, e_c) in enumerate(ranges):
            is_emotional = False

            # 非对称整行暴论：2 行排版时最后一行整行刷情绪色，封杀第一行锚点泄漏
            if color_strategy == "asymmetric_bold" and line_count == 2 and line_idx == (line_count - 1):
                is_emotional = True
            # 动态锚点 / 主词吞并：精准匹配全局唯一视觉锤区间（asymmetric_bold 模式下跳过，防止双区上色）
            elif not (color_strategy == "asymmetric_bold" and line_count == 2) and line_idx == global_best_line_idx and global_best_char_range:
                if s_c >= global_best_char_range[0] and e_c <= global_best_char_range[1]:
                    is_emotional = True

            if is_emotional:
                line_colors.append(emotional_color)
                has_emotional_word = True
            else:
                line_colors.append(white)

        if has_emotional_word:
            any_emotional_anywhere = True

        # 2 行时首行无情绪色保留土豪金（Case C）
        if line_count == 2 and line_idx == 0 and not has_emotional_word and color_strategy in ("dynamic_anchor", "hero_takeover"):
            line_colors = [gold] * total_words

        # ── 同行禁杂色铁律 ──
        if has_emotional_word:
            for idx in range(total_words):
                if line_colors[idx] != emotional_color:
                    line_colors[idx] = white

        output_layout.append((words, line_colors, has_emotional_word))

    # ── 全白兜底：整版无一情绪词时，全版刷经典土豪金 ──
    if not any_emotional_anywhere:
        new_output = []
        for words, line_colors, _ in output_layout:
            new_output.append((words, [gold] * len(words)))
        output_layout = new_output
    else:
        # 丢弃 has_emotional_word 标记，还原二元组
        output_layout = [(w, c) for w, c, _ in output_layout]

    return output_layout


def add_cover_effects(image_path: str, title: str, output_path: str, clip_title: str = "", force_high_contrast: bool = False, summary: str = "", is_ai_bg: bool = False, mvt_font: str = None, color_strategy: str = None, mvt_layout: str = None, emotion_type: str = None, emotional_color: tuple = None, clip_duration: float = None, top_keywords: list = None):
    """
    【双媒介自适应排版引擎】
    1. 自动识别 16:9 与 9:16 并启用完全独立的安全区布局与防遮挡策略
    2. 非对称字号：每行独立计算字号，短句极大化，长句自动收紧
    3. 色彩矩阵优化：红字改用黑边，强化宿命感与阴暗、残酷、反常识的文案张力
    4. 高阶协调与高级感：双黑金/香槟金透明哑光胶囊设计，像素级垂直居中
    5. GPT-4o 视觉质检自愈机制：若 force_high_contrast=True，自动缩容并强行切换高亮对比度颜色
    """
    if emotional_color is None or emotion_type is None:
        emotional_color, inferred_emotion_type = match_emotional_color(
            f"{title} {clip_title}".strip(), summary)
        if emotion_type is None:
            emotion_type = inferred_emotion_type
    img = Image.open(image_path).convert("RGBA")
    width, height = img.size

    # 结合路径特征与物理比例判定平台
    is_bilibili = "bilibili" in image_path.lower() or "bilibili" in output_path.lower()
    is_douyin = "douyin" in image_path.lower() or "douyin" in output_path.lower()

    # 依据平台铁律重绘封面底图尺寸
    if is_bilibili:
        # 强行确保 B站 封面是 16:9 (1920x1080)
        target_width = 1920
        target_height = 1080

        # 如果输入的原始截图是竖屏 (9:16)
        if width < height:
            # 1. 制作高斯模糊左右侧垫底背景
            bg_scale = target_width / width
            bg_w = int(width * bg_scale)
            bg_h = int(height * bg_scale)
            bg_img = img.resize((bg_w, bg_h), Image.Resampling.LANCZOS)
            bg_crop_y = (bg_h - target_height) // 2
            bg_img = bg_img.crop(
                (0, bg_crop_y, target_width, bg_crop_y + target_height))
            from PIL import ImageFilter
            bg_img = bg_img.filter(ImageFilter.GaussianBlur(30))

            # 2. 制作居中前置图
            fg_scale = target_height / height
            fg_w = int(width * fg_scale)
            fg_h = target_height
            fg_img = img.resize((fg_w, fg_h), Image.Resampling.LANCZOS)

            # 3. 拼接
            final_img = Image.new("RGBA", (target_width, target_height))
            final_img.paste(bg_img, (0, 0))
            fg_x = (target_width - fg_w) // 2
            final_img.paste(fg_img, (fg_x, 0), mask=fg_img)
            img = final_img
        else:
            # 如果原本就是横屏，直接居中裁剪/缩放到 1440x1080 保证完美的 4:3
            scale = max(target_width / width, target_height / height)
            new_w = int(width * scale)
            new_h = int(height * scale)
            img_resized = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
            crop_x = (new_w - target_width) // 2
            crop_y = (new_h - target_height) // 2
            img = img_resized.crop(
                (crop_x, crop_y, crop_x + target_width, crop_y + target_height))

        width, height = img.size
        is_horizontal = True

    elif is_douyin:
        # 根据视频时长选择封面长宽比: ≤40s=3:4(竖版), >40s=4:3(横版)
        if clip_duration is not None and clip_duration > 40:
            target_width = 1440
            target_height = 1080
        elif clip_duration is not None:
            target_width = 1080
            target_height = 1440
        else:
            # 默认 9:16 (1080x1920)
            target_width = 1080
            target_height = 1920

        # 如果输入的原始截图是横屏 (16:9)
        if width > height:
            # 1. 制作高斯模糊上下侧垫底背景
            bg_scale = target_height / height
            bg_w = int(width * bg_scale)
            bg_h = int(height * bg_scale)
            bg_img = img.resize((bg_w, bg_h), Image.Resampling.LANCZOS)
            bg_crop_x = (bg_w - target_width) // 2
            bg_img = bg_img.crop(
                (bg_crop_x, 0, bg_crop_x + target_width, target_height))
            from PIL import ImageFilter
            bg_img = bg_img.filter(ImageFilter.GaussianBlur(30))

            # 2. 制作居中前置图
            fg_scale = target_width / width
            fg_w = target_width
            fg_h = int(height * fg_scale)
            fg_img = img.resize((fg_w, fg_h), Image.Resampling.LANCZOS)

            # 3. 拼接
            final_img = Image.new("RGBA", (target_width, target_height))
            final_img.paste(bg_img, (0, 0))
            fg_y = (target_height - fg_h) // 2
            final_img.paste(fg_img, (0, fg_y), mask=fg_img)
            img = final_img
        else:
            # 如果原本就是竖屏，直接居中裁剪/缩放到 1080x1920
            scale = max(target_width / width, target_height / height)
            new_w = int(width * scale)
            new_h = int(height * scale)
            img_resized = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
            crop_x = (new_w - target_width) // 2
            crop_y = (new_h - target_height) // 2
            img = img_resized.crop(
                (crop_x, crop_y, crop_x + target_width, crop_y + target_height))

        width, height = img.size
        is_horizontal = target_width > target_height
    else:
        # 物理分辨率比例兜底自愈，并统一强力拉伸至超清工业标准分辨率，确保字体绝对饱满！
        is_horizontal = width >= height
        if is_horizontal:
            target_width = 1920
            target_height = 1080
            scale = max(target_width / width, target_height / height)
            new_w = int(width * scale)
            new_h = int(height * scale)
            img_resized = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
            crop_x = (new_w - target_width) // 2
            crop_y = (new_h - target_height) // 2
            img = img_resized.crop(
                (crop_x, crop_y, crop_x + target_width, crop_y + target_height))
        else:
            target_width = 1080
            target_height = 1920
            scale = max(target_width / width, target_height / height)
            new_w = int(width * scale)
            new_h = int(height * scale)
            img_resized = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
            crop_x = (new_w - target_width) // 2
            crop_y = (new_h - target_height) // 2
            img = img_resized.crop(
                (crop_x, crop_y, crop_x + target_width, crop_y + target_height))

        width, height = img.size

    # ==========================================
    # 布局定制：动态配置蒙版与平台 UI 安全区
    # ==========================================
    overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
    draw_overlay = ImageDraw.Draw(overlay)

    if is_horizontal:
        # 【横屏配置 - B站/YouTube】大图信息流：渐变在底部，留给下方排字
        mask_height = int(height * 0.40)
        for y in range(height - mask_height, height):
            alpha = int(220 * ((y - (height - mask_height)) / mask_height))
            draw_overlay.line([(0, y), (width, y)], fill=(0, 0, 0, alpha))

        max_width_ratio = 0.92          # 横屏允许的最大文字宽度占比 (16:9 适配)
        bottom_safety_margin = int(height * 0.12)  # 底部留空，躲避视频时间标签和进度条
    else:
        # 【竖屏配置 - 抖音/快手/视频号】短视频流：全局微弱压暗，死守正中央偏上黄金位
        bg_overlay = Image.new("RGBA", img.size, (0, 0, 0, 60))
        overlay = Image.alpha_composite(overlay, bg_overlay)
        draw_overlay = ImageDraw.Draw(overlay)

        max_width_ratio = 0.72         # 竖屏极致安全宽度，严禁碰到右侧点赞/评论图标
        vertical_center_start = int(height * 0.35)  # 文本中心锁定在纵向 35% 处，躲避下方长描述

    img = Image.alpha_composite(img, overlay)
    draw = ImageDraw.Draw(img)

    # ==========================================
    # 字体准备与行独立非对称字号计算 (隔离 AI 生图与截图封面字体逻辑，支持多变量 A/B 测试)
    # ==========================================
    # 彻底修复之前 if-elif 嵌套导致的逻辑死区与宋体霸屏问题
    # 跨平台字体查找策略：bundled fonts 优先 → 系统字体 → 通用回退
    if mvt_font == "yuanti":
        font_path_candidates = [
            "/System/Library/Fonts/PingFang.ttc",
            str(Path(__file__).resolve().parent / "fonts" / "yuanti.ttf"),
            str(Path(__file__).resolve().parent / "fonts" / "yuanti.ttc"),
            str(Path(__file__).resolve().parent / "fonts" / "yuanti.otf"),
            "/System/Library/Fonts/Supplemental/STYuanti-SC-Regular.ttf",
            "/System/Library/Fonts/Supplemental/STYuanti.ttc",
            "/System/Library/Fonts/STHeiti Medium.ttc",
            "C:\\Windows\\Fonts\\msyh.ttc",
            "C:\\Windows\\Fonts\\simhei.ttf",
            "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
            "/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf",
        ]
    elif mvt_font == "songti":
        font_path_candidates = [
            "/System/Library/Fonts/PingFang.ttc",
            "/System/Library/Fonts/Supplemental/Songti.ttc",
            str(Path(__file__).resolve().parent / "fonts" / "songti.ttf"),
            str(Path(__file__).resolve().parent / "fonts" / "songti.ttc"),
            str(Path(__file__).resolve().parent / "fonts" / "songti.otf"),
            "/System/Library/Fonts/STHeiti Medium.ttc",
            "C:\\Windows\\Fonts\\simsun.ttc",
            "C:\\Windows\\Fonts\\simsun.ttf",
            "/usr/share/fonts/truetype/noto/NotoSerifCJK-Bold.ttc",
            "/usr/share/fonts/opentype/noto/NotoSerifCJK-Bold.ttc",
            "/usr/share/fonts/truetype/arphic/uming.ttc",
            str(Path(__file__).resolve().parent / "fonts" / "heiti.ttf"),
        ]
    elif mvt_font == "heiti":
        font_path_candidates = [
            "/System/Library/Fonts/PingFang.ttc",
            "/System/Library/Fonts/STHeiti Medium.ttc",
            str(Path(__file__).resolve().parent / "fonts" / "heiti.ttf"),
            str(Path(__file__).resolve().parent / "fonts" / "heiti.ttc"),
            str(Path(__file__).resolve().parent / "fonts" / "heiti.otf"),
            "C:\\Windows\\Fonts\\msyhbd.ttc",
            "C:\\Windows\\Fonts\\simhei.ttf",
            "C:\\Windows\\Fonts\\msyh.ttc",
            "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
            "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
            "/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf",
        ]
    elif mvt_font == "kaiti":
        font_path_candidates = [
            "/System/Library/Fonts/PingFang.ttc",
            "/System/Library/Fonts/Supplemental/Kaiti.ttc",
            str(Path(__file__).resolve().parent / "fonts" / "kaiti.ttf"),
            str(Path(__file__).resolve().parent / "fonts" / "kaiti.ttc"),
            str(Path(__file__).resolve().parent / "fonts" / "kaiti.otf"),
            "/System/Library/Fonts/STHeiti Medium.ttc",
            "C:\\Windows\\Fonts\\simkai.ttf",
            "/usr/share/fonts/truetype/arphic/ukai.ttc",
            "/usr/share/fonts/truetype/arphic/uming.ttc",
            str(Path(__file__).resolve().parent / "fonts" / "heiti.ttf"),
        ]
    elif mvt_font == "fangsong":
        font_path_candidates = [
            "/System/Library/Fonts/PingFang.ttc",
            "/System/Library/Fonts/Supplemental/FangSong.ttf",
            str(Path(__file__).resolve().parent / "fonts" / "fangsong.ttf"),
            str(Path(__file__).resolve().parent / "fonts" / "fangsong.ttc"),
            str(Path(__file__).resolve().parent / "fonts" / "fangsong.otf"),
            "/System/Library/Fonts/STHeiti Medium.ttc",
            "C:\\Windows\\Fonts\\simfang.ttf",
            "/usr/share/fonts/truetype/arphic/uming.ttc",
            str(Path(__file__).resolve().parent / "fonts" / "songti.ttc"),
            str(Path(__file__).resolve().parent / "fonts" / "heiti.ttf"),
        ]
    elif mvt_font == "lishu":
        font_path_candidates = [
            "/System/Library/Fonts/PingFang.ttc",
            str(Path(__file__).resolve().parent / "fonts" / "lishu.ttf"),
            str(Path(__file__).resolve().parent / "fonts" / "lishu.ttc"),
            str(Path(__file__).resolve().parent / "fonts" / "lishu.otf"),
            "/System/Library/Fonts/STHeiti Medium.ttc",
            "C:\\Windows\\Fonts\\simhei.ttf",
            "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
            str(Path(__file__).resolve().parent / "fonts" / "heiti.ttf"),
        ]
    else:
        font_path_candidates = [
            "/System/Library/Fonts/PingFang.ttc",
            "/System/Library/Fonts/STHeiti Medium.ttc",
            str(Path(__file__).resolve().parent / "fonts" / "heiti.ttf"),
            str(Path(__file__).resolve().parent / "fonts" / "heiti.otf"),
            "C:\\Windows\\Fonts\\msyh.ttc",
            "C:\\Windows\\Fonts\\simhei.ttf",
            "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
            "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
        ]

    font_path = font_path_candidates[0]
    for p in font_path_candidates:
        if Path(p).exists():
            font_path = p
            break

    # 智能分行与清洗
    lines = split_title(title, max_lines=3, is_horizontal=is_horizontal)
    lines = [clean_line(l) for l in lines]
    num_lines = len(lines)
    print(f"  [排版debug] 分行结果({num_lines}行): {lines}")

    # 单行横屏 150px 保底检测：若超出安全宽度则强制 jieba 语义拆行
    if is_horizontal and num_lines == 1:
        test_font_index = 5 if ("PingFang" in font_path) else 0
        try:
            test_font = ImageFont.truetype(font_path, 150, index=test_font_index)
        except IOError:
            test_font = ImageFont.load_default()
        test_bbox = draw.textbbox((0, 0), lines[0], font=test_font)
        if (test_bbox[2] - test_bbox[0]) > width * max_width_ratio:
            lines = split_title(title, max_lines=3, is_horizontal=True)
            lines = [clean_line(l) for l in lines]
            num_lines = len(lines)
            print(f"  [排版debug] 150px溢出，jieba重新拆行({num_lines}行): {lines}")

    line_spacing = int(height * 0.015)
    line_fonts = []
    line_heights = []

    # 【高阶自适应字号排版核心】
    if is_horizontal:
        ideal_size = int(height * 0.14)  # 约 150px
        min_size = int(width * 0.0468)   # 完美自适应最低字号，对应 1920 下的 90px
        width_ratio = max_width_ratio    # 横屏 16:9 宽容度 0.92
    else:
        ideal_size = int(height * 0.10)  # 约 192px
        min_size = int(width * 0.0648)   # 完美自适应最低字号，对应 1080 下的 70px
        width_ratio = 0.86               # 抖音竖屏安全界限拓宽到 86%

    # hero_title 版式：字号全局放大 15%
    hero_boost = 1.15 if mvt_layout == "hero_title" else 1.0

    for line in lines:
        char_count = len(line) if line else 1
        max_allowed_size = int((width * width_ratio) / char_count)

        # 初始估算尺寸
        if max_allowed_size < min_size:
            line_size = max(max_allowed_size, int(width * 0.035))
        else:
            line_size = min(ideal_size, max_allowed_size)
            line_size = max(line_size, min_size)

        line_size = int(line_size * hero_boost)

        if force_high_contrast:
            line_size = int(line_size * 0.8)  # 自愈调小字号，防边缘越界与遮挡

        # 🔮 二分查找最优字号：在最小阈值与初始估算之间搜索最大不溢出尺寸
        max_safe_width = int(width * width_ratio)
        font_index = 5 if ("PingFang" in font_path) else 0

        lo = max(int(width * 0.035), min_size)
        hi = line_size
        best_size = lo

        for _ in range(10):  # 10 次二分 = 1024 级精度
            mid = (lo + hi) // 2
            if mid < lo:
                break
            try:
                test_font = ImageFont.truetype(font_path, mid, index=font_index)
            except IOError:
                test_font = ImageFont.load_default()
            left, top, right, bottom = draw.textbbox((0, 0), line, font=test_font)
            measured_width = right - left

            if measured_width <= max_safe_width:
                best_size = mid
                lo = mid + 1  # 尝试更大
            else:
                hi = mid - 1  # 太大，收缩

        line_size = best_size
        try:
            line_font = ImageFont.truetype(font_path, line_size, index=font_index)
        except IOError:
            line_font = ImageFont.load_default()

        line_fonts.append(line_font)
        line_heights.append(line_size)

    # 计算文本整体总高度并锚定起始位置
    total_text_height = sum(line_heights) + (len(lines) - 1) * line_spacing

    if is_horizontal:
        if num_lines == 1:
            y_offset = height - total_text_height - int(height * 0.18)
        else:
            y_offset = height - total_text_height - bottom_safety_margin
    else:
        y_offset = vertical_center_start - (total_text_height // 2)

    # ==========================================
    # 色彩矩阵与描边渲染 (视觉锤引擎驱动)
    # ==========================================
    gold = (255, 215, 0, 255)
    white = (255, 255, 255, 255)
    black_stroke = (0, 0, 0, 255)

    # 调用视觉锤引擎获取逐词色彩分派
    layout = get_final_absolute_layout(
        lines, emotional_color, gold, white,
        color_strategy or "dynamic_anchor",
        top_keywords=top_keywords or [])

    font_index = 5 if ("PingFang" in font_path) else 0

    for line_idx, (words, colors) in enumerate(layout):
        base_font = line_fonts[line_idx]
        base_font_size = line_heights[line_idx]

        # 版式描边粗细
        if mvt_layout == "outline_only":
            stroke_width = max(3, int(base_font_size * 0.08))
        elif mvt_layout == "hero_title":
            stroke_width = max(1, int(base_font_size * 0.03))
        else:
            stroke_width = max(2, int(base_font_size * 0.05))

        # 行宽测量 — 情绪色词放大 1.10~1.15
        line_width = 0
        for word_idx, word in enumerate(words):
            is_emo = (colors[word_idx] == emotional_color)
            if color_strategy == "asymmetric_bold" and is_emo:
                size_boost = 1.15
            elif is_emo:
                size_boost = 1.10
            else:
                size_boost = 1.0
            word_size = int(base_font_size * size_boost)
            try:
                wf = ImageFont.truetype(font_path, word_size, index=font_index)
            except IOError:
                wf = base_font
            wbox = draw.textbbox((0, 0), word, font=wf)
            line_width += (wbox[2] - wbox[0])

        x_offset = (width - line_width) // 2

        # 逐词渲染 — 颜色直接从视觉锤引擎输出读取
        for word_idx, word in enumerate(words):
            is_emo = (colors[word_idx] == emotional_color)
            if color_strategy == "asymmetric_bold" and is_emo:
                size_boost = 1.15
            elif is_emo:
                size_boost = 1.10
            else:
                size_boost = 1.0

            word_font_size = int(base_font_size * size_boost)
            if word_font_size != base_font_size:
                try:
                    word_font = ImageFont.truetype(font_path, word_font_size, index=font_index)
                except IOError:
                    word_font = base_font
            else:
                word_font = base_font

            fill_color = colors[word_idx]

            draw.text((x_offset, y_offset), word, font=word_font, fill=fill_color,
                      stroke_width=stroke_width, stroke_fill=black_stroke)

            wbox = draw.textbbox((0, 0), word, font=word_font)
            x_offset += (wbox[2] - wbox[0])

        y_offset += base_font_size + line_spacing

    # ==========================================
    # 🌟 顶尖网感：双黑金/香槟金透明哑光胶囊设计，完美对称与视觉对齐
    # ==========================================
    try:
        import re
        import json
        if mvt_layout in ("outline_only", "hero_title", "glass_panel"):
            raise ValueError(
                f"MVT {mvt_layout} specified: skip Capsule drawing.")
        # 1. 动态提取分集序列号 (从路径解析，如 01_xxx)
        m_seq = re.search(r"/(\d+)_[^/]+\.jpg$",
                          str(output_path).replace("\\", "/"))
        if not m_seq:
            m_seq = re.search(r"^[/\\]?(\d+)_", Path(output_path).name)

        # 2. 动态读取 AI 全局语义生成的 Premium 系列主题（从同级 bilibili/douyin 目录下的 analysis.json 中读取）
        theme_name = ""
        analysis_file = Path(output_path).parent / "analysis.json"
        if analysis_file.exists():
            try:
                with open(analysis_file, "r", encoding="utf-8") as af:
                    analysis_data = json.load(af)

                    # 优先读取 Scheme C 的细分多集进化主题
                    group_themes = analysis_data.get("group_themes", {})
                    seq_key = str(int(m_seq.group(1))) if m_seq else ""
                    if seq_key in group_themes:
                        theme_name = group_themes[seq_key]
                    else:
                        theme_name = analysis_data.get("series_theme", "")
            except Exception:
                pass

        # 智能匹配高阶语义分类自愈引擎（结合 hook 金句与标题打分选择）
        if not theme_name:
            theme_name = match_premium_theme(
                clip_title if clip_title else title, title)

        # 仅在能成功提取时绘制，保证强力防空
        if m_seq or theme_name:
            # 依据平台自适应布局设计百分比参数
            if is_horizontal:
                margin_x = int(width * 0.018)
                margin_y = int(height * 0.046)
                padding_x = int(width * 0.0135)
                padding_y = int(height * 0.011)
                border_width = max(1, int(width * 0.001))
                theme_font_size = int(width * 0.013)
                ep_font_size = int(width * 0.0156)
            else:
                # 抖音竖屏安全界限：顶部下移以完全躲避刘海屏与系统状态栏，并保持黄金窄屏占比
                margin_x = int(width * 0.041)
                margin_y = int(height * 0.0625)
                padding_x = int(width * 0.020)
                padding_y = int(height * 0.0052)
                border_width = max(1, int(width * 0.0009))
                theme_font_size = int(width * 0.026)
                ep_font_size = int(width * 0.024)

            # 核心设计参数（黄金调色盘）
            gold_border = (212, 175, 55, 255)  # 哑光金边框 #D4AF37
            bg_fill = (30, 30, 30, 195)        # 奢华深色磨砂半透明遮罩，完美复现高质感毛玻璃
            text_color = (212, 175, 55, 255)  # 哑光金色文字

            # 创建专门的透明图层以支持真正的 Alpha 混合与磨砂玻璃质感
            label_overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
            label_draw = ImageDraw.Draw(label_overlay)

            # 智能「防撞自愈」缩容引擎：如果两边胶囊在窄屏下过于拥挤，自动等比微调字号
            min_gap = int(width * 0.05)
            theme_text = f"《{theme_name}》系列" if theme_name else ""
            seq_num = int(m_seq.group(1)) if m_seq else 1
            ep_text = f"EP.{seq_num:02d}" if m_seq else ""

            for attempt in range(15):
                try:
                    font_theme = ImageFont.truetype(
                        font_path, theme_font_size, index=font_index)
                    font_ep = ImageFont.truetype(
                        font_path, ep_font_size, index=font_index)
                except IOError:
                    font_theme = ImageFont.load_default()
                    font_ep = ImageFont.load_default()

                left_b, _, right_b, _ = label_draw.textbbox(
                    (0, 0), theme_text, font=font_theme)
                tw = right_b - left_b if theme_name else 0
                rect_l_x2 = margin_x + tw + padding_x * 2

                left_b, _, right_b, _ = label_draw.textbbox(
                    (0, 0), ep_text, font=font_ep)
                ew = right_b - left_b if m_seq else 0
                rect_r_x1 = width - margin_x - ew - padding_x * 2

                if not theme_name or not m_seq or (rect_r_x1 - rect_l_x2 >= min_gap):
                    break
                # 两侧过挤，自动以 1px 为单位收缩字号进行缩容自愈
                theme_font_size -= 1
                ep_font_size = max(12, ep_font_size - 1)

            # ---------- 绘制左侧主题 ----------
            if theme_name:
                left_b, top_b, right_b, bottom_b = label_draw.textbbox(
                    (0, 0), theme_text, font=font_theme)
                tw, th = right_b - left_b, bottom_b - top_b

                rect_l_x1 = margin_x
                rect_l_y1 = margin_y
                rect_l_x2 = rect_l_x1 + tw + padding_x * 2
                rect_l_y2 = rect_l_y1 + th + padding_y * 2

                # 智能计算完美半圆胶囊半径 (Pill Shape)
                radius_l = (rect_l_y2 - rect_l_y1) // 2

                # 绘制左边圆角矩形框 on label_draw
                label_draw.rounded_rectangle(
                    [rect_l_x1, rect_l_y1, rect_l_x2, rect_l_y2],
                    radius=radius_l,
                    fill=bg_fill,
                    outline=gold_border,
                    width=border_width,
                )
                # 写入左边文字（使用高精度数学垂直居中对齐）
                text_y_l = rect_l_y1 + \
                    (rect_l_y2 - rect_l_y1 - th) // 2 - top_b
                label_draw.text(
                    (rect_l_x1 + padding_x, text_y_l),
                    theme_text,
                    fill=text_color,
                    font=font_theme,
                )

            # ---------- 绘制右侧序列号 ----------
            if m_seq:
                left_b, top_b, right_b, bottom_b = label_draw.textbbox(
                    (0, 0), ep_text, font=font_ep)
                ew, eh = right_b - left_b, bottom_b - top_b

                rect_r_x2 = width - margin_x
                rect_r_x1 = rect_r_x2 - ew - padding_x * 2
                rect_r_y1 = margin_y
                rect_r_y2 = rect_r_y1 + eh + padding_y * 2

                # 智能计算完美半圆胶囊半径 (Pill Shape)
                radius_r = (rect_r_y2 - rect_r_y1) // 2

                # 绘制右边圆角矩形框 on label_draw
                label_draw.rounded_rectangle(
                    [rect_r_x1, rect_r_y1, rect_r_x2, rect_r_y2],
                    radius=radius_r,
                    fill=bg_fill,
                    outline=gold_border,
                    width=border_width,
                )
                # 写入右边文字（使用高精度数学垂直居中对齐）
                text_y_r = rect_r_y1 + \
                    (rect_r_y2 - rect_r_y1 - eh) // 2 - top_b
                label_draw.text(
                    (rect_r_x1 + padding_x, text_y_r),
                    ep_text,
                    fill=text_color,
                    font=font_ep,
                )

            # 🔮 将透明标签图层与主图进行高阶 Alpha 混合，实现真正的毛玻璃半透明效果！
            img = Image.alpha_composite(img, label_overlay)

    except Exception as label_err:
        print(f"⚠️ 品牌系列标签渲染异常，已优雅降级跳过以保证核心封面完好。原因: {label_err}")

    final_img = img.convert("RGB")
    final_img.save(output_path)
    print(f"✅ 最终封面积极完成精品包装升级：{output_path}")


def main():
    import argparse
    parser = argparse.ArgumentParser(description="爆款封面生成器")
    parser.add_argument("--force", "-f", action="store_true", help="强制覆盖已有封面")
    parser.add_argument("--yes", "-y", action="store_true", help="自动确认所有覆盖操作")
    parser.add_argument("--dir", "-d", type=str, help="指定 clips 目录路径")
    parser.add_argument("--ai-bg", action="store_true",
                        help="是否使用 AI (DALL-E 3) 绘图代替视频截图作为封面底图")
    parser.add_argument("--cover-qa", action="store_true",
                        help="是否启用 GPT-4o 封面视觉质检自愈机制")
    args = parser.parse_args()

    clips_dir = Path(args.dir).resolve() if args.dir else CLIPS_DIR_DEFAULT

    if not clips_dir.exists():
        print(f"❌ 未找到 clips 目录: {clips_dir}")
        return

    # 动态解析 A/B 测试中 AI 绘图底图的触发概率比率 (读取自 config.json 或环境变量)
    ai_bg_ratio = 0.0
    config_path = Path(__file__).resolve().parent / "config.json"
    if config_path.exists():
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                cfg = json.load(f)
                from llm.llm_processor import apply_tier_preset
                apply_tier_preset(cfg)
                val = cfg.get("ai_bg_cover", False)
                if isinstance(val, bool):
                    ai_bg_ratio = 1.0 if val else 0.0
                elif isinstance(val, (int, float)):
                    ai_bg_ratio = float(val)
        except Exception:
            pass

    # 环境/命令行覆盖校验 (支持 ENV 或命令行 `--ai-bg` 强制覆盖)
    env_ai_bg = os.getenv("AI_BG_COVER", "")
    if env_ai_bg.lower() in ("false", "0", "no"):
        ai_bg_ratio = 0.0
    elif env_ai_bg.lower() in ("true", "1", "yes"):
        if ai_bg_ratio <= 0.0:
            ai_bg_ratio = 1.0
    elif env_ai_bg:
        try:
            ai_bg_ratio = float(env_ai_bg)
        except ValueError:
            pass

    if ai_bg_ratio > 0.0 and ai_bg_ratio < 1.0:
        print(
            f"📊 [A/B 测试开启] 自适应封面底图生图概率设置为: {ai_bg_ratio * 100:.1f}% (AI组 vs 对照截图组)")

    for titles_file in clips_dir.rglob("titles.txt"):
        print(f"\n📂 正在处理目录: {titles_file.parent.name}")
        content = titles_file.read_text(encoding="utf-8")

        # 完美解耦分块：以每集开头 "数字. 【标题】" 进行物理切割，防止多余空行撕裂元数据
        content_clean = content.replace("\r\n", "\n")
        blocks = re.split(r'\n(?=\d+\.\s*[【\[])', content_clean)

        updated_blocks = [blocks[0]]  # header

        for block in blocks[1:]:
            block_content = block.strip()
            if not block_content:
                continue
            title_match = re.search(
                r"(\d+)\.\s*[【\[](.*?)[】\]]", block_content)
            if not title_match:
                updated_blocks.append(block)
                continue

            seq_num = title_match.group(1).strip()
            title = title_match.group(2).strip()

            # 兼容中英文冒号
            slogan_match = re.search(r"封面标语[：:]\s*(.*)", block_content)
            cover_text = slogan_match.group(
                1).strip() if slogan_match else title

            # 兼容中英文冒号，提取摘要描述作为 AI 绘图灵感来源
            summary_match = re.search(r"摘要[：:]\s*(.*)", block_content)
            summary = summary_match.group(1).strip() if summary_match else ""

            # 提取上游标签作为视觉锤锚点评分的 top_keywords（+50 最高权重）
            tags_match = re.search(r"标签[：:]\s*(.*)", block_content)
            tags = [t.strip() for t in tags_match.group(1).split(',') if t.strip()] if tags_match else []

            # 安全文件名生成
            safe_cover_text = sanitize_filename(cover_text)

            mp4_files = list(titles_file.parent.glob(f"{seq_num}_*.mp4"))
            if not mp4_files:
                updated_blocks.append(block)
                continue

            video_file = next(
                (f for f in mp4_files if "_加片头" in f.name), mp4_files[0])

            # 获取视频时长用于封面长宽比选择（抖音 3:4/4:3 自适应）
            video_dur = None
            try:
                from core.media_processor import video_duration
                video_dur = video_duration(str(video_file))
            except Exception:
                pass

            bg_path = titles_file.parent / f"封面截图_{seq_num}.jpg"
            final_path = titles_file.parent / \
                f"{seq_num}_{safe_cover_text}.jpg"

            if final_path.exists():
                if not args.force and not args.yes:
                    print(f"  ⚠️  封面已存在: {final_path.name}")
                    try:
                        ans = input(f"  覆盖它吗？[y/N]: ").strip().lower()
                        if ans != "y":
                            print(f"  ↳ 跳过。")
                            updated_blocks.append(block)
                            continue
                    except EOFError:
                        print(f"  ↳ 非交互环境，默认跳过已存在封面。")
                        updated_blocks.append(block)
                        continue

            is_temp_bg_created = False
            generated_prompt = ""
            use_ai_bg = False  # 显式初始化重置，彻底消灭循环变量污染漏洞
            try:
                if not bg_path.exists():
                    success = False
                    # 结合 A/B 测试概率与强制命令行选项动态判定是否生成 AI 底图背景
                    use_ai_bg = args.ai_bg or (random.random() < ai_bg_ratio)
                    if use_ai_bg:
                        is_horizontal = "douyin" not in str(
                            titles_file).lower()
                        success, generated_prompt = generate_ai_cover_background(
                            summary, cover_text, str(bg_path), is_horizontal=is_horizontal)

                    # 优雅退避自愈：AI 绘图未启用、无 Token 或连接失败时，自动回退到经典视频高潮帧提取
                    if not success:
                        success = extract_frame(
                            str(video_file), str(bg_path), time_sec=2.0)
                        if args.ai_bg or (ai_bg_ratio > 0.0 and use_ai_bg):
                            generated_prompt = "无（AI 绘图失败，降级采用视频原画面截图底图）"
                        elif ai_bg_ratio > 0.0:
                            generated_prompt = "无（A/B 测试划分：对照组-原视频截图封面）"
                        else:
                            generated_prompt = "无（未启用 AI 绘图，采用视频原画面截图底图）"

                    if not success:
                        updated_blocks.append(block)
                        continue
                    is_temp_bg_created = True
                else:
                    generated_prompt = "（封面底图已存在，跳过底图生成）"
                    # 从 SQLite 数据库中尝试读取本切片已绑定的 cover_type
                    try:
                        db_file = Path(__file__).resolve(
                        ).parent / "data" / "analytics.db"
                        if db_file.exists():
                            from ab_test_optimizer import get_db_connection
                            with get_db_connection() as conn:
                                cursor = conn.cursor()
                                # 兼容提取 clean video name 来对齐 segment_id
                                from ab_test_optimizer import extract_core_video_name
                                core_name = extract_core_video_name(
                                    titles_file.parent.name)
                                seg_id = f"{titles_file.parent.name}_{seq_num}"
                                cursor.execute(
                                    "SELECT cover_type FROM segments WHERE segment_id = ?", (seg_id,))
                                row = cursor.fetchone()
                                if not row:
                                    # 模糊指纹匹配模糊查询
                                    cursor.execute("""
                                        SELECT cover_type FROM segments 
                                        WHERE (segment_id LIKE '%' || ? || '%' AND segment_id LIKE '%' || ?)
                                    """, (core_name, f"_{int(seq_num)}"))
                                    row = cursor.fetchone()
                                if row and row[0]:
                                    use_ai_bg = (row[0] == "ai")
                                    print(
                                        f"🔮 [A/B 测试对齐] 从数据库读取到本集已固定的封面类型: {row[0].upper()}")
                    except Exception as db_err:
                        pass

                # 🔮 触发截图封面多变量 A/B 测试 (MVT) 正交组合决策器
                mvt_font, color_strategy, mvt_layout = None, None, None
                assigned_genre = "academic"
                analysis_file = titles_file.parent / "analysis.json"
                if analysis_file.exists():
                    try:
                        with open(analysis_file, "r", encoding="utf-8") as af:
                            analysis_data = json.load(af)
                            assigned_genre = analysis_data.get(
                                "genre", "academic")
                    except Exception:
                        pass

                emotion_text = f"{title} {summary}".strip()
                emotion_color, emotion_type = match_emotional_color(
                    emotion_text, summary)
                # 推断平台与横竖屏
                platform_name = "bilibili" if "bilibili" in str(titles_file).lower() else "douyin" if "douyin" in str(titles_file).lower() else None
                is_horizontal = platform_name != "douyin"
                try:
                    from ab_test_optimizer import select_screenshot_mvt_combination
                    mvt_combo = select_screenshot_mvt_combination(
                        assigned_genre, emotion_type=emotion_type, platform_name=platform_name,
                        is_ai_bg=use_ai_bg, is_horizontal=is_horizontal)
                    mvt_font = mvt_combo.get("font_type")
                    color_strategy = mvt_combo.get("color_strategy")
                    mvt_layout = mvt_combo.get("layout_style")
                    print(
                        f"🎨 [MVT 正交指派] 话题流派: {assigned_genre.upper()} | 情绪: {emotion_type} | 实配: 字体={mvt_font}, 配色策略={color_strategy}, 版式={mvt_layout} | 封面类型: {'AI' if use_ai_bg else 'Screenshot'} | 平台: {platform_name}")
                except Exception as mvt_err:
                    print(f"  ⚠️ MVT 正交排版决策失败: {mvt_err}")

                # 1. 首次渲染合成大字报封面 (传递 summary 以便自适应情感配色识别，传参 is_ai_bg 与 MVT 特征实现高度定制路由)
                add_cover_effects(str(bg_path), cover_text, str(final_path), clip_title=title, force_high_contrast=False,
                                  summary=summary, is_ai_bg=use_ai_bg, mvt_font=mvt_font, color_strategy=color_strategy, mvt_layout=mvt_layout, emotion_type=emotion_type, emotional_color=emotion_color, clip_duration=video_dur, top_keywords=tags)

                # 2. 挂载插件化热插拔视觉质检自愈中间件 (Pluggable Middleware)
                if args.cover_qa:
                    print(f"👁️ [GPT-4o 视觉质检] 启动封面多模态美学评估: {final_path.name}")
                    from llm.llm_processor import audit_visual_quality
                    qa_res = audit_visual_quality(
                        str(final_path), audit_type="cover")

                    if not qa_res.get("pass", True):
                        print(
                            f"  ❌ [GPT-4o 质检打回 - 得分: {qa_res.get('score', 0)}]: {qa_res.get('reason')}")
                        print(f"  👉 正在基于 GPT-4o 审计建议执行【高对比度色彩与文字自适应缩容重绘】...")
                        # 开启高对比度换色与文字 8 折等比防撞缩容 (传递 summary 以便自适应情感配色识别，传参 is_ai_bg 与 MVT 特征实现高度定制路由)
                        add_cover_effects(str(bg_path), cover_text, str(final_path), clip_title=title, force_high_contrast=True,
                                          summary=summary, is_ai_bg=use_ai_bg, mvt_font=mvt_font, color_strategy=color_strategy, mvt_layout=mvt_layout, clip_duration=video_dur, top_keywords=tags)
                        print("  ✅ [自愈完成] 封面高对比度重绘成功！")
                    else:
                        print(
                            f"  ✓ [GPT-4o 质检通过 - 得分: {qa_res.get('score', 100)}]")

            except Exception as e:
                print(f"❌ 渲染失败 (序号 {seq_num}): {e}")
            finally:
                # 严格 the 中间态资源清理生命周期控制
                if is_temp_bg_created and bg_path.exists():
                    try:
                        os.remove(bg_path)
                        print(f"  🗑️ 已清理临时截图: {bg_path.name}")
                    except Exception as e:
                        print(f"  ⚠️ 临时截图清理失败: {e}")

            # 同步 A/B 测试状态与生图决策至 SQLite 数据库中
            try:
                from ab_test_optimizer import update_segment_cover_status
                video_name = titles_file.parent.parent.name
                segment_id = f"{video_name}_{seq_num}"

                sync_prompt = ""
                if "无（" in generated_prompt or "未启用" in generated_prompt:
                    sync_type = "Screenshot"
                elif "（封面已存在" in generated_prompt:
                    sync_type = None  # 封面已存在，不覆盖原有更新
                else:
                    sync_type = "AI"
                    sync_prompt = generated_prompt

                if sync_type is not None:
                    update_segment_cover_status(
                        segment_id, sync_type, sync_prompt, title=title)

                # 同步本次封面实际的 MVT 决策参数至 SQLite 中（AI 和 Screenshot 统一落盘）
                if mvt_font is not None:
                    try:
                        from ab_test_optimizer import update_segment_mvt_status, classify_title_style, classify_cover_slogan_style
                        title_style = classify_title_style(title, summary)
                        cover_slogan_style = classify_cover_slogan_style(
                            cover_text)
                        update_segment_mvt_status(
                            segment_id,
                            mvt_font,
                            mvt_layout,
                            color_strategy=color_strategy,
                            title=title,
                            emotion_type=emotion_type,
                            title_style=title_style,
                            cover_slogan_style=cover_slogan_style)
                    except Exception as mvt_sync_err:
                        print(f"  ⚠️ MVT 排版特征同步数据库失败: {mvt_sync_err}")
            except Exception as sync_err:
                print(f"  ⚠️ A/B 测试状态同步数据库失败: {sync_err}")

            # 将生成的 AI 封面 Prompt 写入/更新至当前 clip 的 block 描述中
            if "AI封面Prompt" not in block:
                block = block.rstrip() + f"\n    AI封面Prompt：{generated_prompt}"
            else:
                block = re.sub(
                    r"AI封面Prompt[：:].*", f"AI封面Prompt：{generated_prompt}", block)

            updated_blocks.append(block)

        # 在处理完当前 titles.txt 文件的所有切片块之后，将更新后的内容回写
        titles_file.write_text("\n\n".join(updated_blocks), encoding="utf-8")


if __name__ == "__main__":
    main()
