"""Process-local object storage for the evaluation gate only.

The gate imports a bundle and replays it inside one short-lived process; nothing
it stores must outlive that process. It is never selected by deployment settings:
only the gate composition passes it as the storage factory.
"""

from __future__ import annotations

from app.domain.external.object_storage import BoundedObjectBytes, ObjectNotFoundError


class InMemoryObjectStorage:
    """Both the storage client (init/shutdown) and the ObjectStoragePort."""

    def __init__(self) -> None:
        self._objects: dict[str, bytes] = {}

    async def init(self) -> None:
        return None

    async def shutdown(self) -> None:
        self._objects.clear()

    async def put_bytes(self, key: str, data: bytes) -> None:
        self._objects[key] = bytes(data)

    async def get_bytes(self, key: str) -> bytes:
        try:
            return self._objects[key]
        except KeyError as error:
            raise ObjectNotFoundError("object_not_found") from error

    async def get_bounded_bytes(self, key: str, limit: int, *, observed=None) -> BoundedObjectBytes:
        if type(limit) is not int or not 1 <= limit <= 8388608:
            raise ValueError("invalid_object_read_limit")
        data = await self.get_bytes(key)
        chunk = data[: limit + 1]
        if observed is not None:
            observed(0, chunk)
        return BoundedObjectBytes(data=chunk[:limit], truncated=len(chunk) > limit)

    async def delete_bytes(self, key: str) -> None:
        self._objects.pop(key, None)

    async def presigned_get_url(self, key: str, expires_seconds: int = 604800) -> str | None:
        return None


__all__ = ["InMemoryObjectStorage"]
