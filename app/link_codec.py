"""Tamper-proof, human-identifiable encrypted GPU connection codes.

Implements RFC 8439 ChaCha20-Poly1305 AEAD (pure Python standard library,
zero third-party dependencies).

Token format:
  GPU-KEY-V1:<TAG>:<SHORT4>:<BASE64URL(nonce12 || ciphertext || tag16)>

The readable prefix ("GPU-KEY-V1:<TAG>:<SHORT4>") is authenticated as AEAD
Associated Data (AAD), so modifying or truncating even a single character
anywhere in the prefix or body immediately fails Poly1305 verification.
"""
import base64
import hashlib
import hmac
import ipaddress
import json
import re
import secrets
import struct
import urllib.parse
import zlib

OPEN_PREFIX = "GPU-KEY-V1"
OPEN_KEY = hashlib.sha256(b"gpu-share-manager::aead-link-codec::v1::open-channel-key").digest()

TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_-])(GPU-KEY-V1:[A-Za-z0-9_-]{1,16}:[0-9A-F]{4}:[A-Za-z0-9_-]{40,8192})(?![A-Za-z0-9_-])"
)
ALIAS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$")
USER_RE = re.compile(r"^[a-z_][a-z0-9_.-]{0,31}$")
HOSTKEY_ALIAS_RE = re.compile(r"^(?:gpu-link-[0-9a-f]{24}|gpu-lease-[0-9a-f]{16})$")
ET_ROOM_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{3,47}$")
ET_SECRET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{7,63}$")
ET_PEER_RE = re.compile(r"^(tcp|udp|ws|wss|quic|wg)://([A-Za-z0-9.\-\[\]:]+)(?:/[^\s\"'`<>|;&$]*)?$")


# ---------------- RFC 8439 ChaCha20-Poly1305 ----------------

def _rotl32(v: int, c: int) -> int:
    return ((v << c) & 0xFFFFFFFF) | (v >> (32 - c))


def _qround(st: list, a: int, b: int, c: int, d: int):
    st[a] = (st[a] + st[b]) & 0xFFFFFFFF; st[d] = _rotl32(st[d] ^ st[a], 16)
    st[c] = (st[c] + st[d]) & 0xFFFFFFFF; st[b] = _rotl32(st[b] ^ st[c], 12)
    st[a] = (st[a] + st[b]) & 0xFFFFFFFF; st[d] = _rotl32(st[d] ^ st[a], 8)
    st[c] = (st[c] + st[d]) & 0xFFFFFFFF; st[b] = _rotl32(st[b] ^ st[c], 7)


def _chacha20_block(key: bytes, counter: int, nonce: bytes) -> bytes:
    if len(key) != 32 or len(nonce) != 12:
        raise ValueError("Invalid ChaCha20 key or nonce size")
    constants = (0x61707865, 0x3320646E, 0x79622D32, 0x6B206574)
    k = struct.unpack("<8I", key)
    n = struct.unpack("<3I", nonce)
    init = list(constants) + list(k) + [counter & 0xFFFFFFFF] + list(n)
    st = list(init)
    for _ in range(10):
        _qround(st, 0, 4, 8, 12)
        _qround(st, 1, 5, 9, 13)
        _qround(st, 2, 6, 10, 14)
        _qround(st, 3, 7, 11, 15)
        _qround(st, 0, 5, 10, 15)
        _qround(st, 1, 6, 11, 12)
        _qround(st, 2, 7, 8, 13)
        _qround(st, 3, 4, 9, 14)
    out = [(st[i] + init[i]) & 0xFFFFFFFF for i in range(16)]
    return struct.pack("<16I", *out)


def chacha20_xor(key: bytes, counter: int, nonce: bytes, data: bytes) -> bytes:
    out = bytearray(len(data))
    blk_idx = 0
    for off in range(0, len(data), 64):
        ks = _chacha20_block(key, counter + blk_idx, nonce)
        chunk = data[off:off + 64]
        for i, b in enumerate(chunk):
            out[off + i] = b ^ ks[i]
        blk_idx += 1
    return bytes(out)


