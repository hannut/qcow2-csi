# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Hannu Teulahti

"""Fetch csi.proto for CSI_VERSION and generate qcow2_csi/gen/csi_pb2*.py.

csi.proto and the code generated from it belong to the CSI project, so each file starts with its licence and
copyright lines.
"""

import pathlib
import urllib.request

from grpc_tools import protoc

CSI_VERSION = "v1.14.0"
gen = pathlib.Path(__file__).resolve().parent.parent / "qcow2_csi" / "gen"
proto = gen / "csi.proto"
url = f"https://raw.githubusercontent.com/container-storage-interface/spec/{CSI_VERSION}/csi.proto"
proto.write_bytes(urllib.request.urlopen(url).read())
include = pathlib.Path(protoc.__file__).parent / "_proto"
args = [
    "protoc",
    f"-I{gen}",
    f"-I{include}",
    f"--python_out={gen}",
    f"--pyi_out={gen}",
    f"--grpc_python_out={gen}",
    str(proto),
]
if protoc.main(args):
    msg = "protoc failed"
    raise SystemExit(msg)
grpc_mod = gen / "csi_pb2_grpc.py"
grpc_mod.write_text(
    grpc_mod.read_text().replace("import csi_pb2 as", "from . import csi_pb2 as")
)
spdx = (
    "SPDX-License-Identifier: Apache-2.0",
    "SPDX-FileCopyrightText: Container Storage Interface (CSI) authors",
)
for path, comment in (
    (proto, "//"),
    (gen / "csi_pb2.py", "#"),
    (gen / "csi_pb2.pyi", "#"),
    (grpc_mod, "#"),
):
    path.write_text("".join(f"{comment} {line}\n" for line in spdx) + path.read_text())
