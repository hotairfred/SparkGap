"""telnet_local_port: the local port carries telnet_port's spots; a local-only line never reaches telnet_port."""

import types

import sparkgap


class _Port:
    def __init__(self) -> None:
        self.sent: list[str] = []

    def broadcast_spot(self, **spot) -> None:
        self.sent.append(spot['dx_call'])


def _skimmer() -> types.SimpleNamespace:
    sk = types.SimpleNamespace(telnet=_Port(), telnet_local=_Port())
    sk.broadcast = types.MethodType(sparkgap.SparkGap.broadcast, sk)
    return sk


def test_the_local_port_mirrors_the_rbn_port() -> None:
    sk = _skimmer()
    sk.broadcast('rbn', dx_call='W1AW')
    sk.broadcast('local', dx_call='K8TLJ')
    assert sk.telnet.sent == ['W1AW']
    assert sk.telnet_local.sent == ['W1AW', 'K8TLJ']


def test_routing_without_a_local_port() -> None:
    sk = _skimmer()
    sk.telnet_local = None
    sk.broadcast('rbn', dx_call='W1AW')
    sk.broadcast('all', dx_call='N5CVT')
    assert sk.telnet.sent == ['W1AW', 'N5CVT']
