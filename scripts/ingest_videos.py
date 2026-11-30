"""
把教學影片轉成蒸餾語料：下載 → 每 N 秒抽一張影格（去掉重複畫面）→ 語音轉逐字稿
→ 寫成 data/persona/<name>/video_NN_<id>.jsonl（每張保留的影格配上那段時間講的話）。

用法（在專案根目錄，用 data/persona/.venv 的 python）：
    python scripts/ingest_videos.py --referer https://課程網站/嵌入影片的那一頁
    python scripts/ingest_videos.py --local-dir D:/所長影片        # 已經有影片檔就不用下載
    python scripts/ingest_videos.py --skip-download                 # 只重跑抽圖 / 轉錄

影片網址清單：data/persona/<name>/videos.txt（一行一個，順序即課程順序）。
Vimeo「僅限嵌入」的影片必須用 --referer 帶上嵌入它的頁面網址；需要登入才能看的再加
--cookies-from-browser chrome。

每一步都可中斷續跑：已下載的影片、已抽好的影格、已轉好的逐字稿都會跳過。
"""

import argparse
import glob
import json
import os
import re
import shutil
import subprocess
import sys

import imageio_ffmpeg
from PIL import Image, ImageChops, ImageStat

FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()
VIDEO_EXTS = (".mp4", ".mkv", ".mov", ".webm", ".m4v")

# 幫語音辨識認得交易術語，並讓輸出偏向繁體
WHISPER_PROMPT = ("以下是繁體中文的加密貨幣合約交易教學。比特幣、以太坊、K線、均線、支撐、壓力、"
                  "趨勢線、頸線、止損、止盈、槓桿、倉位、做多、做空、回踩、突破、假突破、背離、"
                  "斐波那契、成交量、級別、四小時、日線、開倉、平倉、爆倉、插針、震盪、盤整。")


def read_urls(path: str) -> list[str]:
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as f:
        text = f.read()
    # 容許多個網址黏在同一行
    return list(dict.fromkeys(re.findall(r"https?://[^\s]+?(?=https?://|\s|$)", text)))


def video_id(url: str) -> str:
    yt = re.search(r"(?:youtu\.be/|[?&]v=|/shorts/)([\w-]{11})", url)     # YouTube：跟 yt-dlp 的 %(id)s 一致
    if yt:
        return yt.group(1)
    m = re.search(r"(\d{6,})", url)
    return m.group(1) if m else re.sub(r"\W+", "_", url)[-40:]


def download(urls: list[str], out_dir: str, referer: str | None, cookies_browser: str | None,
             username: str | None,
             max_height: int) -> dict[str, dict]:
    import yt_dlp

    os.makedirs(out_dir, exist_ok=True)
    meta_path = os.path.join(out_dir, "meta.json")
    meta = json.load(open(meta_path, encoding="utf-8")) if os.path.exists(meta_path) else {}

    opts = {
        "outtmpl": os.path.join(out_dir, "%(id)s.%(ext)s"),
        "format": f"bv*[height<={max_height}]+ba/b[height<={max_height}]/b",
        "merge_output_format": "mp4",
        "ffmpeg_location": FFMPEG,
        "quiet": True, "no_warnings": True, "noprogress": True,
        "retries": 5,
    }
    if referer:
        opts["http_headers"] = {"Referer": referer}
    if cookies_browser:
        opts["cookiesfrombrowser"] = (cookies_browser,)
    if username:
        # 密碼只在你自己的終端機輸入，不會顯示、不會存檔
        import getpass
        opts["username"] = username
        opts["password"] = getpass.getpass(f"Vimeo password for {username}: ")

    failed = []
    with yt_dlp.YoutubeDL(opts) as ydl:
        for i, url in enumerate(urls, 1):
            vid = video_id(url)
            if any(os.path.exists(os.path.join(out_dir, vid + e)) for e in VIDEO_EXTS):
                print(f"[{i}/{len(urls)}] {vid} already downloaded")
                continue
            # 僅限嵌入的影片要走 player 網址 + Referer
            target = url
            if referer and "vimeo.com" in url and "player.vimeo.com" not in url:
                target = f"https://player.vimeo.com/video/{vid}"
            try:
                info = ydl.extract_info(target, download=True)
                meta[vid] = {"title": info.get("title") or vid,
                             "duration": info.get("duration"), "url": url}
                print(f"[{i}/{len(urls)}] {vid} downloaded: {meta[vid]['title']}")
            except Exception as e:
                failed.append(vid)
                print(f"[{i}/{len(urls)}] {vid} FAILED: {str(e)[:200]}")
            with open(meta_path, "w", encoding="utf-8") as f:
                json.dump(meta, f, ensure_ascii=False, indent=1)
    if failed:
        print(f"\n{len(failed)} 支下載失敗：{', '.join(failed)}")
    return meta


