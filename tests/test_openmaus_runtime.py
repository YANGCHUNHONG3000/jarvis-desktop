from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
import shutil
import subprocess

import pytest

from agent_service import openmaus_runtime as m


PACKAGE = Path(__file__).resolve().parents[1] / 'data/openmaus-isolation/v0.1.150/package'


@pytest.fixture(scope='module')
def node():
    executable = shutil.which('node')
    if not executable:
        pytest.skip('Node unavailable')
    version = subprocess.run([executable, '--version'], capture_output=True, text=True, check=True).stdout
    if int(version.strip().lstrip('v').split('.')[0]) < 24:
        pytest.skip('Requires Node >=24')
    return executable


@pytest.fixture(scope='module')
def runtime(tmp_path_factory):
    if not PACKAGE.is_dir():
        pytest.skip('Pinned, manually acquired upstream archive unavailable')
    root = tmp_path_factory.mktemp('openmaus-runtime') / 'prepared'
    return m.prepare_runtime(PACKAGE, root, gateway_port=29741, gateway_token='g' * 48, harness_port=29743)


def test_patches_reject_unknown_bytes():
    with pytest.raises(m.OpenMausRuntimeError, match='index_mismatch'):
        m.patch_bundle(b'unknown upstream')
    with pytest.raises(m.OpenMausRuntimeError, match='mcp_mismatch'):
        m.patch_mcp(b'unknown mcp')


@pytest.mark.parametrize('port', [True, 80, 65536, '8799', None])
def test_bad_ports(port):
    with pytest.raises(m.OpenMausRuntimeError, match='invalid_port'):
        m._port(port)


def test_exact_upstream_patches_and_original_preserved(runtime):
    receipt = m.validate_runtime(runtime)
    assert sha256((PACKAGE / 'dist-server/index.js').read_bytes()).hexdigest() == m.INDEX_SHA256
    assert sha256(runtime.entry.read_bytes()).hexdigest() == m.PATCHED_INDEX_SHA256
    assert sha256(runtime.mcp_entry.read_bytes()).hexdigest() == m.PATCHED_MCP_SHA256
    assert len(receipt['original_files']) == 1715
    assert (runtime.package / 'LICENSE').read_bytes() == (PACKAGE / 'LICENSE').read_bytes()
    assert (runtime.package / 'enterprise/LICENSE').read_bytes() == (PACKAGE / 'enterprise/LICENSE').read_bytes()
    assert {row['name'] for row in receipt['patches']} == {row[0] for row in m.PATCHES}
    text = runtime.entry.read_text('utf-8')
    for name, old, new, count in m.PATCHES:
        if old not in new:
            assert old not in text, name
        else:
            assert text.count(new) == count, name


def test_environment_does_not_inherit_credentials_or_node_options(runtime, node, monkeypatch):
    for key in ('OPENAI_API_KEY', 'ANTHROPIC_API_KEY', 'NODE_OPTIONS', 'HTTP_PROXY', 'OMB_CLOUD_ROLE',
                'OMB_PUBLIC_URL', 'COMPOSIO_API_KEY', 'OPENAI_COMPAT_API_KEY', 'CODEX_HOME'):
        monkeypatch.setenv(key, 'sensitive-sentinel')
    env = m.build_environment(runtime, node)
    assert not any(value == 'sensitive-sentinel' for value in env.values())
    assert env['USERPROFILE'] == env['HOME'] == str(runtime.home)
    assert env['OPENMAUSBOT_TOKEN'] == runtime.control_token
    assert env['PATH'] == str(Path(node).resolve().parent)
    assert runtime.gateway_token not in repr(runtime)
    command = m.build_command(runtime, node)
    assert '--permission' in command
    assert not any(arg in command for arg in ['--allow-child-process', '--allow-worker', '--allow-addons'])
    assert [arg for arg in command if arg.startswith('--allow-fs-write=')] == [f'--allow-fs-write={runtime.home}']
    assert str(runtime.root.parent) not in [arg.split('=', 1)[-1] for arg in command if arg.startswith('--allow-fs-read=')]


def test_bad_runtime_reuse_and_path_swap(runtime, tmp_path):
    with pytest.raises(m.OpenMausRuntimeError, match='runtime_not_empty'):
        m.prepare_runtime(PACKAGE, runtime.root, gateway_port=29741, gateway_token='g' * 48, harness_port=29743)
    with pytest.raises(m.OpenMausRuntimeError, match='path_mismatch'):
        m.validate_runtime(replace(runtime, entry=tmp_path / 'foreign.js'))