def poly1305_mac(msg: bytes, key: bytes) -> bytes:
    if len(key) != 32:
        raise ValueError("Invalid Poly1305 key size")
    r = int.from_bytes(key[:16], "little") & 0x0FFFFFFC0FFFFFFC0FFFFFFC0FFFFFFF
    s = int.from_bytes(key[16:], "little")
    p = (1 << 130) - 5
    acc = 0
    for off in range(0, len(msg), 16):
        block = msg[off:off + 16]
        n = int.from_bytes(block + b"\x01", "little")
        acc = ((acc + n) * r) % p
    acc = (acc + s) & ((1 << 128) - 1)
    return acc.to_bytes(16, "little")


def _pad16(data: bytes) -> bytes:
    rem = len(data) & 15
    return b"\x00" * (16 - rem) if rem else b""


def aead_encrypt(key: bytes, nonce: bytes, plaintext: bytes, aad: bytes) -> bytes:
    otk = _chacha20_block(key, 0, nonce)[:32]
    ct = chacha20_xor(key, 1, nonce, plaintext)
    mac_data = aad + _pad16(aad) + ct + _pad16(ct) + struct.pack("<QQ", len(aad), len(ct))
    tag = poly1305_mac(mac_data, otk)
    return ct + tag


def aead_decrypt(key: bytes, nonce: bytes, ct_and_tag: bytes, aad: bytes) -> bytes:
    if len(ct_and_tag) < 16:
        raise ValueError("连接码不完整，请重新完整复制。")
    ct, tag = ct_and_tag[:-16], ct_and_tag[-16:]
    otk = _chacha20_block(key, 0, nonce)[:32]
    mac_data = aad + _pad16(aad) + ct + _pad16(ct) + struct.pack("<QQ", len(aad), len(ct))
    expected = poly1305_mac(mac_data, otk)
    if not hmac.compare_digest(expected, tag):
        raise ValueError("连接码校验失败：内容不完整或已被修改。")
    return chacha20_xor(key, 1, nonce, ct)


# ---------------- Public Connection Code API ----------------

def make_tag(label: str, gpu_model: str = "") -> str:
    """Create a short human-readable ASCII tag for the token prefix, e.g. RTX4090 or A800."""
    for src in (gpu_model or "", label or ""):
        cleaned = re.sub(r"[^A-Za-z0-9_-]+", "", str(src).upper())
        if len(cleaned) >= 2:
            return cleaned[:14]
    return "GPU"


def _b64u_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64u_decode(text: str) -> bytes:
    pad = "=" * ((4 - (len(text) % 4)) % 4)
    try:
        return base64.urlsafe_b64decode((text + pad).encode("ascii"))
    except Exception as exc:
        raise ValueError("连接码格式损坏，请重新完整复制。") from exc


def extract_token(raw_text: str) -> str:
    text = str(raw_text or "").strip()
    if not text:
        raise ValueError("请先复制机主发来的加密连接码（GPU-KEY-V1:...）。")
    # Also tolerate line-wrapped tokens if user copied across wrapped chat bubbles
    m = TOKEN_RE.search(text)
    if m:
        return m.group(1)
    compact = re.sub(r"\s+", "", text)
    m2 = TOKEN_RE.search(compact)
    if m2:
        return m2.group(1)
    raise ValueError("未在内容中找到有效的 GPU 加密连接码（应以 GPU-KEY-V1: 开头）。")


def peek_token(raw_text: str) -> dict:
    token = extract_token(raw_text)
    parts = token.split(":")
    if len(parts) != 4 or parts[0] != OPEN_PREFIX:
        raise ValueError("连接码格式无效。")
    prefix, tag, short4, body = parts
    return {
        "token": token,
        "prefix": prefix,
        "tag": tag,
        "short4": short4,
        "body": body,
    }


