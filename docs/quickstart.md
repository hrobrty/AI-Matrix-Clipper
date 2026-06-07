# 🚀 快速开始

## 前置环境

- **Python 3.10+**
- **ffmpeg**

=== "macOS"

    ```bash
    brew install ffmpeg
    ```

=== "Ubuntu / Debian"

    ```bash
    sudo apt update && sudo apt install ffmpeg
    ```

=== "Windows"

    前往 [ffmpeg.org](https://ffmpeg.org) 下载，将 `bin` 目录加入 PATH。

验证安装：

```bash
ffmpeg -version
```

---

## 第一步：克隆项目

```bash
git clone https://github.com/hrobrty/AI-Matrix-Clipper.git
cd AI-Matrix-Clipper
```

## 第二步：安装依赖

```bash
conda create -n video_clipper python=3.10 -y
conda activate video_clipper
pip install -r requirements.txt
```

> 启动时会自动检测 conda 环境和依赖版本。

## 第三步：配置 API Key

```bash
cp .env.example .env
```

编辑 `.env`，填入 DeepSeek API Key（**必填，也是唯一必需的 Key**）：

```
DEEPSEEK_API_KEY=sk-你的key
```

> 去 [platform.deepseek.com](https://platform.deepseek.com) 注册，新用户送 500 万 token。

## 第四步：跑起来

```bash
python video_clipper.py "你的视频.mp4"
```

跑完后在 `videos/clips/bilibili/` 下查看成品。
