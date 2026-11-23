"""Almacén clave-valor con expiración para el estado OAuth del conector MCP.

En Lambda se usa DynamoDB (tabla ``MCP_OAUTH_TABLE``, clave ``PK``, TTL en ``ttl``);
en tests y en local sin tabla, un diccionario en memoria. Las claves de tokens y
códigos son el SHA-256 del valor: la tabla nunca guarda el secreto en claro.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from typing import Any, Protocol


def hash_secreto(valor: str) -> str:
    return hashlib.sha256(valor.encode()).hexdigest()


class Store(Protocol):
    def put(self, clave: str, datos: dict[str, Any], ttl_segundos: int | None) -> None: ...
    def get(self, clave: str) -> dict[str, Any] | None: ...
    def pop(self, clave: str) -> dict[str, Any] | None:
        """Lee y borra de forma atómica (uso único: códigos, solicitudes, refresh)."""
    def delete(self, clave: str) -> None: ...


class MemoryStore:
    def __init__(self) -> None:
        self._datos: dict[str, tuple[dict[str, Any], float | None]] = {}

    def put(self, clave: str, datos: dict[str, Any], ttl_segundos: int | None) -> None:
        vence = time.time() + ttl_segundos if ttl_segundos else None
        self._datos[clave] = (json.loads(json.dumps(datos)), vence)

    def get(self, clave: str) -> dict[str, Any] | None:
        item = self._datos.get(clave)
        if not item:
            return None
        datos, vence = item
        if vence is not None and vence < time.time():
            self._datos.pop(clave, None)
            return None
        return datos

    def pop(self, clave: str) -> dict[str, Any] | None:
        datos = self.get(clave)
        self._datos.pop(clave, None)
        return datos

    def delete(self, clave: str) -> None:
        self._datos.pop(clave, None)


class DynamoStore:
    def __init__(self, tabla: str, region: str | None = None) -> None:
        import boto3

        self._tabla = boto3.resource(
            "dynamodb", region_name=region or os.environ.get("REGION") or os.environ.get("AWS_REGION")
        ).Table(tabla)

    @staticmethod
    def _vigente(item: dict[str, Any] | None) -> dict[str, Any] | None:
        # El TTL de DynamoDB borra con atraso (hasta horas): se valida aquí también.
        if not item:
            return None
        ttl = item.get("ttl")
        if ttl is not None and int(ttl) < time.time():
            return None
        return json.loads(item["datos"])

    def put(self, clave: str, datos: dict[str, Any], ttl_segundos: int | None) -> None:
        item: dict[str, Any] = {"PK": clave, "datos": json.dumps(datos)}
        if ttl_segundos:
            item["ttl"] = int(time.time()) + ttl_segundos
        self._tabla.put_item(Item=item)

    def get(self, clave: str) -> dict[str, Any] | None:
        return self._vigente(self._tabla.get_item(Key={"PK": clave}, ConsistentRead=True).get("Item"))

    def pop(self, clave: str) -> dict[str, Any] | None:
        resp = self._tabla.delete_item(Key={"PK": clave}, ReturnValues="ALL_OLD")
        return self._vigente(resp.get("Attributes"))

    def delete(self, clave: str) -> None:
        self._tabla.delete_item(Key={"PK": clave})


def store_desde_entorno() -> Store:
    tabla = os.environ.get("MCP_OAUTH_TABLE", "").strip()
    return DynamoStore(tabla) if tabla else MemoryStore()
