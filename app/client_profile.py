"""One pinned SSH host and one certified client per saved desktop record."""
import base64
import json
from pathlib import Path
import re
import secrets
import subprocess as sp
import tempfile

from hosts_store import tmp_dir
import platform_compat


def validate_profile(name):
    if not isinstance(name, str) or not re.fullmatch(r"gpu-link-[0-9a-f]{24}", name):
        raise ValueError("连接包编号无效。")
    return name


def windows_protect(data, binding, *, decrypt=False):
    """Cross-platform secret sealing (DPAPI on Windows, 0600 master-key AEAD on POSIX)."""
    return platform_compat.protect_secret(data, binding, decrypt=decrypt)


def issue(folder, alias, public_key):
    keygen_bin = platform_compat.find_exe("ssh-keygen", "ssh-keygen")

    def keygen(*args):
        sp.run([keygen_bin, "-q", *args], cwd=folder, stdin=sp.DEVNULL,
               capture_output=True, timeout=10, check=True, **platform_compat.sp_kwargs())

    for keyfile in ("host", "issuer"):
        keygen("-t", "ed25519", "-N", "", "-C", alias, "-f", keyfile)
    (folder / "client.pub").write_text(public_key + "\n", encoding="ascii")
    # Only this one certificate is issued. Remove the issuer private key with the temp directory.
    keygen("-s", "issuer", "-I", alias, "-n", alias, "-O", "clear", "-O", "permit-pty", "-O", "permit-port-forwarding", "client.pub")
    return {
        "host_private": (folder / "host").read_text(encoding="ascii"),
        "host_public": " ".join((folder / "host.pub").read_text(encoding="ascii").split()[:2]),
        "issuer": " ".join((folder / "issuer.pub").read_text(encoding="ascii").split()[:2]),
        "certificate": (folder / "client-cert.pub").read_text(encoding="ascii").strip(),
    }


def prepare(root, previous, public_key, peer, peer_id, bind, target):
    existing = previous.get("profile_id")
    alias = validate_profile(existing) if existing else "gpu-link-" + secrets.token_hex(12)
    binding_v2 = json.dumps([alias, peer, peer_id, public_key, bind, target]).encode("utf-8")
    binding_v1 = json.dumps([alias, peer, peer_id, public_key, bind]).encode("utf-8")
    if existing:
        if previous.get("relay_ip") != bind:
            raise ValueError("中转地址已变化，原连接码指向另一地址。请恢复原地址或新建授权。")
        try:
            sealed = previous["sealed_profile"]
            encoded = base64.b64decode(sealed, validate=True)
            try:
                raw = windows_protect(encoded, binding_v2, decrypt=True)
            except (OSError, ValueError):
                # Backward compatibility for legacy single-host records encrypted with 5-field binding.
                raw = windows_protect(encoded, binding_v1, decrypt=True)
            profile = json.loads(raw)
        except (KeyError, ValueError, OSError, TypeError) as exc:
            raise ValueError("原连接配置无法解锁，请在原中转机使用原账户或检查本地数据目录。") from exc
    else:
        with tempfile.TemporaryDirectory(dir=tmp_dir()) as tmp:
            profile = issue(Path(tmp), alias, public_key)
        encoded = windows_protect(json.dumps(profile).encode("ascii"), binding_v2)
        sealed = base64.b64encode(encoded).decode("ascii")
    return profile, dict(profile_id=alias, sealed_profile=sealed, relay_ip=bind, reused=bool(existing))
