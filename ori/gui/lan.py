"""Serve HTTPS on one explicit private IPv4 interface."""

import hashlib
import ssl
from http.server import ThreadingHTTPServer
from ipaddress import IPv4Address, IPv4Interface, IPv4Network

from ori.gui.pairing import Pairing

PRIVATE = tuple(map(IPv4Network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))


def interface(value):
    address = IPv4Interface(value)
    network = address.network
    if (not any(network.subnet_of(block) for block in PRIVATE)
            or address.ip in (network.network_address, network.broadcast_address)):
        raise ValueError("use a private LAN address and prefix, for example 192.168.1.20/24")
    return address


class PhoneServer(ThreadingHTTPServer):
    def __init__(self, address, port, cert, key, handler):
        self.network = address.network
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.context.load_cert_chain(cert, key)
        leaf = cert.read_text().split("-----END CERTIFICATE-----", 1)[0]
        der = ssl.PEM_cert_to_DER_cert(leaf + "-----END CERTIFICATE-----")
        fingerprint = hashlib.sha256(der).digest().hex(":").upper()
        super().__init__((str(address.ip), port), handler)
        self.pairing = Pairing(f"https://{address.ip}:{self.server_port}", fingerprint)

    def verify_request(self, request, client_address):
        return IPv4Address(client_address[0]) in self.network

    def finish_request(self, request, client_address):
        # A waiting TLS client must not hold up the accept loop.
        request.settimeout(15)
        try:
            with self.context.wrap_socket(request, server_side=True) as secure:
                super().finish_request(secure, client_address)
        except (ssl.SSLError, ConnectionError, TimeoutError):
            return
