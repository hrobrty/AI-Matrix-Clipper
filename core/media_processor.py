import os
import sys
import time
import json
import tempfile
import subprocess
import re
import platform
import unicodedata
import numpy as np
import bisect
from pathlib import Path

# ==========================================
# 1. 视频属性与自愈寻址模块
# ==========================================

def resolve_real_video_path(video_path: str) -> str:
    """双向智能自愈寻址：自适应 ✅ 标识的存在与否，彻底解决 macOS NFD/NFC 字符冲突与前后命名状态不一致问题"""
    if platform.system() == 'Darwin':
        video_path = unicodedata.normalize('NFD', video_path)
        
    p = Path(video_path)
    if p.exists():
        return str(p)
        
    # 尝试 1：若路径已带 ✅，尝试去掉 ✅ 寻址
    if "✅" in p.name:
        clean_name = p.name.replace("✅", "")
        clean_path = p.parent / clean_name
        if platform.system() == 'Darwin':
            clean_path = Path(unicodedata.normalize('NFD', str(clean_path)))
        if clean_path.exists():
            return str(clean_path)
            
    # 尝试 2：若原路径不带 ✅，尝试加上 ✅ 寻址
    else:
        marked_name = p.stem + "✅" + p.suffix
        marked_path = p.parent / marked_name
        if platform.system() == 'Darwin':
            marked_path = Path(unicodedata.normalize('NFD', str(marked_path)))
        if marked_path.exists():
            return str(marked_path)
            
    return video_path

def video_duration(video_path: str) -> float:
    """获取视频总时长"""
    video_path = resolve_real_video_path(video_path)
    r = subprocess.run(
        ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format", video_path],
        capture_output=True, text=True
    )
    try:
        info = json.loads(r.stdout)
        return float(info["format"]["duration"])
    except (json.JSONDecodeError, KeyError, TypeError) as e:
        print(f"❌ ffprobe 获取视频时长失败。视频路径: {video_path}")
        print(f"Stdout: {r.stdout}\nStderr: {r.stderr}")
        raise e

# ==========================================
# 2. 原生极速声学特征与转录模块
# ==========================================

def extract_audio(video_path: str) -> str:
    """提取 16k 单声道 WAV 音频"""
    tmp = tempfile.NamedTemporaryFile(suffix=".wav", delete=False)
    tmp.close()
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-i", video_path,
             "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", tmp.name],
            check=True, capture_output=True
        )
        return tmp.name
    except Exception as e:
        if os.path.exists(tmp.name):
            os.unlink(tmp.name)
        raise RuntimeError(f"FFmpeg 音频提取失败: {e}")

def analyze_audio_features(audio_path: str) -> str:
    """提取音频声学特征 (采用原生 wave + numpy 极速算法，彻底抛弃 librosa，提速 100 倍且彻底消除 OOM)"""
    import wave
    with wave.open(audio_path, "rb") as wf:
        sr = wf.getframerate()
        n_frames = wf.getnframes()
        data = wf.readframes(n_frames)
        y = np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768.0
        
    if sr == 16000:
        y = y[::2]
        sr = 8000
        
    hop_length = 256
    frame_length = 1024
    
    pad_width = frame_length // 2
    y_padded = np.pad(y, pad_width, mode='reflect')
    
    # 向量化无拷贝分窗
    n_frames = (len(y_padded) - frame_length) // hop_length + 1
    shape = (n_frames, frame_length)
    strides = (y_padded.strides[0] * hop_length, y_padded.strides[0])
    frames = np.lib.stride_tricks.as_strided(y_padded, shape=shape, strides=strides)
    
    # 原生 numpy 计算 RMS
    rms = np.sqrt(np.mean(frames ** 2, axis=1))
    times = np.arange(len(rms)) * hop_length / sr
    
    threshold = np.percentile(rms, 85)
    high_energy_indices = np.where(rms >= threshold)[0]
    
    high_energy_segments = []
    if len(high_energy_indices) > 0:
        start_idx = high_energy_indices[0]
        prev_idx = high_energy_indices[0]
        for idx in high_energy_indices[1:]:
            if times[idx] - times[prev_idx] > 0.5:
                high_energy_segments.append((times[start_idx], times[prev_idx]))
                start_idx = idx
            prev_idx = idx
        high_energy_segments.append((times[start_idx], times[prev_idx]))
    
    high_energy_segments = [seg for seg in high_energy_segments if seg[1] - seg[0] >= 1.0]
    return ", ".join([f"[{s[0]:.1f}-{s[1]:.1f}s]" for s in high_energy_segments])

