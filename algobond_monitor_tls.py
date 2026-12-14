"""Provision certificates for the direct HTTPS monitor through Certbot."""

import os
import shutil
import ssl
import subprocess


def load_tls(cert, key):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key, password="")
    return context


class LetsEncryptCertificate:
    def __init__(self, project, address, email):
        self.certbot = shutil.which("certbot")
        if self.certbot is None:
            raise RuntimeError("Установите Certbot 5.3 или новее и добавьте certbot в PATH.")
        self.root = project / "data" / "letsencrypt"
        self.address = str(address)
        self.email = email
        self.name = "algobond-monitor-" + self.address.replace(":", "-")
        self.live = self.root / "live" / self.name

    def load(self):
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        command = [
            self.certbot, "certonly", "--standalone", "--preferred-challenges", "http-01",
            "--server", "https://acme-v02.api.letsencrypt.org/directory",
            "--ip-address", self.address, "--preferred-profile", "shortlived",
            "--cert-name", self.name, "--keep-until-expiring", "--non-interactive",
            "--agree-tos", f"--email={self.email}", "--no-directory-hooks",
            "--config-dir", str(self.root), "--work-dir", str(self.root / "work"),
            "--logs-dir", str(self.root / "logs"),
        ]
        environment = os.environ.copy()
        environment.pop("ALGOBOND_MONITOR_PASSWORD", None)
        try:
            result = subprocess.run(
                command, stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8",
                errors="replace", env=environment, timeout=300,
            )
        except subprocess.TimeoutExpired as error:
            raise RuntimeError("Certbot не завершился за пять минут.") from error
        if result.returncode:
            detail = (result.stderr or result.stdout).strip()[-1500:]
            raise RuntimeError(f"Certbot завершился с кодом {result.returncode}. {detail}")
        return load_tls(self.live / "fullchain.pem", self.live / "privkey.pem")
