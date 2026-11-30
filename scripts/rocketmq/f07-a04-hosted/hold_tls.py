"""Hold one reviewed TLS 8081 handshake briefly while the relay socket is read."""
import argparse
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import select
import socket
import ssl
import sys

from relay_tcp_path import HOLD_SECONDS, binding, require


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('plan', type=Path)
    parser.add_argument('reviewed_sha256')
    parser.add_argument('ca', type=Path)
    args = parser.parse_args()
    raw = args.plan.read_bytes()
    require(sha256(raw).hexdigest() == args.reviewed_sha256, 'reviewed plan digest differs')
    ca = args.ca.read_bytes()
    plan = json.loads(raw)
    relay = binding(plan)
    require(0 < len(ca) <= 262144 and sha256(ca).hexdigest() == plan['ca_sha256'], 'reviewed CA digest differs')
    context = ssl.create_default_context(cadata=ca.decode('ascii'))
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.set_alpn_protocols(['h2'])
    with socket.create_connection((relay['ingress']['address'], plan['port']), timeout=4,
                                  source_address=(plan['candidate_ipv4'], 0)) as conn:
        with context.wrap_socket(conn, server_hostname=plan['tls_name']) as channel:
            leaf = sha256(channel.getpeercert(binary_form=True)).hexdigest()
            require(channel.selected_alpn_protocol() == 'h2' and leaf == plan['peer_sha256'],
                    'reviewed Broker certificate or ALPN differs')
            print(json.dumps({'observed_at': datetime.now(timezone.utc).isoformat(),
                              'plan_sha256': args.reviewed_sha256, 'read_only': True,
                              'local': channel.getsockname(), 'remote': channel.getpeername(),
                              'tls_verified': True, 'protocol': channel.version(), 'alpn': channel.selected_alpn_protocol(),
                              'netns_inode': Path('/proc/self/ns/net').stat().st_ino,
                              'peer_sha256': leaf, 'application_bytes': 0}), flush=True)
            # A receipt can only be collected while this connection still exists.
            select.select([sys.stdin], [], [], HOLD_SECONDS)


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, KeyError) as error:
        sys.exit(f'TLS path observation refused: {type(error).__name__}')
