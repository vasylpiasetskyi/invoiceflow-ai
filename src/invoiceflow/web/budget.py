"""The "processing is paused" notice: is the daily LLM spend cap reached right now?"""

from datetime import UTC, datetime

from fastapi import Request

from invoiceflow.llm.budget import budget_state
from invoiceflow.settings import Settings


async def note_budget(request: Request) -> None:
    """Router dependency: put the budget state on the request for `render`.

    Without a cap this makes no query.
    """
    settings: Settings = request.app.state.settings
    request.state.llm_budget = await budget_state(
        getattr(request.app.state, "sessionmaker", None),
        settings.llm_daily_spend_cap_usd,
        datetime.now(UTC),
    )
