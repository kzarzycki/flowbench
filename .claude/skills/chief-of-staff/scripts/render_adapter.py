#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""Compile a portable CoS/PM role capability contract into harness-native enforcement artifacts.

    render_adapter.py --contract <role.yaml> --target <omnigent|claude-code|agy|codex> [--harness <name>] [--out <dir>]

Zero Omnigent runtime dependency: runs standalone with Python 3.11+ and PyYAML.
Fails closed on unknown capabilities, overlapping allow/forbid sets, or any
``forbid`` capability that a target adapter cannot enforce structurally.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

SCHEMA_VERSION = 1
SUPPORTED_TARGETS = ("omnigent", "claude-code", "agy", "codex")
DEFAULT_OMNIGENT_HARNESS = "claude-native"

KNOWN_ALLOW_CAPABILITIES: frozenset[str] = frozenset(
    {
        "orchestration.session.spawn_lead",
        "orchestration.session.message",
        "orchestration.session.observe",
        "orchestration.session.lifecycle",
        "orchestration.host.inspect",
        "cos.values.read",
        "cos.start_gate.check",
        "cos.board.read",
        "cos.board.write",
        "cos.decisions.read",
        "cos.decisions.append",
        "cos.registry.read_write",
        "cos.on_duty.read_write",
        "tracker.read",
        "tracker.issue.create",
        "tracker.issue.comment",
        "owner.ask_card",
        "owner.inbox.post",
        "memory.recall",
        "memory.retain",
        "schedule.reminder",
    }
)

KNOWN_FORBID_CAPABILITIES: frozenset[str] = frozenset(
    {
        "os.shell",
        "fs.write_code",
        "forge.merge_pr",
        "forge.approve_pr",
        "forge.push",
        "orchestration.dispatch_worker",
        "orchestration.dispatch_verifier",
    }
)

# Every target explicitly declares which forbid capabilities it can enforce structurally.
# A contract forbidding anything outside a target's enforceable set fails closed.
_TARGET_ENFORCEABLE_FORBIDS: dict[str, frozenset[str]] = {
    target: KNOWN_FORBID_CAPABILITIES for target in SUPPORTED_TARGETS
}

# Canonical forbidden tools per capability across harnesses.
_CLAUDE_FORBIDDEN_TOOLS: dict[str, tuple[str, ...]] = {
    "os.shell": ("Bash",),
    "fs.write_code": ("Edit", "Write", "MultiEdit", "NotebookEdit"),
}

_AGY_FORBIDDEN_TOOLS: dict[str, tuple[str, ...]] = {
    "os.shell": ("run_command", "send_command_input"),
    "fs.write_code": (
        "write_file",
        "edit_file",
        "write_to_file",
        "replace_file_content",
        "multi_replace_file_content",
    ),
}

_CODEX_FORBIDDEN_TOOLS: dict[str, tuple[str, ...]] = {
    "os.shell": ("shell", "Bash", "bash", "exec_command", "write_stdin"),
    "fs.write_code": ("apply_patch", "Write", "Edit", "write", "edit"),
}

_OMNIGENT_FORBIDDEN_TOOLS: dict[str, tuple[str, ...]] = {
    "os.shell": ("Bash", "bash", "shell", "run_command", "send_command_input", "sys_os_shell"),
    "fs.write_code": (
        "Edit",
        "Write",
        "MultiEdit",
        "NotebookEdit",
        "apply_patch",
        "write_file",
        "edit_file",
        "write_to_file",
        "replace_file_content",
        "multi_replace_file_content",
        "sys_os_write",
        "sys_os_edit",
    ),
}

