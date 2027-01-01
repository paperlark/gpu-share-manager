<div align="center">

# GPU Share Manager

[![Download](https://img.shields.io/github/v/release/paperlark/gpu-share-manager?color=2672E4&label=Download)](https://github.com/paperlark/gpu-share-manager/releases/latest)
[![Windows](https://img.shields.io/badge/Windows-10%20%2F%2011-0078D6)]()
[![Linux](https://img.shields.io/badge/Linux-Desktop%20%2F%20Server%20%2F%20CLI-156B3D)]()
[![License](https://img.shields.io/badge/License-MIT%20%2B%20No%20Claude%20(MITNC--1.0)-D32F2F)](LICENSE)

[简体中文](README.md) · **English**

[Install](#installation) · [Quick Start](#quick-start) · [Network Modes](#network-modes) · [CLI](#cli-usage) · [Security](#why-it-is-safe-to-share)

</div>

---

## Overview

A **zero-root, cross-platform (Windows ↔ Linux) tool** for safely lending Linux GPUs without touching system `sshd` or opening public ports. Send a single encrypted connection code and the borrower connects straight from terminal or **VS Code Remote-SSH**.

- **Safer than plain SSH / Tailscale SSH / frp**: `bubblewrap` filesystem sandbox + hardware `/dev/nvidia<N>` GPU isolation (with live GPU add/remove) + `systemd --user` hard process-tree teardown on expiry.
- **Lighter than Docker / Slurm / K8s**: No root/admin rights, ready in 1 minute. Runs directly on a Linux GPU host (zero relay hop) or relays multiple remote GPU servers from Windows/Linux.
- **Out-of-the-box workflow**: Built-in rootless networking, tamper-proof AEAD codes, live dual-side GPU monitoring, per-directory cleanup, and portable `data/` storage (zero C-drive writes on Windows).

---

## Installation

**Windows** (download [GPUShareManager-Setup-v1.1.2.exe](https://github.com/paperlark/gpu-share-manager/releases/latest/download/GPUShareManager-Setup-v1.1.2.exe), or run in PowerShell):

```powershell
irm https://raw.githubusercontent.com/paperlark/gpu-share-manager/main/install.ps1 | iex
```

**Linux** (rootless one-liner):

```bash
curl -fsSL https://raw.githubusercontent.com/paperlark/gpu-share-manager/main/install.sh | bash
```

---

## Quick Start

Uses built-in **EasyTier networking** by default—**no account or third-party VPN needed** on either side:

### For Borrowers (1 Step)

- **GUI**: Copy the code (`GPU-KEY-V1:...`) → open **Connect GPU** → **One-Click Import** → launch terminal or **VS Code**.
- **CLI**:
  ```bash
  gpu-share import "GPU-KEY-V1:..." --test && ssh <alias>
  ```

### For Providers (2 Steps)

1. **Add GPU host**: On a Linux GPU host click **Add Local Linux GPU Host** (`gpu-share host add-local`); on a relay machine click **One-Click SSH Scan** (`gpu-share host scan`).
2. **Grant & share code**: Click **New Grant**, pick GPUs and duration, and send the auto-copied encrypted code.

> **Live controls**: Add or remove GPUs, extend leases, toggle the device lock, and clean up individual disks. Attach an EasyTier or Tailscale backup channel without interrupting running jobs. Failover takes about six seconds.

**GPU monitoring** runs every 30 seconds while the desktop app or daemon is running, even with the app in the tray or the browser closed. View 7 or 30 days of local history in `data/monitor/`. Hover for per-GPU readings or expand gaps to see their actual duration. For borrowed GPUs, recording starts after the first successful GPU and disk check or live monitor reading.

---

## Network Modes

Default **EasyTier** covers most remote scenarios; you can also pick another mode per grant:

| Mode | Best For | Borrower Setup | Highlights |
| :--- | :--- | :--- | :--- |
| **Built-in EasyTier (Default)** | Remote / cross-network | **Zero setup** (no account / VPN) | P2P direct first (IPv4/IPv6), auto 4-relay failover + optional custom relay; **locks 1st device by default** |
| **LAN Direct** | Same campus / lab LAN | **Zero setup** | Zero-relay full LAN speed (IPv4 & IPv6) |
| **Tailscale (Optional)** | Existing Tailscale / pre-lock device | Install Tailscale & accept invite once | Pre-locks target device ID before issuing code |

> In relay mode, **remote GPU servers never need EasyTier or Tailscale installed**.

<details>
<summary>First-time Tailscale setup (skip if using default EasyTier or LAN Direct)</summary>

1. Both provider and borrower install and sign into [Tailscale](https://tailscale.com/download).
2. **First external share only**: Open the [Tailscale Machines Console](https://login.tailscale.com/admin/machines), click `...` → `Share...` on your host machine, and send the invite link so the borrower clicks `Accept invite` (not needed for same-account self-use).

</details>

---

## CLI Usage

```bash
gpu-share status                                   # Check daemon, EasyTier & Tailscale status
gpu-share update --apply                           # One-command in-place upgrade (multi-thread + SHA256-verified mirror fallback, preserves data/)
gpu-share web                                      # Open local secure Web UI (--no-browser on servers; forward with ssh -L 24088:127.0.0.1:24088 <server>)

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
<summary>Offline & Custom Install, Architecture, Uninstall, Detailed Docs & Build from Source</summary>

### Offline & Custom Install

- **Windows custom directory**:
  ```powershell
  $env:GPU_SHARE_DIR = "E:\GPUShareManager"; irm https://raw.githubusercontent.com/paperlark/gpu-share-manager/main/install.ps1 | iex
  ```
- **Linux custom flags** (`--dir`, `--no-deps`, `--no-desktop`, etc.):
  ```bash
  curl -fsSL https://raw.githubusercontent.com/paperlark/gpu-share-manager/main/install.sh | bash -s -- --dir ~/gpu-share
  ```
- **Linux offline tarball** (download `gpu-share-manager-linux-v1.1.2.tar.gz` & `SHA256SUMS.txt` from [Releases](https://github.com/paperlark/gpu-share-manager/releases/latest); upgrades preserve `data/`):
  ```bash
  tar -xzf gpu-share-manager-linux-v1.1.2.tar.gz && cd gpu-share-manager-linux-v1.1.2 && ./install.sh
  ```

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
powershell -ExecutionPolicy Bypass -File installer\build_setup.ps1 -Version 1.1.2
```

</details>

---

## License

[MIT + No Claude (MITNC-1.0)](LICENSE)
