#!/bin/bash
# Generate the AES-256-GCM encryption key for Drive tokens
# Run once, store the output in your worker's DRIVE_TOKEN_ENCRYPTION_KEY env var

echo "=== Agent #22: Generating Encryption Key ==="
echo ""
KEY=$(openssl rand -hex 32)
echo "DRIVE_TOKEN_ENCRYPTION_KEY=${KEY}"
echo ""
echo "Add this to your worker environment variables."
echo "NEVER commit this key to git."
echo "NEVER store this key in the database."
echo "Store it ONLY in your worker's env vars (Railway/Fly secrets)."
