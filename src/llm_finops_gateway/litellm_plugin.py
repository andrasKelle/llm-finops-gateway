"""The gateway's FinOps rules as a LiteLLM proxy plugin (ADR-0019).

Register it in the proxy config and point the ``LFG_*`` settings at the same price book,
policy file and ledger database the gateway uses::

    litellm_settings:
      callbacks: llm_finops_gateway.litellm_plugin.plugin

Per chat call, on `/v1/chat/completions` and on the Anthropic `/v1/messages` route that
Claude Code uses (ADR-0027), the plugin runs the same five steps as the gateway: attribution
(team from the
LiteLLM key's team alias, project and use case from ``X-Project`` and ``X-Use-Case``), price
book lookup (unknown model: 422 before the call), policy with an atomic budget reservation
(403 or 429 before the call), then settlement of the real usage into the shared ledger and
the ``X-FinOps-*`` response headers. The response body is left untouched.

Settlement happens once per request, in whichever hook sees the usage first: the response
headers hook for non-streaming chat completions (so the cost header can be set), the success
log event for streamed calls and for every `/v1/messages` call, whose response body carries
neither the provider nor LiteLLM's usage. The failure event releases the reservation.
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from fastapi import HTTPException
from litellm.integrations.custom_logger import CustomLogger
from prometheus_client import REGISTRY

from .alerts import Alerter
from .attribution import Attribution, attribution_from_headers
from .config import Settings
from .enforcement import alias_use_case, budget_headers, cost_headers, rejection
from .ledger import CostEntry, Ledger
from .metrics import Metrics
from .policy import BudgetStatus, PolicyEngine, PolicySet, estimate_cost, project_scope
from .pricing import PriceBook, UnknownModelError
from .providers.base import TokenUsage
from .reload import WatchedFile

log = logging.getLogger(__name__)

META = "finops"  # our one key inside LiteLLM's request metadata
CHAT_CALL_TYPES = frozenset({"completion", "acompletion"})
# `/v1/messages` (Claude Code and other Anthropic Messages clients, ADR-0027). On this route
# `metadata` is the Anthropic request field, so LiteLLM keeps its own under `litellm_metadata`.
MESSAGES_CALL_TYPES = frozenset({"anthropic_messages", "aanthropic_messages"})
# `/v1/responses` (OpenAI Responses API: Copilot with `wireApi` / `apiType` responses,
# ADR-0029). `input` and `instructions` replace `messages`, and `metadata` is the client's own
# field here as well.
# `/v1/responses/compact` arrives with a call type of its own (ADR-0039).
RESPONSES_CALL_TYPES = frozenset(
    {"responses", "aresponses", "compact_responses", "acompact_responses"}
)
# On these two routes LiteLLM's own metadata sits under `litellm_metadata`.
AGENT_CALL_TYPES = MESSAGES_CALL_TYPES | RESPONSES_CALL_TYPES
PENDING_MAX_AGE_S = 3600.0


@dataclass
class _Pending:
    """A reservation waiting for its usage."""

    request_id: str
    attr: Attribution
    model: str
    reserved_usd: Decimal
    warnings: list[str] = field(default_factory=list)
    project_reserved_usd: Decimal | None = None  # None: the project has no budget of its own
    model_scope: str | None = None  # counter key of the model budget that applied (ADR-0025)
    model_reserved_usd: Decimal = Decimal(0)
    use_case_scope: str | None = None  # counter key of the use case budget (ADR-0031)
    use_case_reserved_usd: Decimal = Decimal(0)
    model_alias: str | None = None  # the name the client called, when it was an alias
    created: float = field(default_factory=time.monotonic)


def _usage_of(obj: Any) -> TokenUsage | None:
    """Token usage from a LiteLLM response object or a usage mapping, if it has one."""
    usage = getattr(obj, "usage", None) if not isinstance(obj, dict) else obj.get("usage")
    if usage is None:
        return None

    def get(o: Any, name: str) -> Any:
        return o.get(name) if isinstance(o, dict) else getattr(o, name, None)

    prompt = get(usage, "prompt_tokens")
    completion = get(usage, "completion_tokens")
    if prompt is None or completion is None:
        return None
    details = get(usage, "prompt_tokens_details")
    cached = get(details, "cached_tokens") if details is not None else None
    # Anthropic cache writes, as LiteLLM reports them: the total and its split by lifetime.
    written = get(details, "cache_creation_tokens") if details is not None else None
    split = get(details, "cache_creation_token_details") if details is not None else None
    written_1h = get(split, "ephemeral_1h_input_tokens") if split is not None else None
    cdetails = get(usage, "completion_tokens_details")
    reasoning = get(cdetails, "reasoning_tokens") if cdetails is not None else None
    return TokenUsage(
        input_tokens=int(prompt),
        output_tokens=int(completion),
        cached_input_tokens=int(cached or 0),
        reasoning_tokens=int(reasoning or 0),
        cache_write_input_tokens=int(written or 0),
        cache_write_1h_input_tokens=int(written_1h or 0),
    )


def _key_block(user_api_key_dict: Any) -> dict[str, Any]:
    """The ``finops`` block of the key's LiteLLM metadata."""
    meta = getattr(user_api_key_dict, "metadata", None)
    block = meta.get(META) if isinstance(meta, dict) else None
    return block if isinstance(block, dict) else {}


