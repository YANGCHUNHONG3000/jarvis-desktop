/** Load the original provider completely before admitting the task boundary. */
import { fileURLToPath } from 'node:url';

export const name = 'jarvis-playwright-bootstrap';
export const inject = ['browserUse', 'agents', 'tools', 'systemPrompt', 'workingDirectory'];

export const INTERACTION_TIMEOUTS = Object.freeze({ action: 30000, navigation: 60000, call: 90000 });

export function controlledLaunchOptions(config, nativeConfig = config.nativeConfig) {
  const cli = new URL(config.nativeCli);
  if (cli.protocol !== 'file:' || !config.nativeTimeouts
      || Object.keys(config.nativeTimeouts).sort().join(',') !== 'action,call,navigation'
      || Object.entries(INTERACTION_TIMEOUTS).some(([key, value]) => config.nativeTimeouts[key] !== value)
      || nativeConfig.mode !== 'launch' || nativeConfig.headless !== true
      || nativeConfig.toolCallTimeoutMs !== INTERACTION_TIMEOUTS.call) throw new Error('jarvis_browser_timeout_scope_invalid');
  // This is the original provider's public CLI launch contract, with only the
  // two timeout flags added. Resource ownership, session isolation, startup,
  // cancellation and disposal remain in the upstream mountSessionMcp helper.
  const args = [fileURLToPath(cli), '--browser', 'chromium', '--isolated', '--headless'];
  if (nativeConfig.executablePath !== undefined) args.push('--executable-path', nativeConfig.executablePath);
  args.push('--timeout-action', String(INTERACTION_TIMEOUTS.action), '--timeout-navigation', String(INTERACTION_TIMEOUTS.navigation));
  const env = Object.fromEntries(Object.keys(process.env).filter(key => key.toUpperCase().startsWith('PLAYWRIGHT_MCP_')).map(key => [key, '']));
  return { name: 'playwright-mcp', exclusive: false, command: process.execPath, args, env, toolCallTimeoutMs: INTERACTION_TIMEOUTS.call };
}

export async function apply(ctx, config) {
  const url = new URL(config.nativeModule);
  if (url.protocol !== 'file:') throw new Error('jarvis_local_browser_provider_required');
  if (config.nativeTimeouts !== undefined) {
    const runtime = new URL(config.nativeRuntimeModule);
    if (runtime.protocol !== 'file:') throw new Error('jarvis_local_browser_runtime_required');
    const { BrowserMcpConfig, validateBrowserMcpConfig, mountSessionMcp } = await import(runtime.href);
    const native = BrowserMcpConfig(config.nativeConfig);
    validateBrowserMcpConfig(native);
    mountSessionMcp(ctx, controlledLaunchOptions(config, native));
  } else await ctx.plugin(await import(url.href), config.nativeConfig);
  if (ctx.browserUse.providerName !== 'playwright-mcp') throw new Error('jarvis_browser_provider_not_ready');
  // Native MCP startup only discovers tools; its browser starts lazily. This
  // appended listener follows the provider's prepended connection listener and
  // forces an owned about:blank launch before Agent creation can admit a model.
  ctx.on('agent/created', async ({ agent, signal }) => {
    const boundary = ctx.get('jarvisBoundary');
    if (!boundary) throw new Error('jarvis_browser_boundary_missing');
    await boundary.preflightBrowser(agent, signal);
  });
  ctx.provide('jarvisBrowserReady', { provider: ctx.browserUse.providerName });
}
