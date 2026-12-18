"""Build a self-contained Colab notebook from reviewed synthetic-only files."""
from __future__ import annotations
import base64
import hashlib
import io
import json
from pathlib import Path
import zipfile
import argparse

SOURCE_FILES = (
    "engine/v10_scheduled_retraining.py",
    "engine/v10_model_research.py",
    "engine/v10_optuna_search.py",
    "scripts/v10_colab_checkpoint.py",
)
FIXTURE_FILES = ("research-fixture-v1_features.csv", "research-fixture-v1_manifest.json")
def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()

def build(repo: Path, fixture_dir: Path, requirements: Path, out: Path,
          *, expected_fixture_hashes: dict[str, str]) -> str:
    entries = {name: (repo / name).read_bytes() for name in SOURCE_FILES}
    for name in FIXTURE_FILES:
        b = (fixture_dir / name).read_bytes()
        if digest(b) != expected_fixture_hashes[name]:
            raise ValueError("Fixture hash mismatch: " + name)
        entries["fixture/" + name] = b
    entries["requirements.txt"] = requirements.read_bytes()
    meta = json.loads(entries["fixture/research-fixture-v1_manifest.json"])
    if meta.get("synthetic") is not True or meta.get("data_source_type") != "synthetic":
        raise ValueError("Only trusted synthetic fixture")
    if meta.get("csv_path") != FIXTURE_FILES[0] or meta.get("csv_sha256") != digest(entries["fixture/" + FIXTURE_FILES[0]]):
        raise ValueError("Fixture manifest mismatch")
    hashes = {n: digest(b) for n,b in entries.items()}
    buf = io.BytesIO()
    with zipfile.ZipFile(buf,"w",compression=zipfile.ZIP_DEFLATED) as z:
        for n,b in sorted(entries.items()):
            info = zipfile.ZipInfo(n, date_time=(2026,1,1,0,0,0))
            info.compress_type=zipfile.ZIP_DEFLATED
            z.writestr(info,b)
    payload = buf.getvalue()
    bundle_sha = digest(payload)
    def code(source):
        return {"cell_type":"code","metadata":{},"execution_count":None,"outputs":[],"source":source.splitlines(True)}
    def md(source):
        return {"cell_type":"markdown","metadata":{},"source":source.splitlines(True)}
    setup = '''import base64, hashlib, io, json, os, sys, tempfile, zipfile, subprocess, importlib.metadata
from pathlib import Path
os.umask(0o077)
BUNDLE_SHA = '''+repr(bundle_sha)+'''
EXPECTED = '''+repr(hashes)+'''
payload = base64.b64decode('''+repr(base64.b64encode(payload).decode("ascii"))+''')
assert hashlib.sha256(payload).hexdigest() == BUNDLE_SHA
ROOT = Path(tempfile.mkdtemp(prefix="v10-colab-synthetic-")).resolve()
SRC = ROOT / "source"
SRC.mkdir(mode=0o700)
with zipfile.ZipFile(io.BytesIO(payload)) as z:
    assert len(z.infolist()) == len(EXPECTED) and set(z.namelist()) == set(EXPECTED)
    checked = {n: z.read(n) for n in EXPECTED}
    assert all(hashlib.sha256(b).hexdigest() == EXPECTED[n] for n,b in checked.items())
for n,b in checked.items():
    target = SRC / n
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("xb") as f:
        f.write(b)
requirements = dict(line.strip().split("==",1) for line in (SRC/"requirements.txt").read_text().splitlines() if line.strip())
def current_matches():
    try:
        return all(importlib.metadata.version(k)==v for k,v in requirements.items())
    except importlib.metadata.PackageNotFoundError:
        return False
if current_matches():
    PY = sys.executable
else:
    venv = ROOT / "venv"
    import shutil
    uv = shutil.which("uv")
    PY = str(venv/"bin/python")
    if uv:
        subprocess.run([uv,"venv","--python",sys.executable,str(venv)],check=True)
        subprocess.run([uv,"pip","install","--python",PY,"-r",str(SRC/"requirements.txt")],check=True)
    else:
        # Colab system Python may lack ensurepip. Install into a separate venv
        # using the host pip's --python option, not the host package directory.
        subprocess.run([sys.executable,"-m","venv","--without-pip",str(venv)],check=True)
        subprocess.run([sys.executable,"-m","pip","--python",PY,"install","--disable-pip-version-check","-r",str(SRC/"requirements.txt")],check=True)
subprocess.run([PY,"-B","-c","import optuna, sklearn, lightgbm; print('Environment:',optuna.__version__,sklearn.__version__,lightgbm.__version__)"],cwd=SRC,check=True)
STATE = ROOT/"state"
STATE.mkdir(mode=0o700)
TRANSPORT = ROOT/"transport"
TRANSPORT.mkdir(mode=0o700)
STUDY = STATE/"study"
MANIFEST = SRC/"fixture/research-fixture-v1_manifest.json"
print("Bundle SHA:", BUNDLE_SHA)
print("Workspace:",ROOT)
'''
    settings = '''# Set once before the first batch; changing these starts a different study.
TRIALS_PER_FOLD = 30
OUTER_MIN_TRAIN_DAYS = 320
BATCH_SIZE = 10
MASTER_SEED = 42
# Optional: restore a trusted checkpoint uploaded by the user.
RESTORE_ZIP = None
if RESTORE_ZIP is not None:
    subprocess.run([PY,"-B","-c",
        "import sys; from scripts.v10_colab_checkpoint import restore_checkpoint; restore_checkpoint(sys.argv[1],sys.argv[2],bundle_sha256=sys.argv[3])",
        str(RESTORE_ZIP),str(STUDY),BUNDLE_SHA],cwd=SRC,check=True)
else:
    STUDY.mkdir(mode=0o700,exist_ok=False)
'''
    run = '''# Run this cell for each batch. A finished batch is saved before another begins.
import uuid
stamp = uuid.uuid4().hex
REPORT = TRANSPORT/f"report-{stamp}.json"
CHECKPOINT = TRANSPORT/f"checkpoint-{stamp}.zip"
cmd = [PY,"-B","-m","engine.v10_optuna_search","--manifest",str(MANIFEST),
       "--synthetic-only","--study-dir",str(STUDY),"--trials-per-fold",str(TRIALS_PER_FOLD),
       "--outer-min-train-days",str(OUTER_MIN_TRAIN_DAYS),"--max-new-trials",str(BATCH_SIZE),
       "--master-seed",str(MASTER_SEED)]
with REPORT.open("xb") as f:
    subprocess.run(cmd,cwd=SRC,stdout=f,check=True)
report = json.loads(REPORT.read_text())
assert report["synthetic_only"] and not report["promoted_to_official"]
subprocess.run([PY,"-B","-c",
    "import sys; from scripts.v10_colab_checkpoint import export_checkpoint; export_checkpoint(sys.argv[1],sys.argv[2],bundle_sha256=sys.argv[3])",
    str(STUDY),str(CHECKPOINT),BUNDLE_SHA],cwd=SRC,check=True)
print(report["status"],report["budget_summary"])
print("Checkpoint:",CHECKPOINT)
if report["outer_pooled"] is not None:
    print(report["outer_pooled"]["model_metrics"])
'''
    download = '''# Save after each batch. No automatic Drive access.
from google.colab import files
files.download(str(CHECKPOINT))
# Optional: files.download(str(REPORT))
'''
    nb={"nbformat":4,"nbformat_minor":5,
        "metadata":{"kernelspec":{"display_name":"Python 3","language":"python","name":"python3"},
                    "language_info":{"name":"python"},"colab":{"provenance":[]}},
        "cells":[md("# V10 合成データ研究（CPU）\n合成専用。実株価・APIキー・正式モデルは使用しない。研究結果であり実相場の精度ではない。初回に依存パッケージを取得する場合がある。各バッチ後にチェックポイントをダウンロードする。VM切断前に退避できなかった試行は失われる。別ランタイムでは同一Python・依存版・CPUアーキテクチャ・バンドルのみ復元可。Carbonの既存DBを流用しない。\n"),
                 code(setup),md("## 初期設定と復元\n復元時は、信頼できる自分のチェックポイントをColabのファイル欄でアップロードして RESTORE_ZIP にそのパスを指定。前回と同一の設定にする。設定セルは新しい作業環境で一度だけ実行する。\n"),code(settings),
                 md("## 学習\n一度に10試行。完了後、次のセルで保存してから繰り返す。COMPLETEなら終了する。\n"),code(run),code(download)]}
    for i,c in enumerate(nb["cells"]):
        c["id"]=f"v10-colab-{i}"
    with out.open("x",encoding="utf-8") as f:
        json.dump(nb,f,ensure_ascii=False,indent=1)
    return bundle_sha

if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("--fixture-dir",type=Path,required=True)
    p.add_argument("--fixture-hashes",type=Path,required=True)
    p.add_argument("--requirements",type=Path,required=True)
    p.add_argument("--output",type=Path,required=True)
    a=p.parse_args()
    expected={Path(line.split(None,1)[1]).name:line.split(None,1)[0] for line in a.fixture_hashes.read_text().splitlines() if line.strip()}
    if set(expected)!=set(FIXTURE_FILES):
        raise ValueError("Unexpected fixture hash list")
    print(build(Path(__file__).resolve().parents[1],a.fixture_dir,a.requirements,a.output,expected_fixture_hashes=expected))
