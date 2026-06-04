import os
import re
import json
import datetime
from pathlib import Path

PROMPT_DIR = Path(__file__).resolve().parent.parent / "prompts"

# prompt_type → 文件名 stem 映射（兼容旧调用方继续传 "system_prompt" / "user_prompt"）
_TYPE_STEM = {
    "system_prompt": "system",
    "user_prompt":   "user",
}


def _platform_dir(platform_name: str) -> Path:
    return PROMPT_DIR / platform_name


def resolve_genre_rules(platform_name: str, genre: str) -> str:
    """解析品类规则文本，用于替换 system_stage1.txt 等原始文件中的 {genre_rules} 占位符。"""
    if not genre:
        return "按照通用切片故事完整性切割。"
    pdir = _platform_dir(platform_name)

    # 1. 品类专属文件: user_{genre}.txt
    genre_file = pdir / f"user_{genre}.txt"
    if genre_file.exists():
        try:
            return genre_file.read_text(encoding="utf-8").strip()
        except Exception:
            pass

    # 2. user_main.txt
    main_file = pdir / "user_main.txt"
    if main_file.exists():
        try:
            return main_file.read_text(encoding="utf-8").strip()
        except Exception:
            pass

    # 3. user_generic.json → shared 部分
    generic_json = pdir / "user_generic.json"
    if not generic_json.exists():
        generic_json = pdir / "user_generic.txt"
    if generic_json.exists():
        try:
            gdata = _load_generic_json(generic_json)
            return gdata.get("shared", "按照通用切片故事完整性切割。")
        except Exception:
            pass

    return "按照通用切片故事完整性切割。"


def load_prompt_config(platform_name: str, prompt_type: str, genre: str = None, log_callback=None) -> str:
    """
    从 prompts/{platform}/ 目录加载外部 Prompt 文本。
    平台相关文件按 {platform}/ 子目录管理，共享文件留在 prompts/ 根目录。
    """
    pdir = _platform_dir(platform_name)
    stem = _TYPE_STEM.get(prompt_type, prompt_type)
    base_file = pdir / f"{stem}.txt"

    if not pdir.is_dir():
        raise FileNotFoundError(
            f"🚨 平台 prompt 目录缺失: prompts/{platform_name}/，请先创建此目录并放入配置文件！")

    if not base_file.exists():
        raise FileNotFoundError(
            f"🚨 核心提示词配置文件缺失: prompts/{platform_name}/{base_file.name}，请先创建此文件以控制大模型输出！")

    try:
        base_prompt = base_file.read_text(encoding="utf-8").strip()
    except Exception as e:
        raise IOError(f"🚨 读取提示词文件 prompts/{platform_name}/{base_file.name} 失败: {e}")

    # 如果提供了特定的风格类型且加载的是用户 prompt 模版
    if genre and prompt_type == "user_prompt":
        # 1. 优先查品类专属文件: user_{genre}.txt
        genre_file = pdir / f"user_{genre}.txt"
        if not genre_file.exists():
            # 2. 无专文件 → 用焦点品类主文件 user_main.txt
            main_file = pdir / "user_main.txt"
            if main_file.exists():
                try:
                    genre_rules = main_file.read_text(encoding="utf-8").strip()
                    if "{genre_rules}" in base_prompt:
                        base_prompt = base_prompt.replace("{genre_rules}", genre_rules)
                    else:
                        base_prompt = base_prompt + f"\n\n--- 动态风格附加规则 ---\n{genre_rules}"
                    if log_callback:
                        log_callback(
                            f"📌 使用主 Prompt 文件: {platform_name}/user_main.txt（品类 [{genre}] 无专文件）", "info")
                    return base_prompt
                except Exception as e:
                    if log_callback:
                        log_callback(f"⚠️ 读取主文件 user_main.txt 失败: {e}，继续降级", "warn")

            # 2.5 冷启动：_main.txt 不存在时自动从 generic 生成
            if not main_file.exists():
                sync_main_prompt(platform_name, genre, log_callback=log_callback)

            # 3. 从 user_generic.json 提取品类规则
            generic_json = pdir / "user_generic.json"
            # 兼容旧 .txt 文件
            if not generic_json.exists():
                generic_json = pdir / "user_generic.txt"
            genre_rules = ""
            if generic_json.exists():
                try:
                    gdata = _load_generic_json(generic_json)
                    shared = gdata.get("shared", "")
                    section = gdata.get("genres", {}).get(genre, "")
                    if section:
                        genre_rules = f"{shared}\n\n### 品类专属规则\n{section}".strip()
                        genre_rules = _fill_placeholders(genre_rules, platform_name)
                    else:
                        genre_rules = shared
                except Exception:
                    genre_rules = ""

                if log_callback:
                    log_callback(
                        f"⚠️ 风格规则文件缺失: user_{genre}.txt，从 user_generic.json 提取 [{genre}] 规则", "warn")
            else:
                if log_callback:
                    log_callback(f"⚠️ 风格规则文件缺失: user_{genre}.txt，无通用降级文件", "warn")

            if "{genre_rules}" in base_prompt:
                base_prompt = base_prompt.replace("{genre_rules}", genre_rules)
            elif genre_rules:
                base_prompt = base_prompt + f"\n\n--- 动态风格附加规则 ---\n{genre_rules}"
            return base_prompt

        # 品类专文件存在，直接加载
        try:
            genre_rules = genre_file.read_text(encoding="utf-8").strip()
        except Exception as e:
            raise IOError(f"🚨 读取风格附加配置文件 prompts/{platform_name}/{genre_file.name} 失败: {e}")

        if "{genre_rules}" in base_prompt:
            base_prompt = base_prompt.replace("{genre_rules}", genre_rules)
        else:
            base_prompt = base_prompt + f"\n\n--- 动态风格附加规则 ---\n{genre_rules}"
    else:
        # 没有 genre 但有 {genre_rules} 占位符 → 用 generic 的 shared 部分填充
        if "{genre_rules}" in base_prompt:
            generic_json = pdir / "user_generic.json"
            if not generic_json.exists():
                generic_json = pdir / "user_generic.txt"
            if generic_json.exists():
                try:
                    gdata = _load_generic_json(generic_json)
                    base_prompt = base_prompt.replace("{genre_rules}", gdata.get("shared", ""))
                except Exception:
                    base_prompt = base_prompt.replace("{genre_rules}", "按照通用切片故事完整性切割。")
            else:
                base_prompt = base_prompt.replace("{genre_rules}", "按照通用切片故事完整性切割。")

    return base_prompt


