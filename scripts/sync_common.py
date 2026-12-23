"""Copy canonical templates/service_common.py into each service so services stay standalone."""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TEMPLATE = ROOT / "templates" / "service_common.py"
SERVICES = ("auth", "metadata", "storage-node", "node-registry", "replication")


def main() -> int:
    check_only = "--check" in sys.argv[1:]
    template_bytes = TEMPLATE.read_bytes()
    out_of_sync: list[str] = []

    for svc in SERVICES:
        target = ROOT / "services" / svc / "app" / "common.py"
        if check_only:
            if not target.exists() or target.read_bytes() != template_bytes:
                out_of_sync.append(str(target.relative_to(ROOT)))
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(TEMPLATE, target)
            print(f"synced {target.relative_to(ROOT)}")

    if check_only and out_of_sync:
        print("Out of sync:", ", ".join(out_of_sync), file=sys.stderr)
        return 1
    if check_only:
        print("All service common.py copies are in sync.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
