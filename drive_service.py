"""
Agent #22 Worker — Google Drive Service

Per-company Drive access using encrypted OAuth tokens.
Handles token refresh automatically.
"""

import io
import hashlib
import structlog
from typing import Optional

from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload

from config import config
from crypto_utils import decrypt_refresh_token, encrypt_refresh_token

logger = structlog.get_logger(__name__)

VIDEO_MIME_TYPES = [
    "video/mp4", "video/quicktime", "video/x-msvideo",
    "video/webm", "video/x-matroska", "video/3gpp",
    "audio/mpeg", "audio/wav", "audio/x-m4a", "audio/mp4",
]


class DriveService:
    """
    Per-company Google Drive access.

    Each call requires company_id to load the correct credentials.
    Token refresh is handled transparently and persisted.
    """

    def __init__(self, supabase_client):
        self.supabase = supabase_client

    def _get_credentials(self, company_id: str) -> tuple[Credentials, dict]:
        """Load and decrypt credentials for a company."""
        result = self.supabase.table("company_drive_connections") \
            .select("*") \
            .eq("company_id", company_id) \
            .eq("is_active", True) \
            .single() \
            .execute()

        conn = result.data
        if not conn:
            raise ValueError(f"No active Drive connection for company {company_id}")

        refresh_token = decrypt_refresh_token(conn["encrypted_refresh_token"])

        creds = Credentials(
            token=conn.get("access_token"),
            refresh_token=refresh_token,
            client_id=config.GOOGLE_CLIENT_ID,
            client_secret=config.GOOGLE_CLIENT_SECRET,
            token_uri="https://oauth2.googleapis.com/token",
        )

        # Refresh if expired
        if not creds.valid:
            from google.auth.transport.requests import Request
            creds.refresh(Request())

            # Persist the refreshed access token + re-encrypt if refresh token changed
            update_data = {
                "access_token": creds.token,
                "token_expires_at": creds.expiry.isoformat() if creds.expiry else None,
            }

            if creds.refresh_token and creds.refresh_token != refresh_token:
                update_data["encrypted_refresh_token"] = encrypt_refresh_token(creds.refresh_token)

            self.supabase.table("company_drive_connections") \
                .update(update_data) \
                .eq("company_id", company_id) \
                .execute()

            logger.info("drive.token_refreshed", company_id=company_id)

        return creds, conn

    def _build_service(self, company_id: str):
        creds, conn = self._get_credentials(company_id)
        return build("drive", "v3", credentials=creds), conn

    def list_video_files(self, company_id: str, folder_id: str) -> list[dict]:
        """List video/audio files in a Drive folder."""
        service, _ = self._build_service(company_id)

        mime_query = " or ".join([f"mimeType='{mt}'" for mt in VIDEO_MIME_TYPES])
        query = f"'{folder_id}' in parents and ({mime_query}) and trashed=false"

        results = service.files().list(
            q=query,
            fields="files(id, name, mimeType, size, md5Checksum, createdTime)",
            orderBy="name",
            pageSize=100,
        ).execute()

        files = results.get("files", [])
        logger.info("drive.listed_files", company_id=company_id, folder_id=folder_id, count=len(files))
        return files

    def get_file_info(self, company_id: str, file_id: str) -> dict:
        """Get metadata for a specific file."""
        service, _ = self._build_service(company_id)
        return service.files().get(
            fileId=file_id,
            fields="id, name, mimeType, size, md5Checksum",
        ).execute()

    def download_file(self, company_id: str, file_id: str, output_path: str) -> str:
        """Download a file and compute SHA-256 checksum. Returns checksum."""
        service, _ = self._build_service(company_id)

        request = service.files().get_media(fileId=file_id)
        sha256 = hashlib.sha256()

        with io.FileIO(output_path, "wb") as fh:
            downloader = MediaIoBaseDownload(fh, request, chunksize=10 * 1024 * 1024)
            done = False
            while not done:
                status, done = downloader.next_chunk()
                if status:
                    logger.info(
                        "drive.downloading",
                        company_id=company_id,
                        file_id=file_id,
                        progress=f"{int(status.progress() * 100)}%",
                    )

        # Compute checksum
        with open(output_path, "rb") as f:
            for chunk in iter(lambda: f.read(8192), b""):
                sha256.update(chunk)

        checksum = sha256.hexdigest()
        logger.info("drive.downloaded", company_id=company_id, file_id=file_id, checksum=checksum[:16])
        return checksum