def load_branding_candidates(log_callback=None) -> list[str]:
    """从 prompts/branding_candidates.txt 加载系列候选词库（跨平台共享）"""
    c_file = PROMPT_DIR / "branding_candidates.txt"
    if not c_file.exists():
        raise FileNotFoundError(f"🚨 候选品牌词库文件缺失: prompts/{c_file.name}，请先创建此文件！")
    try:
        content = c_file.read_text(encoding="utf-8").strip()
        return [item.strip() for item in content.split(",") if item.strip()]
    except Exception as e:
        raise IOError(f"🚨 读取品牌词库 prompts/{c_file.name} 失败: {e}")


def load_branding_guidelines(platform_name: str, log_callback=None) -> str:
    """从 prompts/{platform}/branding_guidelines.txt 加载平台系列主题设计调性"""
    g_file = _platform_dir(platform_name) / "branding_guidelines.txt"
    if not g_file.exists():
        raise FileNotFoundError(
            f"🚨 品牌调性文件缺失: prompts/{platform_name}/{g_file.name}，请先创建此文件！")
    try:
        return g_file.read_text(encoding="utf-8").strip()
    except Exception as e:
        raise IOError(f"🚨 读取品牌调性 prompts/{platform_name}/{g_file.name} 失败: {e}")


def load_asr_corrections(log_callback=None) -> str:
    """从 prompts/asr_corrections.txt 加载 ASR 同音纠错与黑话豁免规则（跨平台共享）"""
    c_file = PROMPT_DIR / "asr_corrections.txt"
    if not c_file.exists():
        try:
            default_content = (
                "【ASR 语音识别智能自愈与黑话豁免规范】\n"
                "1. ⚡【ASR 同音纠错与字词自愈】：由于口误或识别口音，转录中存在大量同音错字，需结合语境还原为正确简体字！\n"
                "2. 🚫【禁止和谐野生表达】：严禁和谐原本极具张力的野生词汇！"
            )
            c_file.write_text(default_content, encoding="utf-8")
            return default_content
        except Exception:
            return "【ASR 语音识别智能自愈与黑话豁免规范】"
    try:
        return c_file.read_text(encoding="utf-8").strip()
    except Exception as e:
        if log_callback:
            log_callback(f"⚠️ 读取 ASR 纠偏库失败: {e}，使用内存精简本。", "warn")
        return "【ASR 语音识别智能自愈与黑话豁免规范】"


