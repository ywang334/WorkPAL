"""The five engineering stages and their existing public contracts."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import get_args

from apps.orchestrator.detail import DetailEngine
from apps.orchestrator.detail_api import install_detail_routes
from apps.orchestrator.hardware import HardwareEngine
from apps.orchestrator.hardware_api import install_hardware_routes
from apps.orchestrator.requirements import RequirementsEngine
from apps.orchestrator.requirements_api import install_requirements_routes
from apps.orchestrator.software import SoftwareEngine
from apps.orchestrator.software_api import install_software_routes
from apps.orchestrator.strategy import StrategyEngine
from apps.orchestrator.strategy_api import install_strategy_routes
from packages.contracts.pipeline import PipelineStage


@dataclass(frozen=True)
class Stage:
    name: PipelineStage
    engine: type
    routes: Callable
    project_field: str = "project"
    requires: tuple[str, ...] = ()


# Dependencies are constructor inputs, not automatic approval to run a later stage.
STAGES = (
    Stage("requirements", RequirementsEngine, install_requirements_routes, "module_name"),
    Stage("strategy", StrategyEngine, install_strategy_routes, requires=("requirements",)),
    Stage("hardware", HardwareEngine, install_hardware_routes, requires=("strategy",)),
    Stage("detail", DetailEngine, install_detail_routes),
    Stage("software", SoftwareEngine, install_software_routes),
)
if tuple(s.name for s in STAGES) != get_args(PipelineStage):
    raise RuntimeError("Workflow registry and public pipeline contract differ")
