"""Сохранённый интерфейс аудита v0.3.9 с тем же TTL."""
if __package__:
    from .v0310_contamination_audit import audit
else:
    from v0310_contamination_audit import audit

__all__ = ["audit"]
