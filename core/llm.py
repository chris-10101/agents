"""Claude calls through Pydantic AI, with cost logging, a budget for each agent and a daily cap for all of them."""

import copy
import logging
import re
import sqlite3
from collections.abc import Callable
from typing import Literal, NamedTuple, TypeVar

from pydantic import BaseModel
from pydantic_ai import Agent, NativeOutput
from pydantic_ai.capabilities import NativeTool
from pydantic_ai.exceptions import ModelAPIError, UnexpectedModelBehavior, UsageLimitExceeded
from pydantic_ai.models import Model
from pydantic_ai.models.anthropic import AnthropicModel, AnthropicModelSettings
from pydantic_ai.native_tools import WebSearchTool
from pydantic_ai.providers.anthropic import AnthropicProvider
from pydantic_ai.usage import RunUsage, UsageLimits

from core import config
from core.agents import Agent as PersonalAgent
from core.db import spent_today
from core.secrets import get_secret

# USD per million tokens: input, output, cache read, cache write.
PRICES = {"claude-opus-5-6": (4.00, 20.00, 0.20, 5.00)}

WEB_SEARCH_USD = 0.01  # per search

MAX_OUTPUT_TOKENS = 8000
MAX_REQUESTS = 2  # the first try plus one retry if the answer doesn't fit the schema

# Limits for one investigation, where Claude chooses what to look at.
class Looking(NamedTuple):
    requests: int
    input_tokens: int  # added up over every request; most of it is cached and cheap
    output_tokens: int
    searches: int
    reserve_usd: float


FULL_LOOK = Looking(14, 200_000, 12_000, 3, 0.75)
QUICK_LOOK = Looking(7, 120_000, 8_000, 1, 0.40)

T = TypeVar("T", bound=BaseModel)
log = logging.getLogger(__name__)


class SpendCapReached(RuntimeError):
    """Stop the run: today's budget is used."""


class ClaudeUnavailable(RuntimeError):
    """Stop the run: bad key, no credit or an outage. The next lead would fail too."""


class BadAnswer(RuntimeError):
    """Only this lead failed; the run can carry on."""


def cost_usd(model: str, usage: RunUsage) -> float:
    price_in, price_out, price_read, price_write = PRICES[model]
    # Pydantic AI's input_tokens already includes cached tokens.
    fresh = usage.input_tokens - usage.cache_read_tokens - usage.cache_write_tokens
    return (
        fresh * price_in
        + usage.output_tokens * price_out
        + usage.cache_read_tokens * price_read
        + usage.cache_write_tokens * price_write
    ) / 1_000_000 + usage.details.get("web_search_requests", 0) * WEB_SEARCH_USD


class LLM:
    def __init__(self, db: sqlite3.Connection, model: Model | None = None):
        self.db = db
        self.agent: PersonalAgent | None = None
        self.model = model or AnthropicModel(
            config.MODEL, provider=AnthropicProvider(api_key=get_secret("anthropic_api_key"))
        )

    def for_agent(self, agent: PersonalAgent | None) -> "LLM":
        """The same Claude, with calls counted against this agent's budget."""
        other = copy.copy(self)
        other.agent = agent
        return other

    def ask(
        self,
        purpose: str,
        output_type: type[T],
        instructions: str,
        prompt: str,
        effort: Literal["low", "medium", "high"] = "medium",
    ) -> T:
        # Reserve the worst case for the whole call, so the cap holds even after a retry.
        price_in, price_out, *_ = PRICES[config.MODEL]
        input_tokens = (len(instructions) + len(prompt)) / 2 + MAX_OUTPUT_TOKENS  # a retry resends the answer
        self._check_budget(
            MAX_REQUESTS * (input_tokens * price_in + MAX_OUTPUT_TOKENS * price_out) / 1_000_000)
        agent = Agent(
            self.model,
            output_type=NativeOutput(output_type),
            instructions=instructions,
            model_settings=AnthropicModelSettings(
                max_tokens=MAX_OUTPUT_TOKENS, anthropic_effort=effort
            ),
            retries=MAX_REQUESTS - 1,
        )
        return self._run(purpose, agent, prompt, UsageLimits(request_limit=MAX_REQUESTS))

    def investigate(self, purpose: str, output_type: type[T], instructions: str, prompt: str,
                    tools: dict[str, Callable[..., str]], quick: bool = False) -> T:
        """Let Claude choose what to look at, with the tools on this agent's list. Only ever pass ones that read."""
        def allowed(name: str) -> bool:
            return self.agent is None or name in self.agent.tools  # no agent: a trial run by hand
        look = QUICK_LOOK if quick else FULL_LOOK
        self._check_budget(look.reserve_usd)
        agent = Agent(
            self.model,
            output_type=NativeOutput(output_type),
            instructions=instructions,
            tools=[tool for name, tool in tools.items() if allowed(name)],
            capabilities=[NativeTool(WebSearchTool(max_uses=look.searches))] if allowed("web_search") else [],
            model_settings=AnthropicModelSettings(
                max_tokens=MAX_OUTPUT_TOKENS, anthropic_effort="medium", anthropic_cache=True
            ),
            retries=1,
        )
        return self._run(purpose, agent, prompt, UsageLimits(
            request_limit=look.requests, input_tokens_limit=look.input_tokens,
            output_tokens_limit=look.output_tokens))

    def _run(self, purpose: str, agent: Agent, prompt: str, limits: UsageLimits):
        usage = RunUsage()  # passed in so failed calls are still costed
        try:
            result = agent.run_sync(prompt, usage=usage, usage_limits=limits)
            if errors := set(re.findall(r"error_code'?\"?: '?\"?(\w+)", str(result.all_messages()))) - {"None"}:
                log.warning("%s: web search trouble: %s", purpose, ", ".join(sorted(errors)))
            return result.output
        except ModelAPIError as error:
            raise ClaudeUnavailable(f"Claude call failed: {error}") from error
        except (UnexpectedModelBehavior, UsageLimitExceeded) as error:
            raise BadAnswer(f"Claude gave no usable answer: {error}") from error
        finally:
            self.db.execute(
                "INSERT INTO costs (agent, purpose, model, input_tokens, output_tokens, usd)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (self.agent.id if self.agent else "", purpose, config.MODEL, usage.input_tokens, usage.output_tokens,
                 cost_usd(config.MODEL, usage)),
            )

    def _check_budget(self, worst: float) -> None:
        spent = spent_today(self.db)
        if spent + worst > config.DAILY_SPEND_CAP_USD:
            raise SpendCapReached(
                f"Daily cap of ${config.DAILY_SPEND_CAP_USD:.2f} reached (${spent:.2f} spent)"
            )
        if self.agent and (own := spent_today(self.db, self.agent.id)) + worst > self.agent.daily_budget_usd:
            raise SpendCapReached(
                f"{self.agent.name} has used its ${self.agent.daily_budget_usd:.2f} for today (${own:.2f} spent)")
