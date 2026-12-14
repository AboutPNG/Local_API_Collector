#!/usr/bin/env python3
"""
Makes an HTTPS certificate for the dashboard, so the login password and the data are
encrypted on the network. Start_Dashboard.bat uses it automatically once it exists.

    python make_dashboard_cert.py                         # this PC's names and IP addresses
    python make_dashboard_cert.py --name wifi.corp.local  # add a name or IP people type
    python make_dashboard_cert.py --force                 # replace the existing certificate

It writes three files into the .streamlit folder:
    dashboard_key.pem    the private key. Only this Windows user, Administrators and SYSTEM
                         can read it. Never copy it anywhere.
    dashboard_cert.pem   the certificate the dashboard serves
    dashboard_cert.crt   the same certificate, to install on the PCs and wall displays that
                         open the dashboard, so their browsers trust it (see below)

The certificate is self-signed and marked as unable to sign other certificates. So installing
it on a PC lets that PC trust this dashboard and nothing else. It lasts 397 days; run this
again with --force before then, and install the new .crt again.

On each PC that opens the dashboard: copy dashboard_cert.crt to it, double-click it, choose
Install Certificate > Local Machine > Place all certificates in the following store >
Trusted Root Certification Authorities. Then restart the browser.

If your company has its own certificate authority, use a certificate from it instead: save
it as dashboard_cert.pem and its key as dashboard_key.pem in the .streamlit folder, and
nothing needs installing on the PCs.
"""

import argparse
import datetime
import ipaddress
import os
import socket
import subprocess
import sys
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

HERE = Path(__file__).resolve().parent
OUT = HERE / ".streamlit"
KEY_FILE = OUT / "dashboard_key.pem"
CERT_FILE = OUT / "dashboard_cert.pem"
SHARE_FILE = OUT / "dashboard_cert.crt"
DAYS = 397      # browsers distrust longer-lived server certificates


def local_names():
    """Every name and address this PC might be reached by."""
    names = {"localhost", "127.0.0.1", "::1", socket.gethostname(), socket.getfqdn()}
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None):
            names.add(info[4][0].split("%")[0])     # drop any IPv6 zone index
    except OSError:
        pass
    # The address used to reach other machines. Connecting a UDP socket sends nothing; it only
    # picks the network interface, which finds the LAN address even when the name lookup doesn't
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("10.255.255.255", 1))
            names.add(probe.getsockname()[0])
    except OSError:
        pass
    return {n for n in names if n and n != "0.0.0.0"}


def subject_alt_names(names):
    entries = []
    for name in sorted(names, key=str.lower):
        try:
            entries.append(x509.IPAddress(ipaddress.ip_address(name)))
        except ValueError:
            entries.append(x509.DNSName(name.lower()))
    return entries


def _windows_current_principal():
    """Current user's SID (works for local, AD, Entra ID, and Microsoft accounts),
    falling back to DOMAIN\\USERNAME."""
    try:
        out = subprocess.run(
            ["whoami", "/user", "/fo", "csv", "/nh"],
            capture_output=True, text=True, timeout=10,
        )
        if out.returncode == 0 and out.stdout.strip():
            parts = [p.strip().strip('"') for p in out.stdout.strip().splitlines()[0].split(",")]
            if len(parts) >= 2 and parts[-1].startswith("S-"):
                return f"*{parts[-1]}"
    except OSError:
        pass
    user = os.environ.get("USERNAME", "")
    domain = os.environ.get("USERDOMAIN", "")
    return f"{domain}\\{user}" if domain else user


def lock_down(path):
    """Only the current user, Administrators and SYSTEM may read the private key."""
    if os.name == "nt":
        who = _windows_current_principal()
        result = subprocess.run(
            ["icacls", str(path), "/inheritance:r", "/grant:r", f"{who}:F",
             "*S-1-5-32-544:F", "*S-1-5-18:F"],          # Administrators, SYSTEM
            capture_output=True, text=True)
        if result.returncode != 0:
            print(f"Warning: could not restrict who can read {path.name}:\n{result.stderr or result.stdout}")
    else:
        os.chmod(path, 0o600)


def main():
    parser = argparse.ArgumentParser(description="Make an HTTPS certificate for the dashboard")
    parser.add_argument("--name", action="append", default=[],
                        help="another host name or IP address people use to open the dashboard")
    parser.add_argument("--force", action="store_true", help="replace an existing certificate")
    args = parser.parse_args()

    if (KEY_FILE.exists() or CERT_FILE.exists()) and not args.force:
        sys.exit(f"A certificate already exists in {OUT}. Run again with --force to replace it.")

    names = local_names() | {n.strip() for n in args.name if n.strip()}
    host = socket.gethostname()
    now = datetime.datetime.now(datetime.timezone.utc)

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host),
                         x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Wireless Collector dashboard")])
    cert = (x509.CertificateBuilder()
            .subject_name(subject).issuer_name(subject)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(hours=1))
            .not_valid_after(now + datetime.timedelta(days=DAYS))
            .add_extension(x509.SubjectAlternativeName(subject_alt_names(names)), critical=False)
            # Not a certificate authority: trusting it can't make a PC trust anything else
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.KeyUsage(digital_signature=True, key_encipherment=True,
                                         content_commitment=False, data_encipherment=False,
                                         key_agreement=False, key_cert_sign=False, crl_sign=False,
                                         encipher_only=False, decipher_only=False), critical=True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
            .sign(key, hashes.SHA256()))

    OUT.mkdir(exist_ok=True)
    # Create the key file empty and locked down first, then write the key into it
    KEY_FILE.unlink(missing_ok=True)
    KEY_FILE.touch()
    lock_down(KEY_FILE)
    KEY_FILE.write_bytes(key.private_bytes(serialization.Encoding.PEM,
                                           serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
    pem = cert.public_bytes(serialization.Encoding.PEM)
    CERT_FILE.write_bytes(pem)
    SHARE_FILE.write_bytes(pem)

    fingerprint = cert.fingerprint(hashes.SHA256()).hex(":").upper()
    print(f"Made a certificate valid until {cert.not_valid_after_utc:%Y-%m-%d} for:")
    for name in sorted(names, key=str.lower):
        print(f"    {name}")
    print(f"SHA-256 fingerprint: {fingerprint}")
    print(f"\nRestart Start_Dashboard.bat. The dashboard is then at  https://{host}:8501")
    print(f"To stop browser warnings, install {SHARE_FILE} on each PC that opens it:")
    print("  double-click it > Install Certificate > Local Machine > Place all certificates in")
    print("  the following store > Trusted Root Certification Authorities. Then restart the browser.")


if __name__ == "__main__":
    main()
