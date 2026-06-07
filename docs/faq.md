# ❓ 常见问题

## 只需要配 DeepSeek 一个 Key 就能跑吗？

**是的。** DeepSeek 单模型即可跑通全流程：找爆点 → 写 Hook → 合规检查 → 生成封面文案。新用户有免费额度。

## 切一个 1 小时的视频要多久？花多少钱？

以 1 小时视频切出 3 条切片为例：

| 阶段 | 耗时 | 说明 |
|------|------|------|
| 语音识别 | 1-3 分钟 | Whisper small 模型 |
| AI 分析 | 2-5 分钟 | DeepSeek 单模型全链路 |
| 视频渲染 | 3-8 分钟 | Mac 硬件编码更快 |
| **总计** | **6-16 分钟** | 约消耗 DeepSeek ￥0.8-1.5 |

## 视频存在哪？

原始视频 `videos/`，切片输出 `videos/clips/bilibili/`。

## Mac 上好慢怎么办？

确认 `config.json` 中 `video_encoder` 为 `h264_videotoolbox`。启动时会自动检测并设置。

## 支持 Windows 吗？

完全支持。B站上传器需额外安装 Playwright：

```bash
pip install playwright
python -m playwright install chromium
```

## 怎么调整封面风格？

编辑 `prompts/bilibili/` 目录下的模板文件，改完即生效。

## 怎么控制切片时长和数量？

编辑 `config.json` 的 `platform_configs.bilibili`：
- `seg_min` / `seg_max` — 切片最短/最长时长（秒）
- `hook_min` / `hook_max` — 片头 Hook 最短/最长时长（秒）
