from __future__ import annotations

from typing import Any

from .utils.text import strip_html


def summarize_detail(response: dict[str, Any]) -> dict[str, Any]:
    data = response.get("data", {})
    summary: dict[str, Any] = {
        "title": data.get("title"),
        "cards": [],
        "tables": [],
        "tracking": [],
    }

    def walk(node: Any, path: list[str]) -> None:
        if isinstance(node, list):
            for index, item in enumerate(node):
                walk(item, path + [str(index)])
            return
        if not isinstance(node, dict):
            return

        if "title" in node and "value" in node:
            summary["cards"].append({"title": node.get("title"), "value": strip_html(node.get("value"))})

        node_data = node.get("data")
        if isinstance(node_data, dict) and node_data.get("label") and "value" in node_data:
            summary["cards"].append({"title": node_data.get("label"), "value": strip_html(node_data.get("value"))})

        if node.get("com") == "tracking" and isinstance(node.get("dataSource"), list):
            source = node["dataSource"]
            summary["tracking"].append(
                {
                    "title": node.get("title"),
                    "count": len(source),
                    "latest": source[0] if source else None,
                    "oldest": source[-1] if source else None,
                }
            )

        if node.get("com") == "table" and isinstance(node.get("columns"), list):
            summary["tables"].append(
                {
                    "path": ".".join(path),
                    "columns": [
                        {"title": col.get("title"), "dataIndex": col.get("dataIndex")}
                        for col in node.get("columns", [])
                    ],
                    "rows": len(node.get("dataSource") or []),
                    "pagination": node.get("pagination"),
                    "statDataSource": node.get("statDataSource"),
                }
            )

        for key, value in node.items():
            walk(value, path + [key])

    walk(data, [])
    return summary