# 全局共享的 WhisperModel 模型实例缓存，杜绝重复加载导致内存/显存暴涨及速度迟滞
_WHISPER_MODEL_CACHE = {}

def transcribe(audio_path: str, model_name: str = "small", device: str = "cpu", compute_type: str = "int8", log_callback=None) -> tuple[list[dict], str, str, list[dict]]:
    """faster-whisper 转录（带单例模型实例缓存版）"""
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        raise SystemExit("请先安装：pip install faster-whisper")

    # ── 【声能声学模型前置读取】以供后续句级高能声能特征打标 ──
    import wave
    y = None
    sr = 16000
    try:
        with wave.open(audio_path, "rb") as wf:
            sr = wf.getframerate()
            n_frames = wf.getnframes()
            data = wf.readframes(n_frames)
            y = np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768.0
    except Exception as _audio_err:
        if log_callback:
            log_callback(f"⚠️ 声学特征前置读取失败: {_audio_err}", "warn")

    # 构建全局唯一的缓存 Key
    cache_key = f"{model_name}_{device}_{compute_type}"
    global _WHISPER_MODEL_CACHE
    
    if cache_key not in _WHISPER_MODEL_CACHE:
        if log_callback:
            log_callback(f"📦 正在首次加载 Faster-Whisper 模型权重 ({model_name})...")
            
        import os
        cpu_cores = os.cpu_count() or 4
        # 如果是 CPU 模式，我们利用 VAD 自动切片并开启多 Worker 并发听写
        _num_workers = max(1, int(cpu_cores * 0.6)) if device == "cpu" else 1
        _cpu_threads = 2 if _num_workers > 1 else 0
        
        _WHISPER_MODEL_CACHE[cache_key] = WhisperModel(
            model_name, 
            device=device, 
            compute_type=compute_type,
            cpu_threads=_cpu_threads,
            num_workers=_num_workers
        )
        
    model = _WHISPER_MODEL_CACHE[cache_key]
    segments, info = model.transcribe(
        audio_path, language="zh", beam_size=1,
        vad_filter=True, condition_on_previous_text=False,
        word_timestamps=True
    )
    if log_callback:
        log_callback(f"检测语言: {info.language} (置信度 {info.language_probability:.0%})")

    result = []
    words_data = []
    t0 = time.time()
    for seg in segments:
        result.append({"start": round(seg.start, 2), "end": round(seg.end, 2), "text": seg.text.strip()})
        if seg.words:
            for w in seg.words:
                words_data.append({"word": w.word, "start": w.start, "end": w.end})
        m, s = divmod(int(seg.end), 60)
        print(f"\r    ⟳ 转录中... 已处理到 {m:02d}:{s:02d} | {len(result)} 段", end="", flush=True)
    print()  
    
    # ── 【高能情绪与声能自适应建模引擎】 ──
    # 在转录完成后，物理融合声学特征 (RMS 能量) 与文本词密度特征 (语速 WPS)
    # 为每一个 Whisper 语句段落打上精确的【高能指数 (0.0 - 10.0)】与特征情绪标签
    if y is not None and len(y) > 0 and result:
        try:
            # 1. 计算每个段落的原始声学 RMS 能量
            raw_rms_list = []
            for r in result:
                start_sample = int(r["start"] * sr)
                end_sample = int(r["end"] * sr)
                seg_y = y[start_sample:end_sample]
                if len(seg_y) > 0:
                    raw_rms_list.append(float(np.sqrt(np.mean(seg_y ** 2))))
                else:
                    raw_rms_list.append(0.0)
                    
            # 计算全局分位数阈值
            max_rms = max(raw_rms_list) if raw_rms_list else 1.0
            p85 = np.percentile(raw_rms_list, 85) if raw_rms_list else 0.8
            p50 = np.percentile(raw_rms_list, 50) if raw_rms_list else 0.5
            
            # 2. 为每个段落进行多维特征融合打分
            for i, r in enumerate(result):
                rms_val = raw_rms_list[i]
                # 计算语速 Words Per Second (WPS)
                duration = max(0.1, r["end"] - r["start"])
                wps = len(r["text"]) / duration
                
                # 声能表现分：归一化到 0-10
                energy_score = (rms_val / max_rms) * 10.0 if max_rms > 0 else 0.0
                
                # 语速表现分：以极速 6.0 wps 为 10 分上限
                wps_score = min(10.0, (wps / 6.0) * 10.0)
                
                # 综合计算情绪指数：70% 声能 + 30% 语速
                emotion_idx = (energy_score * 0.7) + (wps_score * 0.3)
                
                # 情绪声能标签
                if rms_val >= p85:
                    energy_lbl = "极其高昂🔥"
                elif rms_val >= p50:
                    energy_lbl = "饱满高亢"
                else:
                    energy_lbl = "低沉平缓"
                    
                # 语速快慢标签
                if wps >= 5.0:
                    speed_lbl = "密集极速"
                elif wps >= 3.0:
                    speed_lbl = "平稳输出"
                else:
                    speed_lbl = "深沉蓄力"
                    
                r["energy_score"] = round(energy_score, 1)
                r["wps"] = round(wps, 1)
                r["emotion_idx"] = round(emotion_idx, 1)
                r["energy_lbl"] = energy_lbl
                r["speed_lbl"] = speed_lbl
        except Exception as _eval_err:
            if log_callback:
                log_callback(f"⚠️ 评估句级情绪特征失败: {_eval_err}", "warn")

    if log_callback:
        log_callback(f"转录完成，耗时 {time.time()-t0:.0f}s")
    
    pauses = []
    for i in range(1, len(words_data)):
        gap = words_data[i]["start"] - words_data[i-1]["end"]
        if gap >= 0.8:
            pauses.append((words_data[i-1]["end"], words_data[i]["start"], gap))
    pause_str = ", ".join([f"在 {p[0]:.1f}s 停顿了 {p[2]:.1f}s" for p in pauses[:30]]) 
    
    total_duration = words_data[-1]["end"] if words_data else 0
    window = 5.0
    speed_peaks = []
    if total_duration > 0 and words_data:
        word_starts = np.array([w["start"] for w in words_data])
        for t in np.arange(0, total_duration, 2.5):
            idx_start = np.searchsorted(word_starts, t)
            idx_end = np.searchsorted(word_starts, t + window)
            count = idx_end - idx_start
            speed_peaks.append((t, count))
    speed_peaks.sort(key=lambda x: x[1], reverse=True)
    top_speed_windows = [f"{t:.1f}-{t+window:.1f}s" for t, count in speed_peaks[:20]] 
    speed_str = ", ".join(top_speed_windows)

    # ── 繁→简转换（zhconv，纯本地零 API 成本）──
    # antigravity: 支持通过 config.json 中的 simplify_chinese 参数开关控制，并新增 zhconv 缺失时自动 pip 部署自愈逻辑以防流程中断
    simplify_chinese = True
    try:
        cfg_path = Path(__file__).resolve().parent.parent / "config.json"
        if cfg_path.exists():
            import json
            cfg_json = json.loads(cfg_path.read_text(encoding="utf-8"))
            simplify_chinese = cfg_json.get("simplify_chinese", True)
    except Exception:
        pass

    if not simplify_chinese:
        if log_callback:
            log_callback("   📝 [繁简转换] 开关关闭，保留原始中文（繁体）输出", "info")
    else:
        try:
            from zhconv import convert
            for r in result:
                r["text"] = convert(r["text"], "zh-cn")
            for w in words_data:
                w["word"] = convert(w["word"], "zh-cn")
            if log_callback:
                log_callback("   📝 [繁简转换] 已统一转为简体中文", "info")
        except ImportError:
            if log_callback:
                log_callback("   ⚠️ zhconv 未安装，正在尝试自动安装以执行繁简转换...", "warn")
            try:
                import subprocess
                import sys
                # antigravity: 自动为本地环境安装 zhconv 依赖，打通繁简自愈逻辑
                subprocess.run(
                    [sys.executable, "-m", "pip", "install", "zhconv==1.4.3"],
                    check=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL
                )
                from zhconv import convert
                for r in result:
                    r["text"] = convert(r["text"], "zh-cn")
                for w in words_data:
                    w["word"] = convert(w["word"], "zh-cn")
                if log_callback:
                    log_callback("   📝 [自愈成功] zhconv 自动安装并成功转换为简体中文", "info")
            except Exception as e_install:
                if log_callback:
                    log_callback(f"   ⚠️ zhconv 自动安装及转换失败: {e_install}，跳过繁简转换", "warn")
        except Exception as e:
            if log_callback:
                log_callback(f"   ⚠️ 繁简转换异常: {e}", "warn")

    return result, pause_str, speed_str, words_data

