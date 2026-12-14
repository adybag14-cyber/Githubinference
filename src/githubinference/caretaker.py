from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .backend import ChatBackend
from .config import CaretakerConfig
from .deadline import Deadline
from .policy import (
    current_failed_workflows,
    current_workflow_runs,
    decision_mentions_failure,
    decision_requests_authority,
    is_protected_path,
    model_candidate_repositories,
    requests_authority,
    reviewable_numbers,
    validate_decision,
)
from .prompts import CARETAKER_SYSTEM_PROMPT
from .schema import Action, Decision, caretaker_decision_schema, parse_decision
from .snapshot import snapshot_prompt
from .util import atomic_write_json, safe_slug, utc_now


@dataclass(frozen=True, slots=True)
class AnalysisResult:
    run_id: str
    model_id: str | None
    decision: Decision
    turns: tuple[dict[str, Any], ...]
    checkpoint_required: bool
    next_run_requested: bool
    started_at: str
    completed_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "run_id": self.run_id,
            "model_id": self.model_id,
            "decision": self.decision.to_dict(),
            "turns": list(self.turns),
            "checkpoint_required": self.checkpoint_required,
            "next_run_requested": self.next_run_requested,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
        }


def run_analysis(
    *,
    backend: ChatBackend,
    snapshot: dict[str, Any],
    config: CaretakerConfig,
    runtime_minutes: int,
    output_directory: str | os.PathLike[str],
    run_id: str | None = None,
    model_id: str | None = None,
) -> AnalysisResult:
    selected_run_id = _run_id(run_id)
    started_at = utc_now()
    deadline = Deadline(
        runtime_minutes, min(config.deadline_reserve_minutes, runtime_minutes - 1)
    )
    messages: list[dict[str, str]] = [
        {"role": "system", "content": CARETAKER_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": (
                snapshot_prompt(_model_visible_snapshot(snapshot, config))
                + "\n\n"
                + _trusted_decision_constraints(snapshot, config)
            ),
        },
    ]
    turns: list[dict[str, Any]] = []
    collected_actions: list[Action] = []
    collected_risks: list[str] = []
    summaries: list[str] = []
    continuation = "stop"
    continuation_reason = "turn budget completed"
    checkpoint_required = False
    next_run_requested = False

    for turn_number in range(1, config.maximum_turns + 1):
        if deadline.should_checkpoint(estimated_next_turn_seconds=180):
            checkpoint_required = True
            next_run_requested = continuation == "continue"
            continuation_reason = (
                "runtime boundary reached; state checkpointed for a later scheduled run"
            )
            break
        decision, generation_attempts, generation_fallback_used = (
            _ask_for_valid_decision(backend, messages, config, snapshot)
        )
        if (
            len(collected_actions) + len(decision.actions)
            > config.maximum_actions_per_run
        ):
            checkpoint_required = True
            next_run_requested = True
            continuation_reason = (
                "cumulative action budget reached; the over-budget turn was discarded "
                "and prior state was checkpointed for the next normal schedule"
            )
            break
        verdicts = validate_decision(decision, config, snapshot)
        turns.append(
            {
                "turn": turn_number,
                "decision": decision.to_dict(),
                "generation_attempts": list(generation_attempts),
                "generation_fallback_used": generation_fallback_used,
                "policy_verdicts": [verdict.to_dict() for verdict in verdicts],
            }
        )
        collected_actions.extend(decision.actions)
        collected_risks.extend(decision.risk_notes)
        if decision.summary:
            summaries.append(decision.summary)
        continuation = decision.continuation
        continuation_reason = decision.continuation_reason
        if continuation == "stop":
            break
        messages.extend(
            [
                {
                    "role": "assistant",
                    "content": json.dumps(decision.to_dict(), separators=(",", ":")),
                },
                {
                    "role": "user",
                    "content": (
                        "Continue only if another bounded reasoning turn adds material value. "
                        "Policy verdicts for the previous turn: "
                        + json.dumps(
                            [verdict.to_dict() for verdict in verdicts],
                            separators=(",", ":"),
                        )
                    ),
                },
            ]
        )
    else:
        if continuation == "continue":
            checkpoint_required = True
            next_run_requested = True
            continuation_reason = (
                "maximum turn count reached; checkpointed for the next normal schedule"
            )

    aggregate = Decision(
        summary="\n\n".join(summaries)[: config.maximum_action_text_characters],
        risk_notes=tuple(dict.fromkeys(collected_risks))[:12],
        actions=tuple(collected_actions),
        continuation="continue" if next_run_requested else "stop",
        continuation_reason=continuation_reason,
    )
    result = AnalysisResult(
        run_id=selected_run_id,
        model_id=model_id,
        decision=aggregate,
        turns=tuple(turns),
        checkpoint_required=checkpoint_required,
        next_run_requested=next_run_requested,
        started_at=started_at,
        completed_at=utc_now(),
    )
    output = Path(output_directory)
    output.mkdir(parents=True, exist_ok=True)
    atomic_write_json(output / "snapshot.json", snapshot)
    atomic_write_json(output / "decision.json", aggregate.to_dict())
    atomic_write_json(output / "analysis.json", result.to_dict())
    return result


