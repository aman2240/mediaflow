import os
import uuid
import subprocess
import asyncio
import logging
import mimetypes
import re
from pathlib import Path
from contextlib import asynccontextmanager
from concurrent.futures import ThreadPoolExecutor

import httpx
import yt_dlp
from fastapi import FastAPI, BackgroundTasks, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import JSONResponse, FileResponse
from pydantic import BaseModel, validator



# ── Logging ───────────────────────────────────────────────────────────────────
logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s  %(levelname)s  %(message)s")
log = logging.getLogger(__name__)

# ── Directories ───────────────────────────────────────────────────────────────
BASE_DIR   = Path(__file__).parent
UPLOAD_DIR = BASE_DIR / "uploads"
OUTPUT_DIR = BASE_DIR / "outputs"
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

# ── Thread-pool for blocking I/O & subprocesses ───────────────────────────────
executor = ThreadPoolExecutor(max_workers=4)

# ── Job store (in-memory) ─────────────────────────────────────────────────────
jobs: dict[str, dict] = {}

# ── Platforms supported by yt-dlp ─────────────────────────────────────────────
YTDLP_DOMAINS = (
    "youtube.com", "youtu.be",
    "vimeo.com",
    "dailymotion.com",
    "twitter.com", "x.com",
    "instagram.com",
    "facebook.com", "fb.watch",
    "tiktok.com",
    "twitch.tv",
)

def is_ytdlp_url(url: str) -> bool:
    """Return True if the URL belongs to a platform yt-dlp can handle."""
    return any(d in url.lower() for d in YTDLP_DOMAINS)


# ── Lifespan ──────────────────────────────────────────────────────────────────
@asynccontextmanager
async def lifespan(app: FastAPI):
    log.info("🚀  MediaFlow API starting …")
    yield
    log.info("🛑  MediaFlow API shutting down …")
    executor.shutdown(wait=False)


app = FastAPI(title="MediaFlow API", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173",
        "https://mediaflow-frontend.onrender.com"],
    allow_methods=["*"],
    allow_headers=["*"],
)

app.mount("/outputs", StaticFiles(directory=str(OUTPUT_DIR)), name="outputs")


# ── Schemas ───────────────────────────────────────────────────────────────────
ALLOWED_OPERATIONS = {"thumbnail", "compress", "extract_audio"}

class ProcessRequest(BaseModel):
    url: str
    operation: str

    @validator("url")
    def validate_url(cls, v):
        v = v.strip()
        if not re.match(r"^https?://", v, re.I):
            raise ValueError("URL must start with http:// or https://")
        return v

    @validator("operation")
    def validate_operation(cls, v):
        if v not in ALLOWED_OPERATIONS:
            raise ValueError(f"operation must be one of {ALLOWED_OPERATIONS}")
        return v


# ── Constants ─────────────────────────────────────────────────────────────────
DOWNLOAD_TIMEOUT  = 120         # seconds (longer for yt-dlp)
FFMPEG_TIMEOUT    = 120         # seconds
MAX_DOWNLOAD_SIZE = 500_000_000 # 500 MB


# ── Download helpers ──────────────────────────────────────────────────────────

def _download_ytdlp(url: str, dest: Path, job_id: str) -> None:
    """Download via yt-dlp with live progress updates."""

    def _progress_hook(d):
        if d["status"] == "downloading":
            total   = d.get("total_bytes") or d.get("total_bytes_estimate", 0)
            downloaded = d.get("downloaded_bytes", 0)
            if total:
                pct = min(int(downloaded / total * 40), 40)
                jobs[job_id]["progress"] = pct
                jobs[job_id]["stage"]    = "downloading"
        elif d["status"] == "finished":
            jobs[job_id]["progress"] = 42
            jobs[job_id]["stage"]    = "downloading"

    ydl_opts = {
        # Download best mp4, or best video+audio merged into mp4
        "format": "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
        "outtmpl": str(dest),           # exact output path
        "merge_output_format": "mp4",
        "progress_hooks": [_progress_hook],
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 30,
        # Limit file size
        "max_filesize": MAX_DOWNLOAD_SIZE,
    }

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)
        log.info("yt-dlp downloaded: %s", info.get("title", url))


