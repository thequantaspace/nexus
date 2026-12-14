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
"""The internal-client rule over real certificates and a real TLS handshake (needs openssl)."""

import contextlib
import shutil
import ssl
import subprocess
from pathlib import Path

import pytest

from notification.peer import from_ssl_object, has_client_auth

OPERATOR = "tlm-tenant-operator.tlm-system.svc"

pytestmark = pytest.mark.skipif(shutil.which("openssl") is None, reason="needs openssl")


def _run(*args: str, cwd: Path) -> None:
    subprocess.run(["openssl", *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture(scope="module")
def pki(tmp_path_factory):
    d = tmp_path_factory.mktemp("pki")
    _run(
        "req",
        "-x509",
        "-newkey",
        "ec",
        "-pkeyopt",
        "ec_paramgen_curve:P-256",
        "-nodes",
        "-keyout",
        "ca.key",
        "-out",
        "ca.crt",
        "-subj",
        "/CN=test-ca",
        "-days",
        "1",
        cwd=d,
    )

    def issue(name: str, ext: str, cn: str = "client") -> Path:
        _run(
            "req",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:P-256",
            "-nodes",
            "-keyout",
            f"{name}.key",
            "-out",
            f"{name}.csr",
            "-subj",
            f"/CN={cn}",
            cwd=d,
        )
        (d / f"{name}.ext").write_text(ext)
        _run(
            "x509",
            "-req",
            "-in",
            f"{name}.csr",
            "-CA",
            "ca.crt",
            "-CAkey",
            "ca.key",
            "-CAcreateserial",
            "-out",
            f"{name}.crt",
            "-days",
            "1",
            "-extfile",
            f"{name}.ext",
            cwd=d,
        )
        return d / name

    issue("server", "subjectAltName=DNS:notification\nextendedKeyUsage=serverAuth\n")
    return d, issue


def _handshake(d: Path, client: Path):
    """Runs a TLS 1.3 handshake in memory, server side configured like our listener."""
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    server_ctx.load_cert_chain(d / "server.crt", d / "server.key")
    server_ctx.load_verify_locations(d / "ca.crt")
    server_ctx.verify_mode = ssl.CERT_REQUIRED
    client_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    client_ctx.load_verify_locations(d / "ca.crt")
    client_ctx.load_cert_chain(f"{client}.crt", f"{client}.key")
    s_in, s_out, c_in, c_out = (ssl.MemoryBIO() for _ in range(4))
    server = server_ctx.wrap_bio(s_in, s_out, server_side=True)
    peer = client_ctx.wrap_bio(c_in, c_out, server_hostname="notification")
    done = {"s": False, "c": False}
    for _ in range(10):
        for key, obj in (("c", peer), ("s", server)):
            if not done[key]:
                try:
                    obj.do_handshake()
                    done[key] = True
                except ssl.SSLWantReadError:
                    pass
        s_in.write(c_out.read())
        c_in.write(s_out.read())
        if all(done.values()):
            break
    # TLS 1.3 sends the client certificate after the client finishes; let the server read it.
    with contextlib.suppress(ssl.SSLWantReadError):
        server.read(1)
    return server


CASES = {
    "operator DNS SAN": (f"subjectAltName=DNS:{OPERATOR}\nextendedKeyUsage=clientAuth\n", True),
    "operator later DNS SAN": (
        f"subjectAltName=URI:spiffe://x,DNS:probe,DNS:{OPERATOR}\nextendedKeyUsage=clientAuth\n",
        True,
    ),
    "bare old name": (
        "subjectAltName=DNS:tlm-tenant-operator\nextendedKeyUsage=clientAuth\n",
        False,
    ),
    "operator URI SAN": (f"subjectAltName=URI:{OPERATOR}\nextendedKeyUsage=clientAuth\n", False),
    "operator email SAN": (
        f"subjectAltName=email:{OPERATOR}\nextendedKeyUsage=clientAuth\n",
        False,
    ),
    "no EKU": (f"subjectAltName=DNS:{OPERATOR}\n", False),
    "clientAuth among others": (
        f"subjectAltName=DNS:{OPERATOR}\nextendedKeyUsage=serverAuth,clientAuth\n",
        True,
    ),
}


@pytest.mark.parametrize(("ext", "want"), CASES.values(), ids=CASES.keys())
def test_rule_over_a_real_handshake(pki, ext, want):
    d, issue = pki
    name = "c" + str(abs(hash(ext)))
    cert = from_ssl_object(_handshake(d, issue(name, ext, cn=OPERATOR)))
    assert cert is not None
    assert cert.internal((OPERATOR,)) is want


def test_server_auth_only_cert_fails_the_handshake(pki):
    d, issue = pki
    client = issue("srvonly", f"subjectAltName=DNS:{OPERATOR}\nextendedKeyUsage=serverAuth\n")
    with pytest.raises(ssl.SSLError):
        _handshake(d, client)


def test_eku_parser(pki):
    d, issue = pki
    der = ssl.PEM_cert_to_DER_cert(
        (issue("eku", "extendedKeyUsage=critical,clientAuth\n").with_suffix(".crt")).read_text()
    )
    assert has_client_auth(der)
    assert not has_client_auth(ssl.PEM_cert_to_DER_cert((d / "server.crt").read_text()))
    assert not has_client_auth(der[:40])
    assert not has_client_auth(b"")
