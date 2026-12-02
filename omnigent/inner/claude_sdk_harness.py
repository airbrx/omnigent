"""
``harness: claude-sdk`` wrap.

Thin module exposing :func:`create_app` — the entrypoint the
shared :mod:`omnigent.runtime.harnesses._runner` invokes after
the parent process resolves ``"claude-sdk"`` to this module via
:data:`omnigent.runtime.harnesses._HARNESS_MODULES`.

Internally, instantiates :class:`omnigent.runtime.harnesses._executor_adapter.ExecutorAdapter`
around a :class:`omnigent.inner.claude_sdk_executor.ClaudeSDKExecutor`
configured from env vars the parent process sets before spawning.

V1 config-flow limitation (documented in the design doc's
Autonomous decisions section): config arrives via env vars rather
than per-spec data on the request body. Omnigent sets these env vars
in its own process before calling
:meth:`HarnessProcessManager.get_client`; the spawned subprocess
inherits them. Single-config-per-AP-process; multi-spec
deployments need a per-spawn env override (follow-up).

Env vars read at startup:

- ``HARNESS_CLAUDE_SDK_MODEL``: model identifier, e.g.
  ``"databricks-claude-opus-4-6"``. ``None`` falls back to
  Claude SDK's own default.
- ``HARNESS_CLAUDE_SDK_CONTEXT_WINDOW``: the spec's declared
  ``executor.context_window`` in tokens, e.g. ``"1000000"``. Sizes the
  history a restarted client replays; unset resolves it from the model.
- ``HARNESS_CLAUDE_SDK_GATEWAY``: ``"1"`` / ``"true"`` to route
  through a vendor-neutral gateway (base URL + bearer-token
  command + model). The Databricks Unity Gateway is one producer of
  this transport; generic ``key`` / ``gateway`` providers are
  another. Otherwise the SDK uses its built-in API path.
- ``HARNESS_CLAUDE_SDK_DATABRICKS_PROFILE``: Databricks-specific
  ``~/.databrickscfg`` profile name, used by the executor for
  Databricks credential resolution / token refresh when the
  gateway transport was fed from a Databricks profile, e.g.
  ``"<your-profile>"``.
- ``HARNESS_CLAUDE_SDK_CWD``: working directory the SDK launches
  the Claude CLI in. ``None`` falls back to the subprocess's
  inherited cwd.
- ``HARNESS_CLAUDE_SDK_PERMISSION_MODE``: SDK permission mode
  (``"auto"``, ``"bypassPermissions"``, ``"acceptEdits"``,
  ``"plan"``, ``"dontAsk"``, ``"default"``). Defaults to
  ``"auto"`` so the agent runs autonomously with background
  safety checks.
- ``HARNESS_CLAUDE_SDK_SYSTEM_PROMPT_PRESET``: ``claude_code`` appends
  agent instructions to Claude Code's prompt. Unset keeps the custom prompt.
- ``HARNESS_CLAUDE_SDK_OS_ENV``: JSON-encoded :class:`OSEnvSpec`
  (from :func:`dataclasses.asdict`) controlling the SDK's
  native OS-tool exposure. When set, the inner executor builds
  the OSEnvSpec from this payload and the SDK exposes
  ``Bash/Read/Edit/Write/Glob/Grep`` to the LLM. When unset,
  the wrap falls back to a default
  ``OSEnvSpec(type="caller_process", sandbox=type="none")`` so
  Omnigent mode parity with the legacy non-AP path holds for
  specs that don't declare an ``os_env:`` block.
- ``HARNESS_CLAUDE_SDK_RETRY_POLICY``: JSON-encoded
  :class:`RetryPolicy` (from :func:`dataclasses.asdict`)
  carrying the spec's ``llm.retry`` budget. When set, the
  inner ``ClaudeSDKExecutor`` constructs the policy from this
  payload and threads ``policy.claude_cli.env()`` through to
  the Claude CLI subprocess (``ANTHROPIC_MAX_RETRIES``,
  ``ANTHROPIC_REQUEST_TIMEOUT_SECONDS``). When unset, the
  executor's default ``RetryPolicy()`` applies — matches AP's
  ``_serialize_retry_policy`` "omit on default" optimization.
  Phase 1f of ``designs/RETRY_ACROSS_HARNESSES.md``.
- ``HARNESS_CLAUDE_SDK_SKILLS_FILTER``: JSON-encoded
  ``str | list[str]`` carrying ``spec.skills_filter``. When
  unset, falls back to ``"all"`` (the SDK's default). Plumbed
  end-to-end so ``skills: none`` in the spec actually produces
  ``ClaudeAgentOptions(skills=[], setting_sources=[])`` — the
  pair that suppresses both host-discovered (user/project)
  skills and the SDK's auto-default of
  ``setting_sources=["user","project"]``. Because those empty
  sources also hide a project's ``disableClaudeAiConnectors``
  opt-out, ``"none"`` carries that opt-out in the launch
  settings and sets ``ENABLE_CLAUDEAI_MCP_SERVERS=false`` for
  the CLI (older Claude Code builds predate the setting), so
  claude.ai connectors stay off.
- ``HARNESS_CLAUDE_SDK_BUNDLE_DIR``: Absolute path to the
  agent bundle's extracted root. When set, the inner executor
  passes ``plugins=[{"type": "local", "path": <bundle_dir>}]``
  to the SDK so any ``<bundle>/skills/<dir>/SKILL.md`` files
  surface as agent-bundled skills (regardless of
  ``skills_filter``). Unset for agents without a bundled-skills
  directory.
- ``HARNESS_CLAUDE_SDK_AGENT_NAME``: Agent display name. Used
  when ``HARNESS_CLAUDE_SDK_BUNDLE_DIR`` is set to write the
  bundle's ``.claude-plugin/plugin.json`` manifest with a
  stable plugin name (so bundled skills show as
  ``<agent>:<skill>`` rather than the bundle's tmpdir
  basename).
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from fastapi import FastAPI

from omnigent.inner.claude_sdk_executor import ClaudeSDKExecutor
from omnigent.inner.datamodel import OSEnvSpec
from omnigent.inner.executor import Executor
from omnigent.inner.os_env_serialization import resolve_harness_os_env
from omnigent.runner.identity import runner_mcp_disabled_servers_active_harnesses
from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
from omnigent.spec.types import RetryPolicy

_logger = logging.getLogger(__name__)

# Env-var keys the wrap reads at executor construction time. See
# the module docstring for semantics. Centralizing as constants
# so misconfigurations surface as a single grep target.
_ENV_MODEL = "HARNESS_CLAUDE_SDK_MODEL"
_ENV_CONTEXT_WINDOW = "HARNESS_CLAUDE_SDK_CONTEXT_WINDOW"
_ENV_GATEWAY = "HARNESS_CLAUDE_SDK_GATEWAY"
_ENV_DATABRICKS_PROFILE = "HARNESS_CLAUDE_SDK_DATABRICKS_PROFILE"
_ENV_GATEWAY_HOST = "HARNESS_CLAUDE_SDK_GATEWAY_HOST"
_ENV_CWD = "HARNESS_CLAUDE_SDK_CWD"
_ENV_PERMISSION_MODE = "HARNESS_CLAUDE_SDK_PERMISSION_MODE"
_ENV_SYSTEM_PROMPT_PRESET = "HARNESS_CLAUDE_SDK_SYSTEM_PROMPT_PRESET"
_ENV_OS_ENV = "HARNESS_CLAUDE_SDK_OS_ENV"
_ENV_RETRY_POLICY = "HARNESS_CLAUDE_SDK_RETRY_POLICY"
_ENV_SKILLS_FILTER = "HARNESS_CLAUDE_SDK_SKILLS_FILTER"
_ENV_BUNDLE_DIR = "HARNESS_CLAUDE_SDK_BUNDLE_DIR"
_ENV_AGENT_NAME = "HARNESS_CLAUDE_SDK_AGENT_NAME"
_ENV_GATEWAY_BASE_URL = "HARNESS_CLAUDE_SDK_GATEWAY_BASE_URL"
_ENV_GATEWAY_AUTH_COMMAND = "HARNESS_CLAUDE_SDK_GATEWAY_AUTH_COMMAND"
_ENV_GATEWAY_AUTH_REFRESH_INTERVAL_MS = "HARNESS_CLAUDE_SDK_GATEWAY_AUTH_REFRESH_INTERVAL_MS"
# Shell command the Claude CLI invokes to retrieve a bearer token.
# Set by the Omnigent workflow layer when executor.auth: {type: api_key, …} is
# declared.  Passed into ClaudeSDKExecutor.api_key_helper so it reaches
# settings.apiKeyHelper at turn time (not read from os.environ — the
# executor strips ANTHROPIC_API_KEY before connecting to avoid subscription
# auth being bypassed).
_ENV_API_KEY_HELPER = "HARNESS_CLAUDE_SDK_API_KEY_HELPER"

# Default permission mode for the Claude SDK. ``"auto"`` auto-approves
# tool calls with background safety checks that verify actions align
# with the request.
_DEFAULT_PERMISSION_MODE = "auto"


def _resolve_os_env() -> OSEnvSpec:
    """Decode the supplied policy without downgrading malformed configuration."""
    return resolve_harness_os_env(_ENV_OS_ENV)


def _resolve_retry_policy() -> RetryPolicy:
    """
    Resolve the inner-executor :class:`RetryPolicy` from env config.

    Reads :data:`_ENV_RETRY_POLICY` and delegates to
    :meth:`RetryPolicy.from_json` for the round-trip. Falls
    back to ``RetryPolicy()`` (defaults) when the env var is
    missing — Omnigent omits the env var when ``llm.retry`` matches
    defaults, so this is the common path.

    Validation/parse errors are logged and demoted to the
    default policy rather than propagating, since a malformed
    retry payload shouldn't prevent the harness from booting —
    we'd rather use the conservative default and surface the
    bad config in logs than fail to start. Phase 1f of
    ``designs/RETRY_ACROSS_HARNESSES.md``.

    :returns: A :class:`RetryPolicy` to hand to
        :class:`ClaudeSDKExecutor`.
    """
    raw = os.environ.get(_ENV_RETRY_POLICY, "").strip()
    if not raw:
        return RetryPolicy()
    try:
        return RetryPolicy.from_json(raw)
    except ValueError as exc:
        _logger.warning(
            "%s could not be parsed (%s); falling back to default RetryPolicy",
            _ENV_RETRY_POLICY,
            exc,
        )
        return RetryPolicy()


def _is_iris_agent(agent_name: str | None) -> bool:
    """Is this harness running Iris (or a fork of her)?

    Defers to ``airbrx.iris.package.is_iris`` rather than re-deriving the
    name test, so the two cannot drift; that helper already gates every
    Iris tool dispatch. Imported lazily and failing open to ``False``,
    because this harness must start for every other agent even if the
    airbrx package is absent from the install.
    """
    if not agent_name:
        return False
    try:
        from types import SimpleNamespace

        from omnigent.airbrx.iris.package import is_iris
    except ImportError:
        return False
    return is_iris(SimpleNamespace(name=agent_name))


def _is_eva_agent(agent_name: str | None) -> bool:
    """Is this harness running Eva (or a fork of her)?

    Same shape and the same reasons as :func:`_is_iris_agent`: defers to
    ``airbrx.eva.package.is_eva`` so the name test lives in one place, imports
    lazily, and fails open to ``False`` so the harness still starts for every
    other agent when the airbrx package is absent.
    """
    if not agent_name:
        return False
    try:
        from types import SimpleNamespace

        from omnigent.airbrx.eva.package import is_eva
    except ImportError:
        return False
    return is_eva(SimpleNamespace(name=agent_name))


def _is_tally_agent(agent_name: str | None) -> bool:
    """Is this harness running Tally (or a fork of her)?

    Same shape and the same reasons as :func:`_is_eva_agent`: defers to
    ``airbrx.tally.package.is_tally``, imports lazily, and fails open to
    ``False`` so the harness still starts when the airbrx package is absent.
    """
    if not agent_name:
        return False
    try:
        from types import SimpleNamespace

        from omnigent.airbrx.tally.package import is_tally
    except ImportError:
        return False
    return is_tally(SimpleNamespace(name=agent_name))


def _resolve_skills_filter() -> str | list[str]:
    """
    Resolve the inner-executor ``skills_filter`` from env config.

    Reads :data:`_ENV_SKILLS_FILTER` and decodes the JSON-encoded
    ``str | list[str]`` (``"all"``, ``"none"``, or a list of skill
    names). When the env var is missing or malformed, falls back
    to ``"all"`` — the SDK's default behavior of loading every
    host-discovered skill.

    :returns: ``"all"``, ``"none"``, or a list of skill names.
    """
    raw = os.environ.get(_ENV_SKILLS_FILTER, "").strip()
    if not raw:
        return "all"
    try:
        decoded = json.loads(raw)
    except json.JSONDecodeError as exc:
        _logger.warning(
            "%s is not valid JSON (%s); falling back to 'all'",
            _ENV_SKILLS_FILTER,
            exc,
        )
        return "all"
    if isinstance(decoded, str) and decoded in ("all", "none"):
        return decoded
    if isinstance(decoded, list) and all(isinstance(s, str) for s in decoded):
        return decoded
    _logger.warning(
        "%s decoded to unsupported shape %r; falling back to 'all'",
        _ENV_SKILLS_FILTER,
        decoded,
    )
    return "all"


def _resolve_context_window() -> int | None:
    """
    Resolve the spec-declared context window from env config.

    :returns: The positive window in tokens, or ``None`` when unset or
        malformed so the executor resolves the window from the model.
    """
    raw = os.environ.get(_ENV_CONTEXT_WINDOW, "").strip()
    if not raw:
        return None
    try:
        window = int(raw)
    except ValueError:
        _logger.warning("%s is not an integer (%r); ignoring it", _ENV_CONTEXT_WINDOW, raw)
        return None
    return window if window > 0 else None


def _build_claude_sdk_executor() -> Executor:
    """
    Construct a :class:`ClaudeSDKExecutor` from env-var config.

    Called lazily by the :class:`ExecutorAdapter` on the first
    turn. Heavyweight init (CLI discovery, eager Databricks
    credential resolution) happens at this point — operators
    see the failure surface as a startup error on the first
    request, not at FastAPI app boot.

    :returns: A configured :class:`ClaudeSDKExecutor` instance.
    :raises OSError: If ``HARNESS_CLAUDE_SDK_GATEWAY`` is set
        but credentials are missing — the inner executor's
        constructor fails loud (matches its existing behavior).
    """
    gateway_raw = os.environ.get(_ENV_GATEWAY, "").strip().lower()
    gateway = gateway_raw in ("1", "true", "yes")
    bundle_dir_raw = os.environ.get(_ENV_BUNDLE_DIR, "").strip()
    bundle_dir = Path(bundle_dir_raw) if bundle_dir_raw else None
    agent_name_raw = os.environ.get(_ENV_AGENT_NAME, "").strip()
    agent_name = agent_name_raw or None
    return ClaudeSDKExecutor(
        active_harnesses=runner_mcp_disabled_servers_active_harnesses(),
        # Run the CLI in the session workspace: an explicit
        # HARNESS_CLAUDE_SDK_CWD wins, else the runner's
        # OMNIGENT_RUNNER_WORKSPACE (the folder the user launched in, and
        # the same one the tmux terminal uses), else the process cwd.
        # Without the workspace fallback the CLI ran out of the runner
        # daemon's $HOME — disagreeing with the terminal and rooting the
        # sandbox at the whole home dir. Mirrors goose / kimi / pi / qwen
        # / hermes harness cwd resolution.
        cwd=os.environ.get(_ENV_CWD) or os.environ.get("OMNIGENT_RUNNER_WORKSPACE") or None,
        os_env=_resolve_os_env(),
        model=os.environ.get(_ENV_MODEL),
        context_window=_resolve_context_window(),
        permission_mode=os.environ.get(_ENV_PERMISSION_MODE, _DEFAULT_PERMISSION_MODE),
        system_prompt_preset=os.environ.get(_ENV_SYSTEM_PROMPT_PRESET) or None,
        gateway=gateway,
        databricks_profile=os.environ.get(_ENV_DATABRICKS_PROFILE),
        gateway_host=os.environ.get(_ENV_GATEWAY_HOST) or None,
        base_url_override=os.environ.get(_ENV_GATEWAY_BASE_URL) or None,
        gateway_auth_command=os.environ.get(_ENV_GATEWAY_AUTH_COMMAND) or None,
        gateway_auth_refresh_interval_ms=os.environ.get(_ENV_GATEWAY_AUTH_REFRESH_INTERVAL_MS)
        or None,
        retry_policy=_resolve_retry_policy(),
        bundle_dir=bundle_dir,
        agent_name=agent_name,
        skills_filter=_resolve_skills_filter(),
        # Iris's contract is four read-only tools and no ambient ones. Without
        # this the CLI also loads the operator's own MCP configuration, and a
        # verified fixture turn carried 154 tools: Iris's four plus 150 from
        # personal connectors, including Gmail send_message and trash_message,
        # Calendar delete_event and Drive trash_file — on a session whose
        # tool-boundary guardrail had failed to load. `skills: none` already
        # closes the equivalent hole for host skills; nothing closed it for MCP.
        #
        # Scoped to Iris deliberately. Every other agent keeps today's
        # behaviour, because an agent the operator built around their own
        # connectors has a legitimate claim to them and Iris does not.
        #
        # Eva has the same contract (only the outreach tools, "no tool this
        # app does not expose") and the same hole. Measured on her bridge
        # host's runner logs: runs on 2026-09-23 and 24 listed 12 of the
        # operator's claude.ai connector servers (Gmail, Slack, Drive, Ramp,
        # Linear among them) and up to 422 of their tools beside her own.
        #
        # Tally has the same contract again (four read-only portal tools and
        # nothing ambient), so she is added by name the same way.
        strict_mcp_config=(
            _is_iris_agent(agent_name) or _is_eva_agent(agent_name) or _is_tally_agent(agent_name)
        ),
        # Iris declares `skills: none`, and her three bundled skills reach her
        # as INSTRUCTIONS, not as something to invoke: `bundle_root()` folds
        # every SKILL.md body into AGENTS.md (1728 -> 5780 characters). Her own
        # policy denies `load_skill`, and `tests/test_host.py` has asserted that
        # refusal since it shipped. So the `Skill` tool is redundant for her.
        #
        # It is also, as far as one measured turn shows, ungated. On
        # production session 35340ac1 (host 605f4d3d, so #30's ALLOW logging
        # was live) `ToolSearch` ran at 09:23:31 and the turn made no
        # `/policies/evaluate` call for it - its only two bracket the turn,
        # where the LLM-request and LLM-response phases sit. Invocation
        # implies that POST: `_can_use_tool_gate` -> `_evaluate_tool_call_policy`
        # has no branch that skips it for a non-`mcp__omnigent__` tool once an
        # evaluator is wired, and one was, because those two calls happened.
        # So the callback was not invoked, and the `load_skill` refusal it
        # would have carried could not fire.
        #
        # Do NOT re-derive the opposite from `CanUseToolShadowedWarning`. That
        # warning is computed only from `allowed_tools` entries that allow a
        # whole tool; it lists what IS shadowed and implies nothing about
        # anything else. Its own text says settings-file allow rules "can also
        # shadow the callback but are not visible here". A tool's absence from
        # it is not evidence the callback runs for that tool. Two of us read it
        # that way and were wrong.
        #
        # Even so, removing `Skill` is defence in depth first: it holds whether
        # or not the gate is consulted, which is why it is worth doing.
        #
        # `ToolSearch` is deliberately left: she uses it to find her own tools,
        # it returns references and executes nothing. Skill loading is
        # execution surface, which is the whole difference.
        #
        # Eva gets the same. She declares `skills: none`, her bundle ships no
        # skills at all (config.yaml and AGENTS.md only), and her
        # tool_boundary already denies `Skill` and allows `ToolSearch` as
        # discovery. So this takes away nothing she uses and closes the same
        # possibly-ungated path.
        #
        # Tally the same: `skills: none`, no bundled skills, and her
        # tool_boundary allows only her four reads and `ToolSearch`.
        disallowed_tools=(
            ["Skill"]
            if _is_iris_agent(agent_name)
            or _is_eva_agent(agent_name)
            or _is_tally_agent(agent_name)
            else None
        ),
        api_key_helper=os.environ.get(_ENV_API_KEY_HELPER) or None,
    )


def create_app() -> FastAPI:
    """
    Build the claude-sdk harness's FastAPI app.

    Required entry point per the harness contract — the runner
    imports this module (resolved from
    :data:`omnigent.runtime.harnesses._HARNESS_MODULES`) and
    invokes ``create_app()`` to get the app it serves.

    :returns: The FastAPI app from :class:`ExecutorAdapter`'s
        :meth:`build` method, with all routes from the harness
        API subset wired up. The wrapped
        :class:`ClaudeSDKExecutor` is constructed lazily on the
        first turn.
    """
    adapter = ExecutorAdapter(
        executor_factory=_build_claude_sdk_executor, executor_factory_on_thread=True
    )
    return adapter.build()
