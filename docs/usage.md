# 💻 使用指南

## 切视频

```bash
# 切本地视频
python video_clipper.py "./长视频.mp4"

# 切 YouTube 视频（自动下载）
python video_clipper.py "https://www.youtube.com/watch?v=xxxxx"

# 快速验证（只切前 N 段）
python video_clipper.py "./长视频.mp4" --test 1

# 纯文本模式（不渲染视频，快速看 AI 产出）
python video_clipper.py "./长视频.mp4" --only-txt
```

## 生成封面

```bash
python generate_covers.py --dir videos/clips/bilibili
```

## 上传到 B站

```bash
# 首次使用需扫码登录，后续自动复用
python bili_uploader.py
```

## 输出文件

```
videos/clips/bilibili/
├── 01_标题_加片头.mp4    # 最终成片
├── 01_标题.jpg           # 封面图
├── titles.txt            # 标题、标签、简介
└── analysis.json         # AI 分析结果
```
