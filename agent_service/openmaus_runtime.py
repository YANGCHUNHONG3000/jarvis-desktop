"""Prepare (never start) the pinned, tool-free OpenMausBot research runtime.

Node permissions and the preload guard reduce privileges of the inspected upstream;
they are not an operating-system sandbox for hostile JavaScript.
"""
from dataclasses import dataclass, field
from hashlib import sha256
import json
import os
from pathlib import Path
import secrets
import shutil


VERSION = '0.1.150'
COMMIT = '5491874882378603aef2536790650a192e63d56d'
ARCHIVE_SHA256 = 'd5e17e6f2294dff63062196ee40e0cad393150b4cc2ba0a44b88d4b416e8c3b5'
INDEX_SHA256 = '956c761746dc45f50ee7d9f2620294dcbc08beeac6bbad5dd3ac366eef5320ce'
PACKAGE_TREE_SHA256 = '7b05b169da386d45f228ddedccab9902162642b56e9ccd9031d4f08040ba3716'
PATCHED_INDEX_SHA256 = 'ead3e4a91a5642223029e06263703004e8097e7b09c5300c6d7399fb5857ec91'
MCP_SHA256 = '06eef2d85f81de551122edccc7835a1b0f9beca9eb4af05e36eaa8ab1ff680d5'
PATCHED_MCP_SHA256 = '84916a1ab93d6618bbaaa51200dcd39e991cb751e8c286b29f85fd0117c24d2b'
MODEL = 'jarvis-development'
INSTANCE = 'jarvisApi'
MCP_TOOLS = ('get_system_health', 'list_bots', 'get_bot_messages', 'create_bot',
             'create_task', 'send_bot_message', 'wait_for_conversation',
             'list_available_models', 'set_bot_model', 'interrupt_conversation')
GUARD_SOURCE = Path(__file__).resolve().parents[1] / 'tools/openmaus_node_guard.cjs'


class OpenMausRuntimeError(ValueError):
    pass


@dataclass(frozen=True)
class RuntimeSpec:
    root: Path
    package: Path
    home: Path
    guard: Path
    entry: Path
    mcp_entry: Path
    harness_port: int
    gateway_port: int
    gateway_token: str = field(repr=False)
    control_token: str = field(repr=False)