def _validate_payload(obj: dict) -> dict:
    if not isinstance(obj, dict) or obj.get("v") != 1:
        raise ValueError("不支持的连接码版本，请升级双方软件。")
    hostname = str(obj.get("h") or "").strip()
    try:
        h_addr = ipaddress.ip_address(hostname)
    except ValueError as exc:
        raise ValueError("连接码中的服务器地址无效。") from exc
    if h_addr.is_multicast or h_addr.is_unspecified or (isinstance(h_addr, ipaddress.IPv6Address) and h_addr.is_link_local):
        raise ValueError("连接码中的服务器地址无效。")
    hostname = str(h_addr)
    user = str(obj.get("u") or "").strip()
    if not USER_RE.fullmatch(user) or user == "root":
        raise ValueError("连接码中的登录用户名无效。")
    try:
        port = int(obj.get("p"))
    except (TypeError, ValueError) as exc:
        raise ValueError("连接码中的端口号无效。") from exc
    if not 1 <= port <= 65535:
        raise ValueError("连接码中的端口号超出范围。")
    hk_alias = str(obj.get("hk") or "").strip()
    if not HOSTKEY_ALIAS_RE.fullmatch(hk_alias):
        raise ValueError("连接码中的主机身份标识无效。")
    kh_line = str(obj.get("kh") or "").strip()
    kh_parts = kh_line.split()
    if len(kh_parts) < 3 or kh_parts[0] != hk_alias or kh_parts[1] != "ssh-ed25519":
        raise ValueError("连接码中的服务器指纹无效。")
    cert = str(obj.get("c") or "").strip()
    if cert and not cert.startswith("ssh-ed25519-cert-v01@openssh.com "):
        raise ValueError("连接码中的 SSH 证书格式无效。")
    priv = str(obj.get("k") or "").strip()
    if not priv or "BEGIN OPENSSH PRIVATE KEY" not in priv or "END OPENSSH PRIVATE KEY" not in priv:
        raise ValueError("连接码缺少有效的客户端密钥。")
    alias = str(obj.get("a") or "").strip()
    if not ALIAS_RE.fullmatch(alias):
        alias = f"gpu-{port}"
    net_mode = str(obj.get("net") or "tailscale").strip().lower()
    if net_mode not in ("tailscale", "lan", "easytier"):
        net_mode = "tailscale"
    et_out = None
    if net_mode == "easytier":
        raw_et = obj.get("et")
        if not isinstance(raw_et, dict):
            raise ValueError("EasyTier 连接码缺少通道参数。")
        rn = str(raw_et.get("n") or "").strip()
        rs = str(raw_et.get("s") or "").strip()
        hip = str(raw_et.get("hip") or hostname).strip()
        try:
            hp = int(raw_et.get("hp") or port)
        except (TypeError, ValueError) as exc:
            raise ValueError("EasyTier 连接码中的隧道端口无效。") from exc
        if not ET_ROOM_RE.fullmatch(rn) or not ET_SECRET_RE.fullmatch(rs):
            raise ValueError("EasyTier 连接码中的房间凭据无效。")
        try:
            hip_v4 = ipaddress.IPv4Address(hip)
        except ValueError as exc:
            raise ValueError("EasyTier 连接码中的虚拟地址无效。") from exc
        if not hip_v4.is_private or hip_v4.is_loopback or hip_v4.is_link_local:
            raise ValueError("EasyTier 连接码中的虚拟地址必须为私有内网地址。")
        if not 1 <= hp <= 65535:
            raise ValueError("EasyTier 连接码中的隧道端口超出范围。")
        raw_peers = raw_et.get("peers") or []
        if not isinstance(raw_peers, list) or not (1 <= len(raw_peers) <= 4):
            raise ValueError("EasyTier 连接码缺少有效的中转节点地址。")
        peers = []
        for pu in raw_peers:
            ps = str(pu or "").strip()
            if not ps or len(ps) > 160 or not ET_PEER_RE.fullmatch(ps):
                raise ValueError("EasyTier 连接码中的中转节点地址无效。")
            parsed_p = urllib.parse.urlparse(ps)
            phost = (parsed_p.hostname or "").strip()
            is_v6_lit = False
            try:
                ipaddress.IPv6Address(phost)
                is_v6_lit = True
            except ValueError:
                pass
            if not phost or (not is_v6_lit and (phost.startswith(".") or phost.endswith(".") or ".." in phost or "." not in phost)):
                raise ValueError("EasyTier 连接码中的中转节点主机名无效。")
            if parsed_p.scheme in ("tcp", "udp", "quic", "wg") and not parsed_p.port:
                raise ValueError("EasyTier 连接码中的中转节点缺少端口号。")
            peers.append(ps)
        et_out = {
            "n": rn,
            "s": rs,
            "hip": hip,
            "hp": hp,
            "peers": peers,
            "lock": bool(raw_et.get("lock", True)),
        }
    fb_out = None
    raw_fb = obj.get("fb")
    if raw_fb is not None:
        if net_mode != "easytier" or not isinstance(raw_fb, dict):
            raise ValueError("连接码中的备用通道参数无效。")
        fb_h = str(raw_fb.get("h") or "").strip()
        try:
            fb_addr = ipaddress.IPv4Address(fb_h)
        except ValueError as exc:
            raise ValueError("连接码中的 Tailscale 备用地址无效。") from exc
        if (fb_addr not in ipaddress.IPv4Network("100.64.0.0/10")) and (not fb_addr.is_loopback):
            raise ValueError("连接码中的 Tailscale 备用地址必须在 100.64.0.0/10 网段内。")
        try:
            fb_p = int(raw_fb.get("p"))
        except (TypeError, ValueError) as exc:
            raise ValueError("连接码中的备用通道端口无效。") from exc
        if not 1 <= fb_p <= 65535:
            raise ValueError("连接码中的备用通道端口超出范围。")
        fb_out = {"h": str(fb_addr), "p": fb_p}
    return {
        "suggested_alias": alias,
        "hostname": hostname,
        "user": user,
        "port": port,
        "host_key_alias": hk_alias,
        "known_hosts": kh_line + "\n",
        "cert_text": (cert + "\n") if cert else "",
        "private_key": priv + "\n",
        "net_mode": net_mode,
        "has_cert": bool(cert),
        "et": et_out,
        "ts_fallback": fb_out,
    }


