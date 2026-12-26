"""Downloads all-MiniLM-L6-v2 (Apache-2.0), verifies its checksum and quantises it to int8.

int8 is 3.5x faster on CPU and a quarter of the size; similarities move by under 0.03. Needs `onnx`
(in requirements-dev.txt) at build time only. Usage: python scripts/fetch_model.py [models/minilm]
"""

import hashlib
import io
import sys
import tarfile
import urllib.request
from pathlib import Path

URL = "https://chroma-onnx-models.s3.amazonaws.com/all-MiniLM-L6-v2/onnx.tar.gz"
SHA256 = "913d7300ceae3b2dbc2c50d1de4baacab4be7b9380491c27fab7418616a16ec3"

out = Path(sys.argv[1] if len(sys.argv) > 1 else "models/minilm")
if (out / "model.int8.onnx").exists():
    sys.exit(0)
out.mkdir(parents=True, exist_ok=True)
data = urllib.request.urlopen(URL, timeout=120).read()
if hashlib.sha256(data).hexdigest() != SHA256:
    sys.exit("checksum mismatch, refusing to use the download")
with tarfile.open(fileobj=io.BytesIO(data)) as tar:
    for name in ("model.onnx", "tokenizer.json"):
        (out / name).write_bytes(tar.extractfile(f"onnx/{name}").read())

from onnxruntime.quantization import QuantType, quantize_dynamic  # noqa: E402

# reduce_range avoids int16 saturation on CPUs without VNNI.
quantize_dynamic(out / "model.onnx", out / "model.int8.onnx", weight_type=QuantType.QInt8, per_channel=True, reduce_range=True)
(out / "model.onnx").unlink()
