import yaml
from uuid import uuid4

from app.core.schemas import IncidentCard, SigmaRuleDraft
from app.sigma.templates import DEFAULT_LOGSOURCE, title_for_class


class SigmaGenerator:
    def generate(self, incident: IncidentCard) -> SigmaRuleDraft:
        rule_id = f"filin-{incident.incident_id}-{uuid4().hex[:6]}"
        title = title_for_class(incident.prediction.class_name)
        event = incident.event
        selection = {"FilinClass": incident.prediction.class_name}
        for field, value in (("DestinationIp", event.destination_ip), ("DestinationPort", event.destination_port),
                             ("Protocol", event.protocol)):
            if value is not None:
                selection[field] = value
        rule = yaml.safe_dump({
            "title": title, "id": rule_id, "status": "experimental",
            "description": "Черновик правила подготовлен по карточке инцидента Филин.",
            "logsource": DEFAULT_LOGSOURCE,
            "detection": {"selection": selection, "condition": "selection"},
            "falsepositives": ["Требуется проверка на лабораторном стенде"],
            "level": incident.risk_level,
        }, allow_unicode=True, sort_keys=False)
        return SigmaRuleDraft(
            rule_id=rule_id,
            title=title,
            rule=rule,
            note="Sigma-правило является кандидатом и требует проверки на тестовом стенде перед применением.",
        )