def test_mutable_manifest_cannot_authorize_package_replacement(runtime, tmp_path):
    copied = tmp_path / 'copied'
    shutil.copytree(runtime.root, copied)
    spec = replace(runtime, root=copied, package=copied / 'package', home=copied / 'home',
                   guard=copied / 'openmaus_node_guard.cjs', entry=copied / 'package/dist-server/index.js',
                   mcp_entry=copied / 'package/dist-server/mcp-server.js')
    changed = spec.package / 'dist-server/index.js'
    changed.write_bytes(changed.read_bytes() + b'\n// tampered\n')
    manifest = copied / 'runtime-manifest.json'
    body = json.loads(manifest.read_text('utf-8'))
    body['files']['dist-server/index.js'] = sha256(changed.read_bytes()).hexdigest()
    manifest.write_text(json.dumps(body), 'utf-8')
    with pytest.raises(m.OpenMausRuntimeError, match='patch_scope_changed'):
        m.validate_runtime(spec)


def probe(runtime, node, script):
    command = m.build_command(runtime, node)[:-1] + ['--eval', script]
    return subprocess.run(command, env=m.build_environment(runtime, node), cwd=runtime.home,
                          capture_output=True, text=True, timeout=15)


def test_node_syntax_only_never_boots_server(runtime, node):
    for entry in (runtime.entry, runtime.mcp_entry, runtime.guard):
        checked = subprocess.run([node, '--check', str(entry)], capture_output=True, text=True, timeout=20)
        assert checked.returncode == 0, checked.stderr


def test_real_bundled_config_schema_accepts_capability_config_before_server_start(runtime, node):
    # The official bundle supplies Zod without an npm install. Exit immediately
    # after loadConfig, before registry construction or server startup. Never
    # emit the instance's local gateway capability token.
    text = runtime.entry.read_text('utf-8')
    needle = 'ensureDirs();var dataDirLease='
    assert text.count(needle) == 1
    injected = '''ensureDirs();{const c=loadConfig();console.log(JSON.stringify({
      instances:Object.keys(instanceConfigs(c)),
      instance:instanceConfigs(c).jarvisApi?.config,
      profile:c.newBotDefaults?.profile,
      npmAvailable:npmAvailable(),
      backgroundAiChecks:backgroundAiChecks(),
      cliCandidates:findCliCandidates('npm'),
      discoveryPath:augmentedPath(),
      updates:await serverUpdateChecker({})(),
      autoCompact:c.context?.autoCompact,
      browser:c.features?.browser,
      decider:c.decider?.enabled
    }));process.exit(0)}var dataDirLease='''
    entry = runtime.home / 'config-schema-preflight.mjs'
    entry.write_text(text.replace(needle, injected), 'utf-8')
    command = m.build_command(runtime, node)[:-1] + [str(entry)]
    result = subprocess.run(command, env=m.build_environment(runtime, node), cwd=runtime.home,
                            capture_output=True, text=True, timeout=25)
    assert result.returncode == 0, result.stderr
    assert 'ignoring' not in result.stderr and 'using defaults' not in result.stderr, result.stderr
    loaded = json.loads(result.stdout.strip().splitlines()[-1])
    assert loaded['instances'] == [m.INSTANCE]
    assert loaded['instance']['tools'] is False
    assert loaded['instance']['managedModels'] == [m.MODEL]
    assert loaded['profile']['computer'] == 'off'
    assert loaded['profile']['helperModel'] is False
    assert loaded['npmAvailable'] is False and loaded['cliCandidates'] == []
    assert loaded['backgroundAiChecks'] is False
    assert loaded['discoveryPath'] == str(Path(node).resolve().parent)
    assert loaded['updates']['disabled'] is True
    assert loaded['updates']['checked'] is loaded['updates']['available'] is False
    assert loaded['autoCompact'] is loaded['browser'] is loaded['decider'] is False
    assert m._digest(runtime.home / '.openmausbot/config.json') == m.validate_runtime(runtime)['runtime_config_sha256']
    assert not (runtime.home / '.openmausbot/bots.json').exists()


def test_only_four_needed_state_flush_sites_changed(runtime):
    receipt = m.validate_runtime(runtime)
    changes = {row['name']: row['count'] for row in receipt['patches'] if row['name'].startswith('research-') and 'flush' in row['name']}
    assert changes == {'research-atomic-state-flush': 1, 'research-environment-id-flush': 1,
                       'research-lease-candidate-flush': 2}
    assert receipt['upstream_state']['authoritative'] is False
    assert receipt['upstream_state']['power_loss_durable'] is False
    raw = (PACKAGE / 'dist-server/index.js').read_text('utf-8')
    text = runtime.entry.read_text('utf-8')
    # Boat create/delete idempotency, vault, backup and POSIX session fsync sites
    # remain unchanged. They are not made usable through this compatibility fix.
    assert text.count('flush:!0') == raw.count('flush:!0') - 2
    for blocked in ('fsyncSync3(fd)', 'fsyncSync4(output4)', 'fsyncSync5(fd)', 'fs6.fsyncSync(this.fd)'):
        assert text.count(blocked) == raw.count(blocked)


