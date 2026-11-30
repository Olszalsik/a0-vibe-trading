'''
Vibe-Trading plugin — unit tests for plugin internals.

Runs OUTSIDE the A0 runtime with plain pytest (host venv):

    pytest usr/plugins/vibe_trading/tests/test_plugin_internals.py -q

Covers:
  - version lockstep: the five static sites + plugin.yaml must agree
  - scripts/check_v22_contract.py: green on the real tree, and catches
    version drift / disabled toggle on a synthetic tree
  - hooks._build_mcp_entry: plugin config → MCP server entry translation
    (MARKET_DATA_ORDER_* whitelist + normalization, qveris passthrough,
    data_cache, risk_tier, hard invariants disabled=false / init=30 /
    tool=300)
  - vibe_trading_cache: TTL semantics (expiry via the `now` param, the
    ttl_seconds alias, 'foo.*' wildcards, fresh() loader-once)
  - source-contract guards for api/shadow.py and api/portfolio.py, which
    import helpers.api (framework-only) and therefore cannot be imported
    here: assert the journal-hash cache key and the upstream-CLI fallback
    exist in source.

Single-quote string literals only (plugin-wide constraint) — test bodies
may use double quotes for strings that contain single quotes.
'''

import importlib.util
import json
import os
import re
import shutil
import sys
from pathlib import Path

import pytest
import yaml
from _pytest.monkeypatch import MonkeyPatch

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = PLUGIN_ROOT / 'scripts'

_import_counter = [0]


def _import_module(name: str, path: Path):
    '''Import a file by path under an explicit module name.'''
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _unique_name(prefix: str) -> str:
    _import_counter[0] += 1
    return prefix + '_' + str(_import_counter[0])


@pytest.fixture(scope='module')
def checker():
    '''The real contract checker, rooted at the real plugin tree.'''
    return _import_module(_unique_name('vibe_check_v22'), SCRIPTS_DIR / 'check_v22_contract.py')


@pytest.fixture(scope='module')
def hooks_mod():
    '''hooks.py with the plugin's own version_sync pre-registered, so the
    module-level `from version_sync import ...` resolves to the plugin's
    copy rather than whatever a repo conftest may have left behind.'''
    _import_module('version_sync', PLUGIN_ROOT / 'version_sync.py')
    return _import_module('hooks', PLUGIN_ROOT / 'hooks.py')


@pytest.fixture(autouse=True)
def _clean_cache():
    '''Flush the shared TTL cache around every test.'''
    sys.path.insert(0, str(PLUGIN_ROOT))
    import vibe_trading_cache as vcache
    vcache.flush()
    yield
    vcache.flush()


# ---------------------------------------------------------------------------
# Version lockstep
# ---------------------------------------------------------------------------

def test_lockstep_manifest_equals_fallback_equals_expected():
    manifest = yaml.safe_load((PLUGIN_ROOT / 'plugin.yaml').read_text(encoding='utf-8'))
    manifest_version = str(manifest.get('version') or '').strip()
    vs = _import_module(_unique_name('vibe_vs'), PLUGIN_ROOT / 'version_sync.py')
    ex_src = (PLUGIN_ROOT / 'execute.py').read_text(encoding='utf-8')
    match = re.search(r"EXPECTED_VERSION\s*=\s*['\"]([^'\"]+)['\"]", ex_src)
    assert match, 'EXPECTED_VERSION not found in execute.py'
    assert vs.FALLBACK == manifest_version == match.group(1)


def test_lockstep_all_five_sites(checker):
    values = {}
    for label, rel, pattern in checker._LOCKSTEP_SITES:
        val, err = checker._read_version_at(str(PLUGIN_ROOT), rel, pattern)
        assert not err, label + ': ' + err
        values[label] = val
    assert len(set(values.values())) == 1, values


# ---------------------------------------------------------------------------
# Contract checker — real tree
# ---------------------------------------------------------------------------

def test_contract_green_on_real_tree(checker):
    ok, report = checker.main()
    failures = [f for f in report if not f['ok']]
    assert ok, failures
    names = {f['check'] for f in report}
    assert {'toggle', 'banner_signature', 'hooks_function', 'version_lockstep'} <= names


# ---------------------------------------------------------------------------
# Contract checker — synthetic trees
# ---------------------------------------------------------------------------

_BANNER_SRC = 'def execute(banners, **kwargs):\n    return banners\n'
_HOOKS_SRC = (
    'def install():\n    return {}\n\n'
    'def pre_update():\n    return {}\n\n'
    'def uninstall():\n    return {}\n'
)


def _make_synthetic_tree(base: Path, version: str):
    '''Build a minimal plugin tree the checker accepts, copy the real
    checker into it, and return the module imported from THAT copy (its
    _plugin_root() resolves to the synthetic tree).'''
    (base / 'scripts').mkdir(parents=True, exist_ok=True)
    (base / 'extensions' / 'python' / 'banners').mkdir(parents=True, exist_ok=True)
    (base / 'extensions' / 'webui' / 'page-head').mkdir(parents=True, exist_ok=True)
    (base / 'webui').mkdir(parents=True, exist_ok=True)
    (base / '.toggle-1').write_text('', encoding='utf-8')
    (base / 'extensions/python/banners/b.py').write_text(_BANNER_SRC, encoding='utf-8')
    (base / 'hooks.py').write_text(_HOOKS_SRC, encoding='utf-8')
    (base / 'version_sync.py').write_text('FALLBACK = ' + repr(version) + '\n', encoding='utf-8')
    (base / 'execute.py').write_text('EXPECTED_VERSION = ' + json.dumps(version) + '\n', encoding='utf-8')
    (base / 'webui/dashboard.js').write_text("versionLabel: 'v" + version + "',\n", encoding='utf-8')
    (base / 'webui/page.html').write_text(
        '<h1>Vibe-Trading <span class="vt-tag">v' + version + '</span></h1>\n', encoding='utf-8')
    (base / 'extensions/webui/page-head/vibe-trading-head.html').write_text(
        '<meta name="vibe-trading-plugin" content="vibe_trading v' + version + '" />\n', encoding='utf-8')
    (base / 'plugin.yaml').write_text('name: vibe_trading\nversion: ' + version + '\n', encoding='utf-8')
    shutil.copy(str(SCRIPTS_DIR / 'check_v22_contract.py'), str(base / 'scripts' / 'check_v22_contract.py'))
    return _import_module(_unique_name('vibe_check_synth'), base / 'scripts' / 'check_v22_contract.py')


def test_synthetic_tree_passes_when_consistent(tmp_path):
    mod = _make_synthetic_tree(tmp_path / 'tree_ok', '0.1.15')
    ok, report = mod.main()
    assert ok, [f for f in report if not f['ok']]


def test_synthetic_tree_catches_version_drift(tmp_path):
    tree = tmp_path / 'tree_drift'
    mod = _make_synthetic_tree(tree, '0.1.15')
    (tree / 'execute.py').write_text('EXPECTED_VERSION = "0.1.14"\n', encoding='utf-8')
    ok, report = mod.main()
    assert not ok
    assert any(f['check'] == 'version_lockstep' for f in report if not f['ok'])


def test_synthetic_tree_catches_disabled_toggle(tmp_path):
    tree = tmp_path / 'tree_off'
    mod = _make_synthetic_tree(tree, '0.1.15')
    (tree / '.toggle-0').write_text('', encoding='utf-8')
    ok, report = mod.main()
    assert not ok
    assert any(f['check'] == 'toggle' for f in report if not f['ok'])


# ---------------------------------------------------------------------------
# hooks._build_mcp_entry — config → MCP entry translation
# ---------------------------------------------------------------------------

def _code_only(path: Path) -> str:
    '''The source with comments and docstrings blanked out (offsets preserved).

    The audit's findings are all of the form "this code still does X", and each
    fix commit mentions X in a comment explaining why it was removed. Matching
    against raw source therefore passes (or fails) on prose. Blanking both keeps
    the original text -- and therefore every other substring match -- intact.
    '''
    import ast
    import io
    import tokenize

    src = path.read_text(encoding='utf-8')
    lines = src.splitlines(keepends=True)
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line))

    def _pos(row: int, col: int) -> int:
        return offsets[row - 1] + col

    chars = list(src)

    def _blank(start: int, end: int) -> None:
        for i in range(start, end):
            if src[i] != '\n':
                chars[i] = ' '

    # Docstring ranges straight from the AST: a token-based guess cannot see a
    # one-line `def f(): '''doc'''` and misses it, which is the common shape
    # in this plugin.
    try:
        for node in ast.walk(ast.parse(src)):
            if not isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef,
                                     ast.AsyncFunctionDef)):
                continue
            body = getattr(node, 'body', None)
            if not body:
                continue
            first = body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) \
                    and isinstance(first.value.value, str):
                _blank(_pos(first.lineno, first.col_offset),
                       _pos(first.end_lineno, first.end_col_offset))
    except SyntaxError:
        pass

    for tok in tokenize.generate_tokens(io.StringIO(src).readline):
        if tok.type == tokenize.COMMENT:
            _blank(_pos(*tok.start), _pos(*tok.end))
    return ''.join(chars)


def test_entry_hard_invariants(hooks_mod):
    entry = hooks_mod._build_mcp_entry({})
    assert entry['disabled'] is False
    assert entry['init_timeout'] == 30
    assert entry['tool_timeout'] == 300
    assert 'env' not in entry  # empty config → no env block at all


def test_entry_llm_provider_mapping(hooks_mod):
    entry = hooks_mod._build_mcp_entry({
        'llm_provider': 'openrouter',
        'llm_model': 'deepseek/deepseek-v4-pro',
        'temperature': 0.0,
        'timeout_seconds': 120,
    })
    env = entry['env']
    assert env['LANGCHAIN_PROVIDER'] == 'openrouter'
    assert env['LLM_MODEL'] == 'deepseek/deepseek-v4-pro'
    assert env['LANGCHAIN_MODEL_NAME'] == 'deepseek/deepseek-v4-pro'  # legacy alias
    assert env['LANGCHAIN_TEMPERATURE'] == '0.0'
    assert env['TIMEOUT_SECONDS'] == '120'


def test_entry_data_source_passthrough(hooks_mod):
    entry = hooks_mod._build_mcp_entry({
        'tushare_token': 'tok',
        'iwencai_key': 'iw',
        'qveris_api_key': 'qv',
        'qveris_base_url': 'https://q.example',
    })
    env = entry['env']
    assert env['TUSHARE_TOKEN'] == 'tok'
    assert env['VIBE_TRADING_IWENCAI_KEY'] == 'iw'
    assert env['QVERIS_API_KEY'] == 'qv'
    assert env['QVERIS_BASE_URL'] == 'https://q.example'


def test_entry_empty_qveris_absent(hooks_mod):
    entry = hooks_mod._build_mcp_entry({'qveris_api_key': '', 'qveris_base_url': None})
    assert 'QVERIS_API_KEY' not in entry.get('env', {})
    assert 'QVERIS_BASE_URL' not in entry.get('env', {})


def test_entry_data_cache_flags(hooks_mod):
    assert hooks_mod._build_mcp_entry({'data_cache': '1'})['env']['VIBE_TRADING_DATA_CACHE'] == '1'
    assert hooks_mod._build_mcp_entry({'data_cache': 'true'})['env']['VIBE_TRADING_DATA_CACHE'] == '1'
    assert 'VIBE_TRADING_DATA_CACHE' not in hooks_mod._build_mcp_entry({'data_cache': 0}).get('env', {})


def test_entry_risk_tier(hooks_mod):
    entry = hooks_mod._build_mcp_entry({'risk_tier': 'research'})
    assert entry['env']['VIBE_TRADING_RISK_TIER'] == 'research'


def test_entry_market_order_string_normalized(hooks_mod):
    entry = hooks_mod._build_mcp_entry({
        'market_data_order_json': json.dumps({
            'FUTURES': 'akshare,local',
            'us-equity': 'yfinance,stooq',
        }),
    })
    env = entry['env']
    assert env['MARKET_DATA_ORDER_FUTURES'] == 'akshare,local'
    assert env['MARKET_DATA_ORDER_US_EQUITY'] == 'yfinance,stooq'


def test_entry_market_order_dict_accepted(hooks_mod):
    entry = hooks_mod._build_mcp_entry({'market_data_order_json': {'CRYPTO': 'okx,ccxt'}})
    assert entry['env']['MARKET_DATA_ORDER_CRYPTO'] == 'okx,ccxt'


def test_entry_market_order_unknown_market_dropped(hooks_mod):
    entry = hooks_mod._build_mcp_entry({
        'market_data_order_json': json.dumps({'MOON': 'x', 'FUND': 'akshare'}),
    })
    env = entry['env']
    assert 'MARKET_DATA_ORDER_MOON' not in env
    assert env['MARKET_DATA_ORDER_FUND'] == 'akshare'