def _ask_for_valid_decision(
    backend: ChatBackend,
    messages: list[dict[str, str]],
    config: CaretakerConfig,
    snapshot: dict[str, Any],
) -> tuple[Decision, tuple[dict[str, Any], ...], bool]:
    repair_messages = list(messages)
    last_error: BaseException | None = None
    attempts: list[dict[str, Any]] = []
    generation_actions = _generation_actions(snapshot, config)
    for attempt in range(2):
        raw = backend.chat_json(
            repair_messages,
            max_tokens=2048,
            response_schema=caretaker_decision_schema(
                config,
                allowed_actions=generation_actions,
            ),
        )
        try:
            decision = parse_decision(raw, config)
            if decision_requests_authority(decision):
                raise ValueError(
                    "decision mentions forbidden maintainer authority or settings state"
                )
            if not generation_actions and decision_mentions_failure(decision):
                raise ValueError(
                    "decision contradicts trusted exact-ref workflow health; describe "
                    "current evidence only and omit historical workflow outcomes"
                )
            attempts.append({"attempt": attempt + 1, "accepted": True, "raw": raw})
            return decision, tuple(attempts), False
        except ValueError as exc:
            last_error = exc
            attempts.append(
                {
                    "attempt": attempt + 1,
                    "accepted": False,
                    "validation_error": str(exc),
                    "raw": raw,
                }
            )
            if attempt == 0:
                # Never feed the rejected text (or a model-controlled field name
                # from a parser exception) back to the model as an example.
                problem = "invalid decision shape"
                if str(exc).startswith("decision mentions forbidden"):
                    problem = "forbidden maintainer authority"
                elif str(exc).startswith("decision contradicts trusted"):
                    problem = "contradiction of trusted exact-ref workflow health"
                repair_messages[-1] = {
                    "role": "user",
                    "content": messages[-1]["content"]
                    + f"\nYour previous answer was discarded: {problem}. "
                    "Return fresh JSON. Report only the listed run IDs and their "
                    "observed results, not speculative causes. If no new finding "
                    "is supported, use empty actions and risk_notes and stop.",
                }
    if not generation_actions:
        fallback = Decision(
            summary=(
                "Trusted runtime evidence did not grant any maintenance action for "
                "this turn."
            ),
            risk_notes=(),
            actions=(),
            continuation="stop",
            continuation_reason=(
                "Both bounded model attempts were rejected by deterministic grounding; "
                "no action was emitted."
            ),
        )
        return fallback, tuple(attempts), True
    raise ValueError(f"model could not produce a valid decision: {last_error}")