def test_browser_container_probe_removed_without_expanding_file_permissions(runtime, node):
    raw = (PACKAGE / 'dist-server/index.js').read_text('utf-8')
    text = runtime.entry.read_text('utf-8')
    assert raw.count('existsSync83("/.dockerenv")') == 1
    assert 'existsSync83("/.dockerenv")' not in text
    assert 'CLOUD_HOME2||false?"container":"server"' in text
    # A disabled browser's host classification must not demand a root read.
    command = m.build_command(runtime, node)
    assert [arg for arg in command if arg.startswith('--allow-fs-read=')] == [
        f'--allow-fs-read={runtime.package}', f'--allow-fs-read={runtime.home}', f'--allow-fs-read={runtime.guard}']


def test_npm_and_cli_discovery_disabled_without_altering_api_driver(runtime):
    text = runtime.entry.read_text('utf-8')
    assert 'function npmAvailable(){return false}' in text
    assert 'function findCliCandidates(name6,path6=""){return [];' in text
    assert 'function augmentedPath(){return process.env.PATH||"";' in text
    receipt = m.validate_runtime(runtime)
    rows = {row['name']: row['count'] for row in receipt['patches']}
    for name in ('research-no-npm-probe', 'research-no-cli-discovery', 'research-no-host-path-probes'):
        assert rows[name] == 1
    # The HTTP-only API engine's model catalog and chat transport source is
    # separately packaged, byte-for-byte unchanged; no CLI substitute installed.
    for file in ('server/drivers/openai-compat.js', 'server/drivers/openai-chat.js'):
        relative = 'dist-server/' + file
        assert receipt['files'][relative] == receipt['original_files'][relative]


def test_background_checkers_receivers_and_business_ticks_disabled(runtime):
    text = runtime.entry.read_text('utf-8')
    assert 'return async()=>({current:serverVersion(),install:"disabled",available:false,disabled:true,checked:false' in text
    assert 'try{throw new Error("disabled in Jarvis isolated research mode");webhookIngress=await' in text
    assert 'handoffTicks.start({' not in text
    assert 'pruneDecisionLog();setInterval(pruneDecisionLog,360*6e4).unref();' not in text
    assert 'createDevsReports({timer:false,' in text
    for marker in ('routines.start()', 'routines?.start()', 'calendarCalls.start()',
                   'calendarCalls?.start()', 'botWaits.start()', 'appTriggers.start()',
                   'proactive.start()', 'memoryUpkeep.start()', 'memoryUpkeep.resume()',
                   'engineUpdates.start()', 'browserSweep.start()', 'personWaits.boot()', 'limitClock.start()'):
        assert marker not in text
    # Deadlines remain safety mechanisms; they cannot start a business job.
    assert 'watchdog.start();' in text


def test_guard_own_hardlink_publish_and_outside_paths(runtime, node, tmp_path):
    own_source, own_target = runtime.home / 'hardlink-source.txt', runtime.home / 'hardlink-target.txt'
    outside = tmp_path / 'external.txt'
    outside.write_text('private sentinel', 'utf-8')
    code = '''const fs=require('node:fs');
const source=SOURCE,target=TARGET,outside=OUTSIDE;
fs.writeFileSync(source,'owned state',{flag:'wx'});
fs.linkSync(source,target);
if(fs.readFileSync(target,'utf8')!=='owned state')throw Error('link copy mismatch');
for(const pair of [[outside,source+'-outside-in'],[source,outside+'-inside-out']]) {
 let denied=false;try{fs.linkSync(...pair)}catch(e){denied=String(e.message).includes('jarvis_openmaus_guard:')}
 if(!denied)throw Error('outside hardlink was not denied');
}
'''.replace('SOURCE', json.dumps(str(own_source))).replace('TARGET', json.dumps(str(own_target))).replace('OUTSIDE', json.dumps(str(outside)))
    result = probe(runtime, node, code)
    assert result.returncode == 0, result.stderr
    assert outside.read_text('utf-8') == 'private sentinel'
    assert not (tmp_path / 'external.txt-inside-out').exists()


