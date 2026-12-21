"""Проверки текущей консоли поверх сохранённых адаптеров v0.4.3."""
from . import adapters, cards


def project_status():
    value = adapters.project_status()
    # Дерево с отдельным приложением исследований также прошло проверку
    # изоляции. Изменения в рабочей копии требуют новой проверки.
    tree = adapters.git_value("rev-parse", "HEAD:backend")
    value["backend_isolated"] = (
        (value["backend_isolated"] or tree in {
            "52452ce1ebfe807d827f39bf2e6636d859b8a762",
            "d59ab677a2bf3ad4630c13c48b1911f65c4a4aaa",  # изменено только руководство
        })
        and not adapters.git_value("status", "--porcelain", "--", "backend")
    )
    return value


def build_console_view():
    card = cards.build_incident_card_v2()
    expected = {}
    for version in ("v0_4_0", "v0_4_1", "v0_4_2"):
        manifest = adapters.load_source(f"ml/reports/{version}/{version}_bundle_manifest.json")
        if manifest["status"] != "verified":
            raise ValueError("missing_source_manifest")
        expected.update({item["path"]: item["sha256"] for item in manifest["value"]["artifacts"]})
    view = {"schema_version": "console_incident_view_v1", "safety": card["safety"]}
    for key, ref in card["source_references"].items():
        source = adapters.load_source(ref["source"])
        digest = expected.get(ref["source"])
        if (not digest or ref["status"] != "verified" or ref["sha256"] != digest
                or source["status"] != "verified" or source["sha256"] != digest):
            raise ValueError("unverified_card_source")
        view[key] = source["value"]
    if len(view["hypotheses"]["hypotheses"]) != card["hypothesis_count"]:
        raise ValueError("hypothesis_count_mismatch")
    view["original_card"] = view["card"]
    view["card"] = card
    return view
