"""Portable runner helpers copied from the prior F07 R03 hosted fixture."""

import json

import subprocess

DIND = 'docker.io/library/docker@sha256:df0a33cee340ca6bf54b991776aa7b0adecd2f11f426e91a855205c4dede6687'

PYTHON = 'docker.io/library/python@sha256:a61cbd76a882645de7f91423329fe43a67eed60d7da24f9e5331414bb3618b20'

SOCKET = '/r03/daemon.sock'

def command(*args, timeout=12, check=True, capture=True):
    return subprocess.run(args, check=check, text=True, capture_output=capture, timeout=timeout)

def docker(*args, timeout=12):
    return command('docker', *args, timeout=timeout).stdout.strip()

def get_one(text):
    row, = json.loads(text)
    return row
