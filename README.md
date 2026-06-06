# AI-Matrix-Clipper：短视频自动化流水线（开源版）

一条命令把长视频变成 B站 爆款切片——AI 找爆点、剪片子、做封面、写标题、一键上传。

> **License:** Apache 2.0 — 自由使用、修改、分发，保留版权声明即可。

## 快速开始

### 1. 装环境

```bash
conda create -n video_clipper python=3.10 -y
conda activate video_clipper
pip install -r requirements.txt
brew install ffmpeg    # macOS
# Windows: 去 https://ffmpeg.org 下载
```

> 启动时会自动检测 conda 环境和依赖版本，不一致会有提醒。

### 2. 配置 API Key

```bash
cp .env.example .env
```

编辑 `.env`，填入 DeepSeek API Key（必填，新用户送 500 万免费 token）：

```
DEEPSEEK_API_KEY=sk-你的key
```

### 3. 跑起来

```bash
python video_clipper.py "你的视频.mp4"
```

## 日常使用

```bash
# 切本地视频
python video_clipper.py "./长视频.mp4"

# 切 YouTube 视频（自动下载）
python video_clipper.py "https://www.youtube.com/watch?v=xxxxx"

# 快速验证（可指定任意限制数量，如 --test 1 或 --test 2）
python video_clipper.py "./长视频.mp4" --test 1

# 纯文本模式（不渲染视频，快速看 AI 产出）
python video_clipper.py "./长视频.mp4" --only-txt

# 上传到 B站（首次需扫码登录）
python bili_uploader.py
```

## 文件说明

```
video_clipper.py      # 主控切片入口
bili_uploader.py      # B站 上传
generate_covers.py    # 封面生成
add_hooks_to_clips.py # 剪辑引擎
bili_fetch_analytics.py  # B站 播放数据拉取
config.json           # 配置文件
.env                  # API Key 等配置
prompts/              # AI 提示词模板
```

---

## OmniMatrix-Pro 完整版

此仓库为 AI-Matrix-Clipper 开源版（CLI 工具，仅 B站）。

如需 Gradio 图形界面 + 抖音/视频号发布 + AB 测试 + 云端策略，
请下载完整版 OmniMatrix-Pro：
👉 [GitHub Releases](https://github.com/<your-org>/OmniMatrix-Pro/releases)