def test_guard_refuses_preexisting_unowned_source_and_linked_parent(runtime, node, tmp_path):
    source = runtime.home / 'preexisting-source.txt'
    source.write_text('created by Python before Node', 'utf-8')
    result = probe(runtime, node, 'require("node:fs").linkSync(' + json.dumps(str(source)) + ',' +
                   json.dumps(str(runtime.home / 'preexisting-linked.txt')) + ')')
    assert result.returncode != 0 and 'hardlink_source' in result.stderr
    # Python can create a test directory link before Node. The guard rejects it
    # even when its canonical destination is inside the same allowed home.
    directory, alias = runtime.home / 'hardlink-directory', runtime.home / 'hardlink-alias'
    directory.mkdir()
    try:
        alias.symlink_to(directory, target_is_directory=True)
    except OSError:
        pytest.skip('Directory symlink privilege unavailable')
    result = probe(runtime, node, 'const fs=require("node:fs");const source=' + json.dumps(str(runtime.home / 'created-for-alias.txt')) +
                   ';fs.writeFileSync(source,"own");fs.linkSync(source,' + json.dumps(str(alias / 'linked.txt')) + ')')
    assert result.returncode != 0 and 'hardlink_reparse' in result.stderr


def test_guard_keeps_fsync_permission_denied(runtime, node):
    result = probe(runtime, node, 'const fs=require("node:fs");const fd=fs.openSync(' +
                   json.dumps(str(runtime.home / 'must-not-fsync.txt')) + ',"w");fs.fsyncSync(fd)')
    assert result.returncode != 0 and 'ERR_ACCESS_DENIED' in result.stderr


def test_numeric_loopback_lookup_and_exact_listener_without_dns_network(runtime, node):
    code = '''
const assert=require('node:assert/strict'),dns=require('node:dns'),net=require('node:net');
for(const host of ['localhost','::1','example.com','127.0.0.2']) {
 assert.throws(()=>dns.lookup(host,()=>{}),/jarvis_openmaus_guard:dns/);
}
assert.throws(()=>net.createServer().listen(PORT,'localhost'),/jarvis_openmaus_guard:listen/);
assert.throws(()=>net.createServer().listen(PORT,'0.0.0.0'),/jarvis_openmaus_guard:listen/);
dns.lookup('127.0.0.1',{all:true},(err,rows)=>{assert.ifError(err);assert.deepEqual(rows,[{address:'127.0.0.1',family:4}])});
dns.promises.lookup('127.0.0.1').then(one=>assert.deepEqual(one,{address:'127.0.0.1',family:4}));
const server=net.createServer();
server.listen(PORT,'127.0.0.1',()=>{assert.equal(server.address().address,'127.0.0.1');server.close(()=>console.log('exact-loopback-bound-and-closed'))});
'''.replace('PORT', str(runtime.harness_port))
    result = probe(runtime, node, code)
    assert result.returncode == 0, result.stderr
    assert 'exact-loopback-bound-and-closed' in result.stdout


def test_bundled_messages_for_preserves_exact_armed_prompt_without_model_call(runtime, node):
    text = runtime.entry.read_text('utf-8')
    start = text.index('messagesFor=turn=>') + len('messagesFor=')
    end = text.index(',sendTurn=async turn=>', start)
    actual_function = text[start:end]
    exact = 'JARVIS_DEVELOPMENT_REQUEST:offline-contract-0001\nReturn only the requested bounded JSON.'
    # Execute the real patched message builder with all real helper functions in
    # its bundle. No driver sendTurn, registry, lease, socket or model is started.
    injected = '''ensureDirs();{
      const options2={computerUse:false},delivered=new Map(),seesImages=()=>false;
      const messagesFor=FUNCTION;
      const assert=(await import('node:assert/strict')).default;
      const notices=createChiefNotices({schedule:()=>{throw Error('must not schedule')},later:()=>{throw Error('must not retry')}});
      assert.equal(notices.reportIncident({}),undefined);
      assert.equal(notices.reportEscalation({}),'off');
      assert.match(notices.retryRefusal(),/disabled/);
      await assert.rejects(notices.retryThread({}),/retries disabled/);
      const messages=messagesFor({threadId:'offline-probe',text:withTurnClock('injected-clock-must-not-appear',PROMPT),
        systemStable:'Standing system rules',systemVolatile:'Volatile context must not be prefixed',transcript:[]});
      console.log(JSON.stringify({messages}));process.exit(0)
    }var dataDirLease='''.replace('FUNCTION', actual_function).replace('PROMPT', json.dumps(exact))
    needle = 'ensureDirs();var dataDirLease='
    assert text.count(needle) == 1
    entry = runtime.home / 'exact-prompt-preflight.mjs'
    entry.write_text(text.replace(needle, injected), 'utf-8')
    result = subprocess.run(m.build_command(runtime, node)[:-1] + [str(entry)],
                            env=m.build_environment(runtime, node), cwd=runtime.home,
                            capture_output=True, text=True, timeout=25)
    assert result.returncode == 0, result.stderr
    messages = json.loads(result.stdout.strip().splitlines()[-1])['messages']
    assert messages == [{'role': 'system', 'content': 'Standing system rules'},
                        {'role': 'user', 'content': exact}]
    from agent_service.openmaus_gateway import _validated
    _, _, maximum = _validated({'model': m.MODEL, 'messages': messages, 'stream': True,
                                 'stream_options': {'include_usage': True}})
    assert maximum == 4096
    assert 'OMB_AI_CHECKS' in m.build_environment(runtime, node)


