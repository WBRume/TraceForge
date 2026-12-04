"""Validate reusable instructions for ordinary Agent investigation tasks."""

import json
import re
from copy import deepcopy

import yaml

from .contracts import PlaybookError, digest


def require(condition, code):
    if not condition:
        raise PlaybookError(code)


def _compile_spec(document):
    if isinstance(document, str):
        require(len(document) <= 500_000, "SPEC_TOO_LARGE")
        try:
            document = yaml.safe_load(document)
        except yaml.YAMLError as exc:
            raise PlaybookError("INVALID_YAML") from exc
    require(isinstance(document, dict), "INVALID_SPEC")
    require(len(json.dumps(document, ensure_ascii=False)) <= 500_000, "SPEC_TOO_LARGE")
    spec = deepcopy(document)
    if not isinstance(spec.get("execution"), dict) or spec["execution"].get("mode") != "ANALYSIS_GUIDE":
        raise PlaybookError("AGENT_DIAGNOSIS_REQUIRED", status=422)
    require(
        set(spec)
        <= {
            "apiVersion",
            "kind",
            "metadata",
            "match",
            "context",
            "execution",
            "stages",
        },
        "UNKNOWN_SPEC_FIELD",
    )
    require(
        spec.get("apiVersion") == "troubleshooting/v1" and spec.get("kind") == "TroubleshootingPlaybook",
        "INVALID_SPEC_VERSION",
    )
    meta = spec.get("metadata", {})
    require(
        meta.get("taskType") == "DIAGNOSIS"
        and all(isinstance(meta.get(k), str) and meta[k] for k in ("id", "version", "title")),
        "INVALID_METADATA",
    )
    require(len(meta["id"]) <= 120 and len(meta["version"]) <= 40 and len(meta["title"]) <= 500, "INVALID_METADATA")
    require(spec["execution"] == {"mode": "ANALYSIS_GUIDE"}, "INVALID_ANALYSIS_EXECUTION")
    require(isinstance(spec.get("context", {}), dict), "INVALID_ANALYSIS_CONTEXT")
    stages = spec.get("stages")
    require(isinstance(stages, list) and 1 <= len(stages) <= 32, "INVALID_STAGES")
    require(
        all(
            isinstance(s, dict)
            and set(s) == {"id", "objective"}
            and isinstance(s["id"], str)
            and re.fullmatch(r"[a-z][a-z0-9_]*", s["id"])
            and isinstance(s["objective"], str)
            and bool(s["objective"].strip())
            for s in stages
        ),
        "INVALID_ANALYSIS_STAGE",
    )
    order = [s["id"] for s in stages]
    require(len(set(order)) == len(order), "INVALID_STAGE_IDS")
    return {"spec": spec, "spec_digest": digest(spec), "stage_order": order, "evaluator_version": "analysis-1"}


def compile_spec(document):
    try:
        return _compile_spec(document)
    except PlaybookError:
        raise
    except (KeyError, TypeError, ValueError, AttributeError, RecursionError, OverflowError) as exc:
        raise PlaybookError("INVALID_SPEC_STRUCTURE") from exc
