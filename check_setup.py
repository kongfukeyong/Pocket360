"""Read-only dependency check. No network, no camera, no installations."""
import os,sys,importlib.metadata
from pathlib import Path
ROOT=Path(__file__).resolve().parent
hugin=Path(os.environ.get("POCKET360_HUGIN_BIN",str(ROOT/"Hugin"/"bin"))).resolve()
assets=Path(os.environ.get("POCKET360_PANNELLUM_DIR",str(ROOT/"Panorama-viewer"))).resolve()
osmo=ROOT/"osmo-client-1.7.0"
def show(ok,name,detail):
    print(("OK   " if ok else "MISS ")+name+": "+str(detail))
    return ok
good=[]
good.append(show(sys.version_info[:2]==(3,12),"Python 3.12",sys.executable))
try:
    v=importlib.metadata.version("Pillow")
    good.append(show(v=="13.0.0","Pillow 13.0.0",v))
except importlib.metadata.PackageNotFoundError:good.append(show(False,"Pillow","run pip install -r requirements.txt in .venv"))
for file in ("pannellum.js","pannellum.css"):good.append(show((assets/file).is_file(),file,assets/file))
good.append(show(any(p.is_file() for p in (assets/"COPYING",assets.parent/"COPYING")),"Pannellum COPYING",assets))
print("\nRequired for actual stitching:")
for name in ("pto_gen","pto_var","cpfind","cpclean","autooptimiser","checkpto","pano_modify","hugin_executor","nona","enblend","exiftool"):
    show((hugin/(name+".exe")).is_file(),name+".exe",hugin)
print("\nRequired for actual camera control:")
show((osmo/"osmo_client.py").is_file(),"Osmo Client",osmo)
show((ROOT/".osmo-venv"/"Scripts"/"python.exe").is_file(),"Osmo Client isolated venv",ROOT/".osmo-venv")
print("\nGUI core dependencies:", "PASS" if all(good) else "MISSING")
raise SystemExit(0 if all(good) else 1)