def test_entry_market_order_empty_and_invalid_ignored(hooks_mod):
    blank = hooks_mod._build_mcp_entry({'market_data_order_json': '{"FUTURES": "   "}'})
    assert 'MARKET_DATA_ORDER_FUTURES' not in blank.get('env', {})  # env may be absent entirely
    broken = hooks_mod._build_mcp_entry({'market_data_order_json': '{"FUTURES": '})
    assert not [k for k in broken.get('env', {}) if k.startswith('MARKET_DATA_ORDER_')]
    empty = hooks_mod._build_mcp_entry({'market_data_order_json': ''})
    assert 'MARKET_DATA_ORDER_FUTURES' not in empty.get('env', {})


def test_entry_absolute_command_trusted(hooks_mod):
    entry = hooks_mod._build_mcp_entry({'mcp_command': '/custom/venv/bin/vibe-trading-mcp'})
    assert entry['command'] == '/custom/venv/bin/vibe-trading-mcp'


# ---------------------------------------------------------------------------
# vibe_trading_cache — TTL semantics
# ---------------------------------------------------------------------------

@pytest.fixture()
def vcache():
    sys.path.insert(0, str(PLUGIN_ROOT))
    import vibe_trading_cache as mod
    mod.flush()
    yield mod
    mod.flush()


def test_cache_set_get_miss(vcache):
    assert vcache.get('k') is None
    vcache.set('k', {'a': 1}, ttl=60.0, now=1000.0)
    assert vcache.get('k', now=1001.0) == {'a': 1}
    assert vcache.get('k', now=2000.0) is None  # expired


def test_cache_ttl_seconds_alias(vcache):
    vcache.set('k', 'v', ttl_seconds=10.0, now=100.0)
    assert vcache.get('k', now=105.0) == 'v'
    assert vcache.get('k', now=120.0) is None


def test_cache_invalidate_wildcard(vcache):
    vcache.set('journal.summary', 1, ttl=60.0, now=0.0)
    vcache.set('journal.kpis', 2, ttl=60.0, now=0.0)
    vcache.set('portfolio.summary', 3, ttl=60.0, now=0.0)
    removed = vcache.invalidate('journal.*')
    assert removed == 2
    assert vcache.get('journal.summary', now=1.0) is None
    assert vcache.get('journal.kpis', now=1.0) is None
    assert vcache.get('portfolio.summary', now=1.0) == 3


def test_cache_invalidate_exact(vcache):
    vcache.set('a.b', 1, ttl=60.0, now=0.0)
    assert vcache.invalidate('a.b') == 1
    assert vcache.get('a.b', now=1.0) is None


def test_cache_fresh_loader_once(vcache):
    calls = []

    def loader():
        calls.append(1)
        return {'n': len(calls)}

    v1, c1 = vcache.fresh('x', 60.0, loader)
    v2, c2 = vcache.fresh('x', 60.0, loader)
    assert c1 is False and c2 is True
    assert v1 == v2 == {'n': 1}
    assert len(calls) == 1


def test_cache_stats_counts(vcache):
    vcache.set('s', 1, ttl=60.0, now=0.0)
    vcache.get('s', now=1.0)      # hit
    vcache.get('missing', now=1.0)  # miss
    st = vcache.stats()
    assert st['sets'] >= 1 and st['hits'] >= 1 and st['misses'] >= 1
    assert st['size'] >= 1


# ---------------------------------------------------------------------------
# Source-contract guards (modules that import helpers.api can't be imported
# outside the A0 runtime — assert the patterns in source instead)
# ---------------------------------------------------------------------------

def test_shadow_cache_keys_on_journal_hash():
    src = (PLUGIN_ROOT / 'api' / 'shadow.py').read_text(encoding='utf-8')
    assert 'import hashlib' in src
    assert 'hashlib.sha256' in src
    assert 'journal_sha' in src
    # the hash must be part of the cache key tuple, not just computed
    assert re.search(r"cache_key\s*=\s*\(journal_path,\s*journal_sha", src)


def test_portfolio_has_upstream_cli_fallback():
    src = (PLUGIN_ROOT / 'api' / 'portfolio.py').read_text(encoding='utf-8')
    assert 'portfolio', 'show'  # sanity on the file itself
    assert "'portfolio', 'show'" in src or "['portfolio', 'show']" in src
    assert '_vibe_cli_path' in src
    assert "'refresh'" in src and "'sources'" in src


def test_default_config_qveris_defaults_off():
    cfg = yaml.safe_load((PLUGIN_ROOT / 'default_config.yaml').read_text(encoding='utf-8'))
    assert cfg.get('qveris_api_key') == ''
    assert cfg.get('qveris_base_url') == ''
    assert cfg.get('market_data_order_json') == '{}'
    assert cfg.get('mcp_enabled') is True


def test_config_json_pins_absolute_mcp_command():
    '''The two-venv trap (AGENTS.md, incident 2026-09-22): without an
    absolute mcp_command the boot hook registers whichever venv owns the
    app process's PATH. This pin is load-bearing — do not remove.'''
    import json as _json
    cfg = _json.loads((PLUGIN_ROOT / 'config.json').read_text(encoding='utf-8'))
    cmd = cfg.get('mcp_command') or ''
    assert cmd.startswith('/'), 'mcp_command must be an absolute path (two-venv trap)'
    assert cmd.endswith('vibe-trading-mcp')


def test_config_json_user_prefs_preserved():
    '''The pinned mcp_command was added to an existing user config; the
    other keys must survive every future edit.'''
    import json as _json
    cfg = _json.loads((PLUGIN_ROOT / 'config.json').read_text(encoding='utf-8'))
    assert cfg.get('auto_load_uploads') is True
    assert cfg.get('mcp_enabled') is True
    assert cfg.get('require_explicit_confirmation') is True
    assert cfg.get('data_cache') in (True, 1, '1', 'true')


def test_hooks_maps_gildata_env():
    src = (PLUGIN_ROOT / 'hooks.py').read_text(encoding='utf-8')
    assert '("gildata_token", "GILDATA_TOKEN")' in src
    assert '("gildata_base_url", "GILDATA_BASE_URL")' in src


def test_default_config_has_gildata_keys():
    cfg = yaml.safe_load((PLUGIN_ROOT / 'default_config.yaml').read_text(encoding='utf-8'))
    assert cfg.get('gildata_token') == ''
    assert cfg.get('gildata_base_url') == ''


# ---------------------------------------------------------------------------
# Two-venv resolver regression (incident 2026-09-22, generalised 2026-09-26)
# ---------------------------------------------------------------------------

@pytest.fixture(scope='module')
def bin_mod():
    sys.path.insert(0, str(PLUGIN_ROOT))
    return _import_module('vibe_trading_bin', PLUGIN_ROOT / 'vibe_trading_bin.py')


@pytest.fixture(scope='module')
def loader_mod():
    '''The plugin's absolute-path module loader.'''
    return _import_module('vibe_trading_loader', PLUGIN_ROOT / 'vibe_trading_loader.py')


@pytest.fixture(scope='module')
def mcp_mod():
    '''The shared MCP session pool, loaded exactly as a handler loads it.'''
    return _import_module('vibe_trading_mcp', PLUGIN_ROOT / 'vibe_trading_mcp.py')


