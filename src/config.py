"""Application settings loaded from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    database_url: str
    storage_dir: Path
    jwt_secret_key: str
    jwt_algorithm: str
    jwt_expire_minutes: int
    max_pdfs_per_workspace: int
    max_images_per_workspace: int
    max_pdf_bytes: int
    max_image_bytes: int
    cookie_secure: bool


def get_settings() -> Settings:
    return Settings(
        database_url=os.getenv("DATABASE_URL", "sqlite:///./out/practice_desk.db"),
        storage_dir=Path(os.getenv("STORAGE_DIR", "./out/storage")),
        jwt_secret_key=os.getenv(
            "JWT_SECRET_KEY", "dev-insecure-secret-change-in-production-min32"
        ),
        jwt_algorithm=os.getenv("JWT_ALGORITHM", "HS256"),
        jwt_expire_minutes=int(os.getenv("JWT_EXPIRE_MINUTES", "480")),
        max_pdfs_per_workspace=int(os.getenv("MAX_PDFS_PER_WORKSPACE", "50")),
        max_images_per_workspace=int(os.getenv("MAX_IMAGES_PER_WORKSPACE", "50")),
        max_pdf_bytes=int(os.getenv("MAX_PDF_BYTES", str(20 * 1024 * 1024))),
        max_image_bytes=int(os.getenv("MAX_IMAGE_BYTES", str(10 * 1024 * 1024))),
        cookie_secure=os.getenv("COOKIE_SECURE", "false").lower() == "true",
    )
