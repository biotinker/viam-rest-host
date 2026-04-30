from typing import Dict, Type

try:
    from .base import ComponentHandler
    from .switch import SwitchHandler
except ImportError:
    from base import ComponentHandler
    from switch import SwitchHandler


HANDLERS: Dict[str, Type[ComponentHandler]] = {
    SwitchHandler.component_type: SwitchHandler,
}


__all__ = ["ComponentHandler", "HANDLERS"]
