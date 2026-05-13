import os
import uuid
import subprocess
import yt_dlp
import json
import re
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse, FileResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
import urllib.request

# ================= CONFIG =================
OUTPUT_DIR = "/tmp/output"
os.makedirs(OUTPUT_DIR, exist_ok=True)

import glob
import time

# Fungsi untuk membersihkan file lama saat aplikasi start
def cleanup_old_files():
    now = time.time()
    cutoff = now - (24 * 60 * 60) # Hapus file lebih tua dari 24 jam
    
    # Cari semua file mp4 di output dir
    for filepath in glob.glob(os.path.join(OUTPUT_DIR, "*.mp4")):
        if os.path.isfile(filepath) and os.path.getmtime(filepath) < cutoff:
            try:
                os.remove(filepath)
                print(f"🧹 Removed old file: {filepath}")
            except:
                pass

# Jalankan saat script dimulai
cleanup_old_files()

app = FastAPI(title="Gemini-Assisted Clipper")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# ================= UTILS =================
def to_seconds(t):
    try:
        parts = t.split(":")
        if len(parts) == 2:
            m, s = map(int, parts)
            return m * 60 + s
        elif len(parts) == 3:
            h, m, s = map(int, parts)
            return h * 3600 + m * 60 + s
    except:
        return 0
    return 0

def format_time(seconds):
    m = int(seconds // 60)
    s = int(seconds % 60)
    return f"{m:02d}:{s:02d}"

# ================= DOWNLOAD & TRANSCRIPT =================
def get_video_info(url):
    """Mengambil info video dan transkrip tanpa download full video dulu"""
    ydl_opts = {
        'skip_download': True,
        'writeautomaticsub': True,
        'writesubtitles': True,
        'subtitlesformat': 'vtt',
        'quiet': True,
        'no_warnings': True,
        'extractor_args': {'youtube': {'player_client': ['web']}},
    }
    
    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
            if not info:
                return None
            
            # Ambil transkrip jika ada
            transcript_text = ""
            if 'automatic_captions' in info and info['automatic_captions']:
                # Prioritaskan bahasa Indonesia atau Inggris
                lang = 'id' if 'id' in info['automatic_captions'] else 'en'
                if lang in info['automatic_captions']:
                    subs = info['automatic_captions'][lang]
                    sub_url = subs[0]['url']
                    try:
                        response = urllib.request.urlopen(sub_url)
                        data = response.read().decode('utf-8', errors='ignore')
                        # Bersihkan tag VTT/SRT sederhana menjadi teks polos
                        transcript_text = re.sub(r'<[^>]+>', '', data)
                        transcript_text = re.sub(r'\d+\n\d{2}:\d{2}:\d{2}.\d+ --> \d{2}:\d{2}:\d{2}.\d+\n', '', transcript_text)
                        transcript_text = re.sub(r'\n\n+', '\n', transcript_text).strip()
                    except Exception as e:
                        print(f"Error fetching subs: {e}")
                        transcript_text = "Transkrip gagal diambil."
            
            return {
                "title": info.get('title', 'Unknown Title'),
                "duration": info.get('duration', 0),
                "thumbnail": info.get('thumbnail', ''),
                "transcript": transcript_text[:4000] # Batasi karakter agar prompt tidak terlalu panjang
            }
    except Exception as e:
        print(f"Error getting info: {e}")
        return None

def download_and_cut(url, start_sec, end_sec):
    # Nama file unik untuk clip hasil akhir
    clip_filename = f"clip_{uuid.uuid4()}.mp4"
    clip_path = os.path.join(OUTPUT_DIR, clip_filename)
    
    # Nama file unik untuk video sumber sementara
    temp_filename = f"temp_{uuid.uuid4()}.mp4"
    temp_path = os.path.join(OUTPUT_DIR, temp_filename)
    
    ydl_opts = {
        'format': 'best[height<=720]/best', # Download max 720p agar cepat
        'outtmpl': temp_path,
        'quiet': True,
        'no_warnings': True,
        'extractor_args': {'youtube': {'player_client': ['android']}}, # Android client lebih stabil
    }
    
    try:
        # 1. Download Video Utuh
        print(f"⬇️ Downloading source video to {temp_filename}...")
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            ydl.download([url])
        
        if not os.path.exists(temp_path):
            raise Exception("Download file tidak ditemukan.")
            
        # 2. Potong Video menggunakan FFmpeg
        print(f"✂️ Cutting video from {start_sec}s to {end_sec}s...")
        duration = end_sec - start_sec
        
        cmd = [
            "ffmpeg", "-y",
            "-ss", str(start_sec),
            "-i", temp_path,
            "-t", str(duration),
            "-c:v", "libx264",
            "-preset", "ultrafast", # Proses cepat
            "-crf", "23",
            "-c:a", "aac",
            "-movflags", "+faststart", # Agar bisa streaming/play langsung
            clip_path
        ]
        
        result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        
        if result.returncode != 0:
            print(f"FFmpeg Error: {result.stderr.decode()}")
            raise Exception("Gagal memotong video dengan FFmpeg.")

        # Cek apakah file clip berhasil dibuat
        if not os.path.exists(clip_path) or os.path.getsize(clip_path) < 1000:
            raise Exception("File clip kosong atau rusak.")
            
        return f"/video/{clip_filename}"

    except Exception as e:
        print(f"❌ Error dalam proses: {e}")
        # Jika gagal, pastikan file clip (jika ada yang korup) dihapus
        if os.path.exists(clip_path):
            os.remove(clip_path)
        return None

    finally:
        # 3. HAPUS FILE SAMPAH (VIDEO SUMBER)
        # Blok 'finally' akan selalu dijalankan, baik sukses maupun gagal
        if os.path.exists(temp_path):
            try:
                os.remove(temp_path)
                print(f"️ Cleaned up temporary file: {temp_filename}")
            except Exception as e:
                print(f"⚠️ Gagal menghapus file temp {temp_filename}: {e}")

# ================= API ENDPOINTS =================

class AnalyzeRequest(BaseModel):
    url: str

@app.post("/get-info")
def get_info(data: AnalyzeRequest):
    info = get_video_info(data.url)
    if not info:
        raise HTTPException(status_code=400, detail="Gagal mengambil info video")
    return info

@app.post("/create-clip")
def create_clip(data: dict):
    url = data.get("url")
    start = data.get("start")
    end = data.get("end")
    
    if isinstance(start, str): start = to_seconds(start)
    if isinstance(end, str): end = to_seconds(end)
    
    if end <= start:
        raise HTTPException(status_code=400, detail="Waktu akhir harus lebih besar dari awal")
        
    clip_url = download_and_cut(url, start, end)
    if not clip_url:
        raise HTTPException(status_code=500, detail="Gagal memproses clip")
        
    return {"clip_url": clip_url}

@app.get("/video/{name}")
def serve_video(name: str):
    path = os.path.join(OUTPUT_DIR, name)
    if not os.path.exists(path):
        return JSONResponse({"error": "Not found"}, status_code=404)
    return FileResponse(path, media_type="video/mp4")

# ================= FRONTEND UI =================
@app.get("/", response_class=HTMLResponse)
def home():
    # Baca file index.html dari folder yang sama
    with open("index.html", "r", encoding="utf-8") as f:
        return f.read()

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=1414, reload=True)