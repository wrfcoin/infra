"""Role dispatch only. Stop before the token, binary, daemon and any real data."""

import json
from pathlib import Path
import subprocess

import pytest

from test_chain_configuration import render, BOOTSTRAP_888

ROOT = Path(__file__).resolve().parents[2]
WRAPPER = ROOT / 'infra/docker/hsm-entrypoint.sh'
READ = 31
PRODUCE = 32


def run_dispatch(tmp_path, script, switch, role=None, chain='111', **extra):
    env = {'PATH': '/usr/bin:/bin', 'WRFCOIN_CHAIN_ID': chain, 'WRFCOIN_DATA_DIR': str(tmp_path),
           'WRFCOIN_NETWORK_ID': 'mainnet' if chain == '111' else 'testnet', **extra}
    if switch is not None:
        env['WRFCOIN_SYNC_ONLY'] = switch
    if role is not None:
        env['WRFCOIN_P2P_NODE_ROLE'] = role
    return subprocess.run(['/bin/sh', '-ec', script], env=env, capture_output=True, text=True,
                          timeout=5, cwd=tmp_path)


def role_of(tmp_path, *args, **kw):
    before, rest = WRAPPER.read_text().split('exec_wrfcoin_node() {', 1)
    switch, _ = rest.split('\n}\n', 1)[1].split('# Only run SoftHSM2 init', 1)
    script = before + 'exec_wrfcoin_node() { exit 31; }\n' + switch + '\nexit 32\n'
    assert '/usr/local/bin/' not in script and 'softhsm2-util' not in script
    return run_dispatch(tmp_path, script, *args, **kw)


@pytest.mark.parametrize('chain', ['777', '888', '111'])
@pytest.mark.parametrize('switch', ['1', 'true', 'ON', 'Yes', ' True ', ' 1\t'])
def test_join_never_initializes_a_token(tmp_path, chain, switch):
    result = role_of(tmp_path, switch, 'public', chain, WRFCOIN_GENESIS_HASH='a' * 64)
    assert result.returncode == READ


@pytest.mark.parametrize('switch', ['0', 'False', 'off', 'NO', ' 0 ', '', None])
def test_producer_still_requires_token_path(tmp_path, switch):
    assert role_of(tmp_path, switch, 'validator').returncode == PRODUCE


@pytest.mark.parametrize('switch,role', [(None, 'sentry'), ('', 'SENTRY'), ('on', ' sentry ')])
def test_sentry_uses_non_producing_path(tmp_path, switch, role):
    assert role_of(tmp_path, switch, role).returncode == READ


@pytest.mark.parametrize('switch,role', [('0', 'sentry'), ('off', 'sentry'), ('yes', 'validator'),
                                        ('1', 'validator'), ('maybe', None), ('0', 'sentri'),
                                        ('0', 'a\nb'), ('bad-value', 'public')])
def test_bad_role_stops_before_either_path(tmp_path, switch, role):
    result = role_of(tmp_path, switch, role)
    assert result.returncode == 1
    assert 'bad-value' not in result.stderr


def test_implicit_sentry_is_never_allowed_to_cut(tmp_path):
    result = role_of(tmp_path, None, 'sentry', '888', WRFCOIN_CUTTER_PREGENESIS='1')
    assert result.returncode == 1


@pytest.fixture(scope='module')
def compose_parts():
    rendered = render('888', extra=BOOTSTRAP_888)
    assert rendered.returncode == 0
    services = json.loads(rendered.stdout)['services']
    init = services['softhsm-init']
    script = init['command'][0]
    # Trap both outcomes, stripping all token access, persistent writes and long-running commands.
    assert 'HSM_DIR=/app/data/hsm' in script and 'touch /tmp/softhsm-ready' in script
    start = script.split('HSM_DIR=/app/data/hsm')[0].replace('touch /tmp/softhsm-ready', 'exit 31') + '\nexit 32'
    check = init['healthcheck']['test'][1].split('PIN_ENV=')[0].replace('test -f /tmp/softhsm-ready', 'exit 31') + '\nexit 32'
    node = services['wrfcoin-node']['entrypoint'][2].split('exec /usr/local/bin/hsm-entrypoint.sh')[0] + '\nexit 31'
    # Compose config may retain the escaped dollars used for container-side expansion.
    return tuple(script.replace('$$', '$') for script in (start, check, node))


@pytest.mark.parametrize('switch,expected', [('0', PRODUCE), ('1', READ), ('yes', READ), ('TRUE', READ),
                                             ('on', READ), ('NO', PRODUCE), ('false', PRODUCE), ('off', PRODUCE),
                                             ('yesplease', 1), ('-1', 1), ('1 0', 1)])
def test_testnet_compose_init_health_and_outbound_role(tmp_path, compose_parts, switch, expected):
    for script in compose_parts[:2]:
        assert run_dispatch(tmp_path, script, switch).returncode == expected
    expected_outbound = READ if expected == READ else 1
    assert run_dispatch(tmp_path, compose_parts[2], switch).returncode == expected_outbound
    assert run_dispatch(tmp_path, compose_parts[2], switch, WRFCOIN_SERVICE_ID='bonded').returncode == 1