def _download_direct(url: str, dest: Path, job_id: str) -> None:
    """Stream-download a direct media URL via httpx."""
    with httpx.Client(follow_redirects=True, timeout=DOWNLOAD_TIMEOUT) as client:
        with client.stream("GET", url) as resp:
            resp.raise_for_status()

            content_type = resp.headers.get("content-type", "")
            if content_type and not any(t in content_type for t in
                                        ("video", "audio", "octet-stream", "mpeg", "mp4")):
                raise ValueError(f"Unsupported content-type: {content_type}")

            total = int(resp.headers.get("content-length", 0))
            if total > MAX_DOWNLOAD_SIZE:
                raise ValueError("File too large (> 500 MB)")

            downloaded = 0
            with open(dest, "wb") as fh:
                for chunk in resp.iter_bytes(chunk_size=1 << 16):
                    fh.write(chunk)
                    downloaded += len(chunk)
                    if total:
                        pct = min(int(downloaded / total * 40), 40)
                        jobs[job_id]["progress"] = pct
                        jobs[job_id]["stage"]    = "downloading"


async def download_media(url: str, dest: Path, job_id: str) -> None:
    """Choose the right downloader and run it in the thread-pool."""
    loop = asyncio.get_event_loop()

    if is_ytdlp_url(url):
        log.info("Using yt-dlp for: %s", url)
        jobs[job_id]["stage"] = "downloading (yt-dlp)"
        await loop.run_in_executor(executor, _download_ytdlp, url, dest, job_id)
    else:
        log.info("Using direct download for: %s", url)
        await loop.run_in_executor(executor, _download_direct, url, dest, job_id)

# ---self ping
import asyncio
import httpx

async def self_ping():
    """Ping self every 10 minutes to prevent Render sleep."""
    await asyncio.sleep(60)  # wait 1 min after startup
    while True:
        try:
            async with httpx.AsyncClient() as client:
                await client.get(
                    "https://mediaflow-backend.onrender.com/health",
                    timeout=10
                )
            log.info("Self-ping successful")
        except Exception as e:
            log.warning("Self-ping failed: %s", e)
        await asyncio.sleep(600)  # ping every 10 minutes

@asynccontextmanager
async def lifespan(app: FastAPI):
    log.info("🚀  MediaFlow API starting …")
    asyncio.create_task(self_ping())   # ← add this line
    yield
    log.info("🛑  MediaFlow API shutting down …")
    executor.shutdown(wait=False)

# ── FFmpeg helpers ────────────────────────────────────────────────────────────

def _probe_duration(path: Path) -> float:
    """Return duration in seconds using ffprobe (0 if unknown)."""
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error",
             "-show_entries", "format=duration",
             "-of", "default=noprint_wrappers=1:nokey=1",
             str(path)],
            capture_output=True, text=True, timeout=10
        )
        return float(r.stdout.strip() or 0)
    except Exception:
        return 0.0