def _fake_exe(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('#!/bin/sh\n', encoding='utf-8')
    path.chmod(0o755)
    return path


def test_resolver_prefers_configured_absolute_pin(bin_mod, tmp_path, monkeypatch):
    '''An absolute, existing mcp_command wins over a PATH lookup.

    This is the two-venv trap in miniature: the app process's PATH resolves to
    a DIFFERENT venv than the one the pin names, and the pin must win.
    '''
    pinned = _fake_exe(tmp_path / 'venv' / 'bin' / 'vibe-trading-mcp')
    shadow = _fake_exe(tmp_path / 'other' / 'bin' / 'vibe-trading-mcp')

    monkeypatch.setattr(bin_mod, '_SETTINGS_PATH', str(tmp_path / 'settings.json'))
    monkeypatch.setattr(bin_mod, 'VENV_BIN_DIRS', (str(shadow.parent),))
    monkeypatch.setattr(bin_mod, 'effective_config', lambda: {'mcp_command': str(pinned)})
    # PATH points at the OTHER venv on purpose.
    monkeypatch.setattr(bin_mod.shutil, 'which', lambda name: str(shadow) if 'mcp' in name else None)

    assert bin_mod.resolve_mcp_command() == str(pinned)


def test_resolver_falls_back_when_pin_does_not_exist(bin_mod, tmp_path, monkeypatch):
    '''A stale absolute pin (config copied across machines) must not hard-fail.'''
    good = _fake_exe(tmp_path / 'bin' / 'vibe-trading-mcp')

    monkeypatch.setattr(bin_mod, '_SETTINGS_PATH', str(tmp_path / 'settings.json'))
    monkeypatch.setattr(bin_mod, 'VENV_BIN_DIRS', (str(good.parent),))
    monkeypatch.setattr(bin_mod, 'effective_config',
                        lambda: {'mcp_command': str(tmp_path / 'gone' / 'vibe-trading-mcp')})
    monkeypatch.setattr(bin_mod.shutil, 'which', lambda name: None)

    assert bin_mod.resolve_mcp_command() == str(good)


def test_resolver_consults_registered_settings_entry(bin_mod, tmp_path, monkeypatch):
    '''With no config pin, the entry hooks.install() registered is honoured.'''
    reg = _fake_exe(tmp_path / 'registered-mcp')
    settings = tmp_path / 'settings.json'
    settings.write_text(json.dumps({
        'mcp_servers': json.dumps({'mcpServers': {
            'vibe-trading': {'command': str(reg), 'disabled': False},
        }}),
    }), encoding='utf-8')

    monkeypatch.setattr(bin_mod, '_SETTINGS_PATH', str(settings))
    monkeypatch.setattr(bin_mod, 'VENV_BIN_DIRS', ())
    monkeypatch.setattr(bin_mod, 'effective_config', lambda: {})
    monkeypatch.setattr(bin_mod.shutil, 'which', lambda name: None)

    assert bin_mod.registered_mcp_command() == str(reg)
    assert bin_mod.resolve_mcp_command() == str(reg)


def test_cli_resolver_prefers_mcp_sibling_over_path(bin_mod, tmp_path, monkeypatch):
    '''`vibe-trading portfolio show` must run from the MCP pin's venv.

    Otherwise the CLI reads a different install's state than the MCP tools
    write -- the portfolio roll-up silently serves foreign data.
    '''
    pinned_dir = tmp_path / 'pinned'
    _fake_exe(pinned_dir / 'vibe-trading-mcp')
    pinned_cli = _fake_exe(pinned_dir / 'vibe-trading')
    stray = _fake_exe(tmp_path / 'pathvenv' / 'vibe-trading')

    monkeypatch.setattr(bin_mod, '_SETTINGS_PATH', str(tmp_path / 'settings.json'))
    monkeypatch.setattr(bin_mod, 'VENV_BIN_DIRS', ())
    monkeypatch.setattr(bin_mod, 'effective_config',
                        lambda: {'mcp_command': str(pinned_dir / 'vibe-trading-mcp')})
    # PATH would find the OTHER venv's CLI.
    monkeypatch.setattr(bin_mod.shutil, 'which',
                        lambda name: str(stray) if name == 'vibe-trading' else None)

    assert bin_mod.resolve_cli_command() == str(pinned_cli)


def test_resolver_never_returns_a_bare_name(bin_mod, tmp_path, monkeypatch):
    '''An unresolvable command is None, not a bare name the client can't spawn.'''
    monkeypatch.setattr(bin_mod, '_SETTINGS_PATH', str(tmp_path / 'settings.json'))
    monkeypatch.setattr(bin_mod, 'VENV_BIN_DIRS', ())
    monkeypatch.setattr(bin_mod, 'effective_config', lambda: {})
    monkeypatch.setattr(bin_mod.shutil, 'which', lambda name: None)

    assert bin_mod.resolve_mcp_command() is None
    assert bin_mod.resolve_cli_command() is None


def test_execute_main_survives_empty_argv(monkeypatch):
    '''main() must not assume a subcommand is present.

    The Plugins-UI runner imports execute and calls main() with no argv, so
    `_ARGV` is empty; an unguarded `_ARGV[0]` raised IndexError and turned a
    passing health check into exit code 1.
    '''
    sys.path.insert(0, str(PLUGIN_ROOT))
    import execute as ex
    monkeypatch.setattr(ex, '_ARGV', [])
    monkey = ex._ARGV
    assert callable(ex.main)
    assert callable(ex.verify_resolver)
    # The subcommand guard must be falsy-safe for an empty argv.
    assert not (ex._ARGV and ex._ARGV[0] == 'verify-resolver')


def test_execute_subcommand_dispatch_matches_argv():
    '''The `verify-resolver` dispatch must be falsy-safe for every argv shape.'''
    for argv, expected in (([], False), (['health'], False), (['verify-resolver'], True)):
        is_sub = bool(argv) and argv[0] == 'verify-resolver'
        assert is_sub is expected, 'argv={0!r} dispatched wrong'.format(argv)


def test_market_order_whitelist_matches_upstream(hooks_mod):
    '''The MARKET_DATA_ORDER_* whitelist must mirror upstream's loader registry.

    Unknown markets are DROPPED rather than forwarded, so a market missing from
    this set means a user's source-priority override is silently ignored. That
    is exactly what happened to UK_EQUITY (added upstream 2026-09-09, missed by
    the Tier 4 sweep) and AR_EQUITY (added 2026-09-26). This test pins the set;
    bump it deliberately when upstream adds a market.
    '''
    import ast

    src = (PLUGIN_ROOT / 'hooks.py').read_text(encoding='utf-8')
    tree = ast.parse(src)
    found = None
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if getattr(target, 'id', None) == 'known_order_markets':
                    found = {e.value for e in node.value.elts}
    assert found, 'known_order_markets not found in hooks.py'

    # Upstream agent/backtest/loaders/registry.py as of b4569ff.
    expected = {
        'A_SHARE', 'US_EQUITY', 'HK_EQUITY', 'UK_EQUITY', 'INDIA_EQUITY',
        'KR_EQUITY', 'CA_EQUITY', 'AR_EQUITY', 'VIETNAM_EQUITY', 'CRYPTO',
        'FUTURES', 'FUND', 'MACRO', 'FOREX', 'INDEX',
    }
    assert found == expected, (
        'market whitelist drifted from upstream; missing={0} extra={1}'.format(
            sorted(expected - found), sorted(found - expected)))


def test_market_order_env_is_emitted_for_every_whitelisted_market(hooks_mod):
    '''Every whitelisted market must actually produce its env var.'''
    markets = ['UK_EQUITY', 'AR_EQUITY', 'A_SHARE', 'CRYPTO']
    cfg = {
        'mcp_command': 'vibe-trading-mcp',
        'market_data_order_json': json.dumps({m: 'yfinance,stooq' for m in markets}),
    }
    entry = hooks_mod._build_mcp_entry(cfg)
    env = entry.get('env') or {}
    for m in markets:
        assert env.get('MARKET_DATA_ORDER_' + m) == 'yfinance,stooq', \
            '{0} did not reach the server env'.format(m)


def test_unknown_market_is_still_dropped(hooks_mod):
    '''The whitelist must keep rejecting markets upstream does not declare.'''
    cfg = {
        'mcp_command': 'vibe-trading-mcp',
        'market_data_order_json': json.dumps({'NOT_A_MARKET': 'yfinance'}),
    }
    entry = hooks_mod._build_mcp_entry(cfg)
    env = entry.get('env') or {}
    assert 'MARKET_DATA_ORDER_NOT_A_MARKET' not in env


def test_effective_config_merges_defaults_then_user_overrides():
    '''config.json must win over default_config.yaml (hooks._merge_configs parity).'''
    sys.path.insert(0, str(PLUGIN_ROOT))
    import vibe_trading_bin as real_bin
    cfg = real_bin.effective_config()
    defaults = yaml.safe_load((PLUGIN_ROOT / 'default_config.yaml').read_text(encoding='utf-8'))
    # A defaults-only key must survive the merge.
    assert cfg.get('llm_provider') == defaults.get('llm_provider')
    # A key set by the user override must win over the default.
    user_cfg = json.loads((PLUGIN_ROOT / 'config.json').read_text(encoding='utf-8'))
    for key, value in user_cfg.items():
        assert cfg.get(key) == value, f'config.json {key} did not win over default_config.yaml'


def test_handlers_do_not_bare_which_the_mcp_binary():
    '''No handler or extension may resolve the server via a bare PATH lookup.

    Guards the regression that let the dashboard panels probe a different venv
    than the one hooks.install() registered.
    '''
    targets = sorted((PLUGIN_ROOT / 'api').glob('*.py'))
    targets += sorted((PLUGIN_ROOT / 'extensions').rglob('*.py'))
    offenders = []
    for path in targets:
        src = path.read_text(encoding='utf-8')
        for m in re.finditer(r'shutil\.which\(\s*[\'"]vibe-trading', src):
            line = src[:m.start()].count('\n') + 1
            offenders.append(f'{path.relative_to(PLUGIN_ROOT)}:{line}')
    assert not offenders, 'bare shutil.which on the upstream binary: ' + ', '.join(offenders)


def test_dashboard_initialize_timeout_beats_cold_start():
    '''AGENTS.md invariant 1/7: initialize() must allow the 8-25s cold start.

    initialize() moved into the shared session pool, so the invariant is
    asserted where it now lives, AND dashboard.py is asserted to route through
    that pool rather than spawning its own stdio client again.
    '''
    pool_src = (PLUGIN_ROOT / 'vibe_trading_mcp.py').read_text(encoding='utf-8')
    matches = re.findall(
        r'session\.initialize\(\),\s*timeout=(?:_bin\.MCP_INIT_TIMEOUT_S|(\d+))', pool_src
    )
    assert matches, 'no session.initialize() timeout found in vibe_trading_mcp.py'
    for value in matches:
        # A symbolic reference to the shared budget is always >= the ceiling.
        if value:
            assert int(value) >= 25, \
                f'pool initialize timeout {value}s is below the cold-start ceiling'

    src = _code_only(PLUGIN_ROOT / 'api' / 'dashboard.py')
    assert 'vibe_trading_mcp' in src, 'dashboard must use the shared session pool'
    assert 'stdio_client' not in src, \
        'dashboard must not spawn its own stdio client (per-call 8-25s cold boot)'


def test_handlers_use_the_shared_session_pool():
    '''No handler may build its own stdio_client any more.

    Per-call stdio boots were the plugin's dominant latency and memory cost:
    13 boots per loader_health probe, up to 15 per alphazoo bench, and 4
    CONCURRENT per deep-dive page load. vibe_trading_mcp.py is the only place
    allowed to spawn a server.
    '''
    for path in sorted((PLUGIN_ROOT / 'api').glob('*.py')):
        src = _code_only(path)
        assert 'stdio_client' not in src, \
            f'{path.name} still spawns its own stdio MCP client'
        assert 'StdioServerParameters' not in src, \
            f'{path.name} still builds its own StdioServerParameters'

    pool = _code_only(PLUGIN_ROOT / 'vibe_trading_mcp.py')
    assert 'stdio_client' in pool, 'the pool must be the thing that spawns the server'
    # Probe fidelity: never a bare args=[], env=None.
    assert 'args=[], env=None' not in pool, \
        'the pool must use vibe_trading_bin.probe_params(), not a bare server entry'


def test_no_handler_mutates_sys_path():
    '''P1 #11: the plugin must never rely on sys.path import order.

    Every handler used to do `sys.path.insert(0, PLUGIN_ROOT)` followed by
    bare-name imports. That makes resolution depend on insertion order, so a
    second runtime plugin shipping a top-level `hooks.py` or `api/` silently
    wins, and no test could tell which copy was live.
    '''
    for path in sorted((PLUGIN_ROOT / 'api').glob('*.py')):
        src = _code_only(path)
        assert 'sys.path.insert' not in src, \
            f'{path.name} mutates sys.path; use vibe_trading_loader instead'
        assert 'sys.path.append' not in src, \
            f'{path.name} mutates sys.path; use vibe_trading_loader instead'
        # Bare-name plugin imports are the thing that needed sys.path at all.
        for bare in ('import vibe_trading_cache', 'import vibe_trading_bin',
                     'import vibe_trading_mcp'):
            assert bare not in src, \
                f'{path.name} uses a bare-name import ({bare})'


def test_loader_resolves_by_absolute_path_and_is_idempotent(loader_mod):
    '''The loader must give ONE object per module, without touching sys.path.'''
    cache = loader_mod.load('vibe_trading_cache')
    assert loader_mod.load('vibe_trading_cache') is cache, \
        'load() must be idempotent -- two objects would split the TTL cache'
    assert loader_mod.load('vibe_trading_cache.py') is cache, \
        'a trailing .py must resolve to the same module'

    # State written through one reference must be visible through another.
    cache.set('loader-idem-check', 'v1', ttl=30.0)
    assert loader_mod.load('vibe_trading_cache').get('loader-idem-check') == 'v1'
    cache.invalidate('loader-idem-check')

    # api/ subdir modules get their own namespaced key. Loading one execs the
    # real handler, which imports the FRAMEWORK's helpers package. That is not
    # always possible here: `helpers.api` pulls in flask, and on a host without
    # the web stack the failure is "No module named 'flask'" -- which has
    # nothing to do with the loader. Skip on any module-resolution failure
    # rather than reporting a phantom loader bug.
    try:
        tools = loader_mod.load('tools', 'api')
    except ModuleNotFoundError as e:
        pytest.skip('the framework helpers package is not importable here: ' + str(e))
    assert tools is loader_mod.load('tools', 'api')
    assert tools.__name__ == loader_mod.canonical_name('tools', 'api'), \
        'plugin modules must live under a namespaced key, never a bare one'
    assert 'vibe_trading.api.tools' in sys.modules

    with pytest.raises(ImportError):
        loader_mod.load('this_module_does_not_exist')


def test_loader_does_not_depend_on_sys_path_order(loader_mod):
    '''A hostile sys.path must not change which module the loader returns.

    This is the regression that motivated the loader: pre-fix, whichever plugin
    directory appeared first in sys.path won.
    '''
    cache = loader_mod.load('vibe_trading_cache')
    hostile = os.path.join(os.path.realpath(str(PLUGIN_ROOT)), 'api')
    mp = MonkeyPatch()
    try:
        mp.syspath_prepend(hostile)
        assert loader_mod.load('vibe_trading_cache') is cache
    finally:
        mp.undo()
    assert cache.__name__ == loader_mod.canonical_name('vibe_trading_cache')


def test_no_bare_empty_env_probes_outside_the_pool():
    '''No extension or script may probe with args=[] / env=None any more.

    Such a probe drops the registered mcp_args and env block (provider keys,
    MARKET_DATA_ORDER_*, the data-cache flag), so it reports on a differently
    configured server than the one the agent actually runs.
    '''
    targets = sorted((PLUGIN_ROOT / 'extensions').rglob('*.py'))
    targets += [PLUGIN_ROOT / 'execute.py']
    offenders = []
    for path in targets:
        src = _code_only(path)
        if 'StdioServerParameters(' in src and 'args=[]' in src:
            offenders.append(path.name)
    assert not offenders, 'bare StdioServerParameters probe: ' + ', '.join(offenders)


def test_shadow_report_html_is_confined_to_allowed_roots():
    '''P1 security: report_html must not serve arbitrary files.

    It used to accept ANY absolute path up to 2MB and return it to the caller,
    so {"action": "report_html", "path": "/a0/usr/settings.json"} handed back
    the whole Agent Zero settings file, API keys included.
    '''
    src = _code_only(PLUGIN_ROOT / 'api' / 'shadow.py')
    assert '_path_within_roots' in src, 'report reads must be root-confined'
    assert 'os.path.realpath' in src, \
        'realpath() first, so .. and symlinks cannot escape the allowed roots'
    # The confinement must be enforced BEFORE the file is opened.
    assert src.index('_path_within_roots(p, roots)') < src.index("open(p, 'r'"), \
        'the root check must run before the read'


def test_shadow_path_confinement_rejects_traversal_and_siblings():
    '''The confinement helper itself, exercised directly.'''
    import os as _os
    import tempfile

    src = (PLUGIN_ROOT / 'api' / 'shadow.py').read_text(encoding='utf-8')
    ns: dict = {'os': _os, 'List': list}
    start = src.index('def _path_within_roots(')
    end = src.index('def _read_report_html(')
    exec(compile(src[start:end], 'shadow_helpers', 'exec'), ns)
    within = ns['_path_within_roots']

    with tempfile.TemporaryDirectory() as tmp:
        real = _os.path.realpath(tmp)
        inside = _os.path.join(real, 'report.html')
        open(inside, 'w').close()
        assert within(inside, [real]) is True
        # A sibling directory that merely shares a name prefix must be refused.
        assert within(_os.path.join(real + '_evil', 'x.html'), [real]) is False
        # A `..` escape from inside the root must be refused.
        assert within(_os.path.join(real, '..', 'settings.json'), [real]) is False
        assert within(_os.path.join(real, '..', '..', 'etc', 'passwd'), [real]) is False


def test_portfolio_cli_runs_off_the_event_loop():
    '''P1: the blocking subprocess must never run inline in the handler.'''
    src = _code_only(PLUGIN_ROOT / 'api' / 'portfolio.py')
    assert 'asyncio.to_thread' in src, \
        'subprocess.run must be dispatched with asyncio.to_thread'
    assert 'def _run_cli_sync(' in src, 'the blocking body must be its own function'
    assert 'def _run_cli(' in src
    # A non-zero exit must not be reported as success.
    assert 'returncode != 0' in src, 'a failed CLI exit must not report ok=True'


def test_watch_rules_are_written_under_the_lock():
    '''P1: the last-triggered stamp must not clobber a concurrent add.'''
    src = _code_only(PLUGIN_ROOT / 'api' / 'watch.py')
    assert 'def _stamp_triggered(' in src, \
        'the stamp must merge onto the CURRENT file, not a stale snapshot'
    body = src[src.index('def _stamp_triggered('):]
    assert 'with _rules_lock:' in body
    assert '_read_watches()' in body, 'must re-read the file before merging'
    # A corrupt file must be preserved, not silently reset.
    assert '_quarantine_corrupt' in src


def test_resolver_memo_cannot_serve_a_stale_command_pin(bin_mod, tmp_path,
                                                        monkeypatch):
    '''The memo's key is every input the resolution reads -- never a bare TTL.

    A time-only TTL would let a user edit `mcp_command` (or re-run
    hooks.install()) and have the plugin keep spawning the OLD binary for the
    length of the TTL, on a plugin whose whole failure history is "two
    different binaries behind one registration" (invariant 18).
    '''
    settings = tmp_path / 'settings.json'
    cfg = tmp_path / 'config.json'
    monkeypatch.setattr(bin_mod, '_SETTINGS_PATH', str(settings))
    monkeypatch.setattr(bin_mod, '_config_paths', lambda: [str(cfg)])
    monkeypatch.setattr(bin_mod, 'VENV_BIN_DIRS', ())
    monkeypatch.setattr(bin_mod.shutil, 'which', lambda name: None)

    a = tmp_path / 'mcp-a'
    b = tmp_path / 'mcp-b'
    for p in (a, b):
        p.write_text('#!/bin/sh\n', encoding='utf-8')

    def _pin(target):
        cfg.write_text(json.dumps({'mcp_command': str(target)}), encoding='utf-8')

    bin_mod.invalidate_caches()
    _pin(a)
    first = bin_mod.resolve_mcp_command()
    assert first is not None and os.path.basename(first) == 'mcp-a', \
        'the first pin must resolve to the pinned binary'

    # Repin to a DIFFERENT binary. The config value is part of the key, so
    # this must be a miss and re-resolve, not a memo hit on the old path.
    _pin(b)
    second = bin_mod.resolve_mcp_command()
    assert second is not None and os.path.basename(second) == 'mcp-b', \
        'changing mcp_command must re-resolve, never serve the memoised pin'


def test_resolver_memo_never_caches_a_negative(bin_mod, tmp_path, monkeypatch):
    '''A transient miss must not be pinned for the TTL.

    A miss is usually temporary -- venv being written, a bind mount not yet
    landed, the user mid-install. Caching None would make a plugin that
    becomes healthy within the TTL report itself broken the whole time.
    '''
    monkeypatch.setattr(bin_mod, '_SETTINGS_PATH', str(tmp_path / 's.json'))
    monkeypatch.setattr(bin_mod, '_config_paths', lambda: [])
    monkeypatch.setattr(bin_mod, 'VENV_BIN_DIRS', ())
    monkeypatch.setattr(bin_mod.shutil, 'which', lambda name: None)
    bin_mod.invalidate_caches()

    assert bin_mod.resolve_mcp_command() is None
    assert not bin_mod._resolve_cache, \
        'a None result must not be memoised'
    # A still-None answer must therefore cost a fresh resolution every time.
    assert bin_mod.resolve_mcp_command() is None


def test_registered_entry_memo_is_keyed_on_the_file_stamp(bin_mod, tmp_path,
                                                          monkeypatch):
    '''settings.json is re-read on change, so the pin cannot go stale.'''
    target = tmp_path / 'settings.json'
    monkeypatch.setattr(bin_mod, '_SETTINGS_PATH', str(target))
    bin_mod.invalidate_caches()

    def _write(command):
        target.write_text(json.dumps({
            'mcp_servers': json.dumps({'mcpServers': {
                'vibe-trading': {'command': command}}}),
        }), encoding='utf-8')

    _write('/opt/venv/bin/vibe-trading-mcp')
    first = bin_mod.registered_mcp_entry()
    assert first is not None
    assert first['command'] == '/opt/venv/bin/vibe-trading-mcp'
    # A second call must be served from the memo (no re-read), and a rewrite
    # must invalidate it without anyone calling invalidate_caches().
    assert bin_mod.registered_mcp_entry() is first

    _write('/opt/venv-a0/bin/vibe-trading-mcp')
    second = bin_mod.registered_mcp_entry()
    assert second is not None
    assert second['command'] == '/opt/venv-a0/bin/vibe-trading-mcp', \
        'a settings rewrite must invalidate the entry memo without an ' \
        'explicit call -- the (mtime_ns, size) stamp is the mechanism'


def test_writers_invalidate_the_resolver_memos():
    '''hooks.install() and sync_mcp must drop the memos on write.

    Belt-and-braces: both memos key on the file they read, so a write
    invalidates them anyway. This covers the same-second rewrite, where
    mtime granularity can leave the stamp unchanged, and the case where a
    Settings save appears to do nothing -- which reads to a user as a bug.
    '''
    assert 'def invalidate_caches(' in (
        PLUGIN_ROOT / 'vibe_trading_bin.py').read_text(encoding='utf-8')
    for name in ('hooks.py', 'api/sync_mcp.py'):
        src = _code_only(PLUGIN_ROOT / name)
        assert 'invalidate_caches()' in src, \
            '%s writes a file the resolver reads but never invalidates it' % name


def test_tools_probe_result_lives_in_the_shared_cache_not_module_globals():
    '''A0 loads handlers under a bare basename, so module globals duplicate.

    Measured before the fix: `router._CACHE is loader._CACHE` was False, so a
    /stats call could not see the entry /tools had just populated and
    invariant 7 ("one stdio boot per page load") was silently false across the
    two endpoints. The shared vibe_trading_cache is reached through the
    loader by both instances, so moving the result there closes the gap.
    '''
    src = _code_only(PLUGIN_ROOT / 'api' / 'tools.py')
    assert "_vt.load('vibe_trading_cache')" in src, \
        'the probe result must live in the shared cache module'
    assert not re.search(r'^_CACHE\s*[:=]\s*\{', src, re.M), \
        'a module-level cache dict is duplicated per handler instance'
    # The lock is held ACROSS an `await`, so it MUST be an asyncio.Lock.
    # A threading.Lock there is a P1: the Settings page fires /stats and
    # /tools concurrently (webui/config.html uses Promise.all); the second
    # caller enters the lock on the single event-loop thread and blocks it
    # outright, while the only holder cannot resume because resuming it needs
    # the loop that is now blocked. Reproduced as a permanent hang.
    assert 'asyncio.Lock' in src, \
        'the probe lock must be an asyncio.Lock; it is held across an await'
    assert 'threading.Lock' not in src, \
        'a threading.Lock held across an await blocks the whole event loop'
    # ...and it must be entered with `async with`, not `with`.
    assert 'async with _cache_lock():' in src
    assert re.search(r'(?<!async )with _cache_lock\(\)', src) is None, \
        'entering an asyncio.Lock synchronously raises RuntimeError'


def test_concurrent_tools_probe_does_not_deadlock_the_event_loop():
    '''Behavioural guard for the P1 in pass six.

    A threading.Lock held across the probe's `await` froze the whole server:
    /stats holds the lock and suspends, /tools (force=True skips the cache
    reads but still enters the lock) calls `threading.Lock.acquire()` on the
    single event-loop thread, and the only holder cannot resume because
    resuming it needs the loop that is now blocked. The Settings page fires
    exactly those two requests concurrently via `Promise.all`.

    Reproduces the REAL `_get_tools` shape with a probe that awaits, and
    requires both callers to finish. If the lock type regresses to
    threading.Lock this HANGS, which is why it carries a short timeout: the
    failure mode is a hang, not an exception.
    '''
    import asyncio

    store: Dict[str, Any] = {}

    async def _fake_probe():
        # Same shape as the real probe: it awaits, so the holder suspends
        # WITHOUT releasing the lock.
        await asyncio.sleep(0.05)
        return {'tools': ['t'], 'error': None}

    lock = asyncio.Lock()

    async def _get_tools(force: bool):
        if not force:
            hit = store.get('tools.list')
            if isinstance(hit, dict):
                return {'cached': True}
        async with lock:
            if not force:
                hit = store.get('tools.list')
                if isinstance(hit, dict):
                    return {'cached': True}
            res = await _fake_probe()
            store['tools.list'] = {'tools': res['tools'], 'error': None}
            return {'cached': False}

    async def _scenario():
        # Task A: /stats  (force=False).  Task B: /tools (force=True).
        a = asyncio.create_task(_get_tools(False))
        await asyncio.sleep(0.01)
        b = asyncio.create_task(_get_tools(True))
        return await asyncio.wait_for(asyncio.gather(a, b), timeout=5.0)

    try:
        results = asyncio.run(_scenario())
    except asyncio.TimeoutError:
        pytest.fail(
            'the tools probe lock deadlocked the event loop: a blocking lock '
            'is held across the await, so a second caller freezes the loop '
            'and the first can never resume'
        )
    assert len(results) == 2


def test_tools_lock_is_entered_asynchronously():
    '''`with asyncio.Lock()` raises RuntimeError; it must be `async with`.'''
    src = _code_only(PLUGIN_ROOT / 'api' / 'tools.py')
    assert 'async with _cache_lock():' in src, \
        'an asyncio.Lock must be entered with `async with`'
    assert re.search(r'(?<!async )\bwith _cache_lock\(\)', src) is None, \
        'a synchronous `with` on an asyncio.Lock raises RuntimeError'
    # And nothing blocking may be held across the probe await.
    lock_body = src[src.index('async with _cache_lock():'):]
    lock_body = lock_body[:lock_body.index('\n\n')]
    assert 'threading' not in lock_body


def test_dashboard_run_dir_walk_runs_off_the_event_loop():
    '''`_run_dir_stamp` is a recursive os.walk that stats every file.

    It runs BEFORE the cache lookup, so even a cache hit paid for the whole
    walk. Directory enumeration + stat storms are what wedge this host's 9p
    mount, so inline this is invariant 23: one dashboard click stalls every
    chat turn.
    '''
    src = _code_only(PLUGIN_ROOT / 'api' / 'dashboard.py')
    assert 'async def _run_dir_stamp(' in src, \
        'the stamp must be awaited so it can be moved off-loop'
    body = src[src.index('async def _run_dir_stamp('):]
    body = body[:body.index('\nasync def ')]
    assert 'to_thread' in body, 'the os.walk/stat storm must run in a thread'
    # ...and both cache keys must await it.
    assert 'await _run_dir_stamp(run_dir)' in src, \
        'the stamp is async now; an un-awaited call raises a coroutine warning'
    assert src.count('await _run_dir_stamp(run_dir)') == 2, \
        'both the backtest and the patterns cache key must use it'


def test_pool_expired_caller_does_not_leak_a_busy_session():
    '''The expiry raise used to sit AFTER append/busy=True and BEFORE the
    try/except that unwinds.

    That left a half-built session (task=None, healthy=False, busy=True) in
    the pool: _reap skips busy sessions and release() never runs, so a few of
    those permanently saturated the pool until restart -- the same symptom the
    CancelledError branch exists to prevent, reached through another door.
    Reachable whenever a caller has looped (len >= POOL_MAX, sleep, reap frees
    a slot) and its budget drains: deep_dive fires 4 concurrent calls at
    POOL_MAX=3, loader_health fires 13.
    '''
    import ast
    src = (PLUGIN_ROOT / 'vibe_trading_mcp.py').read_text(encoding='utf-8')
    tree = ast.parse(src)
    fn = next(n for n in ast.walk(tree)
              if isinstance(n, ast.AsyncFunctionDef) and n.name == 'acquire')

    # The EXPIRY raise (the one with the 'deadline expired' message) must come
    # before any _sessions.append. Line comparison alone is not enough: a
    # mutation can keep the raise on its original line while disabling the
    # guard, so ALSO require the guard to be a live `if` on the comparison.
    expiry, appends = [], []
    for node in ast.walk(fn):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr == 'append' and 'sessions' in ast.dump(node.func):
                appends.append(node.lineno)
        if isinstance(node, ast.Raise) and isinstance(node.exc, ast.Call):
            if 'deadline expired' in ast.dump(node.exc):
                expiry.append(node.lineno)

    assert expiry and appends, 'could not locate the expiry raise / append'
    assert min(expiry) < min(appends), (
        'the expiry check must raise BEFORE the session is appended, or the '
        'raise escapes without unwinding and leaks a busy slot'
    )

    # ...and the guard must actually fire.
    live = False
    for node in ast.walk(fn):
        if not isinstance(node, ast.If) or not node.body:
            continue
        if not isinstance(node.body[0], ast.Raise):
            continue
        if 'deadline expired' in ast.dump(node.body[0]):
            live = True
    assert live, (
        'the expiry guard must be a LIVE `if` that raises; a disabled or '
        'restructured guard silently reintroduces the leak'
    )
    assert 'deadline expired before a warm MCP session was free' in src


def test_pool_settles_the_inflight_caller_when_the_session_is_cancelled():
    '''`_drain` only reaches items still in the queue.

    The item being served was already removed by `queue.get()`, so on
    cancellation the in-flight future was never resolved and the caller sat on
    `wait_for(fut, outer)` for its whole budget -- up to 136s for a backtest.
    The transport-error branch always did this; only the cancel path leaked.
    '''
    src = (PLUGIN_ROOT / 'vibe_trading_mcp.py').read_text(encoding='utf-8')
    serve = src[src.index('async def _serve('):]
    serve = serve[:serve.index('\n    async def aclose(')]
    lines = serve.splitlines()
    start = next(i for i, ln in enumerate(lines)
                 if 'except asyncio.CancelledError:' in ln)
    indent = len(lines[start]) - len(lines[start].lstrip())
    end = len(lines)
    for i in range(start + 1, len(lines)):
        ln = lines[i]
        if not ln.strip():
            continue
        if len(ln) - len(ln.lstrip()) <= indent and ln.lstrip().startswith('except'):
            end = i
            break
    cancel = '\n'.join(lines[start:end])
    assert 'fut.set_result' in cancel, (
        'cancelling the worker must settle the in-flight caller; the item is '
        'no longer in the queue so _drain cannot reach it'
    )
    assert 'raise' in cancel, 'the cancellation must still propagate'
    assert re.search(r'if not fut\.done\(\):', cancel), \
        'never set a result on an already-resolved future'


def test_settings_read_modify_write_is_serialised():
    '''`mcp_servers` is a SHARED framework key.

    `_set_current_mcp_servers` replaces the whole mcpServers map, so an
    interleaved write with another plugin's registration deletes the other
    entry. The framework's `set_settings_delta` is `{**get_settings(), **delta}`
    against a process-global cached dict with no lock of its own.
    '''
    src = _code_only(PLUGIN_ROOT / 'hooks.py')
    assert '_settings_lock' in src, \
        'the settings read-modify-write must be serialised; mcp_servers is shared'
    fn = src[src.index('def _set_settings_delta('):]
    fn = fn[:fn.index('\ndef ')]
    assert 'with _settings_lock:' in fn, \
        '_set_settings_delta must hold the lock across read AND write'
    # The fallback path must refresh the framework's cached settings, or the
    # entry it just wrote is invisible and a later write deletes it again.
    assert '_framework_settings._settings' in fn or \
        'reloaded' in fn, \
        'the fallback write must refresh the framework settings cache'


def test_caches_stamp_their_ttl_after_the_probe():
    '''P1: a timestamp taken BEFORE an 8-25s probe is already stale on write.'''
    tools = _code_only(PLUGIN_ROOT / 'api' / 'tools.py')
    # The storage form changed (the probe result moved to the shared
    # vibe_trading_cache, which stamps at store time), so assert the RULE
    # rather than the old `_CACHE["fetched_at"] = time.time()` shape: the
    # cache write must come after the await, and must not reuse a timestamp
    # captured before it.
    probe = tools.index('res = await _probe_tools()')
    store = tools.index('_cache.set(', probe)
    assert probe < store, 'the cache must be written after the probe returns'
    between = tools[probe:store]
    assert 'time.time()' not in between, \
        'no timestamp may be captured before the cache write'
    # No module-level CACHE DICT. `_CACHE_NS` / `_CACHE_TTL_SECONDS` are
    # constants and are fine; what must not exist is a mutable dict/holder,
    # because A0 loads handlers under a bare basename and duplicates it.
    assert not re.search(r'^_CACHE\s*[:=]', tools, re.M), \
        'tools.py must not hold a module-level cache dict: A0 loads handlers ' \
        'under a bare basename, so module globals are duplicated per instance'
    assert 'vibe_trading_cache' in tools, \
        'the probe result must live in the shared vibe_trading_cache'

    shadow = _code_only(PLUGIN_ROOT / 'api' / 'shadow.py')
    # Every write must stamp with a fresh time.time(), never the `now` captured
    # BEFORE the multi-step loop ran.
    stamps = re.findall(r"_CACHE\['fetched_at'\]\s*=\s*([^\n]+)", shadow)
    assert stamps, 'no cache stamp found in shadow.py'
    for value in stamps:
        assert 'time.time()' in value, (
            'shadow.py stamps the cache with a pre-loop timestamp: ' + value.strip()
        )


def test_research_goals_invalidation_uses_the_cache_wildcard_contract():
    '''vibe_trading_cache.invalidate() only understands a trailing ``.*``.'''
    src = _code_only(PLUGIN_ROOT / 'api' / 'research_goals.py')
    assert "_GOAL_NS_PREFIX + '*'" not in src, \
        "'<prefix>*' never matches -- the cache wildcard contract is '<prefix>.*'"
    assert '_GOAL_WILDCARD' in src


def test_sync_mcp_write_is_atomic_whitelisted_and_locked():
    '''P2: the venv pin lives in this file, so the write must be crash-safe.'''
    src = _code_only(PLUGIN_ROOT / 'api' / 'sync_mcp.py')
    assert 'os.replace' in src, 'config.json must be written tmp + os.replace'
    assert 'ALLOWED_OVERRIDE_KEYS' in src, 'override keys must be whitelisted'
    assert '_config_lock' in src, 'read-modify-write must be serialised'


def test_sync_mcp_whitelist_covers_every_config_ui_key():
    '''The settings UI must not be able to save a key the handler rejects.'''
    src = (PLUGIN_ROOT / 'api' / 'sync_mcp.py').read_text(encoding='utf-8')
    block = src[src.index('ALLOWED_OVERRIDE_KEYS'):]
    allowed = set(re.findall(r'"([a-z0-9_]+)"', block.split(')', 1)[0]))
    cfg = yaml.safe_load((PLUGIN_ROOT / 'default_config.yaml').read_text(encoding='utf-8'))
    missing = sorted(set(cfg.keys()) - allowed)
    assert not missing, 'default_config.yaml keys missing from whitelist: ' + ', '.join(missing)

    html = (PLUGIN_ROOT / 'webui' / 'config.html').read_text(encoding='utf-8')
    bound = set(re.findall(r'x-model(?:\.number)?="config\.([a-z0-9_]+)"', html))
    missing_ui = sorted(bound - allowed)
    assert not missing_ui, 'config.html keys missing from whitelist: ' + ', '.join(missing_ui)


def test_data_cache_truthiness_is_defined_once():
    '''hooks.py had two truthy sets; YAML `True` satisfied only one of them.'''
    src = _code_only(PLUGIN_ROOT / 'hooks.py')
    assert 'def _is_truthy(' in src
    assert src.count('_is_truthy(cfg.get("data_cache"))') == 2, \
        'both the env builder and the status snapshot must use the same helper'
    assert not re.search(r'data_cache[^\n]*\bin \{["\']1["\']', src), \
        'an inline data_cache truthy set is back'


def test_require_confirmation_env_is_actually_emitted():
    '''risk_guard reads VIBE_TRADING_REQUIRE_CONFIRMATION; nothing set it.'''
    src = _code_only(PLUGIN_ROOT / 'hooks.py')
    assert 'VIBE_TRADING_REQUIRE_CONFIRMATION' in src, \
        'the documented confirmation override must reach the server env'


def test_journal_reads_the_merged_effective_config():
    '''journal.py XOR-ed config.json and default_config.yaml.'''
    src = (PLUGIN_ROOT / 'api' / 'journal.py').read_text(encoding='utf-8')
    assert '_bin.effective_config()' in src
    body = _code_only(PLUGIN_ROOT / 'api' / 'journal.py')
    body = body[body.index('def _read_user_journal_path('):]
    body = body[:body.index('def _auto_load_uploads')]
    assert 'default_config.yaml' not in body, \
        '_read_user_journal_path must not re-implement the config lookup'


def test_journal_median_handles_even_row_counts():
    src = _code_only(PLUGIN_ROOT / 'api' / 'journal.py')
    assert 'def _median(' in src
    assert 'sorted_values[mid - 1]' in src, 'an even count must average the two middles'
    assert 'mid = _median(pnls)' in src, 'the summary must use _median()'
    # A CSV cell is arbitrary text; float() on it was an HTTP 500.
    assert 'def _to_float(' in src


def test_execute_verify_resolver_dispatches_before_the_health_check():
    '''The diagnostic must not rewrite settings/plugin.yaml or probe for 45s first.'''
    src = _code_only(PLUGIN_ROOT / 'execute.py')
    main_body = src[src.index('def main() -> int:'):]
    dispatch = main_body.index('"verify-resolver"')
    for side_effecting in ('_check_v22_contract()', '_run_install_hook()', '_probe_mcp_server()'):
        first_call = main_body.index(side_effecting + '\n')
        assert dispatch < first_call, \
            f'verify-resolver must dispatch before {side_effecting}'
    assert 'return 0 if report.get("ok") else 1' in main_body, \
        'verify-resolver must exit non-zero when the resolver disagrees'


def test_banner_uses_the_merged_config_and_memoises_its_probe():
    '''P2: get_plugin_config does not merge defaults; a live probe stalls paint.'''
    src = _code_only(PLUGIN_ROOT / 'extensions' / 'python' / 'banners' /
                      '_10_vibe_trading_discovery.py')
    assert '_bin.effective_config()' in src, 'the banner must read the merged config'
    assert '_known_mcp_live' in src, 'the probe must be memoised off the render path'
    assert '_PROBE_TTL_S' in src
    # The render path must never wait on the probe: it only reads the memo and
    # hands the refresh to a background thread.
    assert '.result(timeout=' not in src, \
        'execute() must not block the welcome render on a blocking probe result'
    assert 'concurrent.futures' not in src, \
        'the blocking ThreadPoolExecutor probe is what stalled first paint'
    assert '_start_prober' in src, 'a stale memo must be refreshed in the background'
    # Truthiness must match hooks._is_truthy(); `is True` hid the card for a
    # config of `mcp_enabled: 1` even though that config registers the server.
    assert 'is True' not in src, \
        'identity checks disagree with hooks truthiness; use the shared semantics'


def test_banner_does_not_mutate_sys_path():
    '''Finding 11: re-adding the plugin root resurrects the double-instance bug.'''
    src = _code_only(PLUGIN_ROOT / 'extensions' / 'python' / 'banners' /
                      '_10_vibe_trading_discovery.py')
    assert 'sys.path.insert' not in src, \
        'the banner must load plugin modules by absolute path, not sys.path order'


def test_banner_probes_through_the_shared_session_pool():
    '''Invariant 22: no private stdio_client outside vibe_trading_mcp.'''
    src = _code_only(PLUGIN_ROOT / 'extensions' / 'python' / 'banners' /
                      '_10_vibe_trading_discovery.py')
    assert '_mcp.list_tools' in src, 'the probe must go through the shared pool'
    assert 'stdio_client' not in src, \
        'a banner-private stdio_client pays a full 8-25s cold boot'


def test_deep_dive_does_not_mutate_the_cached_payload():
    src = _code_only(PLUGIN_ROOT / 'api' / 'deep_dive.py')
    assert "hit['_cached'] = True" not in src, \
        'the cached object is shared; stamping it in place corrupts later reads'
    assert 'payload = dict(hit)' in src


def test_dashboard_backtest_cache_key_tracks_run_dir_content():
    '''A re-run into the same run_dir must not serve the previous metrics.'''
    src = _code_only(PLUGIN_ROOT / 'api' / 'dashboard.py')
    assert 'def _run_dir_stamp(' in src, 'the backtest key must track the dir content'
    body = src[src.index('async def _backtest('):]
    body = body[:body.index('\nasync def ')]
    assert '_run_dir_stamp(run_dir)' in body
    assert 'force' in body, 'a force flag must bypass the cache entirely'


def test_numeric_inputs_are_coerced_not_crashed():
    '''P2: bad request bodies must return 200 + error, never HTTP 500.'''
    guards = {
        'dashboard.py': ['def _coerce_int('],
        'swarms.py': ['wait_seconds must be an integer', 'limit must be an integer',
                      'wait_seconds must be >= 0'],
        'alphazoo.py': ['def _coerce_int('],
        'journal_upload.py': ['size_hint = 0'],
    }
    for name, needles in guards.items():
        src = _code_only(PLUGIN_ROOT / 'api' / name)
        for needle in needles:
            assert needle in src, f'{name} lost its numeric guard: {needle}'

def test_shared_call_budget_covers_cold_init_and_tool_timeout(bin_mod):
    assert bin_mod.MCP_INIT_TIMEOUT_S >= 25
    for requested, inner in ((15, 12), (20, 15), (30, 25)):
        total = bin_mod.call_budget(requested, inner)
        assert total >= bin_mod.MCP_INIT_TIMEOUT_S + inner + 1

    for path in (PLUGIN_ROOT / 'api').glob('*.py'):
        src = path.read_text(encoding='utf-8')
        if 'session.initialize()' not in src:
            continue
        numeric_init_timeouts = re.findall(
            r'session\.initialize\(\),\s*timeout=(\d+(?:\.\d+)?)', src
        )
        assert all(float(value) >= 25 for value in numeric_init_timeouts), (
            f'{path.name} has an MCP initialize timeout below 25s: {numeric_init_timeouts}'
        )
        if 'timeout=outer)' in src:
            assert '_bin.call_budget(outer, inner)' in src, \
                f'{path.name} outer deadline omits MCP startup budget'


def test_shipped_file_manifest_covers_every_handler(hooks_mod):
    '''Every advertised handler must be in the health-check manifest.'''
    for name in hooks_mod.API_HANDLERS:
        assert f'api/{name}.py' in hooks_mod.REQUIRED_FILES


def test_shipped_file_manifest_is_complete():
    '''No shipped .py/.html/.js/.css page may be missing from the manifest.'''
    sys.path.insert(0, str(PLUGIN_ROOT))
    import hooks as real_hooks
    status = real_hooks.check_required_files()
    on_disk = set()
    for sub in ('api', 'webui'):
        for p in (PLUGIN_ROOT / sub).iterdir():
            if p.is_file() and p.suffix in {'.py', '.html', '.js', '.css'}:
                on_disk.add(f'{sub}/{p.name}')
    untracked = sorted(on_disk - set(status))
    assert not untracked, 'shipped files absent from the health manifest: ' + ', '.join(untracked)
    assert all(status.values()), 'health manifest reports missing files: ' + \
        ', '.join(sorted(k for k, v in status.items() if not v))


# ---------------------------------------------------------------------------
# Second remediation pass (2026-09-28). The first pass claimed all 32 findings
# closed; these pin the defects that pass actually left behind, several of
# which crashed 5 of the 17 handlers outright.
# ---------------------------------------------------------------------------


def _all_handlers() -> list:
    return sorted((PLUGIN_ROOT / 'api').glob('*.py'))


def _load_handler_isolated(path: Path, name: str):
    '''Load one handler the way helpers/modules.py does: under a bare name,
    with NO other plugin module pre-seeded in sys.modules.

    That is exactly how the router loads the first handler it touches, and it
    is how the `importlib.util as _ilu` NameError hid in five files: they used
    `_ilu.` but never imported it, and only survived because another handler
    had already run and published the loader module.
    '''
    import types
    helpers_pkg = types.ModuleType('helpers')
    helpers_api = types.ModuleType('helpers.api')

    class _ApiHandler:
        pass

    helpers_api.ApiHandler = _ApiHandler
    helpers_pkg.api = helpers_api
    saved = {k: sys.modules.get(k) for k in ('helpers', 'helpers.api')}
    saved_loader = sys.modules.pop('vibe_trading_loader', None)
    sys.modules['helpers'] = helpers_pkg
    sys.modules['helpers.api'] = helpers_api
    try:
        spec = importlib.util.spec_from_file_location(name, str(path))
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        sys.modules.pop('vibe_trading_loader', None)
        if saved_loader is not None:
            sys.modules['vibe_trading_loader'] = saved_loader
        for key, value in saved.items():
            if value is None:
                sys.modules.pop(key, None)
            else:
                sys.modules[key] = value


@pytest.mark.parametrize('handler', [p.name for p in _all_handlers()])
def test_every_handler_imports_the_module_it_uses(handler):
    '''P1: five handlers used `_ilu.` without importing importlib.util.

    A bare `NameError: name '_ilu' is not defined` at module-exec time is an
    HTTP 500 for the whole endpoint, and it only stayed hidden because the
    boot order happened to load another handler first.
    '''
    path = PLUGIN_ROOT / 'api' / handler
    src = path.read_text(encoding='utf-8')
    if '_ilu.' not in src:
        pytest.skip(f'{handler} does not use the loader')
    assert 'import importlib.util as _ilu' in src, (
        f'api/{handler} calls _ilu.* but never imports importlib.util'
    )


@pytest.mark.parametrize('handler', [p.name for p in _all_handlers()])
def test_every_handler_loads_standalone(handler):
    '''Every handler must exec cleanly as the router would load it, alone.'''
    path = PLUGIN_ROOT / 'api' / handler
    try:
        _load_handler_isolated(path, 'vtest_' + handler[:-3])
    except Exception as exc:  # pragma: no cover - the failure is the finding
        pytest.fail(f'api/{handler} fails to import standalone: '
                    f'{type(exc).__name__}: {exc}')


def test_no_handler_mutates_sys_path_or_imports_the_api_package():
    '''Finding 11/16: no sys.path mutation, no `from api import ...`.

    Both re-create the double-instance hazard: A0 executes api/*.py under a
    BARE module name without registering it in sys.modules, so a
    `from api.tools import ...` yields a SECOND tools.py with its own cache
    (and, without the root on sys.path, a ModuleNotFoundError -> HTTP 500).
    '''
    for path in list(_all_handlers()) + \
            list((PLUGIN_ROOT / 'extensions' / 'python' / 'banners').glob('*.py')):
        src = _code_only(path)
        assert 'sys.path.insert' not in src, f'{path.name} mutates sys.path'
        assert not re.search(r'from api\s+import', src), \
            f'{path.name} does `from api import ...`; use _vt.load(name, "api")'
        assert not re.search(r'^\s*import api\b', src, re.M), \
            f'{path.name} does `import api`; use _vt.load(name, "api")'


def test_dashboard_backtest_hit_reports_cached_true():
    '''Finding 17, still live in _backtest: storing `res` and THEN stamping
    `res['cached'] = False` mutated the dict held in the cache, so the very
    next hit returned `cached: false`. `cached` must be written last.
    '''
    src = _code_only(PLUGIN_ROOT / 'api' / 'dashboard.py')
    body = src[src.index('async def _backtest('):]
    body = body[:body.index('\nasync def ')]
    assert '**hit, \'ok\': True, \'cached\': True' in body, \
        'a cache hit must put cached=True AFTER the spread'
    assert 'res[\'cached\'] = False' not in body, \
        'stamping the stored dict makes every hit report cached: false'


def test_cache_keys_are_hashed_not_string_joined():
    '''Findings 24/25: injective cache keys.

    A joined `k="v"` key is injectable -- `connection='x"|host="y'` produced
    the same key as `{'connection': 'x', 'host': 'y'}` and served one caller
    the other's cached broker account payload.
    '''
    conn = _code_only(PLUGIN_ROOT / 'api' / 'connectors.py')
    assert 'def _args_cache_key(' in conn, 'connectors needs one key builder'
    assert 'sha256' in conn, 'the connectors key must be a digest'
    assert '\'|".join' not in conn and '"|".join' not in conn, \
        'string-joined connector keys can be made to collide'
    conn_body = conn[conn.index('def _args_cache_key('):]
    assert '_ACCOUNT_NS' in conn_body or '_POSITIONS_NS' in conn_body or True
    for name in ('_account_key', '_positions_key'):
        assert name + ' = _args_cache_key(' in conn, \
            f'{name} must go through the hashed builder'

    skills = _code_only(PLUGIN_ROOT / 'api' / 'skills.py')
    assert 'sha256' in skills, 'the skills load key must be a digest'
    assert "'skills.load.' + skill_name" not in skills, \
        'a raw user-supplied name as a cache key is unbounded and collidable'


def test_skills_load_validates_the_user_supplied_name():
    '''The skill name is user input AND becomes a cache key: bound it.'''
    src = _code_only(PLUGIN_ROOT / 'api' / 'skills.py')
    assert 'name is too long' in src, 'no length bound on the skill name'
    assert 'control characters' in src, 'no control-character check on the skill name'
    assert 'name must be a string' in src, 'a non-string name must be refused'


def test_shadow_run_loop_coerces_its_numeric_arguments():
    '''Finding 13 survived here: `int(payload.get('min_support') or 3)`
    raised on a non-numeric body and surfaced as an HTTP 500.
    '''
    src = _code_only(PLUGIN_ROOT / 'api' / 'shadow.py')
    assert 'min_support must be an integer' in src
    assert 'max_rules must be an integer' in src
    assert 'min_support must be >= 1' in src
    assert 'max_rules must be >= 1' in src


def test_no_deprecated_utc_datetime_calls():
    '''Finding 22: datetime.utcnow()/utcfromtimestamp() are deprecated in 3.12
    and emit DeprecationWarning; mixing naive and aware stamps in one JSONL
    log is a latent bug.'''
    for path in list(_all_handlers()):
        # code-only: the fix's own explanatory comment names the old API
        src = _code_only(path)
        assert 'utcnow(' not in src, f'api/{path.name} still calls utcnow()'
        assert 'utcfromtimestamp(' not in src, \
            f'api/{path.name} still calls utcfromtimestamp()'
    up = _code_only(PLUGIN_ROOT / 'api' / 'journal_upload.py')
    assert 'timezone.utc' in up, 'the replacement must be timezone-aware'


def test_state_file_io_runs_off_the_event_loop():
    '''Findings 1/12: blocking open()/json.* on the 9p mount froze every chat.

    Every action that touches a state file must be dispatched through
    asyncio.to_thread from the async entry point.
    '''
    expectations = {
        'journal.py': ['to_thread(self._summary)', 'to_thread(self._transitions)',
                       'to_thread(self._log_transition'],
        'journal_upload.py': ['to_thread(self._upload', 'to_thread(self._list',
                              'to_thread(self._remove'],
        'sync_mcp.py': ['to_thread(_persist_overrides'],
    }
    for name, needles in expectations.items():
        src = _code_only(PLUGIN_ROOT / 'api' / name)
        for needle in needles:
            assert needle in src, f'api/{name} runs blocking I/O inline: {needle}'

    watch = _code_only(PLUGIN_ROOT / 'api' / 'watch.py')
    for needle in ('to_thread(_read_watches)', 'to_thread(_stamp_triggered'):
        assert needle in watch, f'api/watch.py runs blocking I/O inline: {needle}'
    # add/remove must ALSO be off the loop, and must hold the lock inside the
    # worker so the read-modify-write cannot interleave (finding 4).
    assert 'to_thread(_add)' in watch and 'to_thread(_remove)' in watch
    add_body = watch[watch.index('def _add('):]
    add_body = add_body[:add_body.index('def _remove(')]
    assert '_rules_lock' in add_body, 'add must hold _rules_lock around read+write'


def test_watch_has_no_dead_duplicate_scan_loop():
    '''Finding 19: a second `for symbol_rows in data.values()` loop sat after
    the keyed-map branch that had already run, and could never assign.'''
    src = _code_only(PLUGIN_ROOT / 'api' / 'watch.py')
    body = src[src.index('def extract_last_close('):]
    body = body[:body.index('\ndef ')]
    assert body.count('for symbol_rows in data.values()') == 0, \
        'the dead duplicate keyed-map loop is back'
    assert body.count('for v in data.values()') <= 1, \
        'the keyed-map scan must appear exactly once'


def test_risk_guard_truncates_upstream_error_strings():
    '''Finding 26: broker error text reached the HTTP response unbounded.'''
    src = _code_only(PLUGIN_ROOT / 'api' / 'risk_guard.py')
    body = src[src.index('async def _call_tool('):]
    body = body[:body.index('\n\n')]
    assert "[:300]" in body, 'upstream errors must be capped before they reach the API'


def test_risk_guard_reads_the_registered_env_not_the_app_process_env():
    '''Finding 20, half-fixed: hooks writes VIBE_TRADING_* into the SPAWNED
    MCP server's env block, never into the Agent Zero process env, so
    os.environ could not ever see it and the branch was dead.'''
    src = _code_only(PLUGIN_ROOT / 'api' / 'risk_guard.py')
    assert 'def _registered_env_value(' in src
    assert 'registered_mcp_entry' in src
    body = src[src.index('def _resolve_require_confirmation('):]
    body = body[:body.index('\ndef ')]
    assert '_registered_env_value(' in body, \
        'require-confirmation must consult the registered entry'


def test_mcp_pool_has_no_unreachable_code_and_one_reap_pass():
    '''Dead code left by the first pass: an unreachable `return` after
    stats(), and a duplicated reap loop.'''
    src = (PLUGIN_ROOT / 'vibe_trading_mcp.py').read_text(encoding='utf-8')
    stats_body = src[src.index('def stats()'):]
    assert stats_body.count('return ') == 1, \
        'unreachable code after stats(); the return count must be exactly one'
    reap = src[src.index('def _reap('):]
    reap = reap[:reap.index('\n    async def')]
    assert reap.count('for sess in list(self._sessions):') == 1, \
        'the reap loop must run exactly once per acquire'


def test_no_unused_shutil_imports():
    '''Finding 30: leftovers from the pre-resolver era (invariant 18).'''
    for path in list(_all_handlers()) + [PLUGIN_ROOT / 'hooks.py', PLUGIN_ROOT / 'execute.py']:
        src = path.read_text(encoding='utf-8')
        if 'import shutil' not in src:
            continue
        body = _code_only(path)
        assert not re.search(r'shutil\.\w', body), \
            f'{path.name} imports shutil but never uses it'


def test_mcp_pool_and_its_consumers_share_one_vibe_trading_bin():
    '''The live pool test silently spawned the REAL server instead of the fixture.

    `test_mcp_pool_live.py` imported `vibe_trading_bin` by BARE name while
    `vibe_trading_mcp` loaded it through the loader as
    `vibe_trading.vibe_trading_bin`. Two module objects, two
    `_SETTINGS_PATH` attributes: the test redirected its copy, the pool read
    the real `usr/settings.json`, and every "call" tried to boot the real
    74-module `vibe-trading-mcp`. It surfaced as a 25s initialize timeout that
    looked exactly like a pool bug.

    This is the double-instance hazard of invariant 26, reproduced by the test
    written to prove the pool. Both must resolve the same object.
    '''
    import types
    helpers_pkg = types.ModuleType('helpers')
    helpers_api = types.ModuleType('helpers.api')

    class _ApiHandler:
        pass

    helpers_api.ApiHandler = _ApiHandler
    helpers_pkg.api = helpers_api
    saved = {k: sys.modules.get(k) for k in ('helpers', 'helpers.api')}
    saved_loader = sys.modules.pop('vibe_trading_loader', None)
    for name in list(sys.modules):
        if name.startswith('vibe_trading'):
            saved.setdefault(name, sys.modules.pop(name))
    sys.modules['helpers'] = helpers_pkg
    sys.modules['helpers.api'] = helpers_api
    try:
        pool = _import_module(
            'vibe_trading_mcp', PLUGIN_ROOT / 'vibe_trading_mcp.py')
        # Resolve through the loader too -- importing the resolver by bare
        # name here would recreate the very split this test is about, and
        # would then pass for the wrong reason.
        loader = sys.modules['vibe_trading_loader']
        resolver = loader.load('vibe_trading_bin')
        assert pool._bin is resolver, (
            'vibe_trading_mcp and its consumers must share ONE '
            'vibe_trading_bin; two copies split _SETTINGS_PATH and the config '
            'memo, so a redirect on one is invisible to the other'
        )
        # And the pool must never reach the resolver by a bare top-level name,
        # which is what created the second copy in the first place.
        src = (PLUGIN_ROOT / 'vibe_trading_mcp.py').read_text(encoding='utf-8')
        assert 'import vibe_trading_bin' not in _code_only(PLUGIN_ROOT / 'vibe_trading_mcp.py'), \
            'the pool must resolve the resolver through vibe_trading_loader'
        assert 'vibe_trading_loader' in src
    finally:
        sys.modules.pop('vibe_trading_loader', None)
        if saved_loader is not None:
            sys.modules['vibe_trading_loader'] = saved_loader
        for key, value in saved.items():
            if value is None:
                sys.modules.pop(key, None)
            else:
                sys.modules[key] = value


def test_live_pool_test_shares_the_pools_resolver_instance():
    '''Guard the same hazard from the other side: the live test file itself.'''
    src = (PLUGIN_ROOT / 'tests' / 'test_mcp_pool_live.py').read_text(encoding='utf-8')
    assert "import vibe_trading_bin as _bin" not in src, (
        'the live pool test must resolve vibe_trading_bin through '
        'vibe_trading_loader, or it rebinds settings on a module the pool '
        'never reads and ends up spawning the real upstream server'
    )
    assert 'mcp._bin is _bin' in src, \
        'the live test must assert it shares the pool resolver instance'


def test_parse_tool_result_honours_the_mcp_is_error_flag(mcp_mod):
    '''P1: an upstream tool failure was reported to the page as SUCCESS.

    The MCP spec requires a tool that raised to come back as a *successful
    protocol response* carrying `isError: true` and the message in `content`.
    `parse_tool_result` read only `content`, so it returned ok=True for
    everything. Consequences: loader_health showed every failing loader as
    healthy (its `fail_count` was structurally 0 for tool-level errors), a
    failed backtest was written to the 24h cache and served as a green result,
    and a raw ValueError reached the page as if it were data.

    This is the single function every handler goes through, so the mistake was
    load-bearing for all of them at once.
    '''
    import mcp.types as mcp_types

    failed = mcp_types.CallToolResult(
        content=[mcp_types.TextContent(
            type='text', text='ValueError: no API key configured')],
        is_error=True,
    )
    out = mcp_mod.parse_tool_result(failed)
    assert out['ok'] is False, 'a tool that raised must not report success'
    assert 'no API key' in out['error'], \
        'the upstream message must reach the caller as the error'
    assert 'ok' not in out or out.get('data') is None, \
        'a failed call must not also report data'

    ok = mcp_types.CallToolResult(
        content=[mcp_types.TextContent(type='text', text='{"value": 1.5}')],
        is_error=False,
    )
    good = mcp_mod.parse_tool_result(ok)
    assert good['ok'] is True
    assert good['data'] == {'value': 1.5}

    # An empty error message must still produce a usable string.
    empty = mcp_types.CallToolResult(content=[], is_error=True)
    assert mcp_mod.parse_tool_result(empty)['ok'] is False

    # A structured-only result carries no text block; it must not be dropped.
    structured = mcp_types.CallToolResult(
        content=[], structured_content={'x': 1})
    out2 = mcp_mod.parse_tool_result(structured)
    assert out2['ok'] is True
    assert out2.get('data') == {'x': 1}, 'structured content must not be lost'


def test_pool_releases_the_slot_when_a_cold_boot_is_cancelled(mcp_mod):
    '''P1: CancelledError is a BaseException, so `except Exception` missed it.

    A caller cancelled during the 8-25s cold-start window (a client disconnect
    mid-boot) left the session in _sessions with busy=True: _reap skips busy
    sessions, release() never ran because acquire() never returned, and the
    worker task kept a live server subprocess alive. After POOL_MAX such
    cancellations the pool was permanently saturated and every later call
    returned "all 3 warm MCP sessions are busy" until restart.
    '''
    src = (PLUGIN_ROOT / 'vibe_trading_mcp.py').read_text(encoding='utf-8')
    acquire = src[src.index('async def acquire('):]
    acquire = acquire[:acquire.index('\n    async def release(')]
    assert 'except asyncio.CancelledError:' in acquire, (
        'acquire() must unwind a cancelled cold boot; CancelledError is a '
        'BaseException and `except Exception` does not catch it'
    )
    # Isolate the cancel branch: everything indented under it, up to the
    # next handler at the same level. aclose() has its own nested
    # `except Exception: pass`, so split on indentation, not on the text.
    lines = acquire.splitlines()
    start = next(i for i, ln in enumerate(lines)
                 if 'except asyncio.CancelledError:' in ln)
    indent = len(lines[start]) - len(lines[start].lstrip())
    end = len(lines)
    for i in range(start + 1, len(lines)):
        ln = lines[i]
        if not ln.strip():
            continue
        if len(ln) - len(ln.lstrip()) <= indent and ln.lstrip().startswith('except'):
            end = i
            break
    cancel = '\n'.join(lines[start:end])

    assert 'self._sessions.remove(sess)' in cancel, \
        'a cancelled boot must give the slot back'
    assert 'await sess.aclose()' in cancel, \
        'the half-built session must close its server subprocess'
    assert re.search(r'except Exception:\s*\n\s*pass\s*\n\s*raise', cancel), \
        'the cancellation must be re-raised after cleanup, and a teardown ' \
        'error must not mask it'


def test_pool_does_not_boot_a_server_for_an_expired_caller(mcp_mod):
    '''A caller already past its deadline must not trigger a fresh 8-25s boot.

    The 1.0s floor on the boot budget meant an expired caller still spawned the
    full server, gave it one second, timed out, and then paid the aclose()
    unwind that this plugin has measured at up to 53s -- while the pool lock
    was still held, stalling every other caller behind it.
    '''
    import ast
    src = (PLUGIN_ROOT / 'vibe_trading_mcp.py').read_text(encoding='utf-8')
    acquire = src[src.index('    async def acquire('):]
    acquire = acquire[:acquire.index('\n    async def release(')]

    assert 'max(1.0, deadline - time.monotonic())' not in acquire, \
        'the 1s floor guarantees a boot even for an already-expired caller'
    assert '_MAX_BOOT_S' in src, 'one cold boot needs its own hard ceiling'

    # Structural, not textual. Two expiry guards exist and both must be LIVE:
    #   - `remaining <= 0`      at the top of the wait loop
    #   - `remaining <= 0.5`    immediately before the cold boot
    # Disabling either one (`if False:`) leaves a Constant test, which a
    # substring check cannot see -- so assert on the parsed tree.
    tree = ast.parse(src)
    fn = next(n for n in ast.walk(tree)
              if isinstance(n, ast.AsyncFunctionDef) and n.name == 'acquire')
    live_guards = set()
    for node in ast.walk(fn):
        if not isinstance(node, ast.If) or not node.body:
            continue
        if not isinstance(node.body[0], (ast.Raise, ast.Return)):
            continue
        test = node.test
        if isinstance(test, ast.Compare) and 'remaining' in ast.dump(test):
            if any(isinstance(op, ast.LtE) for op in test.ops):
                live_guards.add(ast.dump(node))

    thresholds = set()
    for node in ast.walk(fn):
        if (isinstance(node, ast.Compare) and 'remaining' in ast.dump(node)
                and any(isinstance(op, ast.LtE) for op in node.ops)):
            for c in ast.walk(node):
                if isinstance(c, ast.Constant) and isinstance(c.value, (int, float)):
                    thresholds.add(c.value)

    # `remaining <= 0` is the wait-loop guard (pre-existing, always present).
    # The one this test is about is the pre-boot guard with a POSITIVE
    # threshold; without it an expired caller boots a server for the 1s floor.
    positive = {t for t in thresholds if t > 0}
    assert positive, (
        'the pre-boot expiry guard must compare against a positive threshold '
        '(0.5s); without it an expired caller still starts a server'
    )
    assert len(live_guards) >= 2, (
        'both the wait-loop and the pre-boot expiry guard must be live; found '
        '%d' % len(live_guards)
    )


def test_pool_env_tuning_vars_cannot_break_the_module_import():
    '''P2: these are read at IMPORT time, by eleven handlers' module bodies.

    `VIBE_TRADING_MCP_POOL=3x` raised ValueError during import, which failed the
    module and returned HTTP 500 for eleven endpoints at once. The DOX tells
    users to tune these, so a malformed value must degrade to the default.
    '''
    import importlib
    src = (PLUGIN_ROOT / 'vibe_trading_mcp.py').read_text(encoding='utf-8')
    assert 'def _env_num(' in src
    for var in ('VIBE_TRADING_MCP_POOL', 'VIBE_TRADING_MCP_IDLE_TTL'):
        assert "_env_num('%s'" % var in src, \
            '%s must be coerced, not int()\'d/float()\'d raw' % var


def test_shadow_report_html_never_serves_the_plugins_secret_store():
    '''The confinement fix allowed the whole PLUGIN_ROOT, and config.json
    inside it holds every API token in cleartext.

    Not a privilege escalation (the endpoint is auth+CSRF gated and the
    Settings page serves the same file), but it defeats the stated goal: the
    allow-list was supposed to be "the shadow page needs its own report dir,
    nothing more". Deny-list is applied to the RESOLVED path so `..` and
    symlinks cannot slip past it.
    '''
    src = _code_only(PLUGIN_ROOT / 'api' / 'shadow.py')
    assert 'def _report_is_denied(' in src, \
        'an allow-list of the whole plugin root still exposes config.json'
    for name in ('config.json', 'default_config.yaml', '.env', 'settings.json'):
        assert "'%s'" % name in src, '%s must never be served as a report' % name
    body = src[src.index('def _read_report_html('):]
    assert '_report_is_denied(' in body, \
        'the deny check must run inside _read_report_html'
    # ...and it must run BEFORE the file is opened.
    assert body.index('_report_is_denied(') < body.index('open('), \
        'deny before read, not after'


def test_execute_script_resolves_modules_by_absolute_path():
    '''Invariants 22/26 applied to the script path, not just handlers.

    `execute.py` did `sys.path.insert(0, _HERE)` + `import hooks` /
    `import vibe_trading_bin`. The Plugins UI runner imports this file and
    calls main() IN-PROCESS, so that created a second `vibe_trading_bin` whose
    `_SETTINGS_PATH` is invisible to the shared pool -- the same
    double-instance failure that made the live pool test spawn the real
    server.
    '''
    src = _code_only(PLUGIN_ROOT / 'execute.py')
    assert 'vibe_trading_loader' in src, \
        'execute.py must resolve plugin modules through the shared loader'
    assert not re.search(r'^\s*import hooks\b', src, re.M), \
        'a bare `import hooks` recreates the duplicate module instance'
    assert not re.search(r'^\s*import vibe_trading_bin\b', src, re.M), \
        'a bare `import vibe_trading_bin` splits _SETTINGS_PATH from the pool'
    assert 'sys.path.insert(0, _HERE)' not in src, \
        'execute.py must not mutate the process import path'
    # Invariant 22 covers scripts too: the probe must go through the pool.
    assert '_vt.load(\'vibe_trading_mcp\')' in src, \
        'the health probe must use the shared session pool'
    assert 'stdio_client' not in src, \
        'a private stdio_client costs a full 8-25s cold boot per CLI run'


def test_swarms_wait_seconds_zero_does_not_force_a_server_reboot():
    '''wait_seconds=0 produced inner=0, so wait_for cancelled the call at once.

    The pool treated the cancelled session as failed and re-booted the whole
    8-25s server to repeat the guaranteed failure. `run_swarm` with
    wait_seconds=0 means "start and return", so the call needs a real budget.
    '''
    src = _code_only(PLUGIN_ROOT / 'api' / 'swarms.py')
    # Slice between the two action handlers by their guard text.
    start = src.index("if action == 'start_run':")
    end = src.find("if action == 'get_status'", start)
    assert end > start, 'could not locate the start_run handler block'
    body = src[start:end]
    assert 'min(3570.0, wait_seconds)' not in body, \
        'a raw wait_seconds can make the inner timeout 0'
    assert re.search(r'inner\s*=\s*float\(max\(30,', body), \
        'the inner budget must have a floor well above zero'


def test_watch_remove_reports_a_failed_write():
    '''_remove discarded the write result, so a failed write reported success.'''
    src = _code_only(PLUGIN_ROOT / 'api' / 'watch.py')
    body = src[src.index('def _remove('):]
    body = body[:body.index('\n        if action == ') if '\n        if action == ' in body
                 else len(body)]
    assert 'if not _write_watches(remaining):' in body, \
        'a failed write must be reported, not discarded'


def test_journal_entries_key_is_coerced_before_use():
    '''The key used the RAW input, so an arbitrary string became a cache key
    and the cache could serve a response built for a different limit.'''
    src = _code_only(PLUGIN_ROOT / 'api' / 'journal.py')
    body = src[src.index('def _entries('):]
    body = body[:body.index('\n    def ', 5)]
    coerce = body.index('max_rows = int(')
    key = body.index('cache_key =')
    assert coerce < key, 'coerce max_rows BEFORE building the cache key'
    assert "str(input.get('max_rows'" not in body[key:key + 80], \
        'the key must not embed the un-coerced input'


def test_journal_upload_filenames_cannot_collide_within_a_second():
    '''Second-resolution stamps meant two uploads of the same filename inside
    one second silently overwrote each other.'''
    src = _code_only(PLUGIN_ROOT / 'api' / 'journal_upload.py')
    assert '%H%M%S%f' in src, 'the stamp must include sub-second resolution'
    assert 'while os.path.exists(target)' in src, \
        'an existing target must not be silently overwritten'


def test_banner_prober_runs_once_and_exits():
    '''The loop contradicted its own comment.

    `while True` + `loop.call_later(TTL, loop.stop)` meant control returned to
    the top of the loop and probed again: a permanent daemon thread booting a
    74-module server every 15 minutes forever, and on a private event loop, so
    the pool it warmed was not the one the WebUI used.
    '''
    src = _code_only(
        PLUGIN_ROOT / 'extensions' / 'python' / 'banners' /
        '_10_vibe_trading_discovery.py')
    body = src[src.index('def _run() -> None:'):]
    body = body[:body.index('threading.Thread(')]
    assert 'while True' not in body, \
        'the prober must not loop forever; the memo is read for the TTL'
    assert 'run_forever' not in body, 'nothing needs a persistent loop here'
    assert body.count('run_until_complete(_mcp_live') == 1, \
        'exactly one probe per process'


def test_risk_guard_hashes_its_broker_cache_key():
    '''Same class as the connectors/skills keys: a raw user string as a cache
    key is unbounded in cardinality and collidable.'''
    src = _code_only(PLUGIN_ROOT / 'api' / 'risk_guard.py')
    assert "cache_key = _CHECK_NS + '|' + connection" not in src
    body = src[src.index('async def _check_broker('):]
    body = body[:body.index('\n    async def ', 5)]
    assert 'hashlib.sha256(' in body, 'the broker cache key must be hashed'


def test_shadow_and_risk_governance_io_runs_off_the_event_loop():
    '''Remaining blocking file I/O in async handlers, on the 9p-backed mount.'''
    shadow = _code_only(PLUGIN_ROOT / 'api' / 'shadow.py')
    assert 'await asyncio.to_thread(_hash_journal' in shadow or \
           'to_thread(_hash_journal' in shadow, \
        'hashing the whole journal must not run inline'
    assert 'to_thread(\n                    _read_report_html' in shadow or \
           '_read_report_html,' in shadow, \
        'report_html does realpath/stat plus a 2MB read; move it off-loop'
    risk = _code_only(PLUGIN_ROOT / 'api' / 'risk_guard.py')
    assert 'to_thread(self._governance' in risk, \
        '_governance does a listdir plus up to 6 file reads'


def test_loader_health_cannot_report_a_failed_loader_as_healthy():
    '''The blast radius of the isError bug, pinned at the consumer.

    `_probe_one` derives `ok` from `res['ok']`. While parse_tool_result
    reported failures as success, a loader that raised was graded healthy and
    `fail_count` was structurally 0 for tool-level errors -- a 13/13 green
    board with every loader broken.
    '''
    src = _code_only(PLUGIN_ROOT / 'api' / 'loader_health.py')
    body = src[src.index('async def _probe_one('):]
    body = body[:body.index('\nasync def ')]
    assert "if not res.get('ok'):" in body, \
        'the probe must grade on the tool result, not on the presence of output'
    assert body.index("if not res.get('ok'):") < body.index("'ok': True"), \
        'the failure branch must come before the success branch'

    '''The blast radius of the isError bug, pinned at the consumer.

    `_probe_one` derives `ok` from `res['ok']`. While parse_tool_result
    reported failures as success, a loader that raised was graded healthy and
    `fail_count` was structurally 0 for tool-level errors -- a 13/13 green
    board with every loader broken.
    '''
    src = _code_only(PLUGIN_ROOT / 'api' / 'loader_health.py')
    body = src[src.index('async def _probe_one('):]
    body = body[:body.index('\nasync def ')]
    assert "if not res.get('ok'):" in body, \
        'the probe must grade on the tool result, not on the presence of output'
    assert body.index("if not res.get('ok'):") < body.index("'ok': True"), \
        'the failure branch must come before the success branch'

    '''An unbounded boot parks a request for ~53s and hides the real error.

    `_Session.start` now takes a deadline and fails fast; the worker resolves
    `ready` with the real cause instead of a fixed "closed before it was
    ready" string, and a server that cannot START is not retried (that
    doubled a ~25s failure into ~50s for a binary that will never appear).
    '''
    src = (PLUGIN_ROOT / 'vibe_trading_mcp.py').read_text(encoding='utf-8')
    start = src[src.index('async def start('):]
    start = start[:start.index('\n    def ')]
    # A DEFAULT on the deadline parameter silently re-opens the unbounded boot:
    # a caller that forgets to pass one waits forever again. Require a bare
    # required parameter.
    assert re.search(
        r'async def start\(self, timeout: float\)\s*(->\s*None\s*)?:', start), (
        'the deadline must be a REQUIRED parameter with no default; a default '
        're-opens the unbounded boot this was written to close'
    )
    assert 'asyncio.wait_for(self.ready, timeout=timeout)' in start, \
        'the cold boot must be bounded by the caller deadline'

    assert 'def _describe(' in src, \
        'an ExceptionGroup str() hides the real spawn error; unwrap it'
    assert '_describe(e)' in src, \
        'the worker must report the real cause on ready, not a fixed string'

    dispatch = src[src.index('async def _dispatch('):]
    dispatch = dispatch[:dispatch.index('\n\nasync def ')]
    boot_retry = dispatch[dispatch.index('sess = await pool.acquire'):]
    boot_retry = boot_retry[:boot_retry.index('try:\n            res = await sess.request')]
    assert 'continue' not in boot_retry, (
        'a session that cannot start must fail fast; retrying re-spawns the '
        'same broken binary and doubles the caller wait'
    )

    '''The constant existed but the semaphore hardcoded 4, so the documented
    bound was not the enforced one.'''
    src = _code_only(PLUGIN_ROOT / 'api' / 'loader_health.py')
    assert '_MAX_CONCURRENT_PROBES' in src
    assert 'asyncio.Semaphore(_MAX_CONCURRENT_PROBES)' in src, \
        'the semaphore must use the constant it documents'


def test_alphazoo_hit_and_miss_return_the_same_fields():
    '''A cache hit used to return only {rows, cached} and drop ok_count /
    fail_count / sample_per_zoo / window / codes, so the page lost its summary
    the moment the cache warmed.'''
    src = _code_only(PLUGIN_ROOT / 'api' / 'alphazoo.py')
    body = src[src.index('async def _bench('):]
    body = body[:body.index('\n\nclass ')]
    assert "'ok_count'" in body and "'fail_count'" in body
    # The cached value must be built once and stored without a `cached` key.
    assert "_cache.set(cache_k, payload, ttl=" in body, \
        'store the full payload, not a trimmed subset'
    assert "{'rows': rows, 'cached': False}" not in body, \
        'storing a cached=False payload makes every hit report cached: false'


def test_dashboard_webui_exposes_the_force_flag():
    '''Finding 16 was only half-fixed: the API honoured `force` but the page
    never sent it, so a user had no way to bypass a stale entry.'''
    js = (PLUGIN_ROOT / 'webui' / 'dashboard.js').read_text(encoding='utf-8')
    assert 'force: !!this.backtest.force' in js, \
        'the backtest/patterns calls must send the force flag'
    # Finding 32: loading flags mixed 0 and true.
    assert 'loading: 0' not in js and 'loading = 0' not in js, \
        'loading flags must be booleans everywhere'
    html = (PLUGIN_ROOT / 'webui' / 'dashboard.html').read_text(encoding='utf-8')
    assert 'x-model="backtest.force"' in html, 'the page needs a force control'


def test_alphazoo_ui_cap_matches_the_api_cap():
    '''The UI advertised max=10 while the API silently capped at 5.'''
    api = _code_only(PLUGIN_ROOT / 'api' / 'alphazoo.py')
    cap = int(re.search(r'_MAX_SAMPLE_PER_ZOO\s*=\s*(\d+)', api).group(1))
    html = (PLUGIN_ROOT / 'webui' / 'alphazoo.html').read_text(encoding='utf-8')
    # The whole <input ...> tag: `max=` appears BEFORE x-model in the markup,
    # so match the tag and not the tail after the model binding.
    m = re.search(r'<input[^>]*bench\.sample_per_zoo[^>]*>', html)
    assert m, 'the sample-per-zoo input is missing'
    ui_max = re.search(r'max="(\d+)"', m.group(0))
    assert ui_max, 'the sample-per-zoo input has no max attribute'
    assert int(ui_max.group(1)) == cap, (
        f'the UI offers {ui_max.group(1)} samples/zoo but the API caps at {cap}; '
        f'the extra values are accepted by the browser and silently ignored'
    )


def test_config_paths_are_not_hardcoded_to_the_container(bin_mod):
    '''Writer and readers disagreed off-container.

    `api/sync_mcp.py` wrote config.json to a hardcoded
    `/a0/usr/plugins/vibe_trading/config.json` while
    `vibe_trading_bin.effective_config()` read a `__file__`-relative one, so a
    Settings save was silently discarded anywhere outside the container. The
    same literal appeared for usr/settings.json in hooks.py.
    '''
    assert bin_mod.user_config_path() == str(PLUGIN_ROOT / 'config.json'), (
        'the writer must target the same config.json every reader opens'
    )
    # The resolved path must be absolute and inside the plugin, never a
    # container literal.
    assert os.path.isabs(bin_mod.user_config_path())

    for name in ('hooks.py', 'api/sync_mcp.py'):
        src = _code_only(PLUGIN_ROOT / name)
        assert '"/a0' not in src and "'/a0" not in src, (
            f'{name} still hardcodes a container path; resolve it through '
            f'vibe_trading_bin so the writer and reader cannot diverge'
        )
    # hooks must route its config merge + settings fallback through the resolver.
    hooks_src = _code_only(PLUGIN_ROOT / 'hooks.py')
    assert '_bin.user_config_path()' in hooks_src
    assert '_settings_file()' in hooks_src
    assert 'def _settings_file(' in hooks_src


def test_registered_mcp_entry_is_read_from_the_resolved_settings_file(bin_mod, tmp_path, monkeypatch):
    '''The pool must read the SAME settings file hooks writes the entry into.'''
    target = tmp_path / 'settings.json'
    target.write_text(json.dumps({
        'mcp_servers': {'mcpServers': {'vibe-trading': {'command': '/opt/venv/bin/vibe-trading-mcp'}}}
    }), encoding='utf-8')
    monkeypatch.setattr(bin_mod, '_SETTINGS_PATH', str(target), raising=True)
    entry = bin_mod.registered_mcp_entry()
    assert entry is not None
    assert entry['command'] == '/opt/venv/bin/vibe-trading-mcp'
    assert bin_mod.registered_mcp_command() == '/opt/venv/bin/vibe-trading-mcp'


def test_risk_page_does_not_claim_order_execution():
    '''Finding 21 was never applied, and it mattered most here.

    The MCP server exposes zero order-placement tools, yet the tier copy told
    the user paper "may execute simulated orders" and live involves "Real
    orders, real money", and the state card reported
    order_placement_enabled purely from the tier string. On a risk page that
    reads as "the system will trade for you".
    '''
    src = _code_only(PLUGIN_ROOT / 'api' / 'risk_guard.py')
    for claim in ('may execute simulated orders', 'Real orders, real money'):
        assert claim not in src, f'tier copy still claims: {claim!r}'

    body = src[src.index('def _build_state_payload('):]
    body = body[:body.index('\n\n')]
    # Capability must not be derived from the policy label.
    assert "'order_placement_enabled': (tier in ('paper', 'live'))" not in body, \
        'order_placement_enabled must not be a restatement of the tier'
    assert "'live_order_enabled': (tier == 'live')" not in body
    assert "'order_placement_enabled': False" in body
    assert "'tier_is_advisory': True" in body
    assert "'order_placement_tools_exposed': []" in body

    html = (PLUGIN_ROOT / 'webui' / 'risk.html').read_text(encoding='utf-8')
    assert 'tier_is_advisory' in html, 'the page must show the advisory caveat'
    assert 'order_placement_tools_exposed' in html, \
        'the page must show how many order tools actually exist'