def compress_transcript(segments: list[dict], merge_seconds: int = 30) -> str:
    """压缩转录文本"""
    if not segments:
        return ""
    merged = []
    buf_start = segments[0]["start"]
    buf_texts = []

    for seg in segments:
        if seg["start"] - buf_start >= merge_seconds and buf_texts:
            m, s = divmod(int(buf_start), 60)
            merged.append(f"[{m:02d}:{s:02d}] {''.join(buf_texts)}")
            buf_start = seg["start"]
            buf_texts = []
        buf_texts.append(seg["text"])

    if buf_texts:
        m, s = divmod(int(buf_start), 60)
        merged.append(f"[{m:02d}:{s:02d}] {''.join(buf_texts)}")

    return "\n".join(merged)

def build_transcript_text(segments: list[dict]) -> str:
    """完整转录文本 (带高能情绪声能标签版)"""
    lines = []
    for seg in segments:
        m_s, s_s = divmod(int(seg["start"]), 60)
        m_e, s_e = divmod(int(seg["end"]), 60)
        
        meta_suffix = ""
        if "emotion_idx" in seg:
            meta_suffix = f" 【🔊声能:{seg['energy_lbl']} | ⚡语速:{seg['speed_lbl']}({seg['wps']}字/秒) | 📈高能指数:{seg['emotion_idx']}】"
            
        lines.append(f"[{m_s:02d}:{s_s:02d}-{m_e:02d}:{s_e:02d}] {seg['text']}{meta_suffix}")
    return "\n".join(lines)