def _key_defaults(user_api_key_dict: Any) -> dict[str, str]:
    """The project and use case the key carries in its ``finops`` block."""
    block = _key_block(user_api_key_dict)
    return {k: str(v) for k, v in block.items() if k in ("project", "use_case") and v}


def _system_chars(system: Any) -> int:
    """Characters of an Anthropic `system` prompt: a string or a list of text blocks."""
    if isinstance(system, str):
        return len(system)
    if isinstance(system, list):
        return sum(len(str(b.get("text", ""))) for b in system if isinstance(b, dict))
    return 0


def _responses_input(value: Any) -> tuple[list[dict[str, Any]], int]:
    """The `input` of a Responses request as messages for the estimate, plus the characters of
    the items that are not messages (function calls and their outputs)."""
    if isinstance(value, str):
        return [{"role": "user", "content": value}], 0
    items = [i for i in value if isinstance(i, dict)] if isinstance(value, list) else []
    messages = [i for i in items if "content" in i]
    return messages, sum(len(json.dumps(i)) for i in items if "content" not in i)


def _spoken(detail: dict[str, Any]) -> dict[str, Any]:
    """The rejection body on every route (ADR-0034). LiteLLM passes only ``detail["error"]`` on
    as the error message, and a coding agent or an editor shows the developer at most that
    message, so the explanation goes next to the code there; the bare code stays available as
    ``code``."""
    text = detail.get("message") or detail.get("hint")
    if not text:
        return detail
    return {**detail, "code": detail["error"], "error": f"{detail['error']}: {text}"}


def _seconds(start: Any, end: Any) -> float | None:
    """Duration between LiteLLM's start_time and end_time (datetimes or floats)."""
    try:
        delta = end - start
    except TypeError:
        return None
    return float(delta.total_seconds()) if hasattr(delta, "total_seconds") else float(delta)


