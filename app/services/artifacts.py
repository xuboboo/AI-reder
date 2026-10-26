from __future__ import annotations

import asyncio
import hashlib
import json
import os
import platform
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urljoin, urlparse

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.metrics import ARTIFACT_VERIFICATIONS
from app.models import ArtifactStatus, ArtifactVerification, SoftwareLibraryItem, TaskRecord
from app.services.normalization import normalize_name
from app.services.url_safety import PublicNetworkTransport, assert_post_connect_safe, ensure_safe_source_url
from app.timeutil import utcnow


def public_artifact_metadata(value: dict[str, object] | None) -> dict[str, object]:
    metadata = dict(value or {})
    metadata.pop("storage_path", None)
    return metadata


def _safe_filename(url: str, content_disposition: str | None) -> str:
    value = ""
    if content_disposition:
        match = re.search(r"filename\*?=(?:UTF-8''|\")?([^\";]+)", content_disposition, re.I)
        if match:
            value = unquote(match.group(1).strip().strip('"'))
    value = value or unquote(Path(urlparse(url).path).name) or "artifact.bin"
    value = re.sub(r"[^0-9A-Za-z._()\-\u4e00-\u9fff]+", "_", value)[:240]
    return value or "artifact.bin"


async def _download(settings: Settings, url: str, destination: Path) -> tuple[str, int, str | None, str]:
    current = url
    timeout = httpx.Timeout(settings.artifact_timeout_seconds)
    limits = httpx.Limits(max_connections=4, max_keepalive_connections=2)
    transport = PublicNetworkTransport(limits=limits, allow_private_networks=settings.allow_private_source_urls)
    async with httpx.AsyncClient(timeout=timeout, transport=transport, trust_env=False, follow_redirects=False, headers={"User-Agent": settings.user_agent}) as client:
        for _ in range(6):
            await ensure_safe_source_url(current, allowed_ports=set(settings.artifact_allowed_ports), allow_private_networks=settings.allow_private_source_urls)
            async with client.stream("GET", current) as response:
                await assert_post_connect_safe(current, allow_private_networks=settings.allow_private_source_urls)
                if response.status_code in {301, 302, 303, 307, 308}:
                    location = response.headers.get("location")
                    if not location:
                        response.raise_for_status()
                    current = urljoin(str(response.url), location)
                    continue
                response.raise_for_status()
                filename = _safe_filename(current, response.headers.get("content-disposition"))
                expected_length = int(response.headers.get("content-length") or 0)
                if expected_length > settings.artifact_max_bytes:
                    raise ValueError("安装包超过允许的最大体积")
                digest = hashlib.sha256()
                total = 0
                with destination.open("wb") as handle:
                    async for chunk in response.aiter_bytes(1024 * 1024):
                        total += len(chunk)
                        if total > settings.artifact_max_bytes:
                            raise ValueError("安装包下载过程中超过允许的最大体积")
                        digest.update(chunk)
                        handle.write(chunk)
                return digest.hexdigest(), total, response.headers.get("content-type"), filename
    raise ValueError("安装包重定向次数过多")


def _windows_signature(path: Path) -> dict[str, object]:
    if platform.system().lower() != "windows":
        return {"signature_status": "unsupported_platform"}
    quoted = str(path).replace("'", "''")
    script = f"""
$signature = Get-AuthenticodeSignature -LiteralPath '{quoted}'
$version = (Get-Item -LiteralPath '{quoted}').VersionInfo
[pscustomobject]@{{
  Status = [string]$signature.Status
  StatusMessage = [string]$signature.StatusMessage
  SignerSubject = if ($signature.SignerCertificate) {{ [string]$signature.SignerCertificate.Subject }} else {{ $null }}
  Thumbprint = if ($signature.SignerCertificate) {{ [string]$signature.SignerCertificate.Thumbprint }} else {{ $null }}
  FileVersion = [string]$version.FileVersion
  ProductName = [string]$version.ProductName
  CompanyName = [string]$version.CompanyName
}} | ConvertTo-Json -Compress
"""
    result = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script], capture_output=True, text=True, timeout=45, check=False)
    if result.returncode != 0:
        return {"signature_status": "verification_error", "signature_error": result.stderr[-2000:]}
    try:
        data = json.loads(result.stdout.strip() or "{}")
    except json.JSONDecodeError:
        return {"signature_status": "verification_error", "signature_error": result.stdout[-2000:]}
    return {
        "signature_status": str(data.get("Status") or "Unknown"),
        "signature_message": data.get("StatusMessage"),
        "signer_subject": data.get("SignerSubject"),
        "certificate_thumbprint": data.get("Thumbprint"),
        "file_version": data.get("FileVersion"),
        "product_name": data.get("ProductName"),
        "company_name": data.get("CompanyName"),
    }


async def process_artifact_task(session: AsyncSession, task: TaskRecord, settings: Settings | None = None) -> dict[str, object]:
    settings = settings or get_settings()
    artifact = await session.get(ArtifactVerification, str(task.payload_json["artifact_id"]))
    if artifact is None:
        raise ValueError("制品验证记录不存在")
    artifact.status = ArtifactStatus.DOWNLOADING
    artifact.task_id = task.id
    artifact.started_at = utcnow()
    await session.commit()

    workdir = settings.artifact_dir / artifact.id
    workdir.mkdir(parents=True, exist_ok=True)
    temp_path = workdir / "download.tmp"
    final_path: Path | None = None
    try:
        sha256, size, content_type, filename = await _download(settings, artifact.url, temp_path)
        final_path = workdir / filename
        os.replace(temp_path, final_path)
        signature = await asyncio.to_thread(_windows_signature, final_path)
        artifact.filename = filename
        artifact.sha256 = sha256
        artifact.size_bytes = size
        artifact.content_type = content_type
        artifact.signature_status = str(signature.get("signature_status") or "unknown")
        artifact.signer_subject = signature.get("signer_subject") or None
        artifact.certificate_thumbprint = signature.get("certificate_thumbprint") or None
        artifact.file_version = signature.get("file_version") or None
        artifact.product_name = signature.get("product_name") or None
        artifact.metadata_json = {**signature, "storage_path": str(final_path), "platform": platform.system()}
        if artifact.expected_sha256 and artifact.expected_sha256.casefold() != sha256.casefold():
            artifact.status = ArtifactStatus.FAILED
            artifact.error = "SHA-256 与期望值不一致"
        else:
            item = await session.get(SoftwareLibraryItem, artifact.library_item_id) if artifact.library_item_id else None
            company = str(signature.get("company_name") or signature.get("signer_subject") or "")
            artifact.publisher_match = None if not item or not item.publisher or not company else normalize_name(item.publisher) in normalize_name(company) or normalize_name(company) in normalize_name(item.publisher)
            artifact.status = ArtifactStatus.VERIFIED
            artifact.error = None
        artifact.finished_at = utcnow()
        ARTIFACT_VERIFICATIONS.labels(artifact.status.value).inc()
        await session.commit()
        return {
            "artifact_id": artifact.id,
            "status": artifact.status.value,
            "sha256": sha256,
            "size_bytes": size,
            "signature_status": artifact.signature_status,
            "signer_subject": artifact.signer_subject,
            "publisher_match": artifact.publisher_match,
        }
    except Exception as exc:
        artifact.status = ArtifactStatus.FAILED
        artifact.error = str(exc)[:8000]
        artifact.finished_at = utcnow()
        ARTIFACT_VERIFICATIONS.labels("failed").inc()
        await session.commit()
        for path in (temp_path, final_path):
            if path is None:
                continue
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        try:
            workdir.rmdir()
        except OSError:
            pass
        raise