# Exact occurrences in the pinned official bundled index. Every old byte is
# checked before writing a separate copy; the downloaded package is never edited.
PATCHES = (
    # Only this separate research copy's non-authoritative state loses flush.
    # All Jarvis intent/receipt/SQLite durability remains in the Python parent.
    ('research-atomic-state-flush', 'options2.durable!==!1&&fsyncSync(fd)', 'void 0', 1),
    ('research-environment-id-flush', 'fsyncSync2(descriptor)', 'void 0', 1),
    ('research-lease-candidate-flush',
     'mode:384,flush:!0})}catch(error66){throw leaseError',
     'mode:384,flush:!1})}catch(error66){throw leaseError', 2),
    ('research-no-docker-browser-probe', 'existsSync83("/.dockerenv")', 'false', 1),
    ('research-no-npm-probe', 'function npmAvailable(){return findCliCandidates("npm").length>0}',
     'function npmAvailable(){return false}', 1),
    ('research-no-cli-discovery', 'function findCliCandidates(name6,path6=augmentedPath()){',
     'function findCliCandidates(name6,path6=""){return [];', 1),
    ('research-no-host-path-probes', 'function augmentedPath(){',
     'function augmentedPath(){return process.env.PATH||"";', 1),
    ('research-disabled-update-checker',
     'function serverUpdateChecker(where2){return createUpdateChecker({current:serverVersion(),install:installKind({...where2,serverRoot:SERVER_ROOT})})}',
     'function serverUpdateChecker(where2){return async()=>({current:serverVersion(),install:"disabled",available:false,disabled:true,checked:false,reason:"Jarvis isolated research mode"})}', 1),
    ('research-disabled-webhook-listener', 'try{webhookIngress=await listenWebhookIngress',
     'try{throw new Error("disabled in Jarvis isolated research mode");webhookIngress=await listenWebhookIngress', 1),
    ('research-disabled-handoff-ticks', 'handoffTicks.start({', 'void({', 1),
    ('research-disabled-automatic-log-prune',
     'pruneDecisionLog();setInterval(pruneDecisionLog,360*6e4).unref();',
     '/* Jarvis isolated research: no automatic evidence pruning. */', 1),
    ('research-disabled-devs-report-timer', 'createDevsReports({', 'createDevsReports({timer:false,', 1),
    ('research-exact-user-prompt',
     'note2=halves.stable===null||!turn.mentionTurn&&replay.volatile===volatile?"":volatileContextNote(volatile,!!replay.volatile)',
     'note2=""', 1),
    ('research-no-user-clock-wrapper',
     'function withTurnClock(clock5,text26){return!clock5||!takesTurnClock(text26)?text26:`${clock5}\n\n${text26}`}',
     'function withTurnClock(clock5,text26){return text26}', 1),
    ('research-no-chief-incidents-or-retries', 'function createChiefNotices(deps){',
     'function createChiefNotices(deps){return {reportIncident:()=>undefined,reportEscalation:()=>"off",incidentRefused:()=>undefined,retryRefusal:()=>"disabled in Jarvis isolated research mode",retryThread:async()=>{throw new Error("automatic incident retries disabled in Jarvis isolated research mode")}};', 1),
    ('routine-start', 'routines.start()', 'void 0', 1),
    ('routine-resume', 'routines?.start()', 'void 0', 1),
    ('wait-start', 'botWaits.start()', 'void 0', 2),
    ('proactive-start', 'proactive.start()', 'void 0', 1),
    ('memory-start', 'memoryUpkeep.start()', 'void 0', 1),
    ('memory-resume', 'memoryUpkeep.resume()', 'void 0', 1),
    ('calendar-start', 'calendarCalls.start()', 'void 0', 1),
    ('calendar-resume', 'calendarCalls?.start()', 'void 0', 1),
    ('engine-update', 'engineUpdates.start()', 'void 0', 1),
    ('app-trigger', 'appTriggers.start()', 'void 0', 1),
    ('browser-sweep', 'browserSweep.start()', 'void 0', 1),
    ('person-wait-boot', 'personWaits.boot()', 'void 0', 1),
    ('limit-clock', 'limitClock.start()', 'void 0', 1),
    ('disable-memory', 'function upkeepEnabled(bot){return!!bot&&bot.memoryUpkeep!==!1&&bot.memoryEnabled!==!1}',
     'function upkeepEnabled(bot){return false}', 1),
    ('disable-watch', 'function ensureWatch(){', 'function ensureWatch(){return null;', 1),
    ('disable-first-hour', 'function startFirstHour(deps){', 'function startFirstHour(deps){return null;', 1),
    ('disable-log-upkeep', 'function startUpkeep(deps){', 'function startUpkeep(deps){return;', 1),
    ('disable-vm-recovery',
     'recoverLocalVms({mode:localVmMode(cfg),seats:localVmMaxInstances(cfg),bots:store2.bots,seen:localVmSeen,status:target4=>containerComputerStatus(void 0,void 0,target4).catch(()=>null),note:noteLocalVmSeen,armIdle:target4=>localVmIdleFor(target4).touch()}).then(()=>localVmUpdates.sweep()).catch(()=>{});',
     '/* Jarvis research: no VM recovery or updater. */', 1),
    ('disable-queued-startup', 'drainQueuedSends(),drainQueuedChannelSends(),cloudComputerPower.armRunning()',
     'void 0,void 0,void 0', 1),
)


def _digest(path):
    return sha256(Path(path).read_bytes()).hexdigest()


