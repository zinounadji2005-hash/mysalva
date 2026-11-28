"""Two parallel outreach tracks for the matchmaking system.

Pipeline A talks to AI/SaaS brands (interest, budget, timeline, goal).
Pipeline B talks to YouTube creators (rates, media kit, availability).

Both reuse Writer's deterministic pre-send gate and outbox staging; only the
prompt, skills and prospect filter change. Prospects already in a live
matchmaking handoff are excluded — autonomous negotiation is paused there.
"""

from __future__ import annotations

import logging

from sellbird.agents.writer import Writer
from sellbird.brain import Brain
from sellbird.state import StateManager

logger = logging.getLogger("sellbird.dual_outreach")


class BrandWriter(Writer):
    """Pipeline A: ask a brand about a creator partnership and its budget."""

    prompt_name = "brand_writer"
    skills_agent = "brand_writer"
    brain_agent = "brand_writer"
    outreach_side = "brand"


class CreatorWriter(Writer):
    """Pipeline B: ask a creator for rates, a media kit and availability."""

    prompt_name = "creator_writer"
    skills_agent = "creator_writer"
    brain_agent = "creator_writer"
    outreach_side = "creator"


class DualOutreachPipeline:
    """Runs the brand and creator writing tracks independently."""

    def __init__(
        self,
        state: StateManager,
        config,
        env=None,
        brain: Brain | None = None,
    ):
        self.state = state
        self.config = config
        self.env = env
        self.brain = brain or Brain(state, config.brain, env=env)

    async def run(self, *, side: str = "", dry_run: bool = False) -> dict:
        """Run one track (or both). A dry run only counts eligible prospects."""
        mm = getattr(self.config, "matchmaking", None)
        if mm is None or not getattr(mm, "enabled", False):
            logger.debug("Dual outreach skipped: matchmaking.enabled=false")
            return {"brand": 0, "creator": 0, "dry_run": dry_run, "disabled": True}

        summary = {"brand": 0, "creator": 0, "dry_run": dry_run, "disabled": False}
        writers: list[tuple[str, type[Writer]]] = []
        if not side or side == "brand":
            writers.append(("brand", BrandWriter))
        if not side or side == "creator":
            writers.append(("creator", CreatorWriter))

        for name, writer_cls in writers:
            writer = writer_cls(self.brain, self.state, self.config, env=self.env)
            candidates = await writer._candidate_prospects()
            summary[name] = len(candidates)
            if dry_run:
                logger.info(
                    "[DRY RUN] %s outreach would write for %d prospect(s)",
                    name.capitalize(), len(candidates),
                )
                continue
            if not candidates:
                continue
            await writer.run()

        return summary
