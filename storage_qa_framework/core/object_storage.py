"""Помощник для пути данных S3 (шлюз SeaweedFS) с проверкой контрольных сумм."""

from __future__ import annotations

import hashlib
import io
import os
from dataclasses import dataclass
from typing import Any

import boto3
from botocore.config import Config


@dataclass(frozen=True)
class S3Settings:
    endpoint: str
    access_key: str
    secret_key: str
    connect_timeout: float = 5.0
    read_timeout: float = 30.0
    max_attempts: int = 10


class S3Client:
    def __init__(self, settings: S3Settings) -> None:
        self.settings = settings
        self.client: Any = boto3.client(
            "s3",
            endpoint_url=settings.endpoint,
            aws_access_key_id=settings.access_key,
            aws_secret_access_key=settings.secret_key,
            region_name="us-east-1",
            config=Config(
                connect_timeout=settings.connect_timeout,
                read_timeout=settings.read_timeout,
                retries={"max_attempts": settings.max_attempts, "mode": "standard"},
                s3={"addressing_style": "path"},
            ),
        )

    def ensure_bucket(self, bucket: str) -> None:
        existing = {b["Name"] for b in self.client.list_buckets().get("Buckets", [])}
        if bucket not in existing:
            self.client.create_bucket(Bucket=bucket)

    def put_random(self, bucket: str, key: str, size_bytes: int) -> str:
        data = os.urandom(size_bytes)
        self.client.put_object(Bucket=bucket, Key=key, Body=data)
        return hashlib.sha256(data).hexdigest()

    def get_sha256(self, bucket: str, key: str) -> str:
        body = self.client.get_object(Bucket=bucket, Key=key)["Body"]
        digest = hashlib.sha256()
        for chunk in iter(lambda: body.read(1024 * 1024), b""):
            digest.update(chunk)
        return digest.hexdigest()

    def upload_multipart(self, bucket: str, key: str, size_bytes: int, part_mb: int = 5) -> str:
        from boto3.s3.transfer import TransferConfig

        data = os.urandom(size_bytes)
        cfg = TransferConfig(multipart_threshold=part_mb * 1024**2, multipart_chunksize=part_mb * 1024**2)
        self.client.upload_fileobj(io.BytesIO(data), bucket, key, Config=cfg)
        return hashlib.sha256(data).hexdigest()

    def delete_bucket(self, bucket: str) -> None:
        paginator = self.client.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=bucket):
            for obj in page.get("Contents", []):
                self.client.delete_object(Bucket=bucket, Key=obj["Key"])
        self.client.delete_bucket(Bucket=bucket)
