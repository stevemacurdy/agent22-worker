"""
Agent #22 Worker — Clip Cutter Service

Deterministic FFmpeg clip cutting with validated timestamps.
Produces both video (MP4) and audio (MP3) for each quote.
"""

import os
import subprocess
import structlog
from pathlib import Path

from config import config

logger = structlog.get_logger(__name__)


class ClipCutterService:
    def __init__(self):
        self._verify_ffmpeg()

    def _verify_ffmpeg(self):
        result = subprocess.run(
            [config.FFMPEG_PATH, "-version"],
            capture_output=True, text=True, timeout=10,
        )
        if result.returncode != 0:
            raise RuntimeError("FFmpeg not available")

    def _get_video_duration(self, video_path: str) -> float:
        """Get total duration of video in seconds."""
        cmd = [
            config.FFMPEG_PATH.replace("ffmpeg", "ffprobe"),
            "-v", "quiet",
            "-show_entries", "format=duration",
            "-of", "json",
            video_path,
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        import json
        data = json.loads(result.stdout)
        return float(data["format"]["duration"])

    def cut_clip(
        self,
        source_path: str,
        start_sec: float,
        end_sec: float,
        padding_sec: float,
        output_dir: str,
        clip_name: str,
        video_duration: float | None = None,
    ) -> dict:
        """
        Cut a single clip (video + audio).

        Returns:
            {
                "video_path": str | None,
                "audio_path": str | None,
                "cut_start_sec": float,
                "cut_end_sec": float,
                "duration_seconds": float,
                "video_size_bytes": int | None,
                "audio_size_bytes": int | None,
            }
        """
        if video_duration is None:
            video_duration = self._get_video_duration(source_path)

        # Apply padding with bounds checking
        cut_start = max(0, start_sec - padding_sec)
        cut_end = min(video_duration, end_sec + padding_sec)
        duration = cut_end - cut_start

        # Validate duration
        if duration < config.MIN_CLIP_DURATION_SEC:
            logger.warning("clip.too_short", name=clip_name, duration=duration)
            return {"video_path": None, "audio_path": None, "error": "Clip too short"}

        if duration > config.MAX_CLIP_DURATION_SEC:
            logger.warning("clip.capped_duration", name=clip_name, original=duration)
            cut_end = cut_start + config.MAX_CLIP_DURATION_SEC
            duration = config.MAX_CLIP_DURATION_SEC

        os.makedirs(output_dir, exist_ok=True)

        # Safe filename
        safe_name = "".join(c if c.isalnum() or c in " -_" else "" for c in clip_name[:60]).strip().replace(" ", "_")

        video_path = os.path.join(output_dir, f"{safe_name}.mp4")
        audio_path = os.path.join(output_dir, f"{safe_name}.mp3")

        # Cut video
        video_cmd = [
            config.FFMPEG_PATH,
            "-ss", f"{cut_start:.3f}",     # seek BEFORE input (fast)
            "-i", source_path,
            "-t", f"{duration:.3f}",
            "-c:v", "libx264",
            "-c:a", "aac",
            "-preset", "fast",
            "-crf", "23",
            "-movflags", "+faststart",
            "-avoid_negative_ts", "make_zero",
            "-y",
            video_path,
        ]

        logger.info("clip.cutting_video", name=safe_name, start=cut_start, end=cut_end)
        result = subprocess.run(video_cmd, capture_output=True, text=True, timeout=300)

        video_ok = result.returncode == 0 and os.path.exists(video_path)
        if not video_ok:
            logger.error("clip.video_failed", name=safe_name, stderr=result.stderr[:300])
            video_path = None

        # Cut audio
        audio_cmd = [
            config.FFMPEG_PATH,
            "-ss", f"{cut_start:.3f}",
            "-i", source_path,
            "-t", f"{duration:.3f}",
            "-vn",
            "-acodec", "libmp3lame",
            "-ab", "192k",
            "-y",
            audio_path,
        ]

        result = subprocess.run(audio_cmd, capture_output=True, text=True, timeout=120)

        audio_ok = result.returncode == 0 and os.path.exists(audio_path)
        if not audio_ok:
            logger.error("clip.audio_failed", name=safe_name, stderr=result.stderr[:300])
            audio_path = None

        return {
            "video_path": video_path if video_ok else None,
            "audio_path": audio_path if audio_ok else None,
            "cut_start_sec": round(cut_start, 3),
            "cut_end_sec": round(cut_end, 3),
            "duration_seconds": round(duration, 2),
            "video_size_bytes": os.path.getsize(video_path) if video_ok else None,
            "audio_size_bytes": os.path.getsize(audio_path) if audio_ok else None,
        }

    def cut_all_clips(
        self,
        source_path: str,
        quotes: list[dict],
        padding_sec: float,
        output_dir: str,
    ) -> list[dict]:
        """Cut clips for all quotes. Returns list of clip results."""
        video_duration = self._get_video_duration(source_path)
        results = []

        for i, quote in enumerate(quotes):
            clip_name = f"q{i:02d}_{quote.get('category', 'quote')}"
            try:
                clip = self.cut_clip(
                    source_path=source_path,
                    start_sec=quote["start_time_sec"],
                    end_sec=quote["end_time_sec"],
                    padding_sec=padding_sec,
                    output_dir=output_dir,
                    clip_name=clip_name,
                    video_duration=video_duration,
                )
                clip["quote_index"] = i
                results.append(clip)
            except Exception as e:
                logger.error("clip.cut_failed", quote_index=i, error=str(e))
                results.append({
                    "quote_index": i,
                    "video_path": None,
                    "audio_path": None,
                    "error": str(e),
                })

        ok = sum(1 for r in results if r.get("video_path") or r.get("audio_path"))
        logger.info("clip.all_complete", success=ok, total=len(quotes))
        return results
