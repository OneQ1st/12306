"""Business services, imported lazily to keep independent modules isolated."""
from importlib import import_module

__all__ = ["LoginService", "QueryService", "OrderService"]

_EXPORTS = {
    "LoginService": ".login_service",
    "QueryService": ".query_service",
    "OrderService": ".order_service",
}


def __getattr__(name):
    module_name = _EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(module_name, __name__), name)
    globals()[name] = value
    return value


def __dir__():
    return sorted(set(globals()) | set(__all__))
