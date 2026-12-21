"""Apply the 2026-12-22 Kasada wrapper fix to a tw-kasada-pow solver-src tree.

Usage: python apply.py <path/to/solver-src>
- overlays vm/liveprofile.go, vm/liveprofilederive.go, vm/liveoffsetadd.go
- adds the goja runtime transitive dependency (google/pprof) to go.mod/go.sum
  for the root module and api module when present.
"""
import shutil
import sys
from pathlib import Path

root = Path(sys.argv[1]).resolve()
here = Path(__file__).resolve().parent
for f in (here / "vm").glob("*.go"):
    shutil.copy2(f, root / "vm" / f.name)

PPROF = "github.com/google/pprof v0.0.0-20261213200306-ca7c90aa472b"
PPROF_SUM = "github.com/google/pprof v0.0.0-20261213200306-ca7c90aa472b h1:G+b90VS1nyca4ZPJMNtUHO9VEue9bFx0pa90Diwj8Ac=\n"
PPROF_SUM_MOD = "github.com/google/pprof v0.0.0-20261213200306-ca7c90aa472b/go.mod h1:yUo1AMMpsPIDFGuwDK8nLcf8+vvAd5l2O6JDZ6hpwrM=\n"

modules = [root] + ([root / "api"] if (root / "api" / "go.mod").is_file() else [])
for mod in modules:
    gm = mod / "go.mod"
    s = gm.read_text(encoding="utf-8")
    if "google/pprof" not in s:
        if not s.endswith("\n"):
            s += "\n"
        s += f"require {PPROF} // indirect\n"
        gm.write_text(s, encoding="utf-8")
    gs = mod / "go.sum"
    t = gs.read_text(encoding="utf-8") if gs.is_file() else ""
    if PPROF not in t:
        if t and not t.endswith("\n"):
            t += "\n"
        t += PPROF_SUM + PPROF_SUM_MOD
        gs.write_text(t, encoding="utf-8")
print(f"solver patch applied to {root}")
