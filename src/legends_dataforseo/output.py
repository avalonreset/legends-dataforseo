"""Explicit, offline response views. Never modify the caller's raw envelope."""

from __future__ import annotations

import copy
import json
import os
import re
from pathlib import Path
from typing import Any

from .client import _safe_local_path


def validate_view(select: list[str] | None = None, limit: int | None = None) -> None:
    if limit is not None and (type(limit) is not int or limit < 1):
        raise ValueError("limit must be a positive integer")
    if select is not None and (not isinstance(select, list) or any(
        not isinstance(path, str) or len(path) > 512 or not re.fullmatch(r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*", path)
        for path in select
    )):
        raise ValueError("Select fields with dotted keys and numeric list indexes, such as tasks.0.result.0.items")


def _lookup(value: Any, path: str) -> tuple[bool, Any]:
    for key in path.split("."):
        if isinstance(value, dict) and key in value:
            value = value[key]
        elif isinstance(value, list) and key.isascii() and key.isdigit() and int(key) < len(value):
            value = value[int(key)]
        else:
            return False, None
    return True, value


def _bounded(value: Any, limit: int | None, path: str, omitted: dict[str, int]) -> Any:
    if not isinstance(value, (list, dict)):
        return value
    root: list[Any] = [None]
    stack: list[tuple[Any, Any, Any, str]] = [(root, 0, value, path)]
    while stack:
        parent, slot, current, cur_path = stack.pop()
        if isinstance(current, list):
            if limit is not None and len(current) > limit:
                omitted[cur_path] = len(current) - limit
                items = current[:limit]
            else:
                items = current
            new_list: list[Any] = [None] * len(items)
            parent[slot] = new_list
            for i in range(len(items) - 1, -1, -1):
                item = items[i]
                if isinstance(item, (list, dict)):
                    stack.append((new_list, i, item, f"{cur_path}.{i}"))
                else:
                    new_list[i] = item
        elif isinstance(current, dict):
            new_dict: dict[Any, Any] = {}
            parent[slot] = new_dict
            for key, item in current.items():
                new_dict[key] = None if isinstance(item, (list, dict)) else item
            for key, item in reversed(list(current.items())):
                if isinstance(item, (list, dict)):
                    stack.append((new_dict, key, item, f"{cur_path}.{key}"))
    return root[0]


def _sanitize_serp_integrity_summary(integrity: dict[str, Any]) -> dict[str, Any]:
    """Keep verification statuses and counts while omitting result domains, queries, and raw errors."""
    safe_keys = (
        "status",
        "detected_status",
        "integrity",
        "verified",
        "unverified",
        "unresolved",
        "verified_basis",
        "signals_used",
        "organic_count",
        "goto_wrapped_count",
        "resolved_domain_count",
        "used_location_coordinate",
        "resolve_poisoned_results",
        "retry_attempts",
        "attempt_task_ids",
        "budget_exhausted",
        "cost_usd_total",
        "latency_ms_total",
        "repull_top10_overlap",
    )
    out: dict[str, Any] = {key: integrity[key] for key in safe_keys if key in integrity}
    if isinstance(integrity.get("canary_hits"), list):
        out["canary_hit_count"] = len(integrity["canary_hits"])
    decoy = integrity.get("decoy")
    if isinstance(decoy, dict):
        out["decoy"] = {
            key: decoy[key]
            for key in ("suspect", "fired", "signals_evaluated", "from_web_count", "provider_resolve")
            if key in decoy
        }
    verification = integrity.get("verification")
    if isinstance(verification, dict):
        safe_ver = {
            key: verification[key]
            for key in ("status", "consensus_passed", "provider", "latency_ms", "credits_estimated")
            if key in verification
        }
        cons = verification.get("consensus")
        if isinstance(cons, dict):
            safe_ver["consensus"] = {
                key: cons[key]
                for key in (
                    "passed",
                    "mode",
                    "from_web_count",
                    "dfs_count",
                    "independent_count",
                    "shared_count",
                    "jaccard",
                    "dfs_in_independent",
                    "independent_in_dfs",
                    "rank1_match",
                    "top3_overlap",
                    "top5_overlap",
                )
                if key in cons
            }
        second_pull = verification.get("second_pull")
        if isinstance(second_pull, dict):
            safe_ver["second_pull"] = {
                key: second_pull[key] for key in ("status", "overlap") if key in second_pull
            }
        out["verification"] = safe_ver
    return out


def _count_technologies(tech: Any) -> tuple[int, int]:
    """Count detected technology entries and populated top-level categories."""
    if not isinstance(tech, dict):
        return 0, 0
    total = 0
    categories = 0
    for group_val in tech.values():
        if isinstance(group_val, dict):
            group_total = sum(len(sub) for sub in group_val.values() if isinstance(sub, list))
            if group_total > 0:
                categories += 1
                total += group_total
        elif isinstance(group_val, list) and group_val:
            categories += 1
            total += len(group_val)
    return total, categories


def response_summary(response: Any) -> dict[str, Any]:
    """Retain every task ID/status/cost; omit query bodies and result contents."""
    if not isinstance(response, dict):
        return {"type": type(response).__name__}
    report = {key: response[key] for key in ("id", "status_code", "cost", "tasks_count", "tasks_error")
              if key in response}
    report["cost_reported"] = response.get("cost") is not None
    if isinstance(response.get("items"), list):
        report["items_returned"] = len(response["items"])
    tasks = response.get("tasks")
    if isinstance(tasks, list):
        report["tasks"] = []
        for task in tasks:
            if not isinstance(task, dict):
                report["tasks"].append({"malformed": True})
                continue
            row = {key: task[key] for key in ("id", "status_code", "cost", "result_count") if key in task}
            status_msg = task.get("status_message")
            if isinstance(status_msg, str) and status_msg.strip():
                row["status_message"] = status_msg
            results = task.get("result")
            if isinstance(results, list):
                row["result_objects"] = len(results)
                has_items_list = any(
                    isinstance(result, dict) and isinstance(result.get("items"), list)
                    for result in results
                )
                items_count = sum(
                    len(result["items"]) for result in results
                    if isinstance(result, dict) and isinstance(result.get("items"), list)
                )
                has_technologies = False
                tech_count = 0
                tech_categories = 0
                for result in results:
                    if isinstance(result, dict) and isinstance(result.get("technologies"), dict):
                        has_technologies = True
                        count, cats = _count_technologies(result["technologies"])
                        tech_count += count
                        tech_categories += cats
                if has_technologies and not has_items_list:
                    row["items_returned"] = tech_count
                    row["technologies_returned"] = tech_count
                    row["technology_categories"] = tech_categories
                else:
                    row["items_returned"] = items_count
                    if has_technologies:
                        row["technologies_returned"] = tech_count
                        row["technology_categories"] = tech_categories
                integrities = [
                    _sanitize_serp_integrity_summary(result["serp_integrity"])
                    for result in results
                    if isinstance(result, dict) and isinstance(result.get("serp_integrity"), dict)
                ]
                if len(integrities) == 1:
                    row["serp_integrity"] = integrities[0]
                elif len(integrities) > 1:
                    row["serp_integrity"] = integrities
            report["tasks"].append(row)
    # Preserve the control state of a bounded wait without dumping its response twice.
    if "response" in response and "attempts" in response:
        report.update({key: response[key] for key in
                       ("state", "stop_reason", "attempts", "elapsed_seconds", "reported_cost_usd", "reported_cost_complete", "cost_scope")
                       if key in response})
        report["response"] = response_summary(response["response"])
    if response.get("preview") is True:
        report.update({key: response[key] for key in ("preview", "path", "method", "estimated_cost_usd", "max_cost_usd")
                       if key in response})
    return report


def response_view(response: Any, *, summary: bool = False, select: list[str] | None = None,
                  limit: int | None = None, output_file: str | None = None) -> Any:
    """Return a raw copy by default, or a labelled view with omission counts."""
    validate_view(select, limit)
    if not (summary or select or limit is not None or output_file):
        return copy.deepcopy(response)
    view: dict[str, Any] = {"view": True, "summary": response_summary(response)}
    omitted: dict[str, int] = {}
    if select:
        view["selected"] = {}
        missing = []
        for path in select:
            found, value = _lookup(response, path)
            if found:
                view["selected"][path] = _bounded(value, limit, path, omitted)
            else:
                missing.append(path)
        if missing:
            view["missing_fields"] = missing
    elif limit is not None and not summary:
        view["data"] = _bounded(response, limit, "$", omitted)
    if omitted:
        view["omitted_items"] = omitted
    if output_file:
        view["output_file"] = output_file
    return view


class ResponseFile:
    """Reserve an explicit new file before HTTP; never overwrite existing results."""

    def __init__(self, path: Path):
        self.path = path
        self.target: Path | None = None
        self._open_stat: os.stat_result | None = None
        self.stream = None
        self.written = False

    def __enter__(self):
        # Do not create directory trees silently: a typo must fail before a paid call.
        target = _safe_local_path(self.path)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(target, flags, 0o600)
        try:
            self._open_stat = os.fstat(fd)
            self.target = target
            self.stream = os.fdopen(fd, "w", encoding="utf-8")
        except Exception:
            if self.stream is None:
                os.close(fd)
            raise
        return self

    def write(self, response: Any) -> None:
        text = json.dumps(response, indent=2, ensure_ascii=False, allow_nan=False) + "\n"
        self.stream.write(text)
        self.stream.flush()
        self.written = True

    def __exit__(self, exc_type, exc_value, traceback):
        if self.stream is not None:
            self.stream.close()
        # Keep partial output after a write failure for diagnosis. Empty reservations
        # are removed only while we still own this open operation's newly created file.
        if not self.written and self.target is not None and self._open_stat is not None:
            try:
                safe_target = _safe_local_path(self.target)
                st = safe_target.lstat()
            except (OSError, ValueError):
                return
            if (
                st.st_size == 0
                and (st.st_dev, st.st_ino) == (self._open_stat.st_dev, self._open_stat.st_ino)
            ):
                try:
                    safe_target.unlink()
                except OSError:
                    pass
