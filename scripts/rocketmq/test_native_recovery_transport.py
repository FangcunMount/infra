"""The reviewed route plan refuses ambiguous or unapproved paths."""
import json
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import patch

import native_recovery_transport as transport
from start_boundary import BoundaryError


def plan(owner='qs.mysql'):
    host = socket.gethostname()
    port = transport.DATABASE_PORTS[owner]
    return dict(
        schema=transport.SCHEMA, host=host, not_before=10, expires_at=50, owner=owner, step_plan_sha256='a'*64,
        grpc_port=8081,
        container=dict(schema=transport.TRANSPORT_GATE_PLAN, host=host, command='recover',
                       directory='/tmp/operation', binding_sha256='b'*64, step='native-recover',
                       image_id='sha256:'+'c'*64, network_id='d'*64,
                       inputs={name:'4'*64 for name in ('config','manifest','export','request','approval')},
                       network_members={'e'*64: {'endpoint_id': 'f'*64, 'ipv4_address': '192.0.2.3/28'}},
                       transport_gate={'id': '8'*32, 'marker_sha256': '9'*64,
                                       'hosts': {'ns.internal': '100.70.90.2', 'db.internal': '100.70.90.3'}}),
        relay=dict(container_id='e'*64, image_id='sha256:'+'1'*64, started_at='t0', user='101:101',
                   endpoint_id='f'*64, ipv4_interface='192.0.2.3/28', runtime_sha256='2'*64,
                   configuration={'source': '/run/owned.json', 'destination': '/etc/relay.json', 'sha256': '3'*64}),
        routes=[dict(address=peer, port=p, relay_port=p) for peer, p in [
            ('100.70.90.1', 8081), ('100.70.90.1', 10911), ('100.70.90.2', 9876), ('100.70.90.3', port)]])


class TransportPlanTests(unittest.TestCase):
    def test_all_original_stores_keep_only_their_database_port(self):
        for owner, port in transport.DATABASE_PORTS.items():
            with self.subTest(owner=owner):
                ingress, routes = transport.inputs(plan(owner))
                self.assertEqual(str(ingress), '192.0.2.3/28')
                self.assertEqual(set(routes), {('100.70.90.1', 8081), ('100.70.90.1', 10911),
                                               ('100.70.90.2', 9876), ('100.70.90.3', port)})

    def test_conflicting_bridge_and_unreviewed_paths_fail(self):
        mutations = [
            ('extra member', lambda p: p['container']['network_members'].update({'0'*64: {}})),
            ('wrong store', lambda p: p.update(owner='qs.mongo')),
            ('local relay as original', lambda p: p['routes'][0].update(address='192.0.2.3')),
            ('loopback', lambda p: p['routes'][0].update(address='127.0.0.1')),
            ('uri hostname ignored', lambda p: p['container']['transport_gate']['hosts'].update({'db.internal': '100.70.90.5'})),
            ('listener crosses services', lambda p: p['routes'][0].update(relay_port=3306)),
            ('unreviewed port', lambda p: p['routes'].append(dict(address='100.70.90.1', port=22, relay_port=22))),
            ('duplicate original endpoint', lambda p: p['routes'].append(p['routes'][0])),
            ('unknown host', lambda p: p.update(host='alien')),
        ]
        for label, mutate in mutations:
            with self.subTest(label=label):
                value = plan()
                mutate(value)
                with self.assertRaises(BoundaryError):
                    transport.inputs(value)

    def test_relay_requires_an_explicit_numeric_nonroot_user_and_group(self):
        value = plan()
        transport.inputs(value)
        value['relay']['user'] = '3000:3000'
        transport.inputs(value)
        for user in ('0:101', '101:0', 'nginx:nginx', '101', '0101:101', '4294967295:101'):
            with self.subTest(user=user):
                value['relay']['user'] = user
                with self.assertRaisesRegex(BoundaryError, 'non-root relay UID and GID'):
                    transport.inputs(value)
        del value['relay']['user']
        with self.assertRaisesRegex(BoundaryError, 'exact reviewed relay required'):
            transport.inputs(value)

    def test_relay_runtime_uid_must_match_the_review(self):
        relay = plan()['relay']
        row = {'Id': relay['container_id'], 'Image': relay['image_id'],
               'State': {'Running': True, 'StartedAt': relay['started_at']},
               'Config': {'User': '3000:3000'}, 'HostConfig': {'ReadonlyRootfs': True}}
        with patch.object(transport, 'inspect', return_value=row):
            with self.assertRaisesRegex(BoundaryError, 'reviewed relay sandbox differs'):
                transport.check_relay(relay)

    def test_additional_broker_address_is_preserved_as_separately_reviewed_route(self):
        value = plan()
        value['routes'].append(dict(address='100.70.90.9', port=10911, relay_port=10911))
        _, routes = transport.inputs(value)
        rules = transport.ruleset('192.0.2.3', routes)
        self.assertEqual(len(rules['nat']), 5)
        self.assertIn('--ctorigdst', rules['filter'][0])
        self.assertEqual(rules['filter'][-1], ['-j', 'REJECT'])

    def test_window_refuses_before_after_and_at_expiration(self):
        value = plan()
        for when, allowed in ((9, False), (10, True), (49, True), (50, False)):
            with self.subTest(when=when), patch.object(transport.time, 'time', return_value=when):
                if allowed:
                    transport.in_window(value)
                else:
                    with self.assertRaises(BoundaryError):
                        transport.in_window(value)

    def test_apply_is_never_reached_for_wrong_marker(self):
        value = plan()
        with patch.object(transport.platform, 'system', return_value='Linux'), patch.object(transport.os, 'geteuid', return_value=0):
            with patch.object(transport, 'docker') as docker:
                with self.assertRaisesRegex(BoundaryError, 'readiness marker differs'):
                    transport.execute(value, bytes(32), '1'*64)
                docker.assert_not_called()

    def test_receipt_publishes_once_without_following_a_preexisting_file(self):
        with tempfile.TemporaryDirectory() as root, transport.namespace_gate(Path(root), transport.os.O_RDONLY) as fd:
            transport.publish(fd, 'ready', b'reviewed')
            with self.assertRaises(FileExistsError):
                transport.publish(fd, 'ready', b'wrong')
            self.assertEqual((Path(root) / 'ready').read_bytes(), b'reviewed')

    def test_cli_default_is_validation_only(self):
        with tempfile.TemporaryDirectory() as root:
            source = Path(root) / 'plan.json'
            raw = transport._encoded(plan())
            source.write_bytes(raw)
            source.chmod(0o600)
            flag = ['native_recovery_transport.py', '--plan', str(source),
                    '--reviewed-sha256', transport.sha256(raw).hexdigest()]
            with patch('sys.argv', flag), patch.object(transport, 'docker') as docker, patch('builtins.print') as output:
                self.assertEqual(transport.main(), 0)
                self.assertFalse(json.loads(output.call_args.args[0])['execution_authorized'])
                docker.assert_not_called()