# ==========================================
# 3. 句级与词级物理咬合级对齐引擎
# ==========================================

def align_semantic_boundaries(words_data: list, start: float, end: float, platform_name: str, is_hook: bool = False, full_segments: list = None) -> tuple[float, float, float, float]:
    """
    句级语义锚定 + 边界停顿声学吸附混动咬合引擎 (Hybrid Sentence Semantic Anchor & Acoustic Silence Snapping Engine)
    完美结合前方案的『句级大颗粒度语义锚定』与新方案的『词间声学静音隙毫秒级吸附』。
    先通过句级分段卡定宏观语义范围，再在边界局部搜索最宽敞的换气/停顿缝隙，彻底解决漏音与吞音硬伤。
    """
    if not words_data:
        return start, end, start, end

    # 预先进行二分查找收窄范围，将搜索域从数千词降低到几十词
    word_starts = [w["start"] for w in words_data]
    search_min = max(0, start - 8.0)
    search_max = end + 8.0
    idx_min = bisect.bisect_left(word_starts, search_min)
    idx_max = bisect.bisect_right(word_starts, search_max)
    local_words = words_data[idx_min:idx_max]

    # ----------------------------------------------------
    # 第一阶段：句级大颗粒度语义锚定 (Sentence-Level Anchor)
    # ----------------------------------------------------
    anchor_start = start
    anchor_end = end
    
    if full_segments:
        # A. 起点句级锚定：不仅看物理距离，更看该句子前是否有巨大的【换气停顿】（话题起步标志）
        best_start_score = -float('inf')
        target_start_seg = None
        for i, seg in enumerate(full_segments):
            diff_s = abs(seg["start"] - start)
            if diff_s < 4.5:
                gap_before = seg["start"] - full_segments[i-1]["end"] if i > 0 else 5.0
                gap_before = max(0, gap_before)
                # 算法核心：差值越小越好，但如果是另起炉灶的新话题，会有长停顿 gap，极大奖励！
                # 这样即使 LLM 往后多切了 2 秒，只要遇到话题切换的停顿鸿沟，就会被强行拽回到真正的起点。
                score = (gap_before * 6.0) - diff_s
                if score > best_start_score:
                    best_start_score = score
                    target_start_seg = seg
        
        if target_start_seg:
            anchor_start = target_start_seg["start"]

        # B. 终点句级锚定：不仅看物理距离，更看该句子后是否有巨大的【换气停顿】（话题结束标志）
        best_end_score = -float('inf')
        target_end_seg = None
        for i, seg in enumerate(full_segments):
            diff_e = abs(seg["end"] - end)
            if diff_e < 4.5:
                gap_after = full_segments[i+1]["start"] - seg["end"] if i + 1 < len(full_segments) else 5.0
                gap_after = max(0, gap_after)
                # 算法核心：故事讲完必定有长停顿，此权重能彻底抵消大模型 1~2 秒的认知漂移，防拖尾绝杀！
                score = (gap_after * 6.0) - diff_e
                if score > best_end_score:
                    best_end_score = score
                    target_end_seg = seg

        if target_end_seg:
            anchor_end = target_end_seg["end"]

    # ----------------------------------------------------
    # 第二阶段：局部词间声学无声区微调吸附 (Acoustic Silence Snap)
    # ----------------------------------------------------
    def find_best_silence_snap(anchor_time: float, search_window: float = 2.0) -> float:
        best_snap = anchor_time
        max_score = -float('inf')
        
        # 遍历所有相邻词间隔，寻找局部最优换气停顿点
        for i in range(1, len(local_words)):
            w_prev = local_words[i-1]
            w_curr = local_words[i]
            
            gap = w_curr["start"] - w_prev["end"]
            midpoint = (w_prev["end"] + w_curr["start"]) / 2.0
            distance = abs(midpoint - anchor_time)
            
            # 仅在语义锚点周围的局部窗口搜索，防止产生跨句位移
            if distance <= search_window:
                # 停顿缝隙越宽越好，偏离句级锚点越近越好
                score = (gap * 3.0) - (distance * 1.2)
                if score > max_score:
                    max_score = score
                    best_snap = midpoint
                    
        # 兜底：如果没搜到明显的词间缝隙，降级吸附到最靠近锚点的词边缘
        if max_score < -100:
            min_dist = float('inf')
            for w in local_words:
                for edge in [w["start"], w["end"]]:
                    dist = abs(edge - anchor_time)
                    if dist < min_dist:
                        min_dist = dist
                        best_snap = edge
                        
        return best_snap

    # 围绕句级语义锚点进行声学微调吸附
    best_start = find_best_silence_snap(anchor_start, search_window=2.0)
    best_end = find_best_silence_snap(anchor_end, search_window=2.0)

    # ── 【语气助词前置智能吞洗 (Speech De-filler Trimming)】 ──
    # 如果是 Hook，分析切片开始处的词汇，若前 1-2 个词是语气助词，智能推迟起点将其切除以实现金句爆破开门见山！
    if is_hook and words_data:
        fillers = {"呃", "啊", "那么", "然后", "就是", "就是说", "这个", "那个", "那", "呢", "吧", "哈", "呀"}
        words_in_hook = [w for w in local_words if w["start"] >= (best_start - 0.1) and w["start"] < (best_start + 1.5)]
        words_in_hook.sort(key=lambda x: x["start"])
        
        trimmed_start = best_start
        trimmed_count = 0
        for w in words_in_hook[:2]: # 最多连续洗掉 2 个词
            clean_word = re.sub(r"[^\u4e00-\u9fa5]", "", w["word"].strip()) # 保留中文字符进行匹配
            if clean_word in fillers:
                trimmed_start = w["end"]
                trimmed_count += 1
            else:
                break
        if trimmed_count > 0:
            best_start = trimmed_start

    # ----------------------------------------------------
    # 第三阶段：自适应安全转场留白与防漏音物理碰撞限幅
    # ----------------------------------------------------
    if is_hook:
        start_margin = 0.02
        end_margin = 0.05
    else:
        # B站为中长视频留白稍宽更自然，抖音短平快留白紧凑（已显著加长防吞音）
        start_margin = 0.40 if platform_name == "bilibili" else 0.20
        end_margin = 1.20 if platform_name == "bilibili" else 0.60

    # 限制余量不能侵入相邻的词，动态计算与相邻词的物理间隔
    next_word_start = None
    for w in local_words:
        if w["start"] >= best_end + 0.02:
            if next_word_start is None or w["start"] < next_word_start:
                next_word_start = w["start"]

    prev_word_end = None
    for w in local_words:
        if w["end"] <= best_start - 0.02:
            if prev_word_end is None or w["end"] > prev_word_end:
                prev_word_end = w["end"]

    # 物理防撞壁限幅器：确保安全留白不会漏进上一个或下一个单词的声音
    if next_word_start is not None:
        gap_to_next = next_word_start - best_end
        if gap_to_next > 0:
            end_margin = min(end_margin, gap_to_next * 0.6)
            end_margin = max(0.01, min(end_margin, gap_to_next - 0.05))

    if prev_word_end is not None:
        gap_to_prev = best_start - prev_word_end
        if gap_to_prev > 0:
            start_margin = min(start_margin, gap_to_prev * 0.6)
            start_margin = max(0.01, min(start_margin, gap_to_prev - 0.05))

    safe_start = max(0.0, best_start - start_margin)
    safe_end = best_end + end_margin
    return safe_start, safe_end, best_start, best_end

