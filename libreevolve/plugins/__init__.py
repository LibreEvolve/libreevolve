"""Optional plugin framework.

Plugins are off by default: a run loads none unless ``config.plugins`` names
them. This package ships the lifecycle base class, the validating registry and the
optional ``causal``, ``modular``, ``deep_research`` and ``ttt_rl`` builtins; it adds no runtime dependencies.
"""

from libreevolve.plugins.base import PluginBase
from libreevolve.plugins.causal import CausalPlugin
from libreevolve.plugins.deep_research import DeepResearchPlugin
from libreevolve.plugins.modular import ModularPlugin
from libreevolve.plugins.registry import (
    PluginDefinition,
    PluginRegistryError,
    available_plugin_names,
    builtin_plugin_registry,
    configured_plugin_labels,
    load_plugins,
    plugin_class_registry,
    plugin_entry_point_spec,
    validate_plugin_spec,
    validate_plugin_specs,
)

__all__ = [
    "CausalPlugin",
    "DeepResearchPlugin",
    "ModularPlugin",
    "PluginBase",
    "PluginDefinition",
    "PluginRegistryError",
    "available_plugin_names",
    "builtin_plugin_registry",
    "configured_plugin_labels",
    "load_plugins",
    "plugin_class_registry",
    "plugin_entry_point_spec",
    "validate_plugin_spec",
    "validate_plugin_specs",
]
