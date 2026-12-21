from uuid import uuid4

import yaml

from app.core.schemas import RuleValidationResult


def validate_rule(rule: str) -> RuleValidationResult:
    try:
        document = yaml.safe_load(rule)
    except yaml.YAMLError:
        document = None
    detection = document.get("detection") if isinstance(document, dict) else None
    condition = detection.get("condition") if isinstance(detection, dict) else None
    if isinstance(condition, str) and condition.strip() and isinstance(detection.get(condition), dict) and detection[condition]:
        status = "needs_review"
        recommendation = "Проверить правило на лабораторных событиях."
        notes = ["Проверена только структура простого условия. Сопоставление с событиями не выполнялось."]
    else:
        status = "rejected"
        recommendation = "Проверить YAML и ссылку condition на непустую выборку."
        notes = ["Поддерживается одно именованное условие."]

    return RuleValidationResult(
        rule_id=f"validation-{uuid4().hex[:8]}",
        status=status,
        matched_events=None,
        false_positive_notes=notes,
        recommendation=recommendation,
    )
