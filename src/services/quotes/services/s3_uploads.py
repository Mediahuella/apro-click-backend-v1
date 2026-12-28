"""Archivos que sube el cliente directo a S3 (comprobantes y órdenes de compra).

El navegador sube con un formulario prefirmado porque la Lambda no acepta más de
6 MB por petición; después el backend verifica que el archivo llegó y que su
contenido es lo que dice ser.
"""
from __future__ import annotations

import os
import re
from typing import Any

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

MAX_BYTES = 10 * 1024 * 1024
_UPLOAD_TTL = 600
_LINK_TTL = 300

#: Tipos admitidos → (extensión, firma con que empieza el archivo).
TIPOS: dict[str, tuple[str, bytes]] = {
    "application/pdf": ("pdf", b"%PDF"),
    "image/jpeg": ("jpg", b"\xff\xd8\xff"),
    "image/png": ("png", b"\x89PNG"),
}


def s3() -> Any:
    # Endpoint regional: con el global, un bucket nuevo responde un redirect
    # que el navegador no sigue en un POST con CORS.
    region = os.environ.get("REGION") or "us-east-2"
    return boto3.client(
        "s3",
        region_name=region,
        endpoint_url=f"https://s3.{region}.amazonaws.com",
        config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"}),
    )


def bucket() -> str:
    name = (os.environ.get("TRANSFER_RECEIPTS_BUCKET") or "").strip()
    if not name:
        raise RuntimeError("TRANSFER_RECEIPTS_BUCKET no está configurado en el entorno")
    return name


def content_type_valido(value: Any) -> str:
    content_type = str(value or "").strip().lower()
    if content_type not in TIPOS:
        raise ValueError("El archivo debe ser PDF, JPG o PNG")
    return content_type


def clean_file_name(value: Any, default: str) -> str:
    """Nombre visible del archivo: sin ruta, comillas ni caracteres de control."""
    base = re.split(r"[\\/]", str(value or ""))[-1]
    return re.sub(r'[\x00-\x1f\x7f"]', "", base).strip()[-200:] or default


def presigned_form(bucket_name: str, key: str, content_type: str) -> dict[str, Any]:
    return s3().generate_presigned_post(
        Bucket=bucket_name,
        Key=key,
        Fields={"Content-Type": content_type},
        Conditions=[
            {"Content-Type": content_type},
            ["content-length-range", 1, MAX_BYTES],
        ],
        ExpiresIn=_UPLOAD_TTL,
    )


def download_url(bucket_name: str, key: str) -> str:
    """URL prefirmada de corta duración, a la que redirigen los links estables."""
    return s3().generate_presigned_url(
        "get_object",
        Params={"Bucket": bucket_name, "Key": key},
        ExpiresIn=_LINK_TTL,
    )


def verify_upload(bucket_name: str, key: str, content_type: str) -> int:
    """Tamaño del archivo subido. ``ValueError`` si falta o no es del tipo."""
    try:
        objeto = s3().get_object(Bucket=bucket_name, Key=key, Range="bytes=0-15")
    except ClientError as e:
        # Sin s3:ListBucket, S3 responde AccessDenied si el objeto no existe.
        if e.response.get("Error", {}).get("Code") in ("NoSuchKey", "AccessDenied"):
            raise ValueError("El archivo aún no se ha subido. Intenta nuevamente.") from e
        raise
    extension, firma = TIPOS[content_type]
    if not objeto["Body"].read().startswith(firma):
        raise ValueError(f"El archivo no es un {extension.upper()} válido")
    return int(objeto["ContentRange"].rsplit("/", 1)[-1])