def load_genres() -> list[dict]:
    """从 prompts/genres.json 加载品类定义，兼容旧 genres.txt"""
    j_file = PROMPT_DIR / "genres.json"
    if j_file.exists():
        try:
            return json.loads(j_file.read_text(encoding="utf-8"))
        except Exception:
            pass
    # 回退旧 genres.txt
    t_file = PROMPT_DIR / "genres.txt"
    if t_file.exists():
        return _parse_genres_txt(t_file)
    return [
        {"id": "academic", "label": "学术/商业讲座", "keywords": ["综上所述", "论证", "逻辑", "因此", "首先"]},
        {"id": "talkshow", "label": "脱口秀/情感吐槽", "keywords": ["卧槽", "哈哈哈", "说白了", "讲真", "心态"]},
        {"id": "interview", "label": "深度访谈/播客", "keywords": ["请问", "你怎么看", "我觉得", "你说得对"]},
    ]


def _parse_genres_txt(filepath: Path) -> list[dict]:
    """解析旧格式 genres.txt（兼容过渡期）"""
    genres = []
    try:
        for line in filepath.read_text(encoding="utf-8").strip().split("\n"):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = [p.strip() for p in line.split("|")]
            if len(parts) >= 3:
                genres.append({
                    "id": parts[0],
                    "label": parts[1],
                    "keywords": [kw.strip() for kw in parts[2].split(",") if kw.strip()]
                })
    except Exception:
        pass
    return genres


DEFAULT_PARAMS = {
    "bilibili": {"buffer_min": 5, "buffer_max": 10},
    "douyin":   {"buffer_min": 3, "buffer_max": 5},
    "sph":      {"buffer_min": 3, "buffer_max": 8},
}


def _fill_placeholders(text: str, platform_name: str, params: dict = None) -> str:
    """填充 {buffer_min} {buffer_max} 等占位符"""
    resolved = DEFAULT_PARAMS.get(platform_name, {}).copy()
    if params:
        resolved.update(params)
    for key, val in resolved.items():
        text = text.replace(f"{{{key}}}", str(val))
    return text


def _load_generic_json(filepath: Path) -> dict:
    """加载 user_generic.json 或兼容旧 .txt 格式"""
    if filepath.suffix == ".json":
        return json.loads(filepath.read_text(encoding="utf-8"))
    # 旧 .txt 回退解析
    full_text = filepath.read_text(encoding="utf-8").strip()
    shared = ""
    if "### 二、" in full_text:
        shared = full_text.split("### 二、")[0].strip()
    genres = {}
    for m in re.finditer(r'<!-- genre:(\w+) -->\s*####[^\n]*\n(.*?)(?=<!-- genre:|\Z)', full_text, re.DOTALL):
        gid = m.group(1)
        section = m.group(2).strip()
        section = "\n".join(line for line in section.split("\n") if not line.strip().startswith("####"))
        genres[gid] = section
    return {"shared": shared, "genres": genres}


def extract_genre_rules_from_generic(platform_name: str, genre: str, params: dict = None):
    """从 prompts/{platform}/user_generic.json 提取指定品类规则，兼容旧 .txt"""
    generic_json = _platform_dir(platform_name) / "user_generic.json"
    if not generic_json.exists():
        generic_json = _platform_dir(platform_name) / "user_generic.txt"
    if not generic_json.exists():
        return None
    try:
        gdata = _load_generic_json(generic_json)
    except Exception:
        return None

    shared = gdata.get("shared", "")
    section = gdata.get("genres", {}).get(genre, "")
    if not section:
        return None

    result = f"{shared}\n\n### 品类专属规则\n{section}".strip()
    result = _fill_placeholders(result, platform_name, params)
    return result


def sync_main_prompt(platform_name: str, genre: str, params: dict = None, log_callback=None) -> bool:
    """从 user_generic.txt 提取品类规则 → 原子写入 prompts/{platform}/user_main.txt"""
    main_file = _platform_dir(platform_name) / "user_main.txt"
    genre_rules = extract_genre_rules_from_generic(platform_name, genre, params)
    if not genre_rules:
        if log_callback:
            log_callback(f"⚠️ 无法从 generic 提取 [{genre}] 规则，user_main.txt 未更新", "warn")
        return False

    try:
        # 注入粉丝画像动态文案指令（品类感知：ecommerce 等品类会消解语调冲突）
        try:
            from analytics.persona_engine import translate_persona_to_prompt
            persona_hints = translate_persona_to_prompt(platform_name, genre=genre)
            if persona_hints:
                genre_rules += "\n" + persona_hints
        except Exception:
            pass

        header = f"# ⚡ 焦点品类: {genre} | 自动同步于 {datetime.datetime.now().strftime('%Y-%m-%d %H:%M')}\n\n"
        tmp_file = main_file.with_suffix(".tmp")
        tmp_file.write_text(header + genre_rules, encoding="utf-8")
        tmp_file.rename(main_file)
        if log_callback:
            param_info = f" | buffer={params.get('buffer_min','?')}-{params.get('buffer_max','?')}s" if params else ""
            log_callback(f"📌 已同步 user_main.txt → 焦点品类 [{genre}]{param_info}", "info")
        return True
    except Exception as e:
        if log_callback:
            log_callback(f"⚠️ 写入 user_main.txt 失败: {e}", "warn")
        return False