@pytest.mark.parametrize('script', [
    "require('node:child_process').spawn(process.execPath,['--version'])",
    "new (require('node:worker_threads').Worker)('process.exit(0)',{eval:true})",
    "require('node:net').connect({host:'example.com',port:443})",
    "require('node:net').connect({host:'127.0.0.1',port:80})",
    "require('node:net').connect({host:'::1',port:29741})",
    "require('node:net').connect({path:'\\\\\\\\.\\\\pipe\\\\foreign'})",
    "require('node:dns').lookup('example.com',()=>{})",
    "new (require('node:dns').Resolver)()",
    "new (require('node:dns').promises.Resolver)()",
    "require('node:http2').connect('http://example.com')",
    "require('node:fs').symlinkSync('foreign','ownhome-link')",
    "require('node:fs').linkSync('foreign','ownhome-link')",
    "require('node:tls').connect({host:'127.0.0.1',port:29741})",
    "require('node:dgram').createSocket('udp4')",
    "require('node:inspector').open(0,'127.0.0.1')",
    "fetch('https://example.com')",
    "fetch('http://127.0.0.1:29741/v1/responses')",
    "require('node:http').request('http://127.0.0.1:29743/api/routines',{method:'POST'})",
    "require('node:net').createServer().listen(29744,'127.0.0.1')",
])
def test_guard_blocks_before_network_or_process_operation(runtime, node, script):
    result = probe(runtime, node, script)
    assert result.returncode != 0
    assert 'jarvis_openmaus_guard:' in result.stderr, result.stderr


def test_esm_builtin_exports_are_guarded(runtime, node):
    result = probe(runtime, node, "import('node:child_process').then(m=>m.spawn(process.execPath,['--version']))")
    assert result.returncode != 0 and 'jarvis_openmaus_guard:' in result.stderr


def test_private_file_permission_and_own_home_write(runtime, node, tmp_path):
    private = tmp_path / 'private-key-sentinel.txt'
    private.write_text('do-not-read', 'utf-8')
    result = probe(runtime, node, 'require("node:fs").readFileSync(' + json.dumps(str(private)) + ')')
    assert result.returncode != 0 and 'ERR_ACCESS_DENIED' in result.stderr
    result = probe(runtime, node, 'require("node:fs").writeFileSync(' + json.dumps(str(private)) + ',"changed")')
    assert result.returncode != 0 and 'ERR_ACCESS_DENIED' in result.stderr
    assert private.read_text('utf-8') == 'do-not-read'
    output = runtime.home / 'probe.txt'
    result = probe(runtime, node, 'require("node:fs").writeFileSync(' + json.dumps(str(output)) + ',"own-home-only")')
    assert result.returncode == 0, result.stderr
    assert output.read_text() == 'own-home-only'


def test_unknown_api_and_permission_body_rejected_without_listener(runtime, node):
    script = '''
const guard=require(process.env.TEST_GUARD);
const assert=require('node:assert/strict');
assert.equal(guard.route('POST','/api/routines'),false);
assert.equal(guard.route('POST','/api/bots/bot1/tasks'),true);
assert.equal(guard.bodyAllowed('/api/bots','POST',{name:'Research',settings:{approvalMode:'full'}}),false);
assert.equal(guard.bodyAllowed('/api/bots','POST',{name:'Research',modelSelection:{instanceId:'codex',model:'gpt-5'}}),false);
assert.equal(guard.bodyAllowed('/api/bots/bot1/messages','POST',{text:'work',threadId:'task1',sendId:'dedupe_id_12345678'}),true);
'''
    command = m.build_command(runtime, node)[:-1] + ['--eval', script]
    env = m.build_environment(runtime, node); env['TEST_GUARD'] = str(runtime.guard)
    result = subprocess.run(command, env=env, cwd=runtime.home, capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr
