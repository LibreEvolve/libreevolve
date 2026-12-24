"""Optional plugin framework.

Plugins are off by default: a run loads none unless ``config.plugins`` names
them. This package ships the lifecycle base class and the validating registry
only; it adds no runtime dependencies.
"""

from libreevolve.plugins.base import PluginBase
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
