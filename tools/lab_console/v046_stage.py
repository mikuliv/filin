"""Архив v0.4.6 от 64e1d59. Исторический запуск сам закрывал ручную проверку."""

from pathlib import Path

from tools.lab_console.historical_campaigns import archive_status

REPORT = Path(__file__).resolve().parents[2] / "ml/reports/v0_4_6"


def main() -> int:
    return archive_status(REPORT)


if __name__ == "__main__":
    raise SystemExit(main())
