/** Model tool selection at the upstream native executor's describe seam. */
import path from 'node:path';
import { desktopToolAllowed } from './agent-desktop.mjs';

const FILE_READ = new Set(['read', 'read_image', 'glob', 'grep']);
const BROWSER = new Set(['browser_navigate', 'browser_snapshot', 'browser_take_screenshot',
  'browser_console_messages', 'browser_network_requests', 'browser_wait_for']);

export function authorizedToolName(config, name) {
  if (config.readOnlyContinuation === true) return FILE_READ.has(name);
  if (FILE_READ.has(name) || name === 'todo_write') return true;
  if (['write', 'edit'].includes(name)) return (config.writableRoots ?? [path.join(config.workspaceRoot, 'outputs')]).length > 0;
  if ((config.windowsTools ?? []).some(tool => tool.name === name)) return true;
  if ((config.officeTools ?? []).some(tool => tool.name === name)) return true;
  if (desktopToolAllowed(config, name)) return true;
  if (!(config.allowedBrowserHosts ?? []).length) return false;
  if (name === 'web_fetch') return config.browserInteraction === undefined;
  if (config.browserInteraction !== undefined && ['mcp__playwright-mcp__browser_click','mcp__playwright-mcp__browser_type'].includes(name)) return true;
  // Mixed-action tools such as browser_tabs are omitted as a whole. Argument
  // authorization remains in the boundary, including exact navigation hosts.
  return BROWSER.has(name.replace(/^mcp__playwright-mcp__/, '')) && name.startsWith('mcp__playwright-mcp__');
}

export function installToolSurface(agent, config, native, record, isBlocked) {
  const describeSelected = definitions => {
    const selected = native.describe(definitions.filter(tool => authorizedToolName(config, tool.name)));
    if (config.browserInteraction?.schema !== 4) return selected;
    return { ...selected, schemas: selected.schemas.map(schema => {
      if (schema.name !== 'mcp__playwright-mcp__browser_snapshot' || !schema.parameters?.properties?.target) return schema;
      return { ...schema, parameters: { ...schema.parameters, properties: { ...schema.parameters.properties,
        target: { ...schema.parameters.properties.target, pattern: '^(f\\d+)?e\\d+$',
          description: 'Omit target for a whole-page snapshot. For a partial snapshot use an exact observed eN/fNeN reference only; CSS selectors such as main are not authorized.' },
      } } };
    }) };
  };
  // Restrictions cover inherited registrations. MCP tools registered in the
  // owning Agent's scope are deliberately exempt upstream, so describe also
  // applies the same policy to the complete, step-resolved definitions.
  const deny = agent.ctx.tools.definitions().map(tool => tool.name).filter(name => !authorizedToolName(config, name));
  const initial = agent.ctx.tools.definitions(agent);
  record({ phase: 'install', original_schemas: native.describe(initial).schemas,
    selected_schemas: describeSelected(initial).schemas,
    removed_names: initial.filter(tool => !authorizedToolName(config, tool.name)).map(tool => tool.name),
    session_id: String(agent.session.id), complete: true });
  if (deny.length) agent.ctx.tools.restrict({ deny });
  agent.ctx.tools.setExecutor({
    describe(definitions) {
      if (isBlocked()) throw new Error('jarvis_unknown_blocks_model');
      const original = native.describe(definitions);
      const selected = describeSelected(definitions);
      record({ phase: 'describe', original_schemas: original.schemas, selected_schemas: selected.schemas,
        removed_names: definitions.filter(tool => !authorizedToolName(config, tool.name)).map(tool => tool.name),
        session_id: String(agent.session.id), complete: true });
      return selected;
    },
    // All parsing, scheduling, logging, execution and finalization remain in
    // the installed official NativeToolExecutor, including startup preflight.
    execute: input => native.execute(input),
  });
}
