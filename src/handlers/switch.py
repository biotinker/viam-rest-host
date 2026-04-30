from typing import Any, List, Mapping

from viam.components.switch import Switch

try:
    from .base import ComponentHandler, Route
except ImportError:
    from base import ComponentHandler, Route


class SwitchHandler(ComponentHandler):
    component_type = "switch"
    resource_class = Switch

    async def read_state(self) -> Mapping[str, Any]:
        position = await self.resource.get_position()
        return {"position": int(position)}

    def routes(self) -> List[Route]:
        return [
            ("POST", "/on", self._on),
            ("POST", "/off", self._off),
            ("POST", "", self._set),
        ]

    async def _on(self, _body: Mapping[str, Any]) -> Mapping[str, Any]:
        await self.resource.set_position(1)
        return {"position": 1}

    async def _off(self, _body: Mapping[str, Any]) -> Mapping[str, Any]:
        await self.resource.set_position(0)
        return {"position": 0}

    async def _set(self, body: Mapping[str, Any]) -> Mapping[str, Any]:
        if "position" not in body:
            raise ValueError("body must contain 'position'")
        position = int(body["position"])
        await self.resource.set_position(position)
        return {"position": position}
