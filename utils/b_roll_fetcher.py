import os
import requests
import random
from pathlib import Path

def fetch_pexels_video(keyword: str, out_path: str) -> bool:
    """
    通过 Pexels API 检索并下载指定关键词的高清空镜头 (B-Roll)。
    优先选择竖屏 (portrait) 且时长充足的素材。
    返回: True(下载成功), False(下载失败)
    """
    api_key = os.getenv("PEXELS_API_KEY", "").strip()
    if not api_key:
        print("  ⚠️ 缺少 PEXELS_API_KEY，跳过空镜头拉取...")
        return False
        
    out_file = Path(out_path)
    if out_file.exists():
        # 如果缓存中已有此名字的素材，直接复用
        return True

    # Pexels API 搜索接口
    url = f"https://api.pexels.com/videos/search?query={keyword}&orientation=portrait&size=medium&per_page=10"
    headers = {
        "Authorization": api_key
    }
    
    try:
        response = requests.get(url, headers=headers, timeout=10)
        if response.status_code != 200:
            print(f"  ❌ Pexels API 请求失败: HTTP {response.status_code}")
            return False
            
        data = response.json()
        videos = data.get("videos", [])
        if not videos:
            # 如果竖屏没搜到，退而求其次搜横屏
            url_fallback = f"https://api.pexels.com/videos/search?query={keyword}&per_page=10"
            resp2 = requests.get(url_fallback, headers=headers, timeout=10)
            if resp2.status_code == 200:
                videos = resp2.json().get("videos", [])
                
        if not videos:
            print(f"  ⚠️ 未能在 Pexels 找到与 '{keyword}' 相关的素材。")
            return False
            
        # 挑选时长 >= 3秒 的视频
        valid_videos = [v for v in videos if v.get("duration", 0) >= 3]
        if not valid_videos:
            valid_videos = videos # 兜底
            
        # 随机挑选一个以增加素材多样性
        selected_video = random.choice(valid_videos)
        
        # 寻找质量适中的 mp4 链接 (优先找 HD/FHD，避免原画过大导致下载太慢)
        video_files = selected_video.get("video_files", [])
        if not video_files:
            return False
            
        # 按高度倒序排序（尽量高清），但排除高度超高的原画
        video_files.sort(key=lambda x: x.get("height", 0), reverse=True)
        target_link = None
        for f in video_files:
            if f.get("file_type") == "video/mp4":
                # 寻找 1080p 左右的
                if 720 <= f.get("height", 0) <= 2160:
                    target_link = f.get("link")
                    break
        
        if not target_link:
            target_link = video_files[0].get("link")
            
        print(f"  🎥 成功命中 B-Roll: {keyword} (时长: {selected_video.get('duration')}s) -> 正在下载...")
        
        # 下载视频
        video_resp = requests.get(target_link, stream=True, timeout=15)
        if video_resp.status_code == 200:
            out_file.parent.mkdir(parents=True, exist_ok=True)
            with open(out_file, 'wb') as f:
                for chunk in video_resp.iter_content(chunk_size=1024 * 1024):
                    if chunk:
                        f.write(chunk)
            return True
        else:
            print("  ❌ B-Roll 下载失败")
            return False
            
    except Exception as e:
        print(f"  ❌ B-Roll 抓取异常: {e}")
        return False
