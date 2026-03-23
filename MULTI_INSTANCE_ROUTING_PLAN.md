# Multi-Instance Routing Plan

## Problem

`set_active_instance` is the wrong abstraction for HTTP multi-agent use.

Right now the server stores the selected Unity editor as session state inside `UnityInstanceMiddleware`, and later tool or resource calls read that value back from request context. That works if one MCP client maps cleanly to one agent. It falls apart when one client multiplexes multiple Codex agents. One agent can flip the active editor while another agent is mid-task, and the second agent starts sending commands to the wrong Unity instance.

The lower transport is mostly fine. `PluginHub.send_command_for_instance(...)` already knows how to route to an explicit Unity target. The real issue is the public contract above it. The system still treats instance selection as ambient mutable state instead of something explicit and local to the current request or connection.

## What Already Works

- The transport layer already supports explicit routing by `unity_instance`.
- The middleware already accepts a hidden per-call `unity_instance` override for tool calls.
- The resource registry already supports URI templates with optional query parameters such as `{?unity_instance}`.

That means this does not need a brand-new routing engine. The pieces are already here. They just are not the primary path yet.

## Root Cause

The current design still leans on shared selection state:

- `set_active_instance` persists a default target in middleware state.
- Most Unity-backed tools do not expose `unity_instance` in their public schema, so clients keep using the ambient default.
- Unity-backed resources are also driven by the injected context value instead of an explicit target.
- `tools/list` changes based on the current active instance, which makes the visible MCP surface itself depend on mutable state.

That last point matters. This is not only a routing race. The connection's tool inventory can change because one agent changed the active instance for everyone else.

## Goals

- Remove shared mutable Unity targeting from the normal HTTP workflow.
- Make tool and resource routing explicit.
- Keep the MCP surface stable per connection.
- Preserve a compatibility path for simpler clients and older workflows.

## Proposed Design

### 1. Make Explicit Targeting Canonical

The canonical contract should be `unity_instance`, not `set_active_instance`.

- Add `unity_instance` to every Unity-backed tool schema.
- Add `{?unity_instance}` to every Unity-backed resource URI.
- If more than one Unity editor is connected and no target is provided, return a clear selection error.
- Do not guess in the ambiguous case.

This is the most important change. Once targeting is explicit, two agents can share one MCP client without stepping on each other.

### 2. Add Instance-Bound MCP Endpoints

Explicit per-call targeting is necessary, but a bound endpoint makes life much easier for agents that stay attached to one editor for a whole session.

Keep the current unbound endpoint for discovery and compatibility, then add an instance-bound form such as:

- `/mcp/instance/{instance}`
- or `/mcp?instance={instance}`

For a bound endpoint:

- Resolve the instance once when the connection is established.
- Inject that fixed target into every request as `bound_unity_instance`.
- Do not allow `set_active_instance` to mutate the connection.
- Let per-call `unity_instance` either be rejected or ignored on the bound endpoint. Rejected is cleaner.

This gives each Codex agent its own stable view of Unity even if all of them talk to the same Python server.

### 3. Stop Using Ambient State for Tool Discovery

`tools/list` should not depend on a mutable session default.

- On a bound endpoint, filter tools using the bound instance only.
- On an unbound endpoint with multiple connected editors, return the union of visible Unity tools across instances plus server-only tools.
- Do not let `set_active_instance` change the tool list for unrelated work.

The MCP surface should be predictable. A connection should not quietly change shape because another agent changed the current editor.

### 4. Demote `set_active_instance`

`set_active_instance` can stay around as a compatibility tool, but it should stop being the recommended multi-instance workflow.

- Keep it only on the unbound endpoint.
- Mark it as legacy for HTTP multi-agent use.
- Continue to support it for simpler single-agent clients if that helps with migration.

The point is not to delete it first. The point is to stop designing around it.

## Implementation Outline

### Routing Layer

Update middleware resolution order to something like:

1. Bound endpoint target
2. Explicit per-call `unity_instance`
3. Legacy stored default from `set_active_instance`
4. Sole-instance auto-select

The legacy stored default stays for compatibility, but it should no longer be the main path.

### Tool Schemas

Expose `unity_instance` in the public MCP tool schema for every Unity-backed tool.

This should be done centrally if possible. Hand-editing dozens of tool signatures is error-prone and easy to miss. The best version of this change happens near tool registration or parameter normalization, where the server can consistently advertise the extra argument for Unity-backed tools.

### Resources

Convert Unity-backed resources to optional query-template forms that accept `unity_instance`.

Examples:

- `mcpforunity://editor/state{?unity_instance}`
- `mcpforunity://scene/gameobject/{instance_id}{?unity_instance}`

Then resolve the active target in this order:

1. Explicit resource query parameter
2. Bound endpoint target
3. Legacy stored default
4. Sole-instance auto-select

### Tool Discovery

Refactor `on_list_tools` so it no longer depends on the mutable selected instance.

- Bound endpoint: filter against the bound instance.
- Unbound endpoint, one connected editor: use that editor.
- Unbound endpoint, multiple connected editors: use the union of enabled tools across all visible editors.

The important part is that one agent calling `set_active_instance` must not change `tools/list` for another.

### Docs and Migration

Update the docs, server intro text, and skill docs so the preferred multi-instance flow becomes:

1. Read `mcpforunity://instances`
2. Use a bound endpoint or pass `unity_instance` explicitly
3. Avoid `set_active_instance` unless running a simple legacy workflow

## What Not To Do

- Do not add a lock around `set_active_instance`. That only serializes the symptom and keeps the bad contract.
- Do not assume `client_id` uniqueness solves this. Even if `client_id` is perfect, multiple logical agents can still share one MCP client connection.
- Do not keep `tools/list` tied to mutable session state. That makes the protocol surface unstable.

## Suggested Tests

- Two logical clients bound to different instances can run commands concurrently without crosstalk.
- An unbound endpoint with two connected editors rejects a Unity-backed call that omits `unity_instance`.
- An explicit per-call `unity_instance` routes correctly even when the legacy default points somewhere else.
- A bound endpoint rejects or ignores `set_active_instance`.
- `tools/list` on a bound endpoint matches the bound instance.
- `tools/list` on an unbound endpoint stays stable even if one caller uses `set_active_instance`.
- Unity-backed resources return data from the requested editor when `unity_instance` is provided.

## Recommended Rollout

### Phase 1

- Expose explicit `unity_instance` on tools.
- Add `unity_instance` query support to resources.
- Keep `set_active_instance` for compatibility.

### Phase 2

- Add bound MCP endpoints.
- Move docs and examples to the bound or explicit-target workflow.

### Phase 3

- Treat `set_active_instance` as legacy for HTTP multi-agent workflows.
- Keep it only where it still provides real value.

## Starting Points

The first pass will likely center on these files:

- `Server/src/transport/unity_instance_middleware.py`
- `Server/src/transport/plugin_hub.py`
- `Server/src/services/tools/set_active_instance.py`
- `Server/src/services/tools/__init__.py`
- `Server/src/services/resources/__init__.py`
- `Server/src/main.py`

If this plan is followed, the Python server stops pretending there is one "current" Unity editor for a whole MCP client session. That is the heart of the fix.
