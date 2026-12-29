<div align="center">

# GPU Share Manager

[![Download](https://img.shields.io/github/v/release/paperlark/gpu-share-manager?color=2672E4&label=Download)](https://github.com/paperlark/gpu-share-manager/releases/latest)
[![Windows](https://img.shields.io/badge/Windows-10%20%2F%2011-0078D6)]()
[![Linux](https://img.shields.io/badge/Linux-Desktop%20%2F%20Server%20%2F%20CLI-156B3D)]()
[![License](https://img.shields.io/badge/License-MIT%20%2B%20No%20Claude%20(MITNC--1.0)-D32F2F)](LICENSE)

[简体中文](README.md) · **English**

[Install](#installation) · [Borrowers (1 Step)](#for-borrowers-1-step) · [Providers (2 Steps)](#for-providers-2-steps) · [CLI](#cli-usage) · [Security](#why-it-is-safe-to-share)

</div>

---

## Overview

A **zero-root, cross-platform (Windows ↔ Linux) tool** for safely lending Linux GPUs without touching system `sshd` or opening public ports. Send a single encrypted connection code and the borrower connects straight from terminal or **VS Code Remote-SSH**.

- **Safer than plain SSH / Tailscale SSH / frp**: `bubblewrap` filesystem sandbox + hardware `/dev/nvidia<N>` GPU isolation (with live GPU add/remove) + `systemd --user` hard process-tree teardown on expiry.
- **Lighter than Docker / Slurm / K8s**: No root/admin rights, ready in 1 minute. Runs directly on a Linux GPU host (zero relay hop) or relays multiple remote GPU servers from Windows/Linux.
- **Zero-friction workflow**: Built-in rootless networking, tamper-proof AEAD codes, live dual-side GPU monitoring, per-directory cleanup, and portable `data/` storage (zero C-drive writes on Windows).

---

## Installation

Download from the [Releases page](https://github.com/paperlark/gpu-share-manager/releases/latest) (`SHA256SUMS.txt` included):

- **Windows**: Run **`GPUShareManager-Setup-v1.0.0.exe`** and install to any non-C drive folder (e.g., `D:\GPUShareManager`). Bundles Python + EasyTier, adds `gpu-share` to user `PATH`, and preserves `data\` across upgrades/uninstalls.
- **Linux**: Download **`gpu-share-manager-linux-v1.0.0.tar.gz`** (rootless; auto-installs missing deps, EasyTier, and `PATH`):
  ```bash
  tar -xzf gpu-share-manager-linux-v1.0.0.tar.gz && cd gpu-share-manager-linux-v1.0.0 && ./install.sh
  ```
  Launch from the app menu or run `gpu-share web` (on headless servers, use CLI directly or `ssh -L 24088:127.0.0.1:24088 <server>`).

> Connection codes are 100% interoperable between Windows and Linux. Linux can share its own local GPUs directly; Windows relays remote Linux GPUs or connects as a borrower.

---

## Network Modes (Built-in EasyTier Recommended)

| Mode | Recommendation | Borrower Setup | Highlights |
| :--- | :---: | :--- | :--- |
| **Built-in EasyTier** | **⭐ Recommended** | **Zero setup** (no account / VPN) | P2P direct first (IPv4/IPv6), auto 4-relay failover + optional custom VPS relay; **locks 1st device by default** |
| **LAN Direct** | Best on same LAN | **Zero setup** | Zero-relay full LAN speed on campus/lab networks or existing VPNs (IPv4 & IPv6) |
| **Tailscale** | Optional | Install Tailscale & accept invite once | Pre-locks target device ID before issuing code; use if both sides already run Tailscale |

> In relay mode, **remote GPU servers never need EasyTier or Tailscale installed**.

---

## For Borrowers (1 Step)

**With default EasyTier or LAN Direct codes, nothing extra needs to be installed:**

1. **Import & connect**:
   - **GUI**: Copy the code (`GPU-KEY-V1:...`) → open **Connect GPU** → **One-Click Import** → launch terminal or **VS Code**.
   - **CLI**: Run `gpu-share import "GPU-KEY-V1:..." --test`, then `ssh <alias>`.

> If the provider sent a **Tailscale code**, complete [Step 0](#step-0-tailscale-setup-skip-if-not-using-tailscale) first.

---

## For Providers (2 Steps)

1. **Add GPU host**:
   - **On a Linux GPU host**: Click **Add Local Linux GPU Host** (or `gpu-share host add-local`).
   - **On a Windows/Linux relay**: Click **One-Click SSH Scan** in Host Management to import remote Linux servers.
2. **Grant & share code**: Click **New Grant** (**⭐ EasyTier + Single-Device Lock** is selected by default), pick GPUs and duration, and send the auto-copied encrypted code.

**Live controls**: Add/remove GPUs on the fly, extend duration, **attach a live EasyTier ↔ Tailscale backup channel without interrupting running jobs (~6s auto-failover)**, toggle single-device lock or reset binding, monitor GPUs live on both sides, and purge directories per disk.

---

## Step 0: Tailscale Setup (Skip If Not Using Tailscale)

> **Only needed if you specifically choose Tailscale mode**—skip completely for default **EasyTier** or **LAN Direct**.

1. Both provider and borrower install and sign into [Tailscale](https://tailscale.com/download).
2. **First external share only**: Open the [Tailscale Machines Console](https://login.tailscale.com/admin/machines), click `...` → `Share...` on your host machine, and send the invite link so the borrower clicks `Accept invite` (not needed for same-account self-use).

---

## CLI Usage

```bash
gpu-share status                                   # Check daemon, EasyTier & Tailscale status
gpu-share web                                      # Open local secure Web UI (--no-browser on servers)

# Provider
gpu-share host add-local                           # [Linux] Share local GPUs directly
gpu-share host scan                                # Scan local SSH / VS Code Remote-SSH configs
gpu-share grant --host mygpu --gpus 0 --easytier --minutes 120 --who alice  # EasyTier (locks 1st device by default)
gpu-share grant --host mygpu --gpus 0 --peer 100.x.x.x --minutes 120        # Tailscale
gpu-share grant --host mygpu --gpus 0,1 --lan 192.168.1.10 --unlimited      # LAN Direct (IPv4/IPv6)
gpu-share gpus gpu-lease-xxxx 0,1                  # Live GPU adjustment
gpu-share backup gpu-lease-xxxx --peer 100.x.x.x   # Attach live Tailscale backup to EasyTier (or --easytier)
gpu-share extend gpu-lease-xxxx --minutes 60       # Extend duration
gpu-share easytier unbind gpu-lease-xxxx           # Reset EasyTier single-device binding
gpu-share easytier set-relay tcp://YOUR_IP:11010   # Optional custom relay (--clear to reset)
gpu-share revoke gpu-lease-xxxx                    # Revoke & keep files (--purge to wipe workspace)
gpu-share monitor --host mygpu --watch 3           # Real-time GPU monitor

# Borrower
gpu-share import "GPU-KEY-V1:..." --test           # Import code & verify GPU/disk access
gpu-share links                                    # List imported links & tunnel status
gpu-share monitor --link gpu-mygpu                 # Monitor assigned GPUs & disk space
```

> All commands support `--json` and `--data-dir <path>`.

---

## Why It Is Safe to Share

- **Filesystem isolation**: Rootless `bubblewrap` sandbox exposes only the lease workspace and optional extra dirs—never host code, datasets, or `~/.ssh`.
- **Hardware GPU isolation**: Only assigned `/dev/nvidia<N>` devices exist inside the sandbox.
- **Expiry and disconnects**. On expiry or revocation, `systemd --user` stops the lease's process group. If the manager loses contact unexpectedly, the host stops the lease at its original deadline or 15 minutes after the last valid control message, whichever comes first. The same 15-minute grace period applies to unlimited leases.
- **End-to-end security**: Zero public SSH ports; RFC 8439 ChaCha20-Poly1305 AEAD codes; per-lease ephemeral EasyTier rooms with port whitelisting and default single-device lock (relays see ciphertext only); local Web UI bound to `127.0.0.1` with random session token and CSRF guards.

---

<details>
<summary>Architecture, Uninstall, Detailed Docs & Build from Source</summary>

### Architecture

```text
Borrower (Windows / Linux · GUI or gpu-share CLI · Terminal / VS Code Remote-SSH)
   │  EasyTier (P2P / 4-relay failover + device lock) / Tailscale / LAN Direct (IPv4 & IPv6)
   ▼
Provider (Windows Desktop/CLI or Linux Daemon/Web UI/CLI · portable data/)
   ├─ [Relay Mode] Forwarded over provider SSH (-W 127.0.0.1:<ephemeral-port>) to remote Linux GPU hosts
   └─ [Linux Local Host Mode] Direct 127.0.0.1:<ephemeral-port> with zero SSH hop
   ▼
Linux GPU Host (zero root, system sshd untouched)
   └─ systemd --user ephemeral service + bubblewrap sandbox
      ├─ Only authorized GPUs (/dev/nvidia<N>) & isolated workspace mounted
      ├─ Loopback forwarding only (127.0.0.1 / ::1); LAN pivoting and reverse tunnels blocked
      └─ Entire cgroup process tree terminated on expiry or revocation
```

### Uninstall

- **Windows**: Run `uninstall.exe` or uninstall from Windows **Installed Apps** (cleans `PATH` & shortcuts; keeps `data\` by default).
- **Linux**: Run `~/.local/share/gpu-share-manager/uninstall.sh` (removes managed `PATH` block; keeps `data/` unless `--purge-data`).

### Detailed Guides (Chinese)

- [00 Quick Start & Portable Migration](docs/00%20%E5%BF%AB%E9%80%9F%E4%B8%8A%E6%89%8B%E4%B8%8E%E4%BE%BF%E6%90%BA%E8%BF%81%E7%A7%BB.md)
- [01 Provider Guide](docs/01%20%E8%87%AA%E7%94%A8%E6%95%99%E7%A8%8B%EF%BD%9C%E5%9C%A8%E5%AE%B6%E8%BF%9E%E6%8E%A5%E5%92%8C%E7%BB%99%E5%88%AB%E4%BA%BA%E5%BC%80%E9%80%9A.md)
- [02 Borrower Guide](docs/02%20%E4%BB%96%E7%94%A8%E6%95%99%E7%A8%8B%EF%BD%9C%E5%8F%91%E7%BB%99%E5%80%9F%E7%94%A8%E4%BA%BA%E5%92%8C%E4%BB%96%E7%9A%84AI.md)
- [03 Architecture & Security Design](docs/03%20%E7%BB%84%E5%86%85%E5%A4%9A%E6%9C%BA%E5%85%B1%E4%BA%AB%E8%AE%BE%E8%AE%A1.md)

### Build from Source

Requires only built-in Windows 10/11 `.NET Framework 4.x` (`csc.exe`) and Python 3:

```powershell
powershell -ExecutionPolicy Bypass -File installer\build_setup.ps1 -Version 1.0.0
```

</details>

---

## License

[MIT + No Claude (MITNC-1.0)](LICENSE)
