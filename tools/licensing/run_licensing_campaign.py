"""Run deterministic positive and destructive-negative licensing scenarios in temporary copies."""
from __future__ import annotations
import json,tempfile
from pathlib import Path
from .common import ROOT,canonical_sha256,dump,load,tracked

from .validate_dependency_licenses import validate as validate_dependencies
from .validate_distribution_profiles import EXPECTED, FORBIDDEN, validate as validate_profiles

DEPENDENCIES = "docs/licensing/python-dependencies-resolved.json"


def positives()->list[dict]:
    manifest=load("licensing/repository-license-manifest.json"); profiles=[load(f"distribution/profiles/{x}.json") for x in ("source-core","laboratory-source","offline-third-party-bundle","model-package","dataset-package")]
    checks=[
      ("history_processed",(ROOT/"docs/licensing/git-authorship.json").is_file()),
      ("provenance_complete",{r["path"] for r in load("docs/licensing/file-provenance-audit.json")["files"]} == set(tracked())),
      ("manifest_zero_unassigned",manifest["summary"]["unassigned_file_count"]==0),
      ("manifest_zero_unknown",manifest["summary"]["unknown_license_file_count"]==0),
      ("manifest_zero_review",manifest["summary"]["review_required_file_count"]==0),
      ("source_core_approved",profiles[0]["status"]=="approved"),("laboratory_source_approved",profiles[1]["status"]=="approved"),
      ("offline_bundle_not_approved",profiles[2]["status"]=="not_approved"),("model_separate",profiles[3]["status"]=="separate_license_required"),("dataset_separate",profiles[4]["status"]=="separate_license_required"),
      ("mpl_exact",canonical_sha256(ROOT,"LICENSE")=="3f3d9e0024b1921b067d6f7f88deb4a60cbe7a78e76c64e3f1d7fc3b779b9d04"),
      ("cc_exact",canonical_sha256(ROOT,"LICENSES/CC-BY-4.0.txt")=="9ba9550ad48438d0836ddab3da480b3b69ffa0aac7b7878b5a0039e7ab429411"),
      ("source_no_images",profiles[0]["contains_images"] is False),("lab_no_images",profiles[1]["contains_images"] is False),
      ("sbom_repository",(ROOT/"sbom/repository.spdx.json").is_file()),("sbom_python",(ROOT/"sbom/python-environment.spdx.json").is_file()),("sbom_containers",(ROOT/"sbom/container-declarations.spdx.json").is_file()),
      ("dco_future_only","не применяется задним числом" in (ROOT/"CONTRIBUTING.md").read_text(encoding="utf-8")),
      ("trademark_scope","не предоставляются автоматически" in (ROOT/"TRADEMARKS.md").read_text(encoding="utf-8")),
      ("suricata_excluded","Suricata" in (ROOT/"docs/licensing/container-distribution-policy.md").read_text(encoding="utf-8")),
    ]
    # Per-type coverage turns the policy into independently reported scenarios.
    extensions=[".py",".js",".css",".html",".json",".yaml",".yml",".md",".txt",".sha256",".conf",""]
    for ext in extensions:
      subset=[x for x in manifest["files"] if Path(x["path"]).suffix==ext]
      checks.append(("assigned_type_"+(ext or "no_extension"),bool(subset) and all(x["license_expression"] for x in subset)))
    required_packages={"jinja2","fastapi","uvicorn","pydantic","pyyaml","pandas","scikit-learn","joblib","requests"}
    present={x["name"] for x in load("docs/licensing/python-dependencies-resolved.json")["packages"]}
    checks.extend(("dependency_"+x,x in present) for x in sorted(required_packages))
    for package in load(DEPENDENCIES)["packages"]:
        name = package["name"]
        checks.append((f"metadata:{name}:{package['version']}", bool(package["version"] and package.get("license_evidence"))
                       and package.get("license_expression") not in {None, "", "NOASSERTION"}
                       and package.get("review_required") is False))
    return [{"id": i, "name": name, "passed": bool(ok)} for i, (name, ok) in enumerate(checks, 1)]


def negatives() -> list[dict]:
    results = []
    with tempfile.TemporaryDirectory(prefix="filin-license-negative-") as tmp:
        root = Path(tmp)
        for name in [DEPENDENCIES, *(f"distribution/profiles/{p}.json" for p in EXPECTED)]:
            target = root / name
            target.parent.mkdir(exist_ok=True, parents=True)
            target.write_bytes((ROOT / name).read_bytes())
        if validate_dependencies(root) or validate_profiles(root):
            raise ValueError("invalid licensing control fixture")

        def exercise(path, value, validate, expected, label):
            original = path.read_bytes()
            try:
                path.write_text(json.dumps(value), encoding="utf-8")
                changed = json.loads(path.read_bytes()) != json.loads(original)
                errors = validate(root)
                results.append({"id": len(results) + 1, "name": label,
                                "expected_code": expected["code"],
                                "detected_codes": [error["code"] for error in errors],
                                "passed": changed and errors == [expected],
                                "temporary_copy": path.is_relative_to(root),
                                "violation_created": changed})
            finally:
                path.write_bytes(original)

        path = root / DEPENDENCIES
        control = json.loads(path.read_bytes())
        for index, package in enumerate(control["packages"]):
            for field, value, error in (("license_expression", "NOASSERTION", "unknown_python_license"),
                                       ("review_required", True, "python_dependency_review_required")):
                changed = json.loads(path.read_bytes())
                changed["packages"][index][field] = value
                exercise(path, changed, validate_dependencies, {"code": error, "package": package["name"]},
                         f"dependency:{package['name']}:{package['version']}:{field}")

        for profile, status in EXPECTED.items():
            path = root / "distribution/profiles" / (profile + ".json")
            payload = json.loads(path.read_bytes())
            exercise(path, {**payload, "release_ready": status != "approved"}, validate_profiles,
                     {"code": "distribution_profile_readiness_invalid", "profile": profile},
                     f"profile:{profile}:release_ready")
            if status == "approved" or profile == "source-public":
                for item in sorted(FORBIDDEN):
                    value = [p for p in payload["excludes"] if p != item]
                    exercise(path, {**payload, "excludes": value}, validate_profiles,
                             {"code": "approved_profile_exclusion_missing", "profile": profile},
                             f"profile:{profile}:without:{item}")
    return results


def main() -> int:
    positive = positives()
    inputs = [ROOT / DEPENDENCIES, *(ROOT / f"distribution/profiles/{p}.json" for p in EXPECTED)]
    original = {p: p.read_bytes() for p in inputs}
    negative = negatives()
    changed = any(p.read_bytes() != original[p] for p in inputs)

    def summary(cases):
        return {"count": len(cases), "passed": sum(x["passed"] for x in cases), "scenarios": cases}

    payload = {"schema_version": "filin_licensing_campaign_v1",
               "positive": summary(positive), "negative": summary(negative),
               "main_worktree_mutated_by_negative_campaign": changed}
    dump("docs/licensing/licensing-campaign-results.json", payload)
    print(json.dumps({key: payload[key]["passed"] for key in ("positive", "negative")}))
    return 0 if (not changed and all(x["passed"] for x in positive + negative)
                 and len(positive) >= 70 and len(negative) >= 100) else 1


if __name__=="__main__":raise SystemExit(main())
