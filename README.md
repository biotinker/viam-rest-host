# rest-host

A Viam module that exposes an HTTP control surface for configured Viam
components. External systems (Home Assistant, custom scripts, dashboards) can
read component state and issue commands over plain HTTP without using the
Viam SDK.

The module is structured as a handler plugin layer so new component types
can be added without touching the core HTTP plumbing. Today it ships with a
switch handler.

## Why this exists

The natural way to control a Viam machine from another service is to use the
Viam SDK on the client side. That's not always practical — for example, the
Python SDK can leak file handles when its connection is unstable, which is
fatal for long-running hosts on flaky networks. `rest-host` flips the
direction: it runs *inside* the machine's `viam-server` process and exposes
the components as HTTP endpoints on the local network.

## Model: biotinker:rest-host:rest-host

Resource type: `rdk:component:generic`.

### Configuration

```json
{
  "port": 8080,
  "refresh": 5.0,
  "components": [
    {"name": "sw1", "type": "switch"},
    {"name": "sw2", "type": "switch"},
    {"name": "sw3", "type": "switch"},
    {"name": "sw4", "type": "switch"}
  ]
}
```

| Field        | Type           | Required | Description                                                              |
|--------------|----------------|----------|--------------------------------------------------------------------------|
| `port`       | int (1–65535)  | yes      | TCP port to bind the HTTP server on. Bound on `0.0.0.0`.                 |
| `components` | array          | yes      | List of components to expose. Each entry needs `name` + `type`.          |
| `refresh`    | float seconds  | no       | Interval for the background poll that refreshes cached state. Default 5. |

Each component name listed must also exist as a configured component on the
machine — they're added as required dependencies of the `rest-host` instance.

Currently supported component `type` values:

| Type     | Maps to             |
|----------|---------------------|
| `switch` | `rdk:component:switch` |

### HTTP API

All responses are `application/json`.

| Method | Path                          | Body              | Response                              |
|--------|-------------------------------|-------------------|---------------------------------------|
| GET    | `/components`                 | —                 | `{"sw1": {"position": 0}, ...}`       |
| GET    | `/component/<name>`           | —                 | Cached state, e.g. `{"position": 1}`  |
| POST   | `/component/<name>/on`        | —                 | `{"position": 1}` (switch only)       |
| POST   | `/component/<name>/off`       | —                 | `{"position": 0}` (switch only)       |
| POST   | `/component/<name>`           | `{"position": n}` | `{"position": n}` (switch only)       |

GETs read from the in-memory cache (refreshed every `refresh` seconds and
immediately after each successful POST), so they're cheap and safe to poll.
POSTs hop from the HTTP thread back onto the asyncio loop and call the
underlying Viam component method synchronously, with a 5 s timeout.

There is no authentication — same threat model as a typical local-network
service. Don't expose the port to the internet.

### Status do_command

```python
await rest_host.do_command({"status": True})
# {"running": True, "port": 8080, "components": ["sw1", ...],
#  "refresh_interval": 5.0, "state": {"sw1": {"position": 0}, ...}}

await rest_host.do_command({"refresh_now": True})
# Forces a state refresh and returns the new cache.
```

## Home Assistant example

Drop into `configuration.yaml` (one entry per switch):

```yaml
switch:
  - platform: rest
    name: viam_sw1
    resource: http://<robot-ip>:8080/component/sw1
    state_resource: http://<robot-ip>:8080/component/sw1
    is_on_template: "{{ value_json.position == 1 }}"
    body_on: '{"position": 1}'
    body_off: '{"position": 0}'
    headers:
      Content-Type: application/json
    scan_interval: 1
```

HA's `rest` switch sends the same URL for on and off, distinguishing via
the request body — so this uses the `POST /component/<name>` route with a
JSON `{"position": n}` body. The `state_resource` lets HA reflect external
state changes (switch flipped via the Viam app or a `curl`) after its next
poll.

`scan_interval` is the **HA-side** poll cadence and defaults to 30 s. HA's
`rest` switch does not optimistically update after a toggle — it waits for
the next state poll — so the UI lags by up to that interval before showing
the new state. Two options:

- **Quick & dirty:** set `scan_interval: 1`. One extra GET per switch per
  second on the LAN; the module answers from the in-memory cache, so it's
  cheap.
- **Slow background polling + immediate update on toggle:** keep
  `scan_interval` long and add an automation that forces a state refresh
  right after each toggle. Example:

  ```yaml
  automation:
    - alias: Refresh viam rest-host switches after toggle
      mode: parallel
      trigger:
        - platform: event
          event_type: call_service
          event_data:
            domain: switch
      condition:
        - "{{ trigger.event.data.service in ['turn_on', 'turn_off', 'toggle'] }}"
        - >-
          {% set ids = trigger.event.data.service_data.entity_id %}
          {% set ids = [ids] if ids is string else ids %}
          {{ ids | select('search', '^switch\\.viam_') | list | length > 0 }}
      action:
        - delay: '00:00:00.2'
        - service: homeassistant.update_entity
          target:
            entity_id: "{{ trigger.event.data.service_data.entity_id }}"
  ```

  Adjust the regex to match whatever prefix you use for these switches.

The module-side `refresh` only governs the background re-poll for changes
that originated outside the module; the cache is refreshed immediately
after every successful POST regardless of `refresh`.

## Extending: adding a new component type

1. Create `src/handlers/<type>.py` implementing `ComponentHandler` from
   `src/handlers/base.py`. Required:
   - `component_type` — string used in config.
   - `resource_class` — the Viam component class (e.g. `viam.components.motor.Motor`).
   - `read_state()` — async, returns a JSON-encodable dict for the cache.
   - `routes()` — list of `(method, path_suffix, async_fn)` tuples. The path
     suffix is appended to `/component/<name>`. The async fn receives the
     parsed JSON request body and returns the response dict.
2. Register the class in `src/handlers/__init__.py` by adding it to
   `HANDLERS`.

No changes to `src/models/rest_host.py` are needed.

## Quick smoke test

After configuring the module on a machine:

```sh
curl http://<robot-ip>:8080/components
curl -X POST http://<robot-ip>:8080/component/sw1/on
curl -X POST http://<robot-ip>:8080/component/sw1/off
curl http://<robot-ip>:8080/component/sw1
```