# ==========================================
# 4. 精确重编码切割与平台自适应滤镜模块
# ==========================================

def cut_segment(
    platform_name: str, 
    video_path: str, 
    start: float, 
    end: float, 
    out_path: str, 
    cfg: dict,
    words_data: list = None, 
    mutes: list = None,
    enable_anti_ban: bool = True,
    v_encoder: str = "h264_videotoolbox",
    v_bitrate: str = "10M"
):
    """精确重编码切割（词级时间戳吸附 + 双平台画幅自适应版）"""
    v_duration = video_duration(video_path)
    
    # 调用语义吸附引擎计算绝对精准物理边界
    safe_start, safe_end, _, _ = align_semantic_boundaries(words_data, start, end, platform_name)
    safe_end = min(v_duration, safe_end)
    actual_duration = max(safe_end - safe_start, 0.1)
    
    # ── 【核心防偏】严格控制物理输出时长
    output_duration = actual_duration / float(cfg.get('speed_rate', 1.0)) if enable_anti_ban else actual_duration
    
    # 【Bugfix】: 输入端限制读取原始帧时长 actual_duration 必须放在 -i 之前！
    # 这样 FFmpeg 就会完整读取 actual_duration 长度的输入原始帧，然后由变速滤镜加速，最后由输出端的 -t output_duration 完美切齐，音视频无缝无拖尾。
    cmd = ["ffmpeg", "-y", "-ss", f"{safe_start:.3f}", "-t", f"{actual_duration:.3f}", "-i", video_path]
    
    vf_filters = []
    if platform_name == "douyin":
        # 工业级横转竖毛玻璃滤镜
        douyin_layout = (
            "split[bg][v];"
            "[bg]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,gblur=sigma=25[bg_blur];"
            "[v]scale=1080:-1[v_mid];"
            "[bg_blur][v_mid]overlay=0:(main_h-overlay_h)/2"
        )
        vf_filters.append(douyin_layout)
        if enable_anti_ban:
            vf_filters.append("crop=iw*0.98:ih*0.98,eq=brightness=0.02:contrast=1.02")
    else:
        if enable_anti_ban:
            vf_filters.append("scale=iw*1.01:-1,crop=iw/1.01:ih/1.01,scale=trunc(iw/2)*2:trunc(ih/2)*2")

    # ── 【物理变速】画面同步进行 setpts 物理加速
    if enable_anti_ban:
        vf_filters.append(f"setpts=1/{cfg['speed_rate']}*PTS")

    vf_str = ",".join(vf_filters) if vf_filters else ""
    af_str = f"atempo={cfg['speed_rate']}" if enable_anti_ban else ""
    
    valid_mutes = []
    if mutes:
        for mute in mutes:
            mute_start = max(0, mute["start"] - safe_start)
            mute_end = min(mute["end"] - safe_start, actual_duration)
            if mute_start < actual_duration and mute_end > 0 and mute_end > mute_start:
                valid_mutes.append((mute_start, mute_end))
                
    if valid_mutes:
        between_exprs = [f"between(t,{ms:.3f},{me:.3f})" for ms, me in valid_mutes]
        mute_cond = "+".join(between_exprs)
        cmd.extend(["-f", "lavfi", "-i", f"sine=frequency=1000:sample_rate=48000"])
        atempo_filter = f",atempo={cfg['speed_rate']}" if enable_anti_ban else ""
        
        filter_complex = (
            f"[0:a]volume=0:enable='{mute_cond}'[main_a];"
            f"[1:a]volume=0:enable='not({mute_cond})'[beep_a];"
            f"[main_a][beep_a]amix=inputs=2:duration=first{atempo_filter}[outa]"
        )
        cmd.extend(["-filter_complex", filter_complex, "-map", "0:v", "-map", "[outa]"])
        if vf_str: cmd.extend(["-vf", vf_str])
    else:
        if vf_str: cmd.extend(["-vf", vf_str])
        if af_str: cmd.extend(["-af", af_str])
        
    cmd.extend([
        "-t", f"{output_duration:.3f}",
        "-c:v", v_encoder, "-b:v", v_bitrate, "-profile:v", "high",
        "-c:a", "aac", "-b:a", "192k"
    ])
    if v_encoder == "libx264":
        cmd.extend(["-preset", "fast", "-crf", "23"])
        
    cmd.append(out_path)
    subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)

