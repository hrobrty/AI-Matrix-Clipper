# ⚙️ 配置参考

## .env 环境变量

| 变量 | 说明 | 默认值 |
|------|------|--------|
| `DEEPSEEK_API_KEY` | DeepSeek API Key（必填） | — |
| `ENABLE_ANTI_BAN` | 防封混淆开关 | `true` |
| `ONLY_TXT_METADATA` | 纯文本模式 | `false` |
| `CACHE_EXPIRATION_DAYS` | 缓存天数 | `14` |
| `VIDEO_ENCODER` | 视频编码器 | Mac 自动 `h264_videotoolbox` |

## config.json

### 语音识别 `whisper`

| 键 | 说明 | 可选值 |
|----|------|--------|
| `model` | 模型尺寸 | `tiny` / `small` / `medium` / `large` |
| `device` | 推理设备 | `auto` / `cpu` / `cuda` |
| `compute_type` | 量化精度 | `auto` / `int8` / `float16` / `float32` |

### 平台配置 `platform_configs.bilibili`

| 键 | 说明 |
|----|------|
| `seg_min` / `seg_max` | 切片最短/最长时长（秒） |
| `hook_min` / `hook_max` | Hook 片头最短/最长时长（秒） |
| `speed_rate` | 全局变速倍率 |
| `folder_name` | 输出子目录 |

### 字幕配置 `subtitle_profiles.bilibili`

| 键 | 说明 |
|----|------|
| `mode` | `off` / `cn` / `en` / `bilingual` |
| `font_cn` / `font_en` | 中英文字体 |
| `cn_size` / `en_size` | 中英文字号 |
| `max_chars` | 单行最大字符数 |
| `margin_bottom` | 距底边距离 |
| `outline` | 描边粗细 |

### 功能开关

| 键 | 说明 |
|----|------|
| `enable_anti_ban` | 防封混淆 |
| `enable_banned_word_muting` | 违禁词消音 |
| `enable_asr_auto_correct` | 字幕自动纠错 |
| `enable_stage2_merge` | Stage 2A+2B 合并 |
| `subtitle_emotion_color` | 情绪彩色字幕 |
| `subtitle_animations` | 动画特效字幕 |
| `subtitle_breath_split` | 呼吸间隔切段 |
| `simplify_chinese` | 繁体转简体 |
| `b_roll.enable` | B-Roll 空镜头注入 |
