"""
Agent #22 Worker — Transcription Service

Whisper API with:
- Automatic audio extraction (FFmpeg)
- Chunking for files > 25MB
- Retry with backoff
- Cost tracking
"""

import os
import json
import subprocess
import structlog
from pathlib import Path
from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception_type
from openai import OpenAI, APITimeoutError, APIConnectionError

from config import config

logger = structlog.get_logger(__name__)

# Whisper pricing: $0.006 per minute
WHISPER_COST_PER_MINUTE = 0.006


class TranscriptionService:
    def __init__(self):
        self.client = OpenAI(api_key=config.OPENAI_API_KEY)

    def extract_audio(self, video_path: str) -> str:
        """Extract audio from video as 16kHz mono MP3. Returns audio path."""
        audio_path = os.path.join(
            config.TEMP_DIR,
            Path(video_path).stem + "_audio.mp3"
        )

        cmd = [
            config.FFMPEG_PATH,
            "-i", video_path,
            "-vn",
            "-acodec", "libmp3lame",
            "-ab", "64k",
            "-ar", "16000",
            "-ac", "1",
            "-y",
            audio_path,
        ]

        result = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
        if result.returncode != 0:
            raise RuntimeError(f"FFmpeg audio extraction failed: {result.stderr[:500]}")

        size_mb = os.path.getsize(audio_path) / (1024 * 1024)
        logger.info("transcription.audio_extracted", path=audio_path, size_mb=f"{size_mb:.1f}")
        return audio_path

    def get_duration(self, audio_path: str) -> float:
        """Get audio duration in seconds using FFprobe."""
        cmd = [
            config.FFMPEG_PATH.replace("ffmpeg", "ffprobe"),
            "-v", "quiet",
            "-show_entries", "format=duration",
            "-of", "json",
            audio_path,
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if result.returncode != 0:
            raise RuntimeError("ffprobe failed")
        data = json.loads(result.stdout)
        return float(data["format"]["duration"])

    def split_audio(self, audio_path: str, chunk_seconds: int = 600) -> list[str]:
        """Split audio into chunks if > 25MB."""
        if os.path.getsize(audio_path) <= config.WHISPER_MAX_FILE_SIZE:
            return [audio_path]

        duration = self.get_duration(audio_path)
        chunks = []
        start = 0.0
        idx = 0

        while start < duration:
            chunk_path = os.path.join(
                config.TEMP_DIR,
                f"{Path(audio_path).stem}_chunk{idx:03d}.mp3"
            )
            cmd = [
                config.FFMPEG_PATH,
                "-i", audio_path,
                "-ss", str(start),
                "-t", str(chunk_seconds),
                "-acodec", "libmp3lame",
                "-ab", "64k",
                "-y",
                chunk_path,
            ]
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
            if result.returncode != 0:
                raise RuntimeError(f"Failed to split chunk {idx}")
            chunks.append(chunk_path)
            start += chunk_seconds
            idx += 1

        logger.info("transcription.audio_split", chunks=len(chunks))
        return chunks

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=2, min=2, max=30),
        retry=retry_if_exception_type((APITimeoutError, APIConnectionError)),
    )
    def _transcribe_chunk(self, audio_path: str) -> dict:
        """Transcribe a single audio chunk via Whisper API."""
        with open(audio_path, "rb") as f:
            response = self.client.audio.transcriptions.create(
                model="whisper-1",
                file=f,
                response_format="verbose_json",
                timestamp_granularities=["segment"],
                language="en",
            )
        return response

    def transcribe(self, video_path: str) -> dict:
        """
        Full transcription pipeline.

        Returns:
            {
                "segments": [{"id": int, "start": float, "end": float, "text": str}],
                "full_text": str,
                "duration_sec": float,
                "cost_usd": float
            }
        """
        # Extract audio
        audio_path = self.extract_audio(video_path)
        duration = self.get_duration(audio_path)

        # Split if needed
        chunks = self.split_audio(audio_path)

        # Transcribe each chunk
        all_segments = []
        chunk_duration = 600

        for i, chunk_path in enumerate(chunks):
            offset = i * chunk_duration if len(chunks) > 1 else 0
            logger.info("transcription.chunk_start", chunk=i + 1, total=len(chunks))

            response = self._transcribe_chunk(chunk_path)

            for seg in response.segments:
                all_segments.append({
                    "id": len(all_segments),
                    "start": round(seg["start"] + offset, 2),
                    "end": round(seg["end"] + offset, 2),
                    "text": seg["text"].strip(),
                })

        full_text = " ".join(s["text"] for s in all_segments)
        cost = (duration / 60.0) * WHISPER_COST_PER_MINUTE

        logger.info(
            "transcription.complete",
            segments=len(all_segments),
            duration_sec=round(duration, 1),
            cost_usd=round(cost, 4),
        )

        # Cleanup temp audio files
        for chunk_path in chunks:
            if os.path.exists(chunk_path) and chunk_path != audio_path:
                os.remove(chunk_path)
        if os.path.exists(audio_path):
            os.remove(audio_path)

        return {
            "segments": all_segments,
            "full_text": full_text,
            "duration_sec": round(duration, 2),
            "cost_usd": round(cost, 4),
        }
