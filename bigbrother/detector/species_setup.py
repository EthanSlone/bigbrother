"""Install SpeciesNet for the species check: download, convert to OpenVINO, test.

    docker compose run --rm tools species-model

Google publishes the classifier as a PyTorch model on Kaggle. BigBrother runs everything on
OpenVINO, so this downloads it once, converts it (PyTorch is installed into a temporary
folder for the conversion only, then thrown away with the container) and checks the
converted model gives the same answers. The result lands in /models/speciesnet, which the
detector reads. Run it again to update; --archive uses a file you downloaded yourself.
"""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

from .species import MODEL_DIR, SIZE, kind_of

log = logging.getLogger(__name__)

VERSION = "v4.0.3a"   # the "always crop" classifier: made for crops of a detected animal
URL = f"https://www.kaggle.com/api/v1/models/google/speciesnet/pyTorch/{VERSION}/1/download"
TORCH_INDEX = "https://download.pytorch.org/whl/cpu"


def _download(url: str, dest: Path) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": "bigbrother-species-setup"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r, open(dest, "wb") as f:
            total, got, last = int(r.headers.get("Content-Length") or 0), 0, 0.0
            while chunk := r.read(1 << 20):
                f.write(chunk)
                got += len(chunk)
                if time.monotonic() - last > 5:
                    last = time.monotonic()
                    print(f"  downloaded {got / 1e6:.0f} MB" + (f" of {total / 1e6:.0f} MB" if total else ""), flush=True)
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise SystemExit(
                f"Kaggle refused the download (HTTP {exc.code}). Download it in a browser instead:\n"
                f"  https://www.kaggle.com/models/google/speciesnet (PyTorch, {VERSION}, Download)\n"
                "put the file in ./config on the server, then run:\n"
                "  docker compose run --rm tools species-model --archive /config/<file name>") from None
        raise


def _extract(archive: Path, to: Path) -> Path:
    import zipfile
    if zipfile.is_zipfile(archive):
        with zipfile.ZipFile(archive) as z:
            for name in z.namelist():   # refuse paths that would land outside `to`
                if name.startswith("/") or ".." in Path(name).parts:
                    raise SystemExit(f"Unsafe path in the archive: {name}")
            z.extractall(to)
    else:
        with tarfile.open(archive) as t:
            t.extractall(to, filter="data")
    infos = list(to.rglob("info.json"))
    if not infos:
        raise SystemExit("That archive has no info.json: is it the SpeciesNet PyTorch download?")
    return infos[0].parent


def _torch(tmp: Path):
    """Import torch and onnx2torch, installing CPU-only copies into `tmp` if needed."""
    try:
        import onnx2torch  # noqa: F401
        import torch
        return torch
    except ImportError:
        pass
    target = tmp / "pkgs"
    print("Installing PyTorch (CPU) temporarily for the conversion, about 200 MB...", flush=True)
    pip = [sys.executable, "-m", "pip", "install", "--quiet", "--disable-pip-version-check", "--target", str(target)]
    subprocess.run(pip + ["--index-url", TORCH_INDEX, "--extra-index-url", "https://pypi.org/simple",
                          "torch", "torchvision"], check=True)
    subprocess.run(pip + ["--no-deps", "onnx2torch"], check=True)
    subprocess.run(pip + ["onnx"], check=True)
    sys.path.insert(0, str(target))
    import onnx2torch  # noqa: F401
    import torch
    return torch


def install(models_dir: Path, archive: Path | None = None) -> int:
    import numpy as np
    import openvino as ov

    out = models_dir / MODEL_DIR
    with tempfile.TemporaryDirectory(dir=models_dir if models_dir.exists() else None) as t:
        tmp = Path(t)
        if archive is None:
            archive = tmp / "speciesnet.tar.gz"
            print(f"Downloading SpeciesNet {VERSION} from Kaggle...", flush=True)
            _download(URL, archive)
        src = _extract(archive, tmp / "src")
        info = json.loads((src / "info.json").read_text())
        labels = (src / info["classifier_labels"]).read_text(encoding="utf-8").splitlines()
        torch = _torch(tmp)

        print("Converting to OpenVINO...", flush=True)
        model = torch.load(src / info["classifier"], map_location="cpu", weights_only=False)
        model.eval()
        example = torch.zeros(1, SIZE, SIZE, 3)
        ov_model = ov.convert_model(model, example_input=example, input=[1, SIZE, SIZE, 3])

        # Check: the converted model must rank like the original on a few inputs.
        compiled = ov.Core().compile_model(ov_model, "CPU")
        rng = np.random.default_rng(0)
        worst, outputs = 0.0, 0
        for i in range(3):
            x = rng.random((1, SIZE, SIZE, 3), dtype=np.float32) if i else np.full((1, SIZE, SIZE, 3), 0.5, np.float32)
            with torch.no_grad():
                a = torch.softmax(model(torch.from_numpy(x)), -1).numpy()[0]
            lb = np.asarray(compiled(x)[0]).reshape(-1)
            outputs = lb.shape[0]
            b = np.exp(lb - lb.max()); b /= b.sum()
            worst = max(worst, float(np.abs(a - b).max()))
            if int(a.argmax()) != int(b.argmax()):
                raise SystemExit("The converted model disagrees with the original; not installing it.")
        labels = [ln for ln in labels if ln.strip()]
        if len(labels) != outputs:
            raise SystemExit(f"{len(labels)} labels but the model has {outputs} outputs.")

        staging = tmp / "out"
        staging.mkdir()
        ov.save_model(ov_model, str(staging / "classifier.xml"))   # weights stored as FP16
        (staging / "labels.txt").write_text("\n".join(labels) + "\n", encoding="utf-8")
        kinds = sorted({k for k in map(kind_of, labels) if k})
        (staging / "info.json").write_text(json.dumps(
            {"source": "Google SpeciesNet (Apache-2.0)", "version": info.get("version", VERSION),
             "labels": len(labels), "kinds": kinds, "installed": int(time.time())}, indent=2))
        if out.exists():
            shutil.rmtree(out)
        out.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(staging), str(out))
    print(f"Installed in {out}: {len(labels)} labels; BigBrother will name {', '.join(kinds)}.")
    print(f"Converted model matches the original (largest difference {worst:.4f}).")
    print("Turn it on per camera: Settings > Cameras > Identify animals, then restart: docker compose restart detector")
    return 0
