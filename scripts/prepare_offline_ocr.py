"""Build-time adaptation of rapidocr 3.10.0 for the bundled single-thread guest."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "runtime/sandbox/documents/rapidocr"
# WorkPAL uses the already required Shapely for round polygon expansion. This
# avoids introducing a second native polygon engine without an offline cp313 wheel.
ORIGINAL = """        offset = pyclipper.PyclipperOffset()
        offset.AddPath(box, pyclipper.JT_ROUND, pyclipper.ET_CLOSEDPOLYGON)
        expanded = np.array(offset.Execute(distance)).reshape((-1, 1, 2))"""
ADAPTED = """        # Modified by WorkPAL for offline CPython 3.13, using Shapely instead of pyclipper.
        expanded = np.rint(np.asarray(poly.buffer(distance).exterior.coords[:-1])).astype(
            np.int32
        ).reshape((-1, 1, 2))"""


def prepare():
    path = ROOT / "ch_ppocr_det/utils.py"
    source = path.read_text()
    if ADAPTED not in source:
        if source.count(ORIGINAL) != 1 or source.count("import pyclipper\n") != 1:
            raise ValueError("Unexpected RapidOCR source. Check documents.lock.")
        path.write_text(source.replace("import pyclipper\n", "").replace(ORIGINAL, ADAPTED))
    config = ROOT / "config.yaml"
    content = config.read_text()
    for key in ("intra_op_num_threads", "inter_op_num_threads"):
        content = content.replace(key + ": -1", key + ": 1")
    if not content.startswith("# WorkPAL"):
        config.write_text("# WorkPAL modification: one thread per offline ONNX session.\n" + content)


if __name__ == "__main__":
    prepare()