def extract_frames(video: str, vid: str, images_dir: str, interval: int, threshold: float) -> list[int]:
    """每 interval 秒抽一張，和上一張保留的畫面差異太小就丟掉。回傳保留影格的秒數。"""
    index_path = os.path.join(images_dir, f"{vid}.frames.json")
    if os.path.exists(index_path):
        return json.load(open(index_path))

    tmp = os.path.join(images_dir, f"_tmp_{vid}")
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp)
    subprocess.run([FFMPEG, "-v", "error", "-y", "-i", video,
                    "-vf", f"fps=1/{interval},scale='min(1280,iw)':-2", "-q:v", "4",
                    os.path.join(tmp, "%06d.jpg")], check=True)

    kept, last = [], None
    for n, path in enumerate(sorted(glob.glob(os.path.join(tmp, "*.jpg")))):
        sec = n * interval
        with Image.open(path) as im:
            thumb = im.convert("L").resize((64, 36))
        if last is not None:
            diff = ImageStat.Stat(ImageChops.difference(thumb, last)).mean[0]
            if diff < threshold:
                continue
        last = thumb
        shutil.move(path, os.path.join(images_dir, f"{vid}_{sec:05d}.jpg"))
        kept.append(sec)
    shutil.rmtree(tmp, ignore_errors=True)
    with open(index_path, "w") as f:
        json.dump(kept, f)
    return kept


def _add_cuda_dll_dirs():
    """Windows 上讓 ctranslate2 找得到 pip 安裝的 cuBLAS / cuDNN"""
    for site in sys.path:
        for sub in ("nvidia/cublas/bin", "nvidia/cudnn/bin"):
            d = os.path.join(site, *sub.split("/"))
            if os.path.isdir(d):
                os.environ["PATH"] = d + os.pathsep + os.environ.get("PATH", "")
                if hasattr(os, "add_dll_directory"):
                    os.add_dll_directory(d)


_model = None


def load_whisper(model_name: str):
    global _model
    if _model is None:
        from faster_whisper import WhisperModel
        _add_cuda_dll_dirs()
        try:
            _model = WhisperModel(model_name, device="cuda", compute_type="float16")
            print(f"  whisper {model_name} on GPU")
        except Exception as e:
            print(f"  GPU unavailable ({str(e)[:100]}), falling back to CPU (slow)")
            _model = WhisperModel(model_name, device="cpu", compute_type="int8")
    return _model


def transcribe(video: str, vid: str, work_dir: str, model_name: str) -> list[dict]:
    out_path = os.path.join(work_dir, f"{vid}.transcript.json")
    if os.path.exists(out_path):
        return json.load(open(out_path, encoding="utf-8"))

    wav = os.path.join(work_dir, f"{vid}.wav")
    subprocess.run([FFMPEG, "-v", "error", "-y", "-i", video, "-vn", "-ac", "1", "-ar", "16000",
                    "-c:a", "pcm_s16le", wav],
                   check=True)
    model = load_whisper(model_name)
    # 自己讀 wav 成 numpy，避開 faster-whisper 內建解碼器的版本相容問題
    import wave
    import numpy as np
    with wave.open(wav, "rb") as w:
        audio = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
    try:
        segments, _ = model.transcribe(audio, language="zh", vad_filter=True, beam_size=5,
                                       initial_prompt=WHISPER_PROMPT,
                                       condition_on_previous_text=False)
        result = [{"start": round(s.start, 1), "end": round(s.end, 1), "text": s.text.strip()}
                  for s in segments if s.text.strip()]
    except RuntimeError as e:
        # GPU 載入成功但推論時缺 DLL：換 CPU 重跑這支
        global _model
        print(f"  GPU inference failed ({str(e)[:100]}), retrying on CPU")
        from faster_whisper import WhisperModel
        _model = WhisperModel(model_name, device="cpu", compute_type="int8")
        os.remove(wav)
        return transcribe(video, vid, work_dir, model_name)
    os.remove(wav)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False)
    return result


def fmt(sec: float) -> str:
    sec = int(sec)
    return f"{sec // 3600}:{sec % 3600 // 60:02d}:{sec % 60:02d}" if sec >= 3600 \
        else f"{sec // 60:02d}:{sec % 60:02d}"


