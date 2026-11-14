"""Build the hash-only inventory of the local, Git-ignored research corpus."""
from __future__ import annotations
import hashlib,json,subprocess
from pathlib import Path
ROOT=Path(__file__).resolve().parents[2]
OUTPUT=ROOT/"docs/research/historical-corpus-inventory.json"
SCOPES=("ml/artifacts","ml/reports","ml/experiments/v0_3_4/frozen_candidate_manifest.yaml")
def digest(path:Path)->str:
 value=hashlib.sha256()
 with path.open("rb") as stream:
  for block in iter(lambda:stream.read(1024*1024),b""):value.update(block)
 return value.hexdigest()
def build()->dict:
 process=subprocess.run(["git","ls-files","-z","--others","--ignored","--exclude-standard","--",*SCOPES],cwd=ROOT,capture_output=True,check=True)
 paths=sorted(item.decode("utf-8") for item in process.stdout.split(b"\0") if item and (ROOT/item.decode("utf-8")).is_file())
 files=[{"path":path,"sha256":digest(ROOT/path),"size":(ROOT/path).stat().st_size,"tracked":False,"distribution_status":"not_approved_for_automatic_git_inclusion"} for path in paths]
 return {"schema_version":"filin_historical_corpus_manifest_v1","digest_basis":"sha256_file_bytes","source":"verified_local_ignored_corpus","file_count":len(files),"distribution_ready":False,"files":files}
def main()->int:
 OUTPUT.write_text(json.dumps(build(),ensure_ascii=False,indent=2)+"\n",encoding="utf-8",newline="\n");print(OUTPUT.relative_to(ROOT).as_posix());return 0
if __name__=="__main__":raise SystemExit(main())
