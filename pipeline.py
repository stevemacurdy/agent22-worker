"""
Agent #22 Worker — Pipeline Orchestrator

Polls Supabase for queued jobs and runs the full pipeline:
Download → Transcribe → Extract Quotes → Cut Clips → Upload → Update Status

Uses FOR UPDATE SKIP LOCKED for safe concurrent workers.
"""

import os
import sys
import time
import json
import shutil
import signal
import traceback
from pathlib import Path
from datetime import datetime, timezone

import structlog
import sentry_sdk
from supabase import create_client

from config import config
from drive_service import DriveService
from transcription_service import TranscriptionService
from quote_extractor import QuoteExtractorService
from clip_cutter import ClipCutterService

# ── Logging ──────────────────────────────────────────────────────────
structlog.configure(
    processors=[
        structlog.stdlib.add_log_level,
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.processors.JSONRenderer(),
    ],
)
logger = structlog.get_logger("agent22.worker")

# ── Sentry ───────────────────────────────────────────────────────────
if config.SENTRY_DSN:
    sentry_sdk.init(
        dsn=config.SENTRY_DSN,
        traces_sample_rate=0.1,
        environment=os.environ.get("ENVIRONMENT", "production"),
    )

# ── Globals ──────────────────────────────────────────────────────────
running = True


def handle_shutdown(signum, frame):
    global running
    logger.info("worker.shutdown_signal", signal=signum)
    running = False


signal.signal(signal.SIGTERM, handle_shutdown)
signal.signal(signal.SIGINT, handle_shutdown)