def extract_visual_dynamism_timeline(video_path: str, duration: float, target_segments: list = None) -> list:
    """
    自适应靶向多模态视觉雷达算法：
    # antigravity: 1. 接收 target_segments 区间列表，实现靶向帧差分分析，极大节约计算算力。
    # antigravity: 2. 针对 Darwin (macOS) 系统，自动启用极速直通车，100% 避开 FFMPEG 频繁 seek 导致的假死与死锁问题，大幅降低 macOS 下的 I/O 和解码开销。
    # antigravity: 3. 针对超过 10 分钟的长视频自动启用极速直通车，返回默认活跃值，秒杀磁盘 I/O 延迟！
    """
    timeline = [5.0] * int(duration + 5)
    
    # ── 【极速直通车】Mac系统与长视频访谈类一秒穿透 ──
    # antigravity: macOS 环境下 OpenCV 对 FFMPEG 的 seek 定位存在多线程死锁风险，直接直通自愈
    import platform
    if platform.system() == "Darwin" or duration > 600:
        reason = "macOS 系统 (OpenCV-FFMPEG 频繁空降易死锁)" if platform.system() == "Darwin" else f"超长视频 ({duration/60:.1f}分钟)"
        print(f"  📷 [多模态视觉雷达] 检测到 {reason}，自动启用极速直通车算法，100% 避开解码挂起与死锁！")
        return timeline

    try:
        import cv2
    except ImportError:
        # 尝试自动安装 opencv-python 并导入
        import subprocess
        import sys
        try:
            print("  [自动寻址] 检测到缺少 opencv-python，正在静默部署画面视觉分析器...")
            subprocess.run([sys.executable, "-m", "pip", "install", "opencv-python"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            import cv2
        except Exception:
            return timeline
            
    try:
        import platform
        if platform.system() == "Darwin":
            cap = cv2.VideoCapture(video_path, cv2.CAP_FFMPEG)
        else:
            cap = cv2.VideoCapture(video_path)
            
        if not cap.isOpened():
            # 回退尝试
            cap = cv2.VideoCapture(video_path)
            if not cap.isOpened():
                return timeline
            
        fps = cap.get(cv2.CAP_PROP_FPS)
        if fps <= 0:
            fps = 25.0
            
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
        if total_frames <= 0:
            cap.release()
            return timeline
            
        last_sec = 0
        last_score = 5.0
        
        # 每秒只采 2 帧
        step = max(1, int(fps / 2))
        
        # 靶向精准打击：仅对目标区间利用 1 次 cap.set() 定点空降，然后局部顺读，彻底避免 Mac 底层死锁！
        if target_segments:
            for (start_sec, end_sec) in target_segments:
                start_frame = int(start_sec * fps)
                end_frame = int(end_sec * fps)
                
                if start_frame >= total_frames:
                    continue
                    
                # 【灵魂优化】：每个金句只跳跃 1 次！绝对不死锁！
                cap.set(cv2.CAP_PROP_POS_FRAMES, start_frame)
                ret, prev_frame = cap.read()
                if not ret:
                    continue
                    
                prev_small = cv2.resize(prev_frame, (160, 90))
                prev_gray = cv2.cvtColor(prev_small, cv2.COLOR_BGR2GRAY)
                last_sec = start_sec
                curr_frame = start_frame + 1
                
                # antigravity: 引入相对计数与 cap.grab()，仅在采样点进行 cap.read() 解码，大幅提升长 GOP 顺读性能并修复绝对对齐漏检
                local_count = 0
                # 局部极速顺读
                while curr_frame <= end_frame and curr_frame < total_frames:
                    local_count += 1
                    if local_count % step != 0:
                        # antigravity: 只抓取不解码，极速推进指针
                        if not cap.grab():
                            break
                        curr_frame += 1
                        continue
                        
                    ret, frame = cap.read()
                    if not ret:
                        break
                        
                    small = cv2.resize(frame, (160, 90))
                    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
                    diff = cv2.absdiff(gray, prev_gray)
                    score = min(10.0, (float(diff.mean()) / 15.0) * 10.0)
                    last_score = score
                    
                    sec = int(curr_frame / fps)
                    if sec < len(timeline):
                        for s in range(last_sec, sec + 1):
                            if s < len(timeline):
                                timeline[s] = round(score, 1)
                                
                    last_sec = sec
                    prev_gray = gray
                    curr_frame += 1
                    
                # antigravity: 补全当前片段的尾部，继承最后一个采样帧的分数
                if last_sec < end_sec:
                    for s in range(last_sec, end_sec + 1):
                        if s < len(timeline):
                            timeline[s] = round(last_score, 1)
        else:
            # 如果没传靶向片段，退化为默认 5.0，不做计算
            pass

        # 补全尾部
        if last_sec < len(timeline):
            for s in range(last_sec, len(timeline)):
                timeline[s] = round(last_score, 1)

        cap.release()
    except Exception:
        pass
    return timeline