class FinOpsPlugin(CustomLogger):
    """LiteLLM callback that enforces and settles the gateway's FinOps policy."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        price_book: PriceBook | None = None,
        policies: PolicySet | None = None,
        ledger: Ledger | None = None,
        metrics: Metrics | None = None,
        alerter: Alerter | None = None,
    ) -> None:
        super().__init__()
        self._settings = settings
        self._book = price_book
        self._policies = policies
        self._ledger = ledger
        self._metrics = metrics
        self._alerter = alerter
        self._engine: PolicyEngine | None = None
        self._pending: dict[str, _Pending] = {}
        self._book_watch: WatchedFile[PriceBook] | None = None
        self._policy_watch: WatchedFile[PolicySet] | None = None

    # ---- wiring ---------------------------------------------------------------------

    def _ensure(self) -> tuple[PriceBook, PolicyEngine, Ledger]:
        """Build the price book, policy engine and ledger on first use, from LFG_* settings
        unless they were injected."""
        if self._engine is None:
            settings = self._settings or Settings()
            if self._book is None:
                self._book_watch = WatchedFile(
                    settings.pricing_path, PriceBook.from_yaml, lambda b: f"version {b.version}"
                )
                self._book = self._book_watch.value
            if self._policies is None:
                if settings.policies_path.exists():
                    self._policy_watch = WatchedFile(
                        settings.policies_path,
                        PolicySet.from_yaml,
                        lambda p: f"version {p.version}",
                    )
                    self._policies = self._policy_watch.value
                else:
                    self._policies = PolicySet.empty()
            if self._ledger is None:
                self._ledger = Ledger(settings.database_url)
            if self._metrics is None:
                # The default registry is what LiteLLM's /metrics/ serves (with its
                # `prometheus` callback on), so the gateway's lfg_* series appear there too.
                try:
                    self._metrics = Metrics(registry=REGISTRY)
                except ValueError:  # already registered in this process
                    self._metrics = Metrics()
                    log.warning("lfg_* metrics already registered; using a private registry")
            if self._alerter is None:
                # Webhook alerts (ADR-0017) on the same events as the gateway's.
                self._alerter = Alerter(
                    settings.alert_webhook_url.get_secret_value()
                    if settings.alert_webhook_url
                    else None,
                    cooldown_seconds=settings.alert_cooldown_seconds,
                    currency=self._book.currency,
                    fmt=settings.alert_format,
                )
            self._engine = PolicyEngine(self._policies, self._ledger)
            log.info(
                "finops plugin ready: price book %s (%s), policies %s, %d models",
                self._book.version,
                self._book.currency,
                self._policies.version,
                len(self._book.models()),
            )
        assert self._book is not None and self._ledger is not None
        # Hot reload (files only; injected objects are the caller's business).
        if self._book_watch is not None:
            self._book = self._book_watch.get()
        if self._policy_watch is not None:
            policies = self._policy_watch.get()
            if policies is not self._policies:
                self._policies = policies
                self._engine.replace(policies)
        return self._book, self._engine, self._ledger

    def _sweep(self, ledger: Ledger) -> None:
        """Release reservations of requests that never reported back."""
        now = time.monotonic()
        for rid in [r for r, p in self._pending.items() if now - p.created > PENDING_MAX_AGE_S]:
            stale = self._pending.pop(rid)
            self._release(stale, ledger)
            log.warning("released stale reservation request_id=%s team=%s", rid, stale.attr.team)

    # ---- step 1 to 3: before the upstream call ---------------------------------------

    async def async_pre_call_hook(
        self, user_api_key_dict: Any, cache: Any, data: dict[str, Any], call_type: str
    ) -> dict[str, Any] | None:
        if call_type not in CHAT_CALL_TYPES and call_type not in AGENT_CALL_TYPES:
            return data
        book, engine, ledger = self._ensure()
        self._sweep(ledger)

        headers = (data.get("proxy_server_request") or {}).get("headers") or {}
        team = getattr(user_api_key_dict, "team_alias", None)
        if not team:
            raise HTTPException(
                status_code=400,
                detail=_spoken(
                    {
                        "error": "missing_attribution",
                        "missing": ["team"],
                        "hint": "The LiteLLM key belongs to no team; create keys with a team_id "
                        "whose team_alias matches a team in policies.yaml.",
                    }
                ),
            )
        # A key may carry a default project and use case in its LiteLLM metadata
        # (`metadata: {finops: {project: ..., use_case: ...}}` on /key/generate); the headers
        # win when present, unless the block says `pin: true`: then what the key carries is
        # binding and a header that says something else is refused (ADR-0035).
        defaults = _key_defaults(user_api_key_dict)
        pinned = _key_block(user_api_key_dict).get("pin") is True
        if pinned:
            for kind, header, noun in (
                ("project", "x-project", "project"),
                ("use_case", "x-use-case", "use case"),
            ):
                own, sent = defaults.get(kind), headers.get(header)
                if own and sent and sent != own:
                    alias = getattr(user_api_key_dict, "key_alias", None)
                    raise HTTPException(
                        status_code=403,
                        detail=_spoken(
                            {
                                "error": f"{kind}_not_allowed",
                                "message": f"key '{alias}' may only be used for {noun} "
                                f"'{own}', not '{sent}'",
                                "team": team,
                            }
                        ),
                    )
        project = headers.get("x-project") or defaults.get("project")
        use_case = headers.get("x-use-case") or defaults.get("use_case")
        if not project:
            raise HTTPException(
                status_code=400,
                detail=_spoken(
                    {
                        "error": "missing_attribution",
                        "missing_headers": ["X-Project"],
                        "hint": "Set X-Project so the call can be charged back, or give the key "
                        'a default project in its metadata ({"finops": {"project": ...}}); '
                        "the team comes from the LiteLLM key.",
                    }
                ),
            )
        # An alias row may name the use case its calls belong to (ADR-0036). A header or a
        # pinned key that says another one is refused; a key's default gives way to it.
        model = str(data.get("model") or "")
        if bound := book.use_case_of(model):
            said = headers.get("x-use-case") or (defaults.get("use_case") if pinned else None)
            if (mismatch := alias_use_case(model, bound, said)) is not None:
                raise HTTPException(status_code=403, detail=_spoken({**mismatch, "team": team}))
            use_case = bound
        base = attribution_from_headers(team, project, use_case, headers.get("x-run-id"))
        attr = Attribution(
            team=base.team,
            project=base.project,
            use_case=base.use_case,
            key_id=getattr(user_api_key_dict, "key_alias", None),
            run_id=base.run_id,
        )

        if not book.has(model):
            self._count(attr.team, model, "unpriced")
            raise HTTPException(status_code=422, detail=str(UnknownModelError(model)))
        # An alias is priced, allow-listed and budgeted as its target (ADR-0033); LiteLLM
        # keeps routing the name the client sent.
        alias = model if book.is_alias(model) else None
        model = book.target(model)

        messages = data.get("messages") or []
        policy = engine.resolve(attr.team)
        reserve_output = policy.budget.reserve_output_tokens if policy.budget else 1
        max_tokens = data.get("max_completion_tokens") or data.get("max_tokens")
        tool_chars = len(json.dumps(data["tools"])) if data.get("tools") else 0
        extra_chars = tool_chars + _system_chars(data.get("system"))
        if call_type in RESPONSES_CALL_TYPES:
            messages, item_chars = _responses_input(data.get("input"))
            max_tokens = data.get("max_output_tokens")
            extra_chars += item_chars + len(str(data.get("instructions") or ""))
        cap = engine.reserve_output_cap(attr.team, attr.project, model, attr.use_case)
        estimate = estimate_cost(
            book, model, messages, max_tokens, reserve_output, extra_chars, cap
        )
        decision = engine.check(attr, model, estimate)
        if not decision.allowed:
            self._count(attr.team, model, decision.violation or "blocked")
            if decision.violation == "budget_exceeded" and self._alerter is not None:
                self._alerter.budget_block(attr.team, decision.budget, decision.message or "")
            status_code, detail, extra = rejection(decision, attr, model, engine.version)
            raise HTTPException(status_code=status_code, detail=_spoken(detail), headers=extra)
        if decision.warnings and decision.budget is not None and self._alerter is not None:
            self._alerter.budget_warn(attr.team, decision.budget, decision.warnings[0])

        request_id = f"lt-{uuid.uuid4().hex}"
        self._pending[request_id] = _Pending(
            request_id,
            attr,
            model,
            decision.reserved_usd,
            list(decision.warnings),
            decision.project_reserved_usd if decision.project_budget is not None else None,
            decision.model_scope,
            decision.model_reserved_usd,
            decision.use_case_scope,
            decision.use_case_reserved_usd,
            alias,
        )
        meta_key = "litellm_metadata" if call_type in AGENT_CALL_TYPES else "metadata"
        data.setdefault(meta_key, {})[META] = {"request_id": request_id, "team": attr.team}
        return data

    def _count(self, team: str, model: str, outcome: str) -> None:
        if self._metrics is not None:
            self._metrics.requests.labels(team, model, outcome).inc()

    @staticmethod
    def _release(pending: _Pending, ledger: Ledger) -> None:
        if pending.reserved_usd:
            ledger.release(pending.attr.team, pending.reserved_usd)
        if pending.project_reserved_usd:
            ledger.release(
                project_scope(pending.attr.team, pending.attr.project),
                pending.project_reserved_usd,
            )
        if pending.model_scope is not None and pending.model_reserved_usd:
            ledger.release(pending.model_scope, pending.model_reserved_usd)
        if pending.use_case_scope is not None and pending.use_case_reserved_usd:
            ledger.release(pending.use_case_scope, pending.use_case_reserved_usd)

    # ---- step 4 and 5: settle, headers ------------------------------------------------

    def _settle(
        self,
        pending: _Pending,
        usage: TokenUsage,
        provider: str,
        litellm_cost: Any = None,
        latency_s: float | None = None,
    ) -> tuple[Decimal, BudgetStatus | None]:
        book, engine, ledger = self._ensure()
        cost = book.cost(
            pending.model,
            usage.input_tokens,
            usage.output_tokens,
            usage.cached_input_tokens,
            usage.cache_write_input_tokens,
            usage.cache_write_1h_input_tokens,
        )
        ledger.record(
            CostEntry(
                request_id=pending.request_id,
                team=pending.attr.team,
                project=pending.attr.project,
                use_case=pending.attr.use_case,
                provider=provider,
                model=pending.model,
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                cached_input_tokens=usage.cached_input_tokens,
                cache_write_input_tokens=usage.cache_write_input_tokens,
                cache_write_1h_input_tokens=usage.cache_write_1h_input_tokens,
                cost_usd=cost,
                price_book_version=book.version,
                key_id=pending.attr.key_id,
                run_id=pending.attr.run_id,
                model_alias=pending.model_alias,
            ),
            release_reserved=pending.reserved_usd,
            project_reserved=pending.project_reserved_usd,
            model_scope=pending.model_scope,
            model_reserved=pending.model_reserved_usd,
            use_case_scope=pending.use_case_scope,
            use_case_reserved=pending.use_case_reserved_usd,
        )
        log.info(
            "settled request_id=%s team=%s project=%s model=%s cost=%s litellm_cost=%s",
            pending.request_id,
            pending.attr.team,
            pending.attr.project,
            pending.model,
            cost,
            litellm_cost,
        )
        status = engine.budget_status(pending.attr.team)
        if self._metrics is not None:
            attr = pending.attr
            self._metrics.observe_cost(
                attr.team,
                attr.project,
                pending.model,
                cost,
                usage.input_tokens,
                usage.output_tokens,
            )
            self._count(attr.team, pending.model, "warned" if pending.warnings else "ok")
            if status is not None:
                self._metrics.budget_used.labels(attr.team).set(float(status.used_pct) / 100)
            if latency_s is not None:
                self._metrics.upstream_latency.labels(provider, pending.model).observe(latency_s)
        return cost, status

    def _project_status(self, pending: _Pending) -> BudgetStatus | None:
        return self._ensure()[1].project_budget_status(pending.attr.team, pending.attr.project)

    def _model_status(self, pending: _Pending) -> BudgetStatus | None:
        attr = pending.attr
        return self._ensure()[1].model_budget_status(attr.team, attr.project, pending.model)

    def _use_case_status(self, pending: _Pending) -> BudgetStatus | None:
        attr = pending.attr
        return self._ensure()[1].use_case_budget_status(attr.team, attr.project, attr.use_case)

    @staticmethod
    def _meta(container: dict[str, Any] | None) -> dict[str, Any] | None:
        for key in ("metadata", "litellm_metadata"):
            meta = (container or {}).get(key)
            found = meta.get(META) if isinstance(meta, dict) else None
            if isinstance(found, dict):
                return found
        return None

    async def async_post_call_response_headers_hook(
        self,
        data: dict[str, Any],
        user_api_key_dict: Any,
        response: Any,
        request_headers: dict[str, str] | None = None,
        litellm_call_info: dict[str, object] | None = None,
    ) -> dict[str, str] | None:
        meta = self._meta(data)
        if meta is None:
            return None
        book, engine, _ = self._ensure()
        request_id = str(meta["request_id"])
        headers = {"X-FinOps-Request-Id": request_id, "X-FinOps-Currency": book.currency}
        pending = self._pending.get(request_id)
        if pending is not None and pending.attr.run_id:
            headers["X-FinOps-Run-Id"] = pending.attr.run_id
        usage = _usage_of(response)
        if pending is not None and usage is not None:
            # Non-streaming: the usage is here, settle now so the cost travels in the headers.
            self._pending.pop(request_id, None)
            hidden = getattr(response, "_hidden_params", None) or {}
            provider = str(hidden.get("custom_llm_provider") or "litellm")
            cost, status = self._settle(pending, usage, provider)
            headers.update(cost_headers(request_id, cost, book.currency, usage.cached_input_tokens))
            headers.update(
                budget_headers(
                    status,
                    pending.warnings,
                    self._project_status(pending),
                    self._model_status(pending),
                    self._use_case_status(pending),
                )
            )
        else:
            # Streaming: the cost is settled from the success event once the stream ends.
            warnings = pending.warnings if pending is not None else []
            project_status = self._project_status(pending) if pending is not None else None
            model_status = self._model_status(pending) if pending is not None else None
            use_case_status = self._use_case_status(pending) if pending is not None else None
            headers.update(
                budget_headers(
                    engine.budget_status(str(meta["team"])),
                    warnings,
                    project_status,
                    model_status,
                    use_case_status,
                )
            )
        return headers

    async def async_log_success_event(
        self, kwargs: dict[str, Any], response_obj: Any, start_time: Any, end_time: Any
    ) -> None:
        meta = self._meta(kwargs.get("litellm_params"))
        if meta is None:
            return
        pending = self._pending.pop(str(meta["request_id"]), None)
        if pending is None:
            return  # settled in the headers hook
        slo = kwargs.get("standard_logging_object") or {}
        usage = _usage_of(response_obj)
        if usage is None and slo.get("prompt_tokens") is not None:
            usage = TokenUsage(
                input_tokens=int(slo.get("prompt_tokens") or 0),
                output_tokens=int(slo.get("completion_tokens") or 0),
            )
        if usage is None:
            log.warning("no usage for request_id=%s; releasing the reservation", pending.request_id)
            self._release(pending, self._ensure()[2])
            return
        provider = str(slo.get("custom_llm_provider") or "litellm")
        self._settle(
            pending, usage, provider, kwargs.get("response_cost"), _seconds(start_time, end_time)
        )

    async def async_log_failure_event(
        self, kwargs: dict[str, Any], response_obj: Any, start_time: Any, end_time: Any
    ) -> None:
        meta = self._meta(kwargs.get("litellm_params"))
        if meta is None:
            return
        pending = self._pending.pop(str(meta["request_id"]), None)
        if pending is not None:
            self._release(pending, self._ensure()[2])
            self._count(pending.attr.team, pending.model, "upstream_error")
            if self._alerter is not None:
                slo = kwargs.get("standard_logging_object") or {}
                self._alerter.upstream_failure(
                    str(slo.get("custom_llm_provider") or "litellm"),
                    "upstream_error",
                    pending.model,
                    str(kwargs.get("exception") or slo.get("error_str") or ""),
                )
            log.info("released reservation after failure request_id=%s", pending.request_id)


plugin = FinOpsPlugin()
