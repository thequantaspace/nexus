# Copyright 2026 The Nexus Authors
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""The verified client certificate, and the internal-client rule we share with auth."""

import ssl
from collections.abc import Iterable
from dataclasses import dataclass

# DER of the OIDs we look for: extKeyUsage (2.5.29.37) and id-kp-clientAuth (1.3.6.1.5.5.7.3.2).
_EKU_OID = bytes.fromhex("551d25")
_CLIENT_AUTH_OID = bytes.fromhex("2b06010505070302")


@dataclass(frozen=True)
class ClientCert:
    """What we use of the client certificate the TLS handshake verified against ca.crt."""

    sans: tuple[tuple[str, str], ...]
    client_auth: bool

    @property
    def first_san(self) -> str | None:
        return self.sans[0][1] if self.sans else None

    def internal(self, allowed: Iterable[str]) -> bool:
        """Auth's rule too: clientAuth EKU and a DNS SAN exactly equal to an allowed name.

        Other SAN types and the subject CN never count. The chain was verified in the handshake,
        because the listener requires a client certificate signed by ca.crt.
        """
        allowed = set(allowed)
        return self.client_auth and any(t == "DNS" and v in allowed for t, v in self.sans)


def from_ssl_object(ssl_object: ssl.SSLObject | None) -> ClientCert | None:
    """The verified client certificate of a connection, or None without one."""
    cert = ssl_object.getpeercert() if ssl_object else None
    der = ssl_object.getpeercert(binary_form=True) if ssl_object and cert else None
    if not cert or not der:
        return None
    sans = tuple((str(t), str(v)) for t, v in cert.get("subjectAltName") or ())
    return ClientCert(sans=sans, client_auth=has_client_auth(der))


def _tlv(data: bytes, pos: int) -> tuple[int, int, int]:
    """Reads one DER element at pos: (tag, start of contents, end of contents)."""
    tag, length = data[pos], data[pos + 1]
    pos += 2
    if length & 0x80:
        n = length & 0x7F
        if n == 0 or n > 4:
            raise ValueError("unsupported DER length")
        length = int.from_bytes(data[pos : pos + n], "big")
        pos += n
    if pos + length > len(data):
        raise ValueError("truncated DER")
    return tag, pos, pos + length


def _children(data: bytes, start: int, end: int) -> list[tuple[int, int, int]]:
    out, pos = [], start
    while pos < end:
        element = _tlv(data, pos)
        out.append(element)
        pos = element[2]
    return out


def has_client_auth(der: bytes) -> bool:
    """True when the certificate's extendedKeyUsage extension lists clientAuth.

    We walk the DER ourselves because the ssl module doesn't expose EKU and we don't want a
    crypto dependency for one lookup. The path is Certificate > TBSCertificate > [3] extensions >
    Extension{extnID, critical?, extnValue} > SEQUENCE OF KeyPurposeId. Malformed input is False.
    """
    try:
        _, start, end = _tlv(der, 0)
        tbs = _children(der, start, end)[0]
        for tag, s, e in _children(der, tbs[1], tbs[2]):
            if tag != 0xA3:  # [3] EXPLICIT Extensions
                continue
            (_, xs, xe), *_ = _children(der, s, e)
            for _, es, ee in _children(der, xs, xe):
                fields = _children(der, es, ee)
                oid, value = fields[0], fields[-1]
                if der[oid[1] : oid[2]] != _EKU_OID:
                    continue
                _, ps, pe = _tlv(der, value[1])
                return any(der[a:b] == _CLIENT_AUTH_OID for _, a, b in _children(der, ps, pe))
    except (IndexError, ValueError):  # fmt: skip
        return False
    return False
