"""Native public-contract entry point; the Agent loop belongs to DeerFlow."""
from __future__ import annotations

import sys
from dataclasses import replace

if sys.version_info < (3, 12):
    raise RuntimeError("The native DeerFlow rental extension requires Python 3.12+")

from deerflow_extension_api import PluginContribution, extension

from rent_agent.config import Settings
from rent_agent.deerflow_plugin.config import RentalPluginConfig
from rent_agent.deerflow_plugin.lifecycle import RentalLifecycle
from rent_agent.deerflow_plugin.middleware import RentalMiddlewareContributor
from rent_agent.deerflow_plugin.service import RentalService
from rent_agent.deerflow_plugin.state import RentalStore
from rent_agent.deerflow_plugin.tools import build_tools
from rent_agent.scraper.scheduling import SchedulingPolicy


@extension(api="0.2.8", name="rent-agent")
def install(registry, config):
    cfg = RentalPluginConfig.model_validate(dict(config))
    store = RentalStore(cfg.storage_path)
    settings = replace(Settings(), sources=cfg.sources, api_wall_clock_budget_sec=cfg.search_budget_sec)
    service = RentalService(store, settings, scheduling_policy=SchedulingPolicy(cfg.source_scheduling))
    accepted = registry.plugin(PluginContribution(
        namespace="rent.agent", title="HomeScout", description="按真实房源和用户条件搜索、比较与解释",
        enabled=cfg.enabled, tools=build_tools(service, cfg),
    ))
    if accepted is not True:
        raise RuntimeError("This host does not support the native rental plugin contract")
    if cfg.enabled:
        registry.task_lifecycle(RentalLifecycle(cfg))
        registry.middlewares(RentalMiddlewareContributor(service))