def _tree_digest(rows):
    return sha256(json.dumps(rows, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def patch_mcp(raw):
    if sha256(raw).hexdigest() != MCP_SHA256:
        raise OpenMausRuntimeError('openmaus_mcp_mismatch')
    text = raw.decode('utf-8')
    marker = 'function parsePositiveLimit(raw, fallback = 30, maximum = 200) {'
    if text.count(marker) != 1:
        raise OpenMausRuntimeError('openmaus_mcp_patch_count')
    tools = json.dumps(MCP_TOOLS, separators=(',', ':'))
    inserted = 'TOOLS.splice(0, TOOLS.length, ...TOOLS.filter(tool => ' + tools + '.includes(tool.name)));\n'
    return text.replace(marker, inserted + marker).encode('utf-8')


def patch_bundle(raw):
    if sha256(raw).hexdigest() != INDEX_SHA256:
        raise OpenMausRuntimeError('openmaus_index_mismatch')
    text = raw.decode('utf-8')
    receipt = []
    for name, old, new, count in PATCHES:
        if text.count(old) != count:
            raise OpenMausRuntimeError('openmaus_patch_count:' + name)
        text = text.replace(old, new)
        receipt.append({'name': name, 'count': count,
                        'old_sha256': sha256(old.encode()).hexdigest(),
                        'new_sha256': sha256(new.encode()).hexdigest()})
    return text.encode('utf-8'), receipt


def _port(value):
    if type(value) is not int or not 1024 <= value <= 65535:
        raise OpenMausRuntimeError('openmaus_invalid_port')
    return value


def _tree(root):
    rows = {}
    for path in sorted(root.rglob('*')):
        if path.is_symlink() or (hasattr(path, 'is_junction') and path.is_junction()):
            raise OpenMausRuntimeError('openmaus_link_forbidden')
        if path.is_file():
            rows[path.relative_to(root).as_posix()] = _digest(path)
    return rows


def _config(spec):
    return {
        'instances': {INSTANCE: {'driver': 'openai-compat', 'displayName': 'Jarvis research gateway',
            'environment': {'JARVIS_PROXY_TOKEN': spec.gateway_token},
            'config': {'url': f'http://127.0.0.1:{spec.gateway_port}/v1',
                       'apiKeyEnv': 'JARVIS_PROXY_TOKEN', 'model': MODEL,
                       'managedModels': [MODEL], 'tools': False}}},
        'features': {'browser': False, 'sharedComputers': False, 'claudeUserMcp': False,
                     'claudeUserSkills': False, 'agentsToolBridge': False, 'skillAuthoring': False,
                     'skillReview': False, 'llmThreadTitles': False, 'smartSetupChoices': False,
                     'autoRecall': False, 'roomMemoryCapture': False, 'savedSteps': False},
        'context': {'autoCompact': False}, 'automaticRecovery': {'enabled': False},
        'cacheKeepWarm': {'enabled': False}, 'decider': {'enabled': False, 'provider': 'off'},
        'mcpServers': {}, 'newBotDefaults': {'profile': {'computer': 'off', 'browser': False,
                     'composio': False, 'mcpServers': [], 'helperModel': False},
                     'routines': [], 'skills': [], 'memory': {}},
    }


def prepare_runtime(package_dir, runtime_dir, *, gateway_port, gateway_token, harness_port):
    """Copy and harden an audited package; no install, service or server is run."""
    source, root = Path(package_dir).resolve(), Path(runtime_dir).resolve()
    _port(gateway_port); _port(harness_port)
    if gateway_port == harness_port or not isinstance(gateway_token, str) or not 32 <= len(gateway_token) <= 256:
        raise OpenMausRuntimeError('openmaus_invalid_gateway')
    if source == root or source in root.parents or root in source.parents:
        raise OpenMausRuntimeError('openmaus_overlapping_runtime')
    if root.exists() and any(root.iterdir()):
        raise OpenMausRuntimeError('openmaus_runtime_not_empty')
    metadata = json.loads((source / 'package.json').read_text('utf-8'))
    if metadata.get('name') != 'openmausbot' or metadata.get('version') != VERSION:
        raise OpenMausRuntimeError('openmaus_package_mismatch')
    original = _tree(source)
    if _tree_digest(original) != PACKAGE_TREE_SHA256:
        raise OpenMausRuntimeError('openmaus_package_tree_mismatch')
    if not {'LICENSE', 'enterprise/LICENSE', 'dist-server/index.js', 'dist-server/mcp-server.js'} <= original.keys():
        raise OpenMausRuntimeError('openmaus_package_incomplete')
    patched, patches = patch_bundle((source / 'dist-server/index.js').read_bytes())
    root.mkdir(parents=True, exist_ok=True)
    package, home, guard = root / 'package', root / 'home', root / 'openmaus_node_guard.cjs'
    shutil.copytree(source, package)
    (package / 'dist-server/index.js').write_bytes(patched)
    (package / 'dist-server/mcp-server.js').write_bytes(patch_mcp((source / 'dist-server/mcp-server.js').read_bytes()))
    guard.write_bytes(GUARD_SOURCE.read_bytes())
    spec = RuntimeSpec(root, package, home, guard, package / 'dist-server/index.js',
                       package / 'dist-server/mcp-server.js', harness_port, gateway_port,
                       gateway_token, secrets.token_urlsafe(32))
    data = home / '.openmausbot'
    for path in (data, home / 'tmp', home / 'AppData/Roaming', home / 'AppData/Local'):
        path.mkdir(parents=True, exist_ok=True)
    (data / 'config.json').write_text(json.dumps(_config(spec), ensure_ascii=False, indent=2), 'utf-8')
    receipt = {'schema': 1, 'version': VERSION, 'commit': COMMIT,
               'archive_sha256': ARCHIVE_SHA256, 'source_index_sha256': INDEX_SHA256,
               'original_files': original, 'files': _tree(package), 'patches': patches,
               'guard_sha256': _digest(guard), 'runtime_config_sha256': _digest(data / 'config.json'),
               'harness_port': harness_port, 'gateway_port': gateway_port,
               'control_token_sha256': sha256(spec.control_token.encode()).hexdigest(),
               'started': False, 'mcp_tools': MCP_TOOLS,
               'upstream_state': {'authoritative': False, 'power_loss_durable': False,
                  'deduplication_authority': False, 'success_authority': False,
                  'flush_changes': {'atomic_state_writer': 1, 'environment_id': 1,
                                    'lease_acquire_candidate': 1, 'lease_reclaim_candidate': 1},
                  'recovery': 'Never replay unknown work; Python parent intents/receipts and shared SQLite remain authoritative'},
               'boundary': 'Node permission reduction; not a hostile-code OS sandbox'}
    (root / 'runtime-manifest.json').write_text(json.dumps(receipt, ensure_ascii=False, indent=2), 'utf-8')
    return spec


def validate_runtime(spec):
    expected = {'package': spec.root / 'package', 'home': spec.root / 'home',
                'guard': spec.root / 'openmaus_node_guard.cjs',
                'entry': spec.root / 'package/dist-server/index.js',
                'mcp_entry': spec.root / 'package/dist-server/mcp-server.js'}
    if any(getattr(spec, key) != path or path.resolve() != path for key, path in expected.items()):
        raise OpenMausRuntimeError('openmaus_runtime_path_mismatch')
    receipt = json.loads((spec.root / 'runtime-manifest.json').read_text('utf-8'))
    if (receipt.get('source_index_sha256') != INDEX_SHA256 or receipt.get('commit') != COMMIT or
            receipt.get('files') != _tree(spec.package) or
            receipt.get('guard_sha256') != _digest(spec.guard) or
            spec.guard.read_bytes() != GUARD_SOURCE.read_bytes() or
            receipt.get('runtime_config_sha256') != _digest(spec.home / '.openmausbot/config.json') or
            json.loads((spec.home / '.openmausbot/config.json').read_text('utf-8')) != _config(spec) or
            receipt.get('control_token_sha256') != sha256(spec.control_token.encode()).hexdigest() or
            receipt.get('gateway_port') != spec.gateway_port or receipt.get('harness_port') != spec.harness_port):
        raise OpenMausRuntimeError('openmaus_runtime_changed')
    original_hashes = receipt.get('original_files', {})
    changed = {key for key in receipt['files'] if receipt['files'][key] != original_hashes.get(key)}
    expected = dict(original_hashes)
    expected['dist-server/index.js'] = PATCHED_INDEX_SHA256
    expected['dist-server/mcp-server.js'] = PATCHED_MCP_SHA256
    if (changed != {'dist-server/index.js', 'dist-server/mcp-server.js'} or
            _tree_digest(original_hashes) != PACKAGE_TREE_SHA256 or receipt['files'] != expected):
        raise OpenMausRuntimeError('openmaus_patch_scope_changed')
    return receipt


def build_environment(spec, node_executable):
    validate_runtime(spec)
    node = Path(node_executable).resolve()
    if not node.is_file() or node.name.lower() not in ('node', 'node.exe'):
        raise OpenMausRuntimeError('openmaus_node_invalid')
    # No inherited key, CLI login, NODE_OPTIONS, proxy, inspect or cloud flags.
    env = {key: value for key, value in os.environ.items() if key.upper() in {'SYSTEMROOT', 'WINDIR'}}
    env.update(USERPROFILE=str(spec.home), HOME=str(spec.home),
               HOMEDRIVE=spec.home.drive, HOMEPATH=str(spec.home)[len(spec.home.drive):],
               APPDATA=str(spec.home / 'AppData/Roaming'), LOCALAPPDATA=str(spec.home / 'AppData/Local'),
               TEMP=str(spec.home / 'tmp'), TMP=str(spec.home / 'tmp'), PATH=str(node.parent),
               OMB_DATA_DIR=str(spec.home / '.openmausbot'), OMB_PORT=str(spec.harness_port),
               OMB_LOOPBACK_TRUST='owner', OMB_HOOKS='0', OMB_WARM_SUMMARY='0',
               OMB_AI_CHECKS='0',
               WS_NO_BUFFER_UTIL='1', WS_NO_UTF_8_VALIDATE='1',
               JARVIS_OMB_GATEWAY_PORT=str(spec.gateway_port), JARVIS_OMB_HARNESS_PORT=str(spec.harness_port),
               JARVIS_OMB_CONTROL_TOKEN=spec.control_token,
               OPENMAUSBOT_URL=f'http://127.0.0.1:{spec.harness_port}', OPENMAUSBOT_TOKEN=spec.control_token)
    return env


def build_command(spec, node_executable, *, mcp=False):
    """Explicit no-shell Node command. Caller owns review, lifecycle and job limit."""
    build_environment(spec, node_executable)
    return [str(Path(node_executable).resolve()), '--permission',
            f'--allow-fs-read={spec.package}', f'--allow-fs-read={spec.home}',
            f'--allow-fs-read={spec.guard}', f'--allow-fs-write={spec.home}',
            '--require', str(spec.guard), str(spec.mcp_entry if mcp else spec.entry)]