class PipelineWorker:
    def __init__(self):
        self.supabase = create_client(config.SUPABASE_URL, config.SUPABASE_SERVICE_ROLE_KEY)
        self.drive = DriveService(self.supabase)
        self.transcriber = TranscriptionService()
        self.extractor = QuoteExtractorService()
        self.cutter = ClipCutterService()
        logger.info("worker.initialized", worker_id=config.WORKER_ID)

    # ── Job Queue ────────────────────────────────────────────────────

    def claim_next_job(self) -> dict | None:
        """
        Atomically claim the next queued job using FOR UPDATE SKIP LOCKED.
        Returns the job dict or None if no jobs available.
        """
        now = datetime.now(timezone.utc).isoformat()

        # Use RPC for atomic claim (FOR UPDATE SKIP LOCKED isn't directly supported by the client)
        result = self.supabase.rpc("claim_media_job", {
            "p_worker_id": config.WORKER_ID,
            "p_now": now,
        }).execute()

        if result.data and len(result.data) > 0:
            job = result.data[0]
            logger.info("worker.job_claimed", job_id=job["id"], company_id=job["company_id"])
            return job

        return None

    def update_job(self, job_id: str, **kwargs):
        """Update job fields."""
        kwargs["updated_at"] = datetime.now(timezone.utc).isoformat()
        self.supabase.table("media_jobs").update(kwargs).eq("id", job_id).execute()

    def update_file(self, file_id: str, **kwargs):
        kwargs["updated_at"] = datetime.now(timezone.utc).isoformat()
        self.supabase.table("media_files").update(kwargs).eq("id", file_id).execute()

    def audit_log(self, company_id: str, action: str, **details):
        self.supabase.table("media_audit_logs").insert({
            "company_id": company_id,
            "action": action,
            "details": {k: v for k, v in details.items() if v is not None},
        }).execute()

    # ── Pipeline ─────────────────────────────────────────────────────

    def process_job(self, job: dict):
        """Run the full pipeline for a job."""
        job_id = job["id"]
        company_id = job["company_id"]

        try:
            self.audit_log(company_id, "job_started", job_id=job_id)
            self.update_job(job_id, status="processing", started_at=datetime.now(timezone.utc).isoformat())

            # Step 1: Resolve files
            files_to_process = self._resolve_files(job)

            if not files_to_process:
                self.update_job(job_id, status="failed", progress_message="No video files found")
                self.audit_log(company_id, "job_failed", job_id=job_id, reason="no_files")
                return

            self.update_job(job_id, total_files=len(files_to_process))

            # Step 2: Create file records
            file_records = self._create_file_records(job_id, company_id, files_to_process)

            # Step 3: Process each file
            completed = 0
            failed = 0

            for i, (file_record, drive_file) in enumerate(zip(file_records, files_to_process)):
                try:
                    pct = int((i / len(file_records)) * 100)
                    self.update_job(
                        job_id,
                        progress_pct=pct,
                        progress_message=f"Processing {i + 1}/{len(file_records)}: {drive_file['name']}",
                    )

                    self._process_file(job, file_record, drive_file)
                    completed += 1

                except Exception as e:
                    failed += 1
                    logger.error(
                        "worker.file_failed",
                        job_id=job_id,
                        file_id=file_record["id"],
                        error=str(e),
                    )
                    sentry_sdk.capture_exception(e, extras={
                        "job_id": job_id,
                        "company_id": company_id,
                        "file_id": file_record["id"],
                    })
                    self.update_file(
                        file_record["id"],
                        status="failed",
                        error_message=str(e)[:500],
                    )

                self.update_job(job_id, completed_files=completed, failed_files=failed)

            # Step 4: Finalize
            final_status = "completed" if failed == 0 else ("partial" if completed > 0 else "failed")
            total_cost = self._compute_total_cost(job_id)

            self.update_job(
                job_id,
                status=final_status,
                progress_pct=100,
                progress_message=f"Done. {completed} files processed, {failed} failed.",
                completed_files=completed,
                failed_files=failed,
                actual_cost_usd=total_cost,
                completed_at=datetime.now(timezone.utc).isoformat(),
                locked_by=None,
                locked_at=None,
            )
            self.audit_log(company_id, f"job_{final_status}", job_id=job_id, completed=completed, failed=failed)

            logger.info(
                "worker.job_complete",
                job_id=job_id,
                status=final_status,
                completed=completed,
                failed=failed,
                cost_usd=total_cost,
            )

        except Exception as e:
            logger.error("worker.job_error", job_id=job_id, error=str(e))
            sentry_sdk.capture_exception(e, extras={"job_id": job_id, "company_id": company_id})
            self.update_job(
                job_id,
                status="failed",
                progress_message=f"Fatal error: {str(e)[:200]}",
                completed_at=datetime.now(timezone.utc).isoformat(),
                locked_by=None,
                locked_at=None,
            )
            self.audit_log(company_id, "job_failed", job_id=job_id, error=str(e)[:200])

    def _resolve_files(self, job: dict) -> list[dict]:
        """Get list of Drive files to process."""
        company_id = job["company_id"]

        if job.get("drive_folder_id"):
            return self.drive.list_video_files(company_id, job["drive_folder_id"])
        elif job.get("drive_file_ids"):
            files = []
            for fid in job["drive_file_ids"]:
                try:
                    info = self.drive.get_file_info(company_id, fid)
                    files.append(info)
                except Exception as e:
                    logger.warning("worker.file_not_found", file_id=fid, error=str(e))
            return files
        return []

    def _create_file_records(self, job_id: str, company_id: str, drive_files: list[dict]) -> list[dict]:
        """Create media_files records in DB."""
        records = []
        for df in drive_files:
            result = self.supabase.table("media_files").upsert(
                {
                    "job_id": job_id,
                    "company_id": company_id,
                    "drive_file_id": df["id"],
                    "file_name": df["name"],
                    "file_mime_type": df.get("mimeType"),
                    "file_size_bytes": int(df.get("size", 0)),
                    "status": "pending",
                },
                on_conflict="job_id,drive_file_id",
            ).execute()
            records.append(result.data[0])
        return records

    def _process_file(self, job: dict, file_record: dict, drive_file: dict):
        """Process a single file through the full pipeline."""
        job_id = job["id"]
        company_id = job["company_id"]
        file_id = file_record["id"]
        file_name = drive_file["name"]

        # Temp dir for this file's work
        work_dir = os.path.join(config.TEMP_DIR, job_id, file_id)
        os.makedirs(work_dir, exist_ok=True)
        local_path = os.path.join(work_dir, file_name)

        try:
            # ── Download ─────────────────────────────────────────
            self.update_file(file_id, status="downloading", download_started_at=datetime.now(timezone.utc).isoformat())

            # Check for idempotency — same file already processed?
            checksum = self.drive.download_file(company_id, drive_file["id"], local_path)
            self.update_file(file_id, file_checksum_sha256=checksum, download_completed_at=datetime.now(timezone.utc).isoformat())

            # Check if this exact file was already processed
            existing = self.supabase.table("media_files") \
                .select("id") \
                .eq("company_id", company_id) \
                .eq("file_checksum_sha256", checksum) \
                .eq("status", "completed") \
                .neq("id", file_id) \
                .limit(1) \
                .execute()

            if existing.data:
                logger.info("worker.file_already_processed", file_id=file_id, checksum=checksum[:16])
                self.update_file(
                    file_id,
                    status="completed",
                    error_message="Skipped — identical file already processed",
                    processed_at=datetime.now(timezone.utc).isoformat(),
                )
                return

            self.audit_log(company_id, "file_accessed", job_id=job_id, file_id=file_id)

            # Size check
            file_size = os.path.getsize(local_path)
            if file_size > config.MAX_FILE_SIZE_BYTES:
                raise ValueError(f"File too large ({file_size / 1e9:.1f}GB). Max is {config.MAX_FILE_SIZE_BYTES / 1e9:.0f}GB.")

            # ── Transcribe ───────────────────────────────────────
            self.update_file(file_id, status="transcribing", transcription_started_at=datetime.now(timezone.utc).isoformat())

            transcript_result = self.transcriber.transcribe(local_path)

            self.update_file(
                file_id,
                transcript_text=transcript_result["full_text"],
                transcript_segments=transcript_result["segments"],
                transcript_duration_sec=transcript_result["duration_sec"],
                whisper_cost_usd=transcript_result["cost_usd"],
                transcription_completed_at=datetime.now(timezone.utc).isoformat(),
            )
            self.audit_log(company_id, "file_transcribed", job_id=job_id, file_id=file_id)

            # ── Extract Quotes ───────────────────────────────────
            self.update_file(file_id, status="extracting_quotes", extraction_started_at=datetime.now(timezone.utc).isoformat())

            extraction_result = self.extractor.extract_quotes(
                segments=transcript_result["segments"],
                criteria=job["quote_criteria"],
                max_quotes=job["max_quotes_per_file"],
                context=job.get("context_notes"),
            )

            # Store quotes in DB
            quote_records = []
            for q in extraction_result["quotes"]:
                result = self.supabase.table("media_quotes").insert({
                    "file_id": file_id,
                    "job_id": job_id,
                    "company_id": company_id,
                    **q,
                    "claude_cost_usd": extraction_result["cost_usd"] / max(len(extraction_result["quotes"]), 1),
                }).execute()
                quote_records.append(result.data[0])

            self.update_file(file_id, extraction_completed_at=datetime.now(timezone.utc).isoformat())

            # ── Cut Clips ────────────────────────────────────────
            self.update_file(file_id, status="cutting_clips", clipping_started_at=datetime.now(timezone.utc).isoformat())

            clip_output_dir = os.path.join(work_dir, "clips")
            clip_results = self.cutter.cut_all_clips(
                source_path=local_path,
                quotes=extraction_result["quotes"],
                padding_sec=job["clip_padding_seconds"],
                output_dir=clip_output_dir,
            )

            # ── Upload Clips to Supabase Storage ─────────────────
            self.update_file(file_id, status="uploading_clips")

            storage_prefix = f"{company_id}/{job_id}/{file_id}"

            for clip_result, quote_record in zip(clip_results, quote_records):
                for clip_type, local_clip_path, mime in [
                    ("video", clip_result.get("video_path"), "video/mp4"),
                    ("audio", clip_result.get("audio_path"), "audio/mpeg"),
                ]:
                    if not local_clip_path or not os.path.exists(local_clip_path):
                        continue

                    clip_filename = os.path.basename(local_clip_path)
                    storage_path = f"{storage_prefix}/{clip_filename}"

                    # Upload to Supabase Storage
                    with open(local_clip_path, "rb") as f:
                        self.supabase.storage.from_("media-clips").upload(
                            path=storage_path,
                            file=f.read(),
                            file_options={"content-type": mime},
                        )

                    # Record in DB
                    self.supabase.table("media_clips").insert({
                        "quote_id": quote_record["id"],
                        "file_id": file_id,
                        "job_id": job_id,
                        "company_id": company_id,
                        "clip_type": clip_type,
                        "storage_path": storage_path,
                        "file_name": clip_filename,
                        "file_size_bytes": os.path.getsize(local_clip_path),
                        "duration_seconds": clip_result.get("duration_seconds", 0),
                        "mime_type": mime,
                        "cut_start_sec": clip_result.get("cut_start_sec", 0),
                        "cut_end_sec": clip_result.get("cut_end_sec", 0),
                    }).execute()

                    self.audit_log(company_id, "clip_generated", job_id=job_id, file_id=file_id, clip_type=clip_type)

            # ── Done ─────────────────────────────────────────────
            self.update_file(
                file_id,
                status="completed",
                clipping_completed_at=datetime.now(timezone.utc).isoformat(),
                processed_at=datetime.now(timezone.utc).isoformat(),
            )

        finally:
            # Cleanup temp files for this file
            if os.path.exists(work_dir):
                shutil.rmtree(work_dir, ignore_errors=True)

    def _compute_total_cost(self, job_id: str) -> float:
        """Sum up all costs for a job."""
        files = self.supabase.table("media_files") \
            .select("whisper_cost_usd") \
            .eq("job_id", job_id) \
            .execute()

        quotes = self.supabase.table("media_quotes") \
            .select("claude_cost_usd") \
            .eq("job_id", job_id) \
            .execute()

        whisper_total = sum(f.get("whisper_cost_usd", 0) or 0 for f in files.data)
        claude_total = sum(q.get("claude_cost_usd", 0) or 0 for q in quotes.data)

        return round(whisper_total + claude_total, 4)

    # ── Stale Lock Cleanup ───────────────────────────────────────

    def cleanup_stale_locks(self):
        """Requeue jobs stuck in processing for too long."""
        self.supabase.rpc("cleanup_stale_media_jobs").execute()

    # ── Main Loop ────────────────────────────────────────────────

    def run(self):
        """Main polling loop."""
        logger.info("worker.starting", worker_id=config.WORKER_ID)
        cleanup_counter = 0

        while running:
            try:
                job = self.claim_next_job()

                if job:
                    self.process_job(job)
                else:
                    time.sleep(config.POLL_INTERVAL_SEC)

                # Cleanup stale locks every ~5 minutes
                cleanup_counter += 1
                if cleanup_counter >= 60:
                    self.cleanup_stale_locks()
                    cleanup_counter = 0

            except Exception as e:
                logger.error("worker.loop_error", error=str(e))
                sentry_sdk.capture_exception(e)
                time.sleep(10)

        logger.info("worker.stopped")


# ── Supabase RPC: claim_media_job ────────────────────────────────
# This SQL function must be created in Supabase for atomic job claiming:
#
# CREATE OR REPLACE FUNCTION claim_media_job(p_worker_id TEXT, p_now TIMESTAMPTZ)
# RETURNS SETOF media_jobs AS $$
# BEGIN
#   RETURN QUERY
#   UPDATE media_jobs
#   SET
#     status = 'processing',
#     locked_by = p_worker_id,
#     locked_at = p_now,
#     updated_at = p_now
#   WHERE id = (
#     SELECT id FROM media_jobs
#     WHERE status = 'queued'
#     ORDER BY created_at ASC
#     LIMIT 1
#     FOR UPDATE SKIP LOCKED
#   )
#   RETURNING *;
# END;
# $$ LANGUAGE plpgsql SECURITY DEFINER;


if __name__ == "__main__":
    worker = PipelineWorker()
    worker.run()