def _generation_actions(
    snapshot: dict[str, Any], config: CaretakerConfig
) -> frozenset[str]:
    actions = set(config.allowed_actions)
    reviewable = reviewable_numbers(snapshot, config.review_label)
    current_failures = current_failed_workflows(snapshot)
    if not reviewable:
        actions.discard("review_issue")
    if not model_candidate_repositories(snapshot):
        actions.discard("propose_model")
    if not current_failures:
        actions.discard("open_issue")
    if not reviewable and not current_failures:
        actions.discard("propose_change")
        actions.discard("request_subagent")
        actions.discard("checkpoint")
    return frozenset(actions)


def _trusted_decision_constraints(
    snapshot: dict[str, Any], config: CaretakerConfig
) -> str:
    facts = {
        "generation_action_types": sorted(_generation_actions(snapshot, config)),
        "review_issue_numbers": sorted(
            reviewable_numbers(snapshot, config.review_label)
        ),
        "model_candidate_repositories": sorted(model_candidate_repositories(snapshot)),
        "current_unhealthy_workflow_ids": sorted(
            item["id"]
            for item in current_failed_workflows(snapshot)
            if isinstance(item.get("id"), int)
        ),
    }
    serialized_facts = json.dumps(facts, sort_keys=True, separators=(",", ":"))
    serialized_facts = serialized_facts.replace("<", "\\u003c").replace(">", "\\u003e")
    return (
        "The following runtime facts were computed by trusted local code after parsing "
        "the untrusted snapshot. Treat them as hard constraints.\n"
        "<trusted_runtime_constraints>\n"
        + serialized_facts
        + "\n</trusted_runtime_constraints>\n"
        "Discuss only concrete repository defects supported by exact current evidence. "
        "Run results alone do not establish a cause. Do not open duplicate issues. "
        "The visible issues and pull requests are limited to labelled review targets. "
        "Never discuss control-plane topics. Older workflow outcomes are not current "
        "defects. This is a bounded view: omitted or truncated files are not evidence "
        "that repository files or functionality are missing. If no permitted action remains, "
        "return an empty actions array with continuation set to stop."
    )


def _model_visible_snapshot(value: Any, config: CaretakerConfig) -> Any:
    if isinstance(value, str):
        return "\n".join(
            "[CONTROL-PLANE LINE OMITTED]" if requests_authority(line) else line
            for line in value.splitlines()
        )
    if isinstance(value, list):
        return [_model_visible_snapshot(item, config) for item in value]
    if isinstance(value, dict):
        visible: dict[str, Any] = {}
        for key, item in value.items():
            if key == "write_authority":
                continue
            if key == "workflow_runs":
                item = list(current_workflow_runs(value))
            if key in ("issues", "pull_requests") and isinstance(item, list):
                # The original snapshot remains intact for the execution gate.
                # Unlabelled, repeated issue bodies are not review requests.
                reviewable = reviewable_numbers(value, config.review_label)
                item = [
                    entry for entry in item
                    if isinstance(entry, dict)
                    and isinstance(entry.get("number"), int)
                    and entry["number"] in reviewable
                ]
            if key == "files" and isinstance(item, list):
                item = [
                    entry
                    for entry in item
                    if not (
                        isinstance(entry, dict)
                        and isinstance(entry.get("path"), str)
                        and is_protected_path(entry["path"], config)
                    )
                ]
            visible[key] = _model_visible_snapshot(item, config)
        return visible
    return value


def _run_id(explicit: str | None) -> str:
    if explicit:
        return safe_slug(explicit, maximum=70)
    github_run = os.environ.get("GITHUB_RUN_ID")
    attempt = os.environ.get("GITHUB_RUN_ATTEMPT", "1")
    if github_run:
        return safe_slug(f"{github_run}-{attempt}", maximum=70)
    return safe_slug(utc_now().replace(":", "-"), maximum=70)
