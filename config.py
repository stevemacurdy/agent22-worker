"""
Agent #22 Worker — Configuration

All secrets come from environment variables. Never hardcoded.
"""

import os
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()


class Config:
    # Supabase (service_role — bypasses RLS for status updates)
    SUPABASE_URL: str = os.environ["SUPABASE_URL"]
    SUPABASE_SERVICE_ROLE_KEY: str = os.environ["SUPABASE_SERVICE_ROLE_KEY"]

    # APIs
    OPENAI_API_KEY: str = os.environ["OPENAI_API_KEY"]
    ANTHROPIC_API_KEY: str = os.environ["ANTHROPIC_API_KEY"]

    # Google OAuth (Web Application credentials — NOT Desktop)
    GOOGLE_CLIENT_ID: str = os.environ["GOOGLE_CLIENT_ID"]
    GOOGLE_CLIENT_SECRET: str = os.environ["GOOGLE_CLIENT_SECRET"]

    # Encryption key for Drive refresh tokens (32-byte hex = 64 hex chars)
    DRIVE_TOKEN_ENCRYPTION_KEY: str = os.environ["DRIVE_TOKEN_ENCRYPTION_KEY"]

    # Sentry
    SENTRY_DSN: str = os.environ.get("SENTRY_DSN", "")

    # Worker identity (for lock tracking)
    WORKER_ID: str = os.environ.get("WORKER_ID", f"worker-{os.getpid()}")

    # Processing limits
    MAX_FILE_SIZE_BYTES: int = int(os.environ.get("MAX_FILE_SIZE_BYTES", str(2 * 1024 * 1024 * 1024)))  # 2GB
    MAX_CLIP_DURATION_SEC: float = float(os.environ.get("MAX_CLIP_DURATION_SEC", "120"))
    MIN_CLIP_DURATION_SEC: float = float(os.environ.get("MIN_CLIP_DURATION_SEC", "3"))
    WHISPER_MAX_FILE_SIZE: int = 25 * 1024 * 1024  # 25MB API limit

    # Polling
    POLL_INTERVAL_SEC: int = int(os.environ.get("POLL_INTERVAL_SEC", "5"))
    STALE_LOCK_MINUTES: int = int(os.environ.get("STALE_LOCK_MINUTES", "120"))

    # Temp storage
    TEMP_DIR: str = os.environ.get("TEMP_DIR", "/tmp/agent22")
    FFMPEG_PATH: str = os.environ.get("FFMPEG_PATH", "ffmpeg")

    @classmethod
    def init_dirs(cls):
        Path(cls.TEMP_DIR).mkdir(parents=True, exist_ok=True)


config = Config()
config.init_dirs()
