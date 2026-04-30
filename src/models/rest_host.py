import asyncio
import json
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import (Any, ClassVar, Dict, List, Mapping, Optional, Sequence,
                    Tuple)
from urllib.parse import urlsplit

from typing_extensions import Self
from viam.components.generic import Generic
from viam.proto.app.robot import ComponentConfig
from viam.proto.common import ResourceName
from viam.resource.base import ResourceBase
from viam.resource.easy_resource import EasyResource
from viam.resource.types import Model, ModelFamily
from viam.utils import ValueTypes

try:
    from ..handlers import HANDLERS, ComponentHandler
except (ImportError, ValueError):
    from handlers import HANDLERS, ComponentHandler


# Default seconds the refresh loop waits between full state polls.
DEFAULT_REFRESH_INTERVAL = 5.0
# Hard ceiling on synchronous dispatch from the HTTP thread back into asyncio.
COMMAND_TIMEOUT = 5.0


class RestHost(Generic, EasyResource):
    MODEL: ClassVar[Model] = Model(
        ModelFamily("biotinker", "rest-host"), "rest-host"
    )

    def __init__(self, name: str):
        super().__init__(name)
        self.port: int = 8080
        self.refresh_interval: float = DEFAULT_REFRESH_INTERVAL
        self.handlers: Dict[str, ComponentHandler] = {}
        self.routes: Dict[Tuple[str, str], Any] = {}  # (method, full_path) -> async fn
        self.state_cache: Dict[str, Mapping[str, Any]] = {}
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.server: Optional[HTTPServer] = None
        self.server_thread: Optional[threading.Thread] = None
        self.refresh_task: Optional[asyncio.Task] = None
        self.running = False

    @classmethod
    def new(
        cls, config: ComponentConfig, dependencies: Mapping[ResourceName, ResourceBase]
    ) -> Self:
        return super().new(config, dependencies)

    @classmethod
    def validate_config(
        cls, config: ComponentConfig
    ) -> Tuple[Sequence[str], Sequence[str]]:
        if "port" not in config.attributes.fields:
            raise ValueError("'port' attribute is required")
        port = config.attributes.fields["port"].number_value
        if port <= 0 or port > 65535:
            raise ValueError("'port' must be between 1 and 65535")

        if "components" not in config.attributes.fields:
            raise ValueError("'components' attribute is required")
        comps = config.attributes.fields["components"].list_value
        if len(comps.values) == 0:
            raise ValueError("at least one component must be specified")

        seen_names = set()
        required_deps: List[str] = []
        for entry in comps.values:
            obj = entry.struct_value.fields
            if "name" not in obj or "type" not in obj:
                raise ValueError("each component entry must have 'name' and 'type'")
            name = obj["name"].string_value
            ctype = obj["type"].string_value
            if not name:
                raise ValueError("component 'name' must be a non-empty string")
            if name in seen_names:
                raise ValueError(f"duplicate component name '{name}'")
            seen_names.add(name)
            if ctype not in HANDLERS:
                raise ValueError(
                    f"unknown component type '{ctype}' for '{name}'; "
                    f"supported: {sorted(HANDLERS.keys())}"
                )
            required_deps.append(name)

        return required_deps, []

    def reconfigure(
        self, config: ComponentConfig, dependencies: Mapping[ResourceName, ResourceBase]
    ):
        self._stop_server()

        self.port = int(config.attributes.fields["port"].number_value)
        if "refresh" in config.attributes.fields:
            interval = config.attributes.fields["refresh"].number_value
            self.refresh_interval = interval if interval > 0 else DEFAULT_REFRESH_INTERVAL
        else:
            self.refresh_interval = DEFAULT_REFRESH_INTERVAL

        self.handlers = {}
        self.routes = {}
        self.state_cache = {}

        comps = config.attributes.fields["components"].list_value
        for entry in comps.values:
            obj = entry.struct_value.fields
            name = obj["name"].string_value
            ctype = obj["type"].string_value
            handler_cls = HANDLERS[ctype]
            resource_name = handler_cls.resource_class.get_resource_name(name)
            if resource_name not in dependencies:
                self.logger.warning(
                    f"component '{name}' (type '{ctype}') not in dependencies; skipping"
                )
                continue
            handler = handler_cls(name, dependencies[resource_name])
            self.handlers[name] = handler
            for method, suffix, fn in handler.routes():
                full_path = f"/component/{name}{suffix}"
                self.routes[(method.upper(), full_path)] = fn

        self.loop = asyncio.get_event_loop()
        self.running = True
        self._start_server()
        self._start_refresh_task()

        self.logger.info(
            f"RestHost configured with {len(self.handlers)} components on port {self.port}"
        )
        return super().reconfigure(config, dependencies)

    async def do_command(
        self,
        command: Mapping[str, ValueTypes],
        *,
        timeout: Optional[float] = None,
        **kwargs,
    ) -> Mapping[str, ValueTypes]:
        if "status" in command:
            return {
                "running": self.running,
                "port": self.port,
                "components": list(self.handlers.keys()),
                "refresh_interval": self.refresh_interval,
                "state": dict(self.state_cache),
            }
        if "refresh_now" in command:
            if not self.running:
                return {"error": "RestHost not running"}
            await self._refresh_all()
            return {"message": "state refreshed", "state": dict(self.state_cache)}
        return {"error": f"unknown command: {list(command.keys())}"}

    def _start_server(self):
        if self.server:
            return
        handler_cls = _make_request_handler(self)
        self.server = HTTPServer(("0.0.0.0", self.port), handler_cls)
        self.server_thread = threading.Thread(
            target=self.server.serve_forever, daemon=True
        )
        self.server_thread.start()
        self.logger.info(f"HTTP server started on port {self.port}")

    def _stop_server(self):
        self.running = False
        if self.refresh_task and not self.refresh_task.done():
            self.refresh_task.cancel()
        self.refresh_task = None

        if self.server:
            self.server.shutdown()
            self.server.server_close()
            self.server = None
        if self.server_thread and self.server_thread.is_alive():
            self.server_thread.join(timeout=1.0)
        self.server_thread = None

    def _start_refresh_task(self):
        if self.refresh_task and not self.refresh_task.done():
            self.refresh_task.cancel()
        self.refresh_task = asyncio.get_event_loop().create_task(self._refresh_loop())
        self.logger.info(f"refresh loop started ({self.refresh_interval}s)")

    async def _refresh_loop(self):
        while self.running:
            try:
                await asyncio.sleep(self.refresh_interval)
                await self._refresh_all()
            except asyncio.CancelledError:
                break
            except Exception as e:
                self.logger.error(f"error in refresh loop: {e}")

    async def _refresh_all(self):
        for name, handler in self.handlers.items():
            try:
                self.state_cache[name] = await handler.read_state()
            except Exception as e:
                self.logger.error(f"failed to read state for '{name}': {e}")

    async def _refresh_one(self, name: str):
        handler = self.handlers.get(name)
        if not handler:
            return
        try:
            self.state_cache[name] = await handler.read_state()
        except Exception as e:
            self.logger.error(f"failed to read state for '{name}': {e}")

    def __del__(self):
        if self.running:
            self._stop_server()


