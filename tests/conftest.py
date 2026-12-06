"""Offline tests never load laptop credentials or contact external services."""
import socket

import pytest


@pytest.fixture(autouse=True)
def offline_services(monkeypatch):
    from harness import cli
    import psycopg

    for name in ('DATABASE_URL', 'CREDENTIALS_DIRECTORY', 'DEEPSEEK_API_KEY',
                 'DIGITALOCEAN_TOKEN', 'DIGITAL_OCEAN_TOKEN'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(cli, 'load_local_env', lambda: None)
    def no_postgres(*args, **kwargs):
        raise AssertionError('offline test attempted a real Postgres connection; inject a fake connector')
    monkeypatch.setattr(psycopg, 'connect', no_postgres)
    connect = socket.socket.connect
    def local_connect(sock, address):
        if sock.family == socket.AF_UNIX or (isinstance(address, tuple) and address[0] in
                                           {'127.0.0.1', '::1', 'localhost'}):
            return connect(sock, address)
        raise AssertionError('offline test attempted an external network connection')
    monkeypatch.setattr(socket.socket, 'connect', local_connect)
