#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
add_hooks_to_clips.py
高阶防封物理压制与零接缝黄金片头缝合引擎
【像素级物理咬合完全体】：彻底修复音画漂移 desync 脱节、缓冲区消音穿透与 Hook 尾音穿透漏洞。
"""

import os
os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")

# 动态注入 standard bin paths 确保 ffmpeg/ffprobe 必然能被寻址
for path in ["/usr/local/bin", "/opt/homebrew/bin"]:
    if path not in os.environ.get("PATH", ""):
        os.environ["PATH"] = f"{path}{os.pathsep}{os.environ.get('PATH', '')}"
import json
import time
import subprocess
import sys
from pathlib import Path
from dotenv import load_dotenv
from concurrent.futures import ThreadPoolExecutor, as_completed

# 独立 subprocess 执行时确保项目根在 sys.path 上
if __name__ == "__main__" and not __package__:
    _proj_root = str(Path(__file__).resolve().parent)
    if _proj_root not in sys.path:
        sys.path.insert(0, _proj_root)

# 加载 .env 环境变量
load_dotenv()

# 从主大脑导入基础配置与共享引擎，确保所有混淆去重与防封逻辑完美统一
from video_clipper import (
    PLATFORM_CONFIGS, ENABLE_ANTI_BAN, V_ENCODER, V_BITRATE, sanitize
)
ENABLE_MUTING = os.getenv("ENABLE_BANNED_WORD_MUTING", "true").lower() in ("true", "1", "yes")
from core.media_processor import (
    video_duration, align_semantic_boundaries, resolve_real_video_path
)

CLIPS_DIR = Path(__file__).resolve().parent / "videos" / "clips"

def _burn_subtitles_on_clip(out_path: str, words_data: list, seg_start: float, seg_end: float, platform_name: str, full_segments: list = None):
    """字幕烧录辅助：config.json → .env 覆盖 → 自动判断"""
    import os as _os
    subtitle_mode = _os.getenv("SUBTITLE_MODE", "").lower()
    if not subtitle_mode:
        try:
            import json
            cfg_path = Path(__file__).resolve().parent / "config.json"
            cfg = json.loads(cfg_path.read_text())
            subtitle_mode = cfg.get("subtitle_profiles", {}).get(platform_name, {}).get("mode", "off")
        except Exception:
            subtitle_mode = "off"
    if subtitle_mode == "off" or not full_segments:
        return
    try:
        from rendering.subtitle_renderer import generate_ass, burn_subtitles
        ass_content = generate_ass(words_data, full_segments, seg_start, seg_end, mode=subtitle_mode, platform_name=platform_name)
        if ass_content:
            burn_subtitles(out_path, ass_content, out_path)
    except Exception as e:
        print(f"  ⚠️ [字幕] 烧录失败（非致命，已跳过）: {e}")


def get_video_bitrate(video_path: str) -> str:
    """获取原视频的码率，并限制最高 10M，最低 1.5M"""
    import subprocess
    import json
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format", str(video_path)],
            capture_output=True, text=True
        )
        info = json.loads(r.stdout)
        bps = int(info["format"]["bit_rate"])
        mbps = bps / 1000000.0
        if mbps > 10.0:
            return "10M"
        elif mbps < 1.0:
            return "1.5M"
        else:
            return f"{mbps:.1f}M"
    except Exception:
        return "5M"

def get_video_dimensions(video_path: str) -> tuple:
    """antigravity: 使用 ffprobe 获取视频的物理分辨率，默认返回 1920, 1080"""
    import subprocess
    import json
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_streams", "-select_streams", "v:0", str(video_path)],
            capture_output=True, text=True
        )
        info = json.loads(r.stdout)
        width = int(info["streams"][0]["width"])
        height = int(info["streams"][0]["height"])
        return width, height
    except Exception:
        return 1920, 1080

def cut_segment(platform_name: str, video_path: str, start: float, end: float, out_path: str, words_data: list = None, mutes: list = None, is_hook: bool = False, full_segments: list = None, v_duration: float = 0.0, bitrate: str = "5M", subtitle_en: str = "", emotions: dict = None):
    """
    自适应物理切割、词级时间戳吸附与防封重度音频混淆压制引擎
    """
    video_path = resolve_real_video_path(video_path)
    if v_duration <= 0:
        v_duration = video_duration(video_path)
    cfg = PLATFORM_CONFIGS[platform_name]
    
    # ── 【语义吸附】如果是正常切片或 Hook，启动词级时间戳吸附，防止截断吞音 ──
    # 向下透传 is_hook，触发高光 Hook 片头 0.15s 极限卡点，斩断声音穿透
    safe_start, safe_end, best_start, best_end = align_semantic_boundaries(words_data, start, end, platform_name, is_hook=is_hook, full_segments=full_segments)
    safe_end = min(v_duration, safe_end)
    actual_duration = max(safe_end - safe_start, 0.1)
    output_duration = actual_duration / float(cfg['speed_rate']) if ENABLE_ANTI_BAN else actual_duration

    # ── 【一Pass烧录字幕准备】 ──
    ass_path = None
    import os as _os
    subtitle_mode = _os.getenv("SUBTITLE_MODE", "").lower()
    if not subtitle_mode:
        try:
            import json
            cfg_path = Path(__file__).resolve().parent / "config.json"
            cfg_json = json.loads(cfg_path.read_text())
            subtitle_mode = cfg_json.get("subtitle_profiles", {}).get(platform_name, {}).get("mode", "off")
        except Exception:
            subtitle_mode = "off"

    if subtitle_mode != "off" and full_segments:
        try:
            from rendering.subtitle_renderer import generate_ass
            # antigravity: 将从 JSON 解包的英文字幕 subtitle_en 透传给 generate_ass，打通英文字幕的压制与烧录流程
            vw, vh = get_video_dimensions(video_path)
            if platform_name == "douyin":
                vw, vh = 1080, 1920
            # antigravity: 透传 emotions 情绪金句和 is_hook 状态以防排版拉伸和错位
            ass_content = generate_ass(words_data, full_segments, safe_start, safe_end, mode=subtitle_mode, platform_name=platform_name, subtitle_en=subtitle_en, video_width=vw, video_height=vh, orig_start=start, orig_end=end, emotions=emotions, is_hook=is_hook)
            if ass_content:
                import tempfile
                with tempfile.NamedTemporaryFile(mode="w", suffix=".ass", delete=False, encoding="utf-8") as f:
                    f.write(ass_content)
                    ass_path = f.name
        except Exception as e:
            print(f"  ⚠️ [字幕] 生成临时 ASS 失败: {e}")
    
    # ── 【核心防偏】严格控制物理输出时长
    # 【Bugfix】: 输入端限制读取原始帧时长 actual_duration 必须放在 -i 之前！
    # 这样 FFmpeg 就会完整读取 actual_duration 长度 of 输入原始帧，然后由变速滤镜加速，最后由输出端的 -t output_duration 完美切齐，音视频无缝无拖尾。
    cmd = ["ffmpeg", "-y", "-ss", f"{safe_start:.3f}", "-t", f"{actual_duration:.3f}", "-i", video_path]
    
    # ── 画幅与防封去重混淆滤镜 ──
    vf_filters = []
    if platform_name == "douyin":
        # 抖音 9:16 横转竖毛玻璃分流布局
        douyin_layout = (
            "split[bg][v];"
            "[bg]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,gblur=sigma=25[bg_blur];"
            "[v]scale=1080:-1[v_mid];"
            "[bg_blur][v_mid]overlay=0:(main_h-overlay_h)/2"
        )
        vf_filters.append(douyin_layout)
        if ENABLE_ANTI_BAN:
            # 画面微小缩放与光影扰动查重绕过
            deep_wash = os.getenv("ENABLE_DEEP_WASH", "true").lower() in ("true", "1", "yes")
            if deep_wash:
                # 深度像素洗白：噪声破坏 OCR 字识别 + 色偏 + 微弱柔焦破坏文字边缘锐度
                # noise=8 人眼几乎不可见但足以干扰 OCR 特征点匹配
                # hqdn3d 去噪后反向造成微弱细节柔化，破坏屏幕文字检测
                vf_filters.append(
                    "crop=iw*0.985:ih*0.985,"
                    "noise=alls=8:allf=t,"
                    "eq=brightness=0.02:contrast=0.97,"
                    "hqdn3d=2:1:2:2"
                )
            else:
                vf_filters.append("crop=iw*0.98:ih*0.98,eq=brightness=0.02:contrast=1.02")
    else:
        # B站 16:9 横屏底层查重绕过
        if ENABLE_ANTI_BAN:
            vf_filters.append("scale=iw*1.01:-1,crop=iw/1.01:ih/1.01,scale=trunc(iw/2)*2:trunc(ih/2)*2")

    # ── 【物理变速】画面同步进行 setpts 物理加速，与 ASR 干扰 atempo 保持像素级音画同步！
    if ENABLE_ANTI_BAN:
        vf_filters.append(f"setpts=1/{cfg['speed_rate']}*PTS")

    vf_str = ",".join(vf_filters) if vf_filters else ""
    
    # ── 声学迷彩 ASR 干扰与变速 ──
    speed_filter = f"atempo={cfg['speed_rate']}" if ENABLE_ANTI_BAN else ""
    af_str = ""  # antigravity: 初始化 af_str 防止消音 if 分支下报 UnboundLocalError 错误

    # ── 区分绝对静音与违禁词消音 ──
    silence_intervals = []
    beep_intervals = []
    
    # 1. 注入前后缀边界留白绝对静音
    silence_start_len = best_start - safe_start
    if silence_start_len > 0.02:
        silence_intervals.append((0.0, silence_start_len))
        
    silence_end_start = best_end - safe_start
    if silence_end_start < actual_duration - 0.02:
        silence_intervals.append((silence_end_start, actual_duration))
        
    # 2. 注入违禁词消音（带1000Hz哔哔声）
    if mutes:
        for mute in mutes:
            mute_start = max(0, mute["start"] - safe_start)
            mute_end = min(mute["end"] - safe_start, actual_duration)
            if mute_start < actual_duration and mute_end > 0 and mute_end > mute_start:
                beep_intervals.append((mute_start, mute_end))

    # 3. 构造 FFmpeg 表达式
    silence_expr = "+".join([f"between(t,{s:.3f},{e:.3f})" for s, e in silence_intervals]) if silence_intervals else ""
    beep_expr = "+".join([f"between(t,{s:.3f},{e:.3f})" for s, e in beep_intervals]) if beep_intervals else ""
    
    all_mute_parts = [expr for expr in (silence_expr, beep_expr) if expr]
    all_mute_cond = "+".join(all_mute_parts) if all_mute_parts else ""

    if beep_intervals:
        cmd.extend(["-f", "lavfi", "-i", "sine=frequency=1000:sample_rate=48000"])

        post_filters = []
        if ENABLE_ANTI_BAN:
            post_filters.append(f"atempo={cfg['speed_rate']}")
        if is_hook:
            post_filters.append(f"afade=t=in:ss=0:d=0.08,afade=t=out:st={output_duration-0.08:.3f}:d=0.08")
        post_filter_chain = ",".join(post_filters)

        if ENABLE_ANTI_BAN and is_hook:
            filter_complex = (
                f"[0:a]volume=0:enable='{all_mute_cond}'[main_a_raw];"
                f"[main_a_raw]aresample=48000,asetrate=48000*1.01,atempo=1/1.01,lowpass=f=8000[main_a];"
                f"[1:a]volume=0:enable='not({beep_expr})'[beep_a];"
                f"[main_a][beep_a]amix=inputs=2:duration=first[out_mix];"
                f"[out_mix]{post_filter_chain}[outa]"
            )
        else:
            filter_complex = (
                f"[0:a]volume=0:enable='{all_mute_cond}'[main_a];"
                f"[1:a]volume=0:enable='not({beep_expr})'[beep_a];"
                f"[main_a][beep_a]amix=inputs=2:duration=first[out_mix]"
            )
            if post_filter_chain:
                filter_complex += f";[out_mix]{post_filter_chain}[outa]"
            else:
                filter_complex = filter_complex.replace("[out_mix]", "[outa]")
                
        cmd.extend(["-filter_complex", filter_complex, "-map", "0:v", "-map", "[outa]"])
        if vf_str: cmd.extend(["-vf", vf_str])
    else:
        # 无需违禁词消音，但可能有边界留白绝对静音
        af_parts = []
        if all_mute_cond:
            af_parts.append(f"volume=0:enable='{all_mute_cond}'")
            
        if ENABLE_ANTI_BAN and is_hook:
            af_parts.append("aresample=48000,asetrate=48000*1.01,atempo=1/1.01,lowpass=f=8000")
            if speed_filter:
                af_parts.append(speed_filter)
        elif speed_filter:
            af_parts.append(speed_filter)
            
        if is_hook:
            # 物理声学去爆音卡嗒声渐入渐出自愈 (De-clicking)
            af_parts.append(f"afade=t=in:ss=0:d=0.08,afade=t=out:st={output_duration-0.08:.3f}:d=0.08")
            
        af_str = ",".join(af_parts) if af_parts else ""
        
    if ass_path:
        from rendering.subtitle_renderer import FONTS_DIR
        safe_ass_path = ass_path.replace("\\", "/")
        safe_fonts_dir = str(FONTS_DIR).replace("\\", "/")
        vf_filters.append(f"ass={safe_ass_path}:fontsdir={safe_fonts_dir}")

    vf_str = ",".join(vf_filters) if vf_filters else ""
    if vf_str: cmd.extend(["-vf", vf_str])
    if af_str: cmd.extend(["-af", af_str])
        
    cmd.extend([
        "-t", f"{output_duration:.3f}",
        "-c:v", V_ENCODER, "-b:v", bitrate, "-profile:v", "high",
        "-c:a", "aac", "-b:a", "192k"
    ])
    if V_ENCODER == "libx264":
        cmd.extend(["-preset", "fast", "-crf", "23"])
        
    cmd.append(out_path)
    try:
        subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=True)
    except subprocess.CalledProcessError as e:
        if V_ENCODER == "h264_videotoolbox":
            print(f"  ⚠️ [自动降级] VideoToolbox 硬件编码会话失败（可能遭遇并发冲突），正在尝试降级为 CPU libx264 软件编码重新剪辑...")
            fallback_cmd = []
            for arg in cmd:
                if arg == "h264_videotoolbox":
                    fallback_cmd.append("libx264")
                elif arg == bitrate:
                    fallback_bitrate = "5M" if bitrate.endswith("M") and float(bitrate[:-1]) > 5.0 else bitrate
                    fallback_cmd.append(fallback_bitrate)
                else:
                    fallback_cmd.append(arg)
            fallback_cmd.extend(["-preset", "fast", "-crf", "23"])
            try:
                subprocess.run(fallback_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=True)
                print(f"  ✅ [降级成功] 成功使用 libx264 软件编码完成剪辑！")
                return
            except Exception as fe:
                print(f"  ❌ [降级失败] 软件编码亦失败: {fe}")

        print(f"❌ ffmpeg 物理切分执行失败！")
        print(f"命令: {' '.join(cmd)}")
        print(f"错误输出: {e.stderr.decode('utf-8', errors='ignore')}")
        raise e
    finally:
        if ass_path and os.path.exists(ass_path):
            try:
                os.unlink(ass_path)
            except Exception:
                pass

def concat_clips(platform_name: str, clip_paths: list[str], out_path: str, bitrate: str = "5M", transition_type: str = "fade"):
    """
    零接缝拼接核心，使用 filter_complex 物理重编码合并，防卡顿与接缝黑屏。
    如果只有 2 段视频（即 Hook + 正片，无过场动画），自动应用自适应 Xfade 转场效果。
    """
    probe_cmd = ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height", "-of", "csv=s=x:p=0", str(clip_paths[0])]
    try:
        res = subprocess.check_output(probe_cmd).decode().strip().split('x')
        target_w, target_h = res[0], res[1]
    except Exception:
        target_w, target_h = ("1080", "1920") if platform_name == "douyin" else ("1920", "1080")

    # 检测是否符合 xfade 转场条件（只有 Hook 与正片 2 段视频）
    use_xfade = False
    d1 = 0.0
    chosen_transition = transition_type
    if len(clip_paths) == 2:
        try:
            dur_cmd = ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(clip_paths[0])]
            d1 = float(subprocess.check_output(dur_cmd).decode().strip())
            if d1 > 0.4:
                use_xfade = True
        except Exception:
            pass

    def _build_cmd(with_xfade: bool, encoder: str, stream_bitrate: str) -> list:
        cmd = ["ffmpeg", "-y"]
        filter_complex = ""
        for idx, p in enumerate(clip_paths):
            cmd.extend(["-i", str(p)])
            v_prep = f"scale={target_w}:{target_h}:force_original_aspect_ratio=decrease,pad={target_w}:{target_h}:(ow-iw)/2:(oh-ih)/2,setsar=1,format=yuv420p"
            filter_complex += f"[{idx}:v:0]{v_prep}[v{idx}]; "
            filter_complex += f"[{idx}:a:0]aresample=48000[a{idx}]; "
        
        if with_xfade:
            # antigravity: 对无过渡动画素材的两段视频，应用随机的 xfade 交叉渐变滤镜与 acrossfade 音频过渡
            transition_duration = 0.3
            offset = max(0.1, d1 - transition_duration)
            filter_complex += f"[v0][v1]xfade=transition={chosen_transition}:duration={transition_duration}:offset={offset}[outv]; "
            filter_complex += f"[a0][a1]acrossfade=d={transition_duration}[outa]"
        else:
            for idx in range(len(clip_paths)):
                filter_complex += f"[v{idx}][a{idx}]"
            filter_complex += f"concat=n={len(clip_paths)}:v=1:a=1[outv][outa]"
        
        cmd.extend([
            "-filter_complex", filter_complex, "-map", "[outv]", "-map", "[outa]",
            "-c:v", encoder, "-b:v", stream_bitrate, "-profile:v", "high",
            "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart"
        ])
        if encoder == "libx264": cmd.extend(["-preset", "fast"])
        cmd.append(out_path)
        return cmd

    # 1. 尝试使用 xfade 拼接（若符合条件）
    success = False
    if use_xfade:
        print(f"  ✨ [{platform_name}] 注入轻量随机转场: 【{chosen_transition}】(零素材无缝过渡)")
        cmd = _build_cmd(with_xfade=True, encoder=V_ENCODER, stream_bitrate=bitrate)
        try:
            subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=True)
            success = True
        except Exception as e:
            print(f"  ⚠️ [转场拼接失败] xfade 渲染失败 (报错: {e})，自动退避为普通 concat 拼接...")

    # 2. 降级使用普通拼接
    if not success:
        cmd = _build_cmd(with_xfade=False, encoder=V_ENCODER, stream_bitrate=bitrate)
        try:
            subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=True)
            success = True
        except subprocess.CalledProcessError as e:
            # 3. 硬件编码器失败降级到 libx264
            if V_ENCODER == "h264_videotoolbox":
                print(f"  ⚠️ [自动降级] VideoToolbox 硬件拼接会话失败，正在尝试降级为 CPU libx264 重新拼接...")
                fallback_cmd = _build_cmd(with_xfade=False, encoder="libx264", stream_bitrate="5M")
                try:
                    subprocess.run(fallback_cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=True)
                    print(f"  ✅ [降级成功] 成功使用 libx264 软件编码完成拼接！")
                    return
                except Exception as fe:
                    print(f"  ❌ [降级失败] 软件编码拼接亦失败: {fe}")
            print(f"❌ ffmpeg 物理拼接执行失败！")
            raise e

def process_single_segment(seg: dict, platform_name: str, video_path: str, words_data: list, full_segments: list, platform_dir: Path, v_duration: float = 0.0, transition_files: list = None, bitrate: str = "5M", seg_emotions: dict = None):
    clip_num = seg["clip_num"]
    title = seg["title"]
    start = seg["start"]
    end = seg["end"]
    hook_start = seg["hook_start"]
    hook_end = seg["hook_end"]
    banned_words = list(seg.get("banned_words", []))
    subtitle_en = seg.get("subtitle_en", "")  # antigravity: 从元数据中解包出英文字幕段落并传递给 cut_segment 压制
    try:
        registry_file = Path(__file__).resolve().parent / "data" / "banned_words_registry.json"
        if registry_file.exists():
            with open(registry_file, "r", encoding="utf-8") as rf:
                dynamic_words = json.load(rf)
                if isinstance(dynamic_words, list):
                    banned_words = list(set(banned_words + dynamic_words))
    except Exception:
        pass
    final_path = platform_dir / seg["fname"]
    
    # ── 【断点续传自愈】如果已经生成过该切片且大小正常，直接跳过物理压制 ──
    if final_path.exists() and final_path.stat().st_size > 1024 * 10:
        print(f"  ⏭️ [{clip_num:02d}] 【{title}】已存在且大小正常，自动跳过压制。")
        return
        
    print(f"  ⟳ [{clip_num:02d}] 正在并发压制 -> 【{title}】")
    try:
        # ── 【深度像素级咬合】在回路最前端，抢先计算出正片与 Hook 吸附对齐后的绝对真实物理边界 ──
        aligned_start, aligned_end, _, _ = align_semantic_boundaries(words_data, start, end, platform_name, is_hook=False, full_segments=full_segments)
        aligned_hook_start, aligned_hook_end, _, _ = align_semantic_boundaries(words_data, hook_start, hook_end, platform_name, is_hook=True, full_segments=full_segments)
        
        # 1. 违禁词相对消音识别
        mutes = []
        if ENABLE_MUTING and banned_words:
            for w_info in words_data:
                if w_info["start"] >= aligned_start and w_info["end"] <= aligned_end:
                    for bw in banned_words:
                        if bw in w_info["word"] or w_info["word"] in bw:
                            mutes.append({"start": w_info["start"], "end": w_info["end"]})

        # 2. 检查 Hook 是否就在片头
        hook_is_at_start = abs(aligned_hook_start - aligned_start) < 4.0
        seg_tmp = platform_dir / f"_seg_{clip_num:02d}_tmp.mp4"

        if hook_is_at_start:
            # Hook 在片头 → 只切一次正片，直接输出
            cut_segment(platform_name, video_path, start, end, str(seg_tmp), words_data=words_data, mutes=mutes, is_hook=False, full_segments=full_segments, v_duration=v_duration, bitrate=bitrate, subtitle_en=subtitle_en, emotions=seg_emotions)
            if final_path.exists(): final_path.unlink()
            seg_tmp.rename(final_path)
            print(f"  ✅ [{clip_num:02d}] [高潮已在开头] 吸附对齐成功，直接输出正片！")
        else:
            # Hook 不在片头 → 正片 + Hook 并行切割，减少一倍 ffmpeg 等待时间
            hook_tmp = platform_dir / f"_hook_{clip_num:02d}_tmp.mp4"
            hook_mutes = [m for m in mutes if aligned_hook_start <= m["start"] <= aligned_hook_end]

            with ThreadPoolExecutor(max_workers=2) as _cut_executor:
                # antigravity: 透传 subtitle_en 确保 Hook 压制和主正片压制都带上英文翻译层
                _f_main = _cut_executor.submit(cut_segment, platform_name, video_path, start, end, str(seg_tmp), words_data, mutes, False, full_segments, v_duration, bitrate, subtitle_en, seg_emotions)
                _f_hook = _cut_executor.submit(cut_segment, platform_name, video_path, hook_start, hook_end, str(hook_tmp), words_data, hook_mutes, True, full_segments, v_duration, bitrate, subtitle_en, seg_emotions)
                _f_main.result()
                _f_hook.result()
            
            # 物理重编码拼接黄金 Hook 片头 + 主片段
            if final_path.exists(): final_path.unlink()
            
            # ── antigravity: 智能语义自适应转场决策 ──
            # 依据切片主导情绪、高能标记和标题调性，自动匹配最合适的高性能转场动效
            transition_type = "fade"
            slice_emotions = [
                e.get("emotion", "neutral") for e in full_segments 
                if start <= e["start"] <= end
            ]
            is_high_energy = seg.get("highlight", False) or any(emo in ("anger", "happy") for emo in slice_emotions)
            is_scornful = any(emo == "scorn" for emo in slice_emotions) or "？" in title or "?" in title

            if is_high_energy:
                transition_type = "slideleft"  # 高燃/喜怒大开大合 -> 滑动平移
            elif is_scornful:
                transition_type = "wipeleft"   # 悬疑反转/冷嘲热讽 -> 擦除扫过
            else:
                transition_type = "fade"       # 温和陈述/悲伤科普 -> 交叉叠影

            # 检测 resource/ 目录下的过场动效，按文件名排序后轮播匹配
            clip_concat_list = [str(hook_tmp)]
            if transition_files:
                transition_path = transition_files[(clip_num - 1) % len(transition_files)]
                clip_concat_list.append(str(transition_path))
                print(f"  ✨ [{clip_num:02d}] 注入过场动效: {transition_path.name} (轮播 {(clip_num - 1) % len(transition_files) + 1}/{len(transition_files)})")
            clip_concat_list.append(str(seg_tmp))
            
            concat_clips(platform_name, clip_concat_list, str(final_path), bitrate=bitrate, transition_type=transition_type)
            
            # 清理物理临时中转片
            hook_tmp.unlink(missing_ok=True)
            seg_tmp.unlink(missing_ok=True)
            print(f"  ✅ [{clip_num:02d}] [爆款 Hook 片头拼接] 像素级咬合与重编码混淆完成！")
            
            # ── 🎭 超级沙盒质检与音画情绪对齐审计 ──
            # 检测是否启用了全局 enable_video_qa 开关
            enable_qa = os.getenv("ENABLE_VIDEO_QA", "").lower() in ("true", "1", "yes")
            try:
                config_path = Path(__file__).resolve().parent / "config.json"
                if config_path.exists():
                    with open(config_path, "r", encoding="utf-8") as cf:
                        _cfg = json.load(cf)
                        if _cfg.get("enable_video_qa", False):
                            enable_qa = True
            except Exception:
                pass
                
            if enable_qa:
                temp_sandbox_img = platform_dir / f"_sandbox_{clip_num:02d}.jpg"
                try:
                    # 提取黄金前三秒的 1.5s 核心帧作为视频情绪切面
                    subprocess.run([
                        "ffmpeg", "-y", "-ss", "1.5", "-i", str(final_path),
                        "-vframes", "1", "-q:v", "2", str(temp_sandbox_img)
                    ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    
                    if temp_sandbox_img.exists():
                        # 给临时截图以标题作为名字映射，方便质检大模型识别文案摘要
                        temp_sandbox_img_renamed = platform_dir / f"{sanitize(title)}.jpg"
                        temp_sandbox_img.rename(temp_sandbox_img_renamed)
                        
                        from llm.llm_processor import audit_visual_quality
                        qa_res = audit_visual_quality(str(temp_sandbox_img_renamed), audit_type="sandbox")
                        print(f"  👁️  [超级沙盒质检] 切片 {clip_num:02d} 【{title}】情感对齐评分: {qa_res.get('score', 100)}/100 | 理由: {qa_res.get('reason')}")
                        
                        temp_sandbox_img_renamed.unlink(missing_ok=True)
                except Exception as qa_err:
                    print(f"  ⚠️ [沙盒质检降级] 质检异常自愈放行: {qa_err}")
                finally:
                    temp_sandbox_img.unlink(missing_ok=True)

    except Exception as e:
        print(f"❌ [{clip_num:02d}] 渲染失败: {e}")
        raise e


def main():
    start_time = time.time()
    if not CLIPS_DIR.exists():
        print("未找到 clips 目录，无需拼接黄金片头。")
        return

    # 确保 resource/ 素材目录存在
    resource_dir = CLIPS_DIR.parent / "resource"
    if not resource_dir.exists():
        resource_dir.mkdir(parents=True, exist_ok=True)
        print(f"📂 已创建过场动效素材目录: {resource_dir}")
        print(f"   💡 用途说明：请将过场动效视频（.mp4/.mov 等）放入此目录。")
        print(f"   💡 文件命名规则：按文件名排序后轮播匹配切片，如 01_intro.mov, 02_过渡.mov")
        print(f"   💡 单个文件则始终使用，多个文件按切片序号 (clip_num % N) 轮播。")
    elif not any(resource_dir.iterdir()):
        print(f"⚠️  过场动效素材目录为空: {resource_dir}")
        print(f"   💡 可将过渡动效视频（.mp4/.mov 等）放入此目录，Hook 压制时将自动注入。")

    # 扫描 resource/ 下所有视频文件，按文件名开头序列号排序后轮播匹配切片
    _VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".avi", ".m4v", ".flv", ".webm"}
    def _seq_key(f: Path) -> tuple:
        """提取文件名开头的数字作为主排序键，无数字的排到最后"""
        stem = f.stem
        digits = ""
        for ch in stem:
            if ch.isdigit():
                digits += ch
            else:
                break
        return (0, int(digits), f.name) if digits else (1, 0, f.name)
    transition_files = sorted(
        [f for f in resource_dir.iterdir() if f.is_file() and f.suffix.lower() in _VIDEO_EXTS],
        key=_seq_key
    )
    if transition_files:
        print(f"🎞️  检测到 {len(transition_files)} 个过场动效: {', '.join(f.name for f in transition_files)}")
        print(f"   🔄 将按序列号轮播匹配（clip_num % {len(transition_files)}）")

    # 扫描目录下所有的 metadata 描述文件
    info_files = list(CLIPS_DIR.rglob("clips_info.json"))
    if not info_files:
        print("未检测到新的待压制原始元数据 JSON。")
        return

    print(f"\n{'═'*60}\n  🎬 剪辑手启动：检测到 {len(info_files)} 组待压制原始元数据\n{'═'*60}")

    for idx, info_file in enumerate(info_files, 1):
        try:
            with open(info_file, "r", encoding="utf-8") as f:
                metadata = json.load(f)
                
            video_path = resolve_real_video_path(metadata["video_path"])
            platform_name = metadata["platform_name"]
            # antigravity: 解包 words_data、full_segments 与 seg_emotions，彻底打通剪辑引擎多维数据流
            words_data = metadata["words_data"]
            segments = metadata["segments"]
            full_segments = metadata.get("full_segments", [])
            seg_emotions = metadata.get("seg_emotions", {})
            
            platform_dir = info_file.parent
            print(f"\n👉 [{idx}/{len(info_files)}] 正在为平台 [{platform_name.upper()}] 渲染高清 Hook 切片矩阵...")
            v_duration = video_duration(video_path)
            bitrate = get_video_bitrate(video_path)
            print(f"  🎬 自适应限制最高码率: {bitrate} (基于原视频码率)")
            
            # ── 🚀 多线程并发压制核心（带实时进度条监控） ──
            max_workers = min(4, os.cpu_count() or 4)
            total_clips = len(segments)
            completed_count = 0
            
            print(f"  ↳ 启动 ThreadPoolExecutor 并发调度，线程数: {max_workers}，待压制切片数: {total_clips}")
            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                futures = {
                    executor.submit(process_single_segment, seg, platform_name, video_path, words_data, full_segments, platform_dir, v_duration, transition_files, bitrate, seg_emotions): seg
                    for seg in segments
                }
                
                for fut in as_completed(futures):
                    seg = futures[fut]
                    clip_num = seg["clip_num"]
                    title = seg["title"]
                    try:
                        fut.result()  # 阻塞触发潜在异常
                        completed_count += 1
                        percentage = (completed_count / total_clips) * 100
                        print(f"  📊 [当前进度] 平台 [{platform_name.upper()}] 切片压制已完成: {completed_count}/{total_clips} ({percentage:.1f}%) | ✅ [{clip_num:02d}] 【{title}】渲染成功")
                    except Exception as e:
                        print(f"  ❌ [{clip_num:02d}] 【{title}】渲染失败: {e}")
                        raise e
            
            # ── 🎯 自动实时生成配套精美大字报封面 ──
            print(f"\n🎨 [自动运营] 正在为平台 [{platform_name.upper()}] 实时压制超清封面...")
            try:
                # 读取配置和环境变量，动态决定是否向封面引擎注入高级参数
                ai_bg = os.getenv("AI_BG_COVER", "").lower() in ("true", "1", "yes")
                cover_qa = os.getenv("ENABLE_COVER_QA", "").lower() in ("true", "1", "yes")
                try:
                    config_path = Path(__file__).resolve().parent / "config.json"
                    if config_path.exists():
                        with open(config_path, "r", encoding="utf-8") as cf:
                            _cfg = json.load(cf)
                            if _cfg.get("ai_bg_cover", False):
                                ai_bg = True
                            if _cfg.get("enable_cover_qa", False):
                                cover_qa = True
                except Exception:
                    pass

                python_exe = sys.executable
                venv_python = "/opt/anaconda3/envs/video_clipper/bin/python"
                if Path(venv_python).exists():
                    python_exe = venv_python

                cmd = [python_exe, "generate_covers.py", "--dir", str(platform_dir), "--force"]
                if cover_qa:
                    cmd.append("--cover-qa")

                subprocess.run(cmd, check=True)
                print(f"✅ [{platform_name.upper()}] 配套精美大字报封面实时压制成功！")
            except Exception as e:
                print(f"⚠️ [{platform_name.upper()}] 自动封面生成失败: {e}")

            # 处理完成后，物理删除 metadata 描述，确保不重复处理
            info_file.unlink(missing_ok=True)
            print(f"🎉 平台 [{platform_name.upper()}] 切片矩阵压制圆满完成！")
            
        except Exception as e:
            print(f"❌ 压制元数据失败 {info_file.name}: {e}")
            import traceback; traceback.print_exc()

    elapsed_time = time.time() - start_time
    mins, secs = divmod(int(elapsed_time), 60)
    print(f"\n{'═'*60}")
    print(f"  🎬 黄金片头与封面压制总耗时: {mins:02d} 分 {secs:02d} 秒 ({elapsed_time:.2f} 秒)")
    print(f"{'═'*60}\n")

if __name__ == "__main__":
    main()
