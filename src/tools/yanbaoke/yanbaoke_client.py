from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

_REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SEARCH_SCRIPT = _REPOSITORY_ROOT / "tools" / "yanbaoke" / "scripts" / "search.mjs"
MAX_CONTENT_CHARS = 4000


def run_node_script(script_path: Path, args: list[str], *, timeout_sec: float = 60.0) -> str:
    node = shutil.which("node")
    if not node:
        raise RuntimeError("未找到 node，请先安装 Node.js")
    cmd = [node, str(script_path), *args]
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_sec,
        check=False,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"node 脚本失败({proc.returncode}): {err}")
    return proc.stdout


def search_reports_json(
    keyword: str,
    *,
    n: int = 5,
    search_type: str = "title",
    script_path: Path | None = None,
    timeout_sec: float = 60.0,
) -> dict[str, Any]:
    sp = script_path or DEFAULT_SEARCH_SCRIPT
    if not sp.is_file():
        raise FileNotFoundError(f"search.mjs 不存在: {sp}")
    args = [keyword, "-n", str(max(1, min(int(n), 500))), "--type", search_type, "--json"]
    output = run_node_script(sp, args, timeout_sec=timeout_sec)
    try:
        payload = json.loads(output)
    except json.JSONDecodeError as exc:
        raise RuntimeError("研报搜索返回了无效 JSON") from exc
    if not isinstance(payload, dict) or not payload.get("success"):
        raise RuntimeError(str(payload.get("message") if isinstance(payload, dict) else "研报搜索返回格式错误"))

    raw_items = payload.get("data")
    if not isinstance(raw_items, list):
        raw_items = []
    items: list[dict[str, Any]] = []
    fields = ("uuid", "title", "url", "time", "pagenum", "org_name", "rtype_name", "formats")
    for raw_item in raw_items:
        if not isinstance(raw_item, dict):
            continue
        item = {field: raw_item[field] for field in fields if field in raw_item}
        content = str(raw_item.get("content") or "")
        item["content"] = content[:MAX_CONTENT_CHARS]
        item["content_truncated"] = len(content) > MAX_CONTENT_CHARS
        items.append(item)

    total = payload.get("total", len(items))
    if not isinstance(total, int) or isinstance(total, bool):
        total = len(items)
    if total <= 0:
        items = []
    return {"total": max(total, 0), "items": items}