def encode_link(
    *,
    alias: str,
    hostname: str,
    user: str,
    port: int,
    host_key_alias: str,
    known_hosts: str,
    cert_text: str,
    private_key: str,
    net_mode: str = "tailscale",
    tag: str = "GPU",
    et_config: dict = None,
    ts_fallback: dict = None,
) -> dict:
    clean_tag = make_tag(tag)
    nm = str(net_mode or "tailscale").lower()
    if nm not in ("tailscale", "lan", "easytier"):
        nm = "tailscale"
    payload = {
        "v": 1,
        "a": alias if ALIAS_RE.fullmatch(str(alias or "")) else f"gpu-{port}",
        "h": str(hostname).strip(),
        "u": str(user).strip(),
        "p": int(port),
        "hk": str(host_key_alias).strip(),
        "kh": str(known_hosts).strip(),
        "c": str(cert_text or "").strip(),
        "k": str(private_key).strip(),
        "net": nm,
    }
    if nm == "easytier":
        if not isinstance(et_config, dict):
            raise ValueError("生成 EasyTier 连接码时缺少通道参数。")
        payload["et"] = {
            "n": str(et_config.get("n") or "").strip(),
            "s": str(et_config.get("s") or "").strip(),
            "hip": str(et_config.get("hip") or hostname).strip(),
            "hp": int(et_config.get("hp") or port),
            "peers": [str(x).strip() for x in (et_config.get("peers") or []) if str(x).strip()][:4],
            "lock": bool(et_config.get("lock", True)),
        }
        if isinstance(ts_fallback, dict) and ts_fallback.get("h") and ts_fallback.get("p"):
            payload["fb"] = {
                "h": str(ts_fallback["h"]).strip(),
                "p": int(ts_fallback["p"]),
            }
    _validate_payload(payload)
    raw_plain = zlib.compress(json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode("ascii"), 9)
    nonce = secrets.token_bytes(12)
    short4 = hashlib.sha256(f"{host_key_alias}:{port}".encode("ascii") + nonce).hexdigest()[:4].upper()
    prefix = OPEN_PREFIX
    aad = f"{prefix}:{clean_tag}:{short4}".encode("ascii")
    ct_tag = aead_encrypt(OPEN_KEY, nonce, raw_plain, aad)
    body = _b64u_encode(nonce + ct_tag)
    token = f"{prefix}:{clean_tag}:{short4}:{body}"
    return {
        "token": token,
        "tag": clean_tag,
        "short4": short4,
    }


def decode_link(raw_text: str) -> dict:
    meta = peek_token(raw_text)
    blob = _b64u_decode(meta["body"])
    aad = f"{meta['prefix']}:{meta['tag']}:{meta['short4']}".encode("ascii")
    if len(blob) < 12 + 16:
        raise ValueError("连接码不完整，请重新完整复制。")
    nonce, ct_tag = blob[:12], blob[12:]
    raw_plain = aead_decrypt(OPEN_KEY, nonce, ct_tag, aad)
    try:
        obj = json.loads(zlib.decompress(raw_plain).decode("ascii"))
    except Exception as exc:
        raise ValueError("连接码内容解析失败，可能已损坏。") from exc
    info = _validate_payload(obj)
    info.update(
        token=meta["token"],
        tag=meta["tag"],
        short4=meta["short4"],
    )
    return info
