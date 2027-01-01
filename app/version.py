"""Application version and GitHub update manifest constants."""

APP_NAME = "GPU 共享管理器"
APP_VERSION = "1.1.0"
GITHUB_REPO = "paperlark/gpu-share-manager"
DEFAULT_DOWNLOAD_THREADS = 4
MANIFEST_URLS = (
    f"https://github.com/{GITHUB_REPO}/releases/latest/download/manifest.json",
    f"https://raw.githubusercontent.com/{GITHUB_REPO}/main/manifest.json",
)
RELEASE_PAGE_URL = f"https://github.com/{GITHUB_REPO}/releases"
# Curated HTTPS GitHub release mirrors used ONLY as fallback after direct GitHub fails,
# and ONLY when strict SHA256 verification is enforced on downloaded binaries.
GITHUB_MIRROR_PREFIXES = (
    "https://cdn.gh-proxy.org/",
    "https://hk.gh-proxy.org/",
    "https://ghproxy.net/",
)