def _run_ffmpeg(args: list[str], timeout: int = FFMPEG_TIMEOUT) -> subprocess.CompletedProcess:
    """Run ffmpeg via subprocess with timeout; raise on non-zero exit."""
    log.info("FFmpeg: %s", " ".join(args))
    result = subprocess.run(
        args,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if result.returncode != 0:
        raise RuntimeError(f"FFmpeg error:\n{result.stderr[-2000:]}")
    return result


def _process_sync(operation: str, input_path: Path,
                  output_path: Path, job_id: str) -> None:
    """Blocking FFmpeg work — runs inside the thread-pool."""
    jobs[job_id]["progress"] = 45
    jobs[job_id]["stage"]    = "processing"

    if operation == "thumbnail":
        duration = _probe_duration(input_path)
        seek = min(2.0, duration * 0.1) if duration > 0 else 2.0
        _run_ffmpeg([
            "ffmpeg", "-y",
            "-ss", str(seek),
            "-i", str(input_path),
            "-vframes", "1",
            "-q:v", "2",
            str(output_path),
        ])

    elif operation == "compress":
        _run_ffmpeg([
            "ffmpeg", "-y",
            "-i", str(input_path),
            "-vcodec", "libx264",
            "-crf", "28",
            "-preset", "fast",
            "-acodec", "aac",
            "-b:a", "128k",
            "-movflags", "+faststart",
            str(output_path),
        ])

    elif operation == "extract_audio":
        _run_ffmpeg([
            "ffmpeg", "-y",
            "-i", str(input_path),
            "-vn",
            "-acodec", "libmp3lame",
            "-q:a", "4",
            str(output_path),
        ])

    jobs[job_id]["progress"] = 90
    jobs[job_id]["stage"]    = "finalizing"


# ── Main pipeline ─────────────────────────────────────────────────────────────

async def _full_pipeline(job_id: str, url: str, operation: str) -> None:
    """End-to-end pipeline; updates job dict throughout."""
    ext_map = {"thumbnail": ".jpg", "compress": ".mp4", "extract_audio": ".mp3"}
    suffix  = ext_map[operation]
    uid     = uuid.uuid4().hex

    # yt-dlp always saves as .mp4; direct URLs keep their extension
    if is_ytdlp_url(url):
        in_path = UPLOAD_DIR / f"{uid}_input.mp4"
    else:
        raw_ext = Path(url.split("?")[0]).suffix or ".mp4"
        in_path = UPLOAD_DIR / f"{uid}_input{raw_ext}"

    out_path = OUTPUT_DIR / f"{uid}_output{suffix}"

    try:
        # 1 — download
        jobs[job_id].update({"stage": "downloading", "progress": 5})
        await download_media(url, in_path, job_id)
        log.info("Downloaded → %s (%.1f MB)",
                 in_path, in_path.stat().st_size / 1e6)

        # 2 — ffmpeg
        loop = asyncio.get_event_loop()
        await loop.run_in_executor(
            executor,
            _process_sync, operation, in_path, out_path, job_id
        )

        # 3 — done
        output_url = f"/outputs/{out_path.name}"
        jobs[job_id].update({
            "status":   "success",
            "stage":    "done",
            "progress": 100,
            "output":   output_url,
            "filename": out_path.name,
        })
        log.info("Job %s done → %s", job_id, output_url)

    except subprocess.TimeoutExpired:
        jobs[job_id].update({"status": "error",
                             "message": "FFmpeg timed out (file too long?)"})
    except yt_dlp.utils.DownloadError as e:
        # Clean up yt-dlp error messages for the user
        msg = str(e)
        if "Sign in" in msg or "age" in msg.lower():
            msg = "This video requires sign-in or is age-restricted."
        elif "Private" in msg or "private" in msg:
            msg = "This video is private."
        elif "copyright" in msg.lower():
            msg = "This video is unavailable due to copyright."
        else:
            msg = f"Could not download video: {msg[:200]}"
        jobs[job_id].update({"status": "error", "message": msg})
    except httpx.HTTPStatusError as e:
        jobs[job_id].update({"status": "error",
                             "message": f"Download failed: HTTP {e.response.status_code}"})
    except Exception as e:
        log.exception("Job %s failed", job_id)
        jobs[job_id].update({"status": "error", "message": str(e)})
    finally:
        try:
            in_path.unlink(missing_ok=True)
        except Exception:
            pass


# ── Routes ────────────────────────────────────────────────────────────────────

@app.post("/process")
async def process_media(req: ProcessRequest, background_tasks: BackgroundTasks):
    job_id = uuid.uuid4().hex
    jobs[job_id] = {
        "status":   "pending",
        "stage":    "queued",
        "progress": 0,
        "output":   None,
        "message":  None,
    }
    background_tasks.add_task(_full_pipeline, job_id, req.url, req.operation)
    return {"status": "accepted", "job_id": job_id}


@app.get("/status/{job_id}")
async def get_status(job_id: str):
    if job_id not in jobs:
        raise HTTPException(status_code=404, detail="Job not found")
    return jobs[job_id]


@app.get("/download/{filename}")
async def download_file(filename: str):
    path = OUTPUT_DIR / filename
    if not path.exists():
        raise HTTPException(status_code=404, detail="File not found")
    media_type, _ = mimetypes.guess_type(str(path))
    return FileResponse(str(path),
                        media_type=media_type or "application/octet-stream",
                        filename=filename)


@app.get("/health")
async def health():
    return {"status": "ok"}