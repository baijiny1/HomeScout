"""Host-owned run lifetime; no process-global session registry."""
from rent_agent.deerflow_plugin.config import RentalPluginConfig
from rent_agent.deerflow_plugin.run_context import RunBinding


class RentalLifecycle:
    def __init__(self, config: RentalPluginConfig | None = None):
        self.config = config

    async def on_task_start(self, app_store, task_store, info):
        if info.agent_name != 'rental':
            return
        cfg = self.config
        task_store.set(RunBinding(info.run_id,
                                  max_tool_calls=cfg.max_tool_calls if cfg else 8,
                                  max_searches=cfg.max_searches if cfg else 2))

    async def on_task_stop(self, app_store, task_store, info, outcome):
        binding = task_store.get(RunBinding)
        if binding:
            binding.cancel()
