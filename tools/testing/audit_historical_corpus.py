"""Verify the optional historical corpus against its hash-only inventory."""
from __future__ import annotations
import argparse,hashlib,json
from pathlib import Path
ROOT=Path(__file__).resolve().parents[2]
MANIFEST="docs/research/historical-corpus-inventory.json"
def sha256(path:Path)->str:
 value=hashlib.sha256()
 with path.open("rb") as stream:
  for block in iter(lambda:stream.read(1024*1024),b""):value.update(block)
 return value.hexdigest()
def audit(root:Path=ROOT)->dict:
 registry=json.loads((root/MANIFEST).read_text(encoding="utf-8"));missing=[];mismatched=[]
 for row in registry["files"]:
  target=root/row["path"]
  if not target.is_file():missing.append(row["path"])
  elif sha256(target)!=row["sha256"]:mismatched.append(row["path"])
 complete=not missing and not mismatched and len(registry["files"])==registry["file_count"]
 return {"schema_version":"filin_historical_corpus_audit_v1","status":"REPRODUCIBLE" if complete else "NOT_REPRODUCIBLE","external_corpus_required":True,"expected_count":registry["file_count"],"missing_count":len(missing),"hash_mismatch_count":len(mismatched),"missing":missing,"hash_mismatches":mismatched,"distribution_ready":registry["distribution_ready"]}
def main()->int:
 parser=argparse.ArgumentParser(description=__doc__);parser.add_argument("--root",type=Path,default=ROOT);parser.add_argument("--require-full-corpus",action="store_true");parser.add_argument("--details",action="store_true")
 args=parser.parse_args();payload=audit(args.root);shown=payload if args.details else {key:value for key,value in payload.items() if key not in {"missing","hash_mismatches"}};print(json.dumps(shown,ensure_ascii=False,indent=2));return 1 if args.require_full_corpus and payload["status"]!="REPRODUCIBLE" else 0
if __name__=="__main__":raise SystemExit(main())