# Capability -> cos-ops MCP tool names (used across standalone and Omnigent targets).
_COS_OPS_TOOLS: dict[str, tuple[str, ...]] = {
    "cos.values.read": ("mcp__cos-ops__cos_values_get",),
    "cos.start_gate.check": ("mcp__cos-ops__cos_start_gate_check",),
    "cos.board.read": ("mcp__cos-ops__cos_board_read",),
    "cos.board.write": ("mcp__cos-ops__cos_board_update",),
    "cos.decisions.read": ("mcp__cos-ops__cos_decision_digest",),
    "cos.decisions.append": ("mcp__cos-ops__cos_decision_log",),
    "cos.registry.read_write": (
        "mcp__cos-ops__cos_registry_list",
        "mcp__cos-ops__cos_registry_update",
    ),
    "cos.on_duty.read_write": (
        "mcp__cos-ops__cos_on_duty_get",
        "mcp__cos-ops__cos_on_duty_set",
    ),
    "tracker.read": ("mcp__cos-ops__cos_tracker_read",),
    "tracker.issue.create": ("mcp__cos-ops__cos_tracker_issue",),
    "tracker.issue.comment": ("mcp__cos-ops__cos_tracker_issue",),
}

# Canonical Omnigent ToolGroupsConfig keys (all explicitly set so opt-out is deterministic).
_OMNIGENT_ALL_TOOL_GROUPS: tuple[str, ...] = (
    "agent_discovery",
    "browser",
    "comments",
    "files",
    "gadgets",
    "journal",
    "memory",
    "policies",
    "projects",
    "scheduled_tasks",
    "user_inbox",
)

_OMNIGENT_CAP_TO_GROUPS: dict[str, tuple[str, ...]] = {
    "orchestration.session.spawn_lead": ("projects", "agent_discovery"),
    "owner.ask_card": ("user_inbox",),
    "owner.inbox.post": ("user_inbox",),
    "memory.recall": ("memory",),
    "memory.retain": ("memory",),
    "schedule.reminder": ("scheduled_tasks",),
}


class ContractError(ValueError):
    """Raised when a role capability contract is invalid or unenforceable."""


@dataclass(frozen=True)
class RoleContract:
    role: str
    title: str
    description: str
    instructions: str
    allow: tuple[str, ...]
    forbid: tuple[str, ...]


def load_contract(path: Path) -> RoleContract:
    """Load and validate a role capability contract YAML file."""
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ContractError(f"{path}: expected a YAML mapping")
    version = raw.get("schema_version")
    if version != SCHEMA_VERSION:
        raise ContractError(
            f"{path}: unsupported schema_version {version!r} (expected {SCHEMA_VERSION})"
        )
    role = str(raw.get("role") or "").strip()
    if not role:
        raise ContractError(f"{path}: 'role' is required")
    title = str(raw.get("title") or role).strip()
    description = str(raw.get("description") or "").strip()
    instructions = str(raw.get("instructions") or "").strip()

    caps = raw.get("capabilities")
    if not isinstance(caps, dict):
        raise ContractError(f"{path}: 'capabilities' mapping is required")
    raw_allow = caps.get("allow")
    raw_forbid = caps.get("forbid")
    if not isinstance(raw_allow, list) or not isinstance(raw_forbid, list):
        raise ContractError(f"{path}: 'capabilities.allow' and 'capabilities.forbid' must be lists")

    allow = tuple(dict.fromkeys(str(c) for c in raw_allow))
    forbid = tuple(dict.fromkeys(str(c) for c in raw_forbid))

    overlap = sorted(set(allow) & set(forbid))
    if overlap:
        raise ContractError(
            f"{path}: capabilities cannot be both allowed and forbidden: {', '.join(overlap)}"
        )

    unknown_allow = sorted(set(allow) - KNOWN_ALLOW_CAPABILITIES)
    unknown_forbid = sorted(set(forbid) - KNOWN_FORBID_CAPABILITIES)
    if unknown_allow or unknown_forbid:
        parts = []
        if unknown_allow:
            parts.append(
                f"unknown or non-allowable capabilities in allow: {', '.join(unknown_allow)}"
            )
        if unknown_forbid:
            parts.append(
                f"unknown or unenforceable capabilities in forbid: {', '.join(unknown_forbid)}"
            )
        raise ContractError(f"{path}: " + "; ".join(parts))

    return RoleContract(
        role=role,
        title=title,
        description=description,
        instructions=instructions,
        allow=allow,
        forbid=forbid,
    )