def sync_mixed_prompt(platform_name: str, genre_ratios: list[tuple], params: dict = None, log_callback=None) -> bool:
    """多品类混合模式：按 final_score 比值提取多套品类规则 → 写入 user_main.txt

    genre_ratios: [(genre, ratio), ...]  例: [("academic", 0.58), ("talkshow", 0.42)]
    ratio 之和始终为 1.0
    """
    pdir = _platform_dir(platform_name)
    main_file = pdir / "user_main.txt"
    mixed_template_file = pdir / "user_mixed.txt"

    # 加载混合模板（从 txt 文件）
    if not mixed_template_file.exists():
        if log_callback:
            log_callback(f"⚠️ 混合模板文件不存在: {mixed_template_file}，回退单品类模式", "warn")
        return False

    generic_json = pdir / "user_generic.json"
    if not generic_json.exists():
        generic_json = pdir / "user_generic.txt"
    if not generic_json.exists():
        return False

    try:
        gdata = _load_generic_json(generic_json)
    except Exception:
        return False

    shared = gdata.get("shared", "")
    genres_data = gdata.get("genres", {})

    # 构建各品类专属规则块（per_genre 模式：画像指令按品类注入，杜绝跨品类语调污染）
    genre_blocks = []
    for genre, ratio in genre_ratios:
        section = genres_data.get(genre, "")
        if not section:
            continue
        pct = int(ratio * 100)
        genre_rules = f"### 【{genre}】— 目标占比: {pct}%（权重 {ratio:.2f}）\n{section}"
        genre_rules = _fill_placeholders(genre_rules, platform_name, params)
        genre_blocks.append((genre, genre_rules))

    if not genre_blocks:
        if log_callback:
            log_callback("⚠️ 未能提取任何品类规则，user_main.txt 未更新", "warn")
        return False

    # 注入粉丝画像动态文案（per_genre 模式：品类隔离，shared 指令放模板顶部）
    try:
        from analytics.persona_engine import translate_persona_to_prompt
        active_genre_list = [g for g, _ in genre_ratios]
        persona = translate_persona_to_prompt(platform_name, genres=active_genre_list, per_genre=True)
        if isinstance(persona, dict):
            persona_shared = persona.get("shared", "")
            persona_hints = persona.get("hints", {})
            # 将各品类专属指令注入对应 block
            final_blocks = []
            for genre, block in genre_blocks:
                g_hint = persona_hints.get(genre, "")
                if g_hint:
                    block += "\n" + g_hint
                final_blocks.append(block)
            genre_blocks = final_blocks
        else:
            # 旧式字符串兼容
            persona_shared = persona if persona else ""
    except Exception:
        persona_shared = ""

    genre_sections = "\n\n".join(genre_blocks)

    # 从 txt 模板文件加载
    template = mixed_template_file.read_text(encoding="utf-8").strip()
    result = template.replace("{shared}", shared)
    result = result.replace("{genre_sections}", genre_sections)

    # shared 画像指令追加在分配指令之后（品类专属指令已在各 block 内部）
    if persona_shared:
        result += "\n" + persona_shared

    try:
        genre_names = ", ".join(f"{g}({int(r*100)}%)" for g, r in genre_ratios)
        header = f"# ⚡ 混合品类策略: {genre_names} | 自动同步于 {datetime.datetime.now().strftime('%Y-%m-%d %H:%M')}\n\n"
        tmp_file = main_file.with_suffix(".tmp")
        tmp_file.write_text(header + result, encoding="utf-8")
        tmp_file.rename(main_file)
        if log_callback:
            log_callback(f"📌 已同步 user_main.txt → 混合品类 [{genre_names}]", "info")
        return True
    except Exception as e:
        if log_callback:
            log_callback(f"⚠️ 写入混合 user_main.txt 失败: {e}", "warn")
        return False
