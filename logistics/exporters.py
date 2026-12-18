from __future__ import annotations

import csv
import io
import json
from typing import Any


def print_json(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def write_csv(rows: list[dict[str, Any]], fields: list[str]) -> None:
    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=fields, extrasaction="ignore")
    writer.writeheader()
    writer.writerows(rows)
    print(output.getvalue(), end="")