def _dedupe(items: list[str]) -> list[str]:
    return list(dict.fromkeys(items))


def _forge_allowed_ops(allow: tuple[str, ...]) -> list[str]:
    ops: list[str] = []
    if "tracker.read" in allow:
        ops.append("read")
    if "tracker.issue.create" in allow:
        ops.append("create_issue")
    if "tracker.issue.comment" in allow:
        ops.extend(["comment_issue", "label_issue"])
    return _dedupe(ops)


def _forge_deny_ops(forbid: tuple[str, ...]) -> list[str]:
    ops: list[str] = []
    if "forge.merge_pr" in forbid:
        ops.append("merge_pr")
    if "forge.approve_pr" in forbid:
        ops.append("approve_pr")
    if "forge.push" in forbid:
        ops.extend(["push", "delete_branch", "edit_workflow"])
    return _dedupe(ops)


def _blocked_dispatch_roles(forbid: tuple[str, ...]) -> list[str]:
    roles: list[str] = []
    if "orchestration.dispatch_worker" in forbid:
        roles.append("worker")
    if "orchestration.dispatch_verifier" in forbid:
        roles.append("verifier")
    return _dedupe(roles)


def _render_pretooluse_guard_script(
    *,
    harness: str,
    role: str,
    forbidden_tools: list[str],
    blocked_dispatch_roles: list[str],
    forbidden_forge_ops: list[str],
    scope_to_agent_type: bool = False,
) -> str:
    """Generate a self-contained fail-closed PreToolUse guard script (zero external deps)."""
    config_json = json.dumps(
        {
            "harness": harness,
            "role": role,
            "scope_to_agent_type": scope_to_agent_type,
            "forbidden_tools": forbidden_tools,
            "blocked_dispatch_roles": blocked_dispatch_roles,
            "forbidden_forge_ops": forbidden_forge_ops,
        },
        indent=2,
        sort_keys=True,
    )
    return f'''#!/usr/bin/env python3
"""Generated standalone PreToolUse capability guard ({harness}, role={role}).

Enforces role contract prohibitions structurally with fail-closed semantics.
"""
from __future__ import annotations

import json
import sys

POLICY = json.loads({json.dumps(config_json)})

FORBIDDEN_TOOL_SUBSTRINGS = tuple(
    s
    for op, needles in (
        ("merge_pr", ("merge_pull_request", "merge_pr", "enable_pull_request_auto_merge")),
        ("approve_pr", ("create_pull_request_review", "pull_request_review_write", "approve_pr")),
        (
            "push",
            (
                "push_files",
                "create_or_update_file",
                "delete_file",
                "create_branch",
                "update_ref",
                "delete_branch",
            ),
        ),
        (
            "edit_workflow",
            ("workflow_dispatch", "create_workflow_dispatch", "rerun_workflow", "cancel_workflow"),
        ),
    )
    if op in POLICY["forbidden_forge_ops"]
    for s in needles
)


def _extract_call(payload: dict) -> tuple[str, dict, str]:
    agent_type = str(payload.get("agent_type") or "").strip()
    if POLICY["harness"] == "agy":
        tc = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {{}}
        name = str(tc.get("name") or "")
        args = tc.get("args") if isinstance(tc.get("args"), dict) else {{}}
        return name, args, agent_type
    name = str(payload.get("tool_name") or "")
    args = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {{}}
    return name, args, agent_type


def _emit(decision: str, reason: str = "") -> None:
    if POLICY["harness"] == "agy":
        out = {{"decision": decision}}
        if reason:
            out["reason"] = reason
    else:
        out = {{
            "hookSpecificOutput": {{
                "hookEventName": "PreToolUse",
                "permissionDecision": decision,
                **({{"permissionDecisionReason": reason}} if reason else {{}}),
            }}
        }}
    sys.stdout.write(json.dumps(out) + "\\n")


def _dispatch_role_fields(args: dict) -> list[str]:
    fields = [
        str(args.get("agent_type") or ""),
        str(args.get("subagent_type") or ""),
        str(args.get("role") or ""),
        str(args.get("Role") or ""),
        str(args.get("agent") or ""),
        str(args.get("agent_name") or ""),
        str(args.get("TypeName") or ""),
    ]
    subagents = args.get("Subagents")
    if isinstance(subagents, list):
        for entry in subagents:
            if isinstance(entry, dict):
                fields.extend(
                    [
                        str(entry.get("TypeName") or ""),
                        str(entry.get("Role") or ""),
                        str(entry.get("role") or ""),
                        str(entry.get("agent_type") or ""),
                        str(entry.get("subagent_type") or ""),
                    ]
                )
    return fields


def evaluate(payload: dict) -> tuple[str, str]:
    name, args, agent_type = _extract_call(payload)
    # In project-wide Claude Code hooks, only restrict sessions running as this role
    # so leads and plain interactive user sessions (no agent_type) keep their own tools.
    if POLICY["scope_to_agent_type"] and agent_type != POLICY["role"]:
        return "allow", ""
    if not name:
        return "deny", "Missing tool name in PreToolUse payload; failing closed."

    # Check both outer tool name and agy's call_mcp_tool(ToolName=...) inner name.
    names_to_check = [name]
    is_cos_ops_call = name.startswith("mcp__cos-ops__") or (
        name == "call_mcp_tool" and str(args.get("ServerName") or "") == "cos-ops"
    )
    if name == "call_mcp_tool" and isinstance(args.get("ToolName"), str):
        names_to_check.append(args["ToolName"])

    for tool_name in names_to_check:
        if tool_name in POLICY["forbidden_tools"]:
            return "deny", f"Tool '{{tool_name}}' is forbidden by the role capability contract."
        if is_cos_ops_call:
            continue
        lowered = tool_name.lower()
        for needle in FORBIDDEN_TOOL_SUBSTRINGS:
            if needle in lowered:
                return (
                    "deny",
                    f"Forge mutation tool '{{tool_name}}' is forbidden by the role capability contract.",
                )

    if POLICY["blocked_dispatch_roles"] and name in (
        "Agent",
        "Task",
        "invoke_subagent",
        "spawn_agent",
        "sys_session_create",
    ):
        role_fields = _dispatch_role_fields(args)
        for blocked_role in POLICY["blocked_dispatch_roles"]:
            if any(blocked_role in field.lower() for field in role_fields):
                return (
                    "deny",
                    f"Dispatching a {{blocked_role}} is forbidden by the role capability contract.",
                )
    return "allow", ""


def main() -> int:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {{}}
        if not isinstance(payload, dict):
            _emit("deny", "Invalid PreToolUse payload; failing closed.")
            return 0
        decision, reason = evaluate(payload)
        _emit(decision, reason)
        return 0
    except Exception as exc:  # noqa: BLE001 — fail-closed guarantee
        _emit("deny", f"Capability guard error (failing closed): {{exc}}")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''


def _omnigent_guard_harness(harness: str) -> str:
    low = harness.lower()
    if "antigravity" in low or low == "agy":
        return "agy"
    if "codex" in low:
        return "codex"
    return "claude-code"


def render_omnigent(
    contract: RoleContract,
    *,
    harness: str = DEFAULT_OMNIGENT_HARNESS,
) -> dict[str, str]:
    """Render a valid Omnigent AgentSpec config.yaml (spec_version: 1) with wired guardrails."""
    resolved_harness = harness.strip()
    if not resolved_harness:
        raise ContractError("Omnigent harness must be a non-empty string")

    tool_groups: dict[str, bool] = {grp: False for grp in _OMNIGENT_ALL_TOOL_GROUPS}
    for cap in contract.allow:
        for grp in _OMNIGENT_CAP_TO_GROUPS.get(cap, ()):
            tool_groups[grp] = True

    disallowed: list[str] = []
    for cap in contract.forbid:
        disallowed.extend(_OMNIGENT_FORBIDDEN_TOOLS.get(cap, ()))
    disallowed = _dedupe(disallowed)

    blocked_roles = _blocked_dispatch_roles(contract.forbid)
    allowed_ops = _forge_allowed_ops(contract.allow)
    deny_ops = _forge_deny_ops(contract.forbid)

    guardrail_policies: dict[str, Any] = {}
    if "os.shell" in contract.forbid or "fs.write_code" in contract.forbid:
        guardrail_policies["read_only_os"] = {
            "type": "function",
            "handler": "omnigent.policies.builtins.orchestration.read_only_os",
        }
    if deny_ops or allowed_ops:
        guardrail_policies["github_read_only"] = {
            "type": "function",
            "handler": "omnigent.policies.builtins.github.github_policy",
            "factory_params": {
                "read_all": "tracker.read" in contract.allow,
                "write_repos": [],
                "allowed_ops": allowed_ops,
                "deny_ops": deny_ops,
            },
        }
    if disallowed or blocked_roles:
        cel_clauses: list[str] = []
        if disallowed:
            tools_lit = json.dumps(disallowed)
            cel_clauses.append(f"(has(event.data.name) && (event.data.name in {tools_lit}))")
        if blocked_roles:
            dispatch_tools = json.dumps(
                ["Agent", "Task", "invoke_subagent", "spawn_agent", "sys_session_create"]
            )
            role_keys = json.dumps(
                ["agent_type", "subagent_type", "role", "Role", "agent", "agent_name", "TypeName"]
            )
            role_variants: list[str] = []
            for r in blocked_roles:
                role_variants.extend([r, r.capitalize(), r.upper()])
            role_checks = " || ".join(
                f'event.data.arguments[k].contains("{v}")' for v in dict.fromkeys(role_variants)
            )
            cel_clauses.append(
                f"((has(event.data.name) && (event.data.name in {dispatch_tools})) && "
                f"(has(event.data.arguments) && "
                f"({role_keys}.exists(k, k in event.data.arguments && "
                f"type(event.data.arguments[k]) == string && ({role_checks})))))"
            )
        cel_expr = (
            'event.type == "tool_call" && ('
            + " || ".join(cel_clauses)
            + ') ? {"result": "DENY", "reason": "Forbidden by role capability contract."} '
            ': {"result": "ALLOW"}'
        )
        guardrail_policies["enforce_capability_contract"] = {
            "type": "function",
            "handler": "omnigent.policies.builtins.cel.cel_policy",
            "factory_params": {
                "expression": cel_expr,
                "reason": f"Forbidden by {contract.role} capability contract.",
            },
        }

    agent_spec: dict[str, Any] = {
        "spec_version": 1,
        "name": contract.role,
        "description": contract.description,
        "spawn": "orchestration.session.spawn_lead" in contract.allow,
        "tool_groups_mode": "allowlist",
        "tool_groups": tool_groups,
        "require_policy_enforcement": bool(guardrail_policies),
    }
    if any(cap in _COS_OPS_TOOLS for cap in contract.allow):
        cos_ops_args = ["mcp"]
        if any(cap.startswith("tracker.") for cap in contract.allow):
            cos_ops_args.append("--enable-tracker")
        agent_spec["tools"] = {
            "cos-ops": {
                "type": "mcp",
                "command": "cos-ops",
                "args": cos_ops_args,
            }
        }
    agent_spec["executor"] = {
        "type": "omnigent",
        "config": {
            "harness": resolved_harness,
            "native_ask_user_question": False,
            "disallowed_tools": disallowed,
        },
    }
    agent_spec["guardrails"] = {
        "policies": guardrail_policies,
    }
    agent_spec["os_env"] = {
        "sandbox": {
            "type": "linux_bwrap",
            "write_paths": ["$COS_STATE_DIR"],
        }
    }

    guard_script = _render_pretooluse_guard_script(
        harness=_omnigent_guard_harness(resolved_harness),
        role=contract.role,
        forbidden_tools=disallowed,
        blocked_dispatch_roles=blocked_roles,
        forbidden_forge_ops=deny_ops,
        scope_to_agent_type=False,
    )

    rendered_spec = yaml.safe_dump(agent_spec, sort_keys=False)
    return {
        "config.yaml": rendered_spec,
        f"{contract.role}-guard.py": guard_script,
    }


def render_claude_code(contract: RoleContract) -> dict[str, str]:
    """Render standalone native Claude Code agent markdown + role-scoped PreToolUse guard."""
    tools: list[str] = []
    if "orchestration.session.spawn_lead" in contract.allow:
        tools.append("Agent")
    if "orchestration.session.message" in contract.allow:
        tools.append("SendMessage")
    if "owner.ask_card" in contract.allow:
        tools.append("AskUserQuestion")
    if "orchestration.session.observe" in contract.allow:
        tools.append("Monitor")
    for cap in contract.allow:
        tools.extend(_COS_OPS_TOOLS.get(cap, ()))

    disallowed: list[str] = []
    for cap in contract.forbid:
        disallowed.extend(_CLAUDE_FORBIDDEN_TOOLS.get(cap, ()))
    disallowed = _dedupe(disallowed)

    fm_dict: dict[str, Any] = {
        "name": contract.role,
        "description": contract.description,
    }
    if contract.role == "chief-of-staff":
        fm_dict["skills"] = ["chief-of-staff"]
    fm_dict["tools"] = _dedupe(tools)
    fm_dict["disallowedTools"] = disallowed
    frontmatter = yaml.safe_dump(fm_dict, sort_keys=False).strip()

    instructions_ref = (
        f"Follow role instructions in `{contract.instructions}`."
        if contract.instructions
        else "Follow the preloaded role skill instructions."
    )
    agent_md = (
        f"---\n{frontmatter}\n---\n\n"
        f"{instructions_ref} Use the typed `cos-ops` MCP tools "
        "for board, decisions, start-gate, values, on-duty pointer, and read+issue-only tracker "
        "operations, and native `Agent` / `SendMessage` / `Monitor` for top-level lead orchestration.\n"
    )

    guard_script = _render_pretooluse_guard_script(
        harness="claude-code",
        role=contract.role,
        forbidden_tools=disallowed,
        blocked_dispatch_roles=_blocked_dispatch_roles(contract.forbid),
        forbidden_forge_ops=_forge_deny_ops(contract.forbid),
        scope_to_agent_type=True,
    )

    # Do NOT emit project-wide permissions.deny here: that would strip Bash/Write/Edit
    # from leads and interactive sessions. Agent frontmatter restricts this agent's tools,
    # and the PreToolUse hook checks agent_type so only this role is restricted.
    settings_snippet = {
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": "*",
                    "hooks": [
                        {
                            "type": "command",
                            "command": f"python3 .claude/hooks/{contract.role}-guard.py",
                        }
                    ],
                }
            ]
        }
    }

    return {
        f"{contract.role}.md": agent_md,
        f"{contract.role}-guard.py": guard_script,
        "settings.hooks.json": json.dumps(settings_snippet, indent=2) + "\n",
    }


def render_agy(contract: RoleContract) -> dict[str, str]:
    """Render antigravity-native (agy 1.5+) permissions.deny + PreToolUse hooks.json + guard."""
    denied: list[str] = []
    for cap in contract.forbid:
        denied.extend(_AGY_FORBIDDEN_TOOLS.get(cap, ()))
    denied = _dedupe(denied)

    settings = {"permissions": {"deny": denied}}
    hooks = {
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": "*",
                    "hooks": [
                        {
                            "type": "command",
                            "command": f"python3 hooks/{contract.role}-guard.py",
                        }
                    ],
                }
            ]
        }
    }
    guard_script = _render_pretooluse_guard_script(
        harness="agy",
        role=contract.role,
        forbidden_tools=denied,
        blocked_dispatch_roles=_blocked_dispatch_roles(contract.forbid),
        forbidden_forge_ops=_forge_deny_ops(contract.forbid),
        scope_to_agent_type=False,
    )
    return {
        "settings.json": json.dumps(settings, indent=2) + "\n",
        "hooks.json": json.dumps(hooks, indent=2) + "\n",
        f"{contract.role}-guard.py": guard_script,
    }


def render_codex(contract: RoleContract) -> dict[str, str]:
    """Render valid Codex config.toml + PreToolUse hooks.json + fail-closed guard script."""
    sandbox_mode = (
        "read-only"
        if ("fs.write_code" in contract.forbid or "os.shell" in contract.forbid)
        else "workspace-write"
    )
    approval_policy = "never" if "os.shell" in contract.forbid else "on-request"
    denied: list[str] = []
    for cap in contract.forbid:
        denied.extend(_CODEX_FORBIDDEN_TOOLS.get(cap, ()))
    denied = _dedupe(denied)

    config_toml = "\n".join(
        [
            f"# Generated Codex adapter config for role '{contract.role}'",
            f'sandbox_mode = "{sandbox_mode}"',
            f'approval_policy = "{approval_policy}"',
            "",
            "[mcp_servers.cos-ops]",
            'command = "cos-ops"',
            'args = ["mcp", "--enable-tracker"]',
            "",
        ]
    )
    hooks = {
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": "*",
                    "hooks": [
                        {
                            "type": "command",
                            "command": f"python3 .codex/hooks/{contract.role}-guard.py",
                        }
                    ],
                }
            ]
        }
    }
    guard_script = _render_pretooluse_guard_script(
        harness="codex",
        role=contract.role,
        forbidden_tools=denied,
        blocked_dispatch_roles=_blocked_dispatch_roles(contract.forbid),
        forbidden_forge_ops=_forge_deny_ops(contract.forbid),
        scope_to_agent_type=False,
    )
    return {
        "config.toml": config_toml,
        "hooks.json": json.dumps(hooks, indent=2) + "\n",
        f"{contract.role}-guard.py": guard_script,
    }


def render_adapter(
    contract: RoleContract,
    target: str,
    *,
    harness: str | None = None,
) -> dict[str, str]:
    """Compile *contract* for *target*, failing closed if any forbid cannot be enforced."""
    if target not in SUPPORTED_TARGETS:
        raise ContractError(
            f"Unsupported target {target!r} (expected one of {', '.join(SUPPORTED_TARGETS)})"
        )
    if harness is not None and target != "omnigent":
        raise ContractError("--harness is only supported with --target omnigent")
    unenforceable = sorted(set(contract.forbid) - _TARGET_ENFORCEABLE_FORBIDS[target])
    if unenforceable:
        raise ContractError(
            f"Target {target!r} cannot structurally enforce forbidden capabilities: {', '.join(unenforceable)}"
        )
    if target == "omnigent":
        return render_omnigent(
            contract,
            harness=DEFAULT_OMNIGENT_HARNESS if harness is None else harness,
        )
    if target == "claude-code":
        return render_claude_code(contract)
    if target == "agy":
        return render_agy(contract)
    return render_codex(contract)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Compile a portable role capability contract for a target harness."
    )
    parser.add_argument(
        "--contract",
        required=True,
        type=Path,
        help="Path to role contract YAML (e.g. cos.role.yaml)",
    )
    parser.add_argument(
        "--target", required=True, choices=SUPPORTED_TARGETS, help="Target harness adapter"
    )
    parser.add_argument(
        "--harness",
        default=None,
        help="Target Omnigent executor harness (e.g. antigravity-native, claude-native; only valid with --target omnigent)",
    )
    parser.add_argument(
        "--out",
        type=Path,
        help="Output directory (if omitted, prints JSON bundle to stdout)",
    )
    args = parser.parse_args(argv)

    try:
        contract = load_contract(args.contract)
        rendered = render_adapter(contract, args.target, harness=args.harness)
    except ContractError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.out is not None:
        args.out.mkdir(parents=True, exist_ok=True)
        for rel_name, content in rendered.items():
            dest = args.out / rel_name
            dest.write_text(content, encoding="utf-8")
            if rel_name.endswith(".py"):
                dest.chmod(0o755)
    else:
        print(json.dumps(rendered, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
