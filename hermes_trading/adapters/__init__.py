"""Data adapters. Each exposes `async def fetch(...) -> dict` carrying a
`schema_version` field. A payload that fails schema validation raises
SchemaError, which halts the loop."""

__all__ = ["SchemaError"]


class SchemaError(RuntimeError):
    """Adapter payload failed schema validation - halt the loop."""
