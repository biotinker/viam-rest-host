from abc import ABC, abstractmethod
from typing import Any, Awaitable, Callable, ClassVar, List, Mapping, Tuple


# A route is (HTTP method, path suffix appended to /component/<name>, async fn).
# The async fn receives the parsed JSON body (empty dict if none) and returns
# the dict to JSON-encode back to the client.
Route = Tuple[str, str, Callable[[Mapping[str, Any]], Awaitable[Mapping[str, Any]]]]


class ComponentHandler(ABC):
    """Per-component-type adapter between HTTP requests and Viam resource calls.

    Subclasses declare which Viam resource class they wrap and provide the
    routes the HTTP server should expose for components of that type. The core
    module is otherwise type-agnostic.
    """

    component_type: ClassVar[str]
    resource_class: ClassVar[type]

    def __init__(self, name: str, resource: Any):
        self.name = name
        self.resource = resource

    @abstractmethod
    async def read_state(self) -> Mapping[str, Any]:
        """Return the current state of the component as a JSON-encodable dict.

        Called by the periodic refresh loop and after every successful POST so
        the cache served on GET reflects the latest state.
        """

    @abstractmethod
    def routes(self) -> List[Route]:
        """Return the HTTP routes this handler exposes."""