def _make_request_handler(host: RestHost):
    """Build a BaseHTTPRequestHandler subclass that closes over the RestHost.

    The HTTP server runs in a background thread, so command dispatch hops back
    onto the asyncio loop via run_coroutine_threadsafe.
    """

    class RequestHandler(BaseHTTPRequestHandler):
        # Suppress the default stderr access log; viam-server captures stdout/stderr
        # and the noise is unhelpful in production logs.
        def log_message(self, format: str, *args):  # noqa: A002
            return

        def _send_json(self, status: int, payload: Mapping[str, Any]):
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _path(self) -> str:
            return urlsplit(self.path).path

        def do_GET(self):
            path = self._path()
            if path == "/components":
                self._send_json(HTTPStatus.OK, dict(host.state_cache))
                return
            if path.startswith("/component/"):
                name = path[len("/component/"):]
                if "/" in name:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "no such route"})
                    return
                if name not in host.handlers:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": f"unknown component '{name}'"})
                    return
                state = host.state_cache.get(name, {})
                self._send_json(HTTPStatus.OK, state)
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "no such route"})

        def do_POST(self):
            path = self._path()
            route = host.routes.get(("POST", path))
            if route is None:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "no such route"})
                return

            length = int(self.headers.get("Content-Length") or 0)
            body: Mapping[str, Any] = {}
            if length > 0:
                raw = self.rfile.read(length)
                try:
                    parsed = json.loads(raw)
                except json.JSONDecodeError as e:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"invalid JSON: {e}"})
                    return
                if not isinstance(parsed, dict):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "body must be a JSON object"})
                    return
                body = parsed

            if host.loop is None or not host.running:
                self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "module not running"})
                return

            future = asyncio.run_coroutine_threadsafe(route(body), host.loop)
            try:
                result = future.result(timeout=COMMAND_TIMEOUT)
            except asyncio.TimeoutError:
                self._send_json(HTTPStatus.GATEWAY_TIMEOUT, {"error": "command timed out"})
                return
            except ValueError as e:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(e)})
                return
            except Exception as e:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(e)})
                return

            # Refresh just this component's cache so subsequent GETs reflect the new state.
            name = path[len("/component/"):].split("/", 1)[0]
            asyncio.run_coroutine_threadsafe(host._refresh_one(name), host.loop)

            self._send_json(HTTPStatus.OK, result)

    return RequestHandler