def write_corpus(path: str, order: int, vid: str, title: str, analyst: str,
                 frames: list[int], segments: list[dict]):
    """每張保留影格一筆：那張圖 + 到下一張圖之前講的話"""
    bounds = frames or [0]
    rows = [{"sec": s, "texts": []} for s in bounds]
    j = 0
    for seg in segments:
        while j + 1 < len(bounds) and seg["start"] >= bounds[j + 1]:
            j += 1
        rows[j]["texts"].append(seg["text"])
    with open(path, "w", encoding="utf-8") as f:
        for r in rows:
            image = f"{vid}_{r['sec']:05d}.jpg" if frames else None
            if not r["texts"] and not image:
                continue
            f.write(json.dumps({
                "label": f"影片{order:02d}《{title}》{fmt(r['sec'])}",
                "author": analyst,
                "content": " ".join(r["texts"]),
                "images": [image] if image else [],
            }, ensure_ascii=False) + "\n")


def main():
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # Windows 主控台預設編碼印不出中文
    p = argparse.ArgumentParser()
    p.add_argument("--name", default="suozhang")
    p.add_argument("--analyst", default="所長")
    p.add_argument("--referer", help="嵌入影片的課程頁面網址（Vimeo 僅限嵌入影片必填）")
    p.add_argument("--cookies-from-browser", help="chrome / edge / firefox（課程頁需登入時）")
    p.add_argument("--username", help="Vimeo 帳號信箱（會在終端機另外問密碼）")
    p.add_argument("--local-dir", help="已有影片檔的資料夾，跳過下載")
    p.add_argument("--skip-download", action="store_true")
    p.add_argument("--interval", type=int, default=5, help="每幾秒抽一張影格")
    p.add_argument("--diff-threshold", type=float, default=4.0,
                   help="畫面差異門檻（0-255 平均灰階差），越小保留越多張")
    p.add_argument("--max-height", type=int, default=1080)
    p.add_argument("--whisper-model", default="large-v3")
    args = p.parse_args()

    base = os.path.join("data", "persona", args.name)
    videos_dir = args.local_dir or os.path.join(base, "videos")
    images_dir = os.path.join(base, "images")
    work_dir = os.path.join(base, "_video")
    for d in (base, images_dir, work_dir):
        os.makedirs(d, exist_ok=True)

    urls = read_urls(os.path.join(base, "videos.txt"))
    meta = {}
    if not args.local_dir and not args.skip_download:
        if not urls:
            sys.exit(f"沒有網址：請把影片網址放進 {base}/videos.txt")
        meta = download(urls, videos_dir, args.referer, args.cookies_from_browser,
                        args.username, args.max_height)
    elif os.path.exists(os.path.join(videos_dir, "meta.json")):
        meta = json.load(open(os.path.join(videos_dir, "meta.json"), encoding="utf-8"))

    files = [f for f in sorted(os.listdir(videos_dir)) if f.lower().endswith(VIDEO_EXTS)] \
        if os.path.isdir(videos_dir) else []
    if not files:
        sys.exit(f"{videos_dir} 裡沒有影片檔")
    # 依 videos.txt 的順序排（沒列到的照檔名排在後面）
    rank = {video_id(u): i for i, u in enumerate(urls)}
    files.sort(key=lambda f: (rank.get(os.path.splitext(f)[0], len(rank)), f))

    total_frames = total_chars = 0
    for order, fname in enumerate(files, 1):
        vid = os.path.splitext(fname)[0]
        safe = re.sub(r"[^\w\-]+", "_", vid)
        video = os.path.join(videos_dir, fname)
        title = meta.get(vid, {}).get("title") or vid
        print(f"[{order}/{len(files)}] {title}")
        frames = extract_frames(video, safe, images_dir, args.interval, args.diff_threshold)
        segments = transcribe(video, safe, work_dir, args.whisper_model)
        chars = sum(len(s["text"]) for s in segments)
        print(f"  {len(frames)} frames kept, {len(segments)} segments, {chars:,} chars")
        write_corpus(os.path.join(base, f"video_{order:02d}_{safe}.jsonl"),
                     order, safe, title, args.analyst, frames, segments)
        total_frames += len(frames)
        total_chars += chars

    print(f"\nDone: {len(files)} videos, {total_frames} frames, {total_chars:,} chars of transcript")
    print("下一步：python scripts/distill_persona.py --dry-run")


if __name__ == "__main__":
    main()
