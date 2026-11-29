"""Safety properties of the public defaults and old LocalScout configurations."""
import copy

from dispatch.agents_scan import _detect_local_roots, build_host_config
from dispatch.registry import load_lanes
from dispatch.route import route
from test_dispatch_route import FIXED_NOW, all_ok_pools, make_packet


def test_shape_19_requires_caller_cases_and_does_not_launch():
    registry = load_lanes()
    host = {'name': 'old-host', 'launchers': ['hub', 'localscout']}
    missing = route(make_packet(shape=19, mode='forth_define'), registry, all_ok_pools(), [], host, now=FIXED_NOW)
    assert missing.action == 'reject'
    assert any('acceptance_cases' in reason for reason in missing.reasons)
    valid = route(make_packet(shape=19, mode='forth_define', acceptance_cases=['3 square 9 assert=']), registry, all_ok_pools(), [], host, now=FIXED_NOW)
    assert valid.action == 'handback_to_coordinator'
    assert valid.chosen is None


def test_legacy_local_lane_never_falls_through_to_provider():
    registry = copy.deepcopy(load_lanes())
    registry['lanes']['legacy.local'] = {'pool': 'local', 'state': 'active', 'launcher': 'localscout', 'family': 'qwen', 'modes': ['forth_define'], 'model': 'old'}
    registry['routes'][18]['lanes'] = ['legacy.local', 'terra']
    packet = make_packet(shape=19, mode='forth_define', acceptance_cases=['3 square 9 assert='])
    for launchers in (['hub'], ['hub', 'localscout']):
        decision = route(packet, registry, all_ok_pools(), [], {'name': 'old-host', 'launchers': launchers}, now=FIXED_NOW)
        assert decision.action == 'handback_to_coordinator'
        assert decision.chosen is None
        assert 'Legacy LocalScout lane' in decision.reasons[0]


def test_legacy_installation_is_not_autodetected(tmp_path):
    old = tmp_path / 'LocalScout'
    old.mkdir()
    (old / 'localscout_cli.py').write_text('')
    found, _ = _detect_local_roots(tmp_path, str(tmp_path), localscout_root_override=old)
    assert found is None
    host = build_host_config({'computer_name': 'PC', 'localscout_root': str(old)}, hub_root=tmp_path)
    assert 'localscout' not in host['launchers']
