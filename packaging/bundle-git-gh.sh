#!/usr/bin/env bash
# EMRG Phase 4 — bundle git + gh (rant #12 §6/§13).
#
# gh: official single-file binary for all platforms (Go, zero deps).
# git:
#   - Windows: Git for Windows portable (official single-file self-extracting exe).
#   - macOS/Linux: NO official portable binary (R59) → CI builds from source:
#       macOS: ./configure && make (system libs)
#       Linux: static build (musl/openssl)
#
# Output layout (matches bin/emrg launcher expectations):
#   dist/runtime/bin/gh          (all platforms)
#   dist/runtime/git/            (Windows: cmd/ + bin/ + mingw64/ + libexec/)
#   dist/runtime/bin/git         (macOS/Linux: single binary)
#
# On CI this is called per-platform after build-runtime.sh.

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
RUNTIME="$ROOT/dist/runtime"
PLATFORM="${1:-$(uname -s | tr '[:upper:]' '[:lower:]')}"

echo "==> bundling git/gh for $PLATFORM"

# ── gh ──────────────────────────────────────────────────────────
if [ -x "$RUNTIME/bin/gh" ]; then
  echo "    gh already present"
else
  GH_VERSION="${GH_VERSION:-2.58.0}"
  case "$PLATFORM" in
    darwin|macos)
      GH_OS="macOS"; GH_ARCH="$(uname -m)" ;;   # amd64 / arm64
    linux)
      GH_OS="linux"
      # ⚠️ uname -m 返回 aarch64/x86_64，gh 资产名用 arm64/amd64——需映射
      case "$(uname -m)" in
        aarch64|arm64) GH_ARCH="arm64" ;;
        x86_64|amd64)  GH_ARCH="amd64" ;;
        *)             GH_ARCH="$(uname -m)" ;;
      esac ;;
    windows|mingw*|msys*|win32)
      GH_OS="windows"; GH_ARCH="amd64" ;;
    *) echo "!! unknown platform $PLATFORM — gh bundling skipped"; exit 1 ;;
  esac
  # ⚠️ gh v2.58.0 起 macOS/Windows 资产改为 .zip（linux 仍是 .tar.gz）
  if [ "$GH_OS" = "linux" ]; then
    GH_URL="https://github.com/cli/cli/releases/download/v${GH_VERSION}/gh_${GH_VERSION}_${GH_OS}_${GH_ARCH}.tar.gz"
  else
    GH_URL="https://github.com/cli/cli/releases/download/v${GH_VERSION}/gh_${GH_VERSION}_${GH_OS}_${GH_ARCH}.zip"
  fi
  echo "    downloading gh from $GH_URL"
  TMP="$(mktemp -d)"
  curl -sL "$GH_URL" -o "$TMP/gh.archive"
  if [ "$GH_OS" = "linux" ]; then
    tar -xzf "$TMP/gh.archive" -C "$TMP"
  elif command -v unzip >/dev/null 2>&1; then
    unzip -q "$TMP/gh.archive" -d "$TMP"
  elif command -v python3 >/dev/null 2>&1; then
    # A runner image is not a constant: `windows-2025` shipped `unzip` for the v0.3.95
    # release and had dropped it two days later, so the same command killed v0.3.96 with
    # `unzip: command not found` (exit 127) and no installer was published. python3 is
    # already a dependency of this pipeline -- the build job runs `python3 scripts/...`
    # earlier on every leg, windows included -- and its stdlib unpacks a zip with nothing
    # installed. Neither tool present is a failure, never a silent skip.
    python3 -m zipfile -e "$TMP/gh.archive" "$TMP"
  else
    echo "!! no unzip and no python3 to extract $GH_URL" >&2
    exit 1
  fi
  # Windows zip 内可执行文件为 gh.exe（find -name gh 找不到 → bin/gh 缺失）
  GH_EXE="$(find "$TMP" \( -name gh -o -name gh.exe \) -type f | head -1)"
  if [ -z "$GH_EXE" ]; then
    echo "!! gh executable not found in archive" >&2
    exit 1
  fi
  GH_TARGET="$RUNTIME/bin/gh"
  case "$GH_OS" in windows) GH_TARGET="$RUNTIME/bin/gh.exe" ;; esac
  cp "$GH_EXE" "$GH_TARGET"
  chmod +x "$GH_TARGET"
  rm -rf "$TMP"
fi

# ── git ─────────────────────────────────────────────────────────
if [ -x "$RUNTIME/bin/git" ] || [ -x "$RUNTIME/git/cmd/git.exe" ]; then
  echo "    git already present"
  exit 0
fi

case "$PLATFORM" in
  windows|mingw*|msys*|win32)
    # Git for Windows portable（官方单文件自解压，R60）
    GIT_VERSION="${GIT_VERSION:-2.46.0}"
    GIT_URL="https://github.com/git-for-windows/git/releases/download/v${GIT_VERSION}.windows.1/PortableGit-${GIT_VERSION}-64-bit.7z.exe"
    echo "    downloading Git for Windows portable"
    TMP="$(mktemp -d)"
    curl -sL "$GIT_URL" -o "$TMP/git.exe"
    # 7z 自解压（静默解压到 git/）
    mkdir -p "$RUNTIME/git"
    "$TMP/git.exe" -o"$RUNTIME/git" -y 2>/dev/null || 7z x "$TMP/git.exe" -o"$RUNTIME/git" -y
    rm -rf "$TMP"
    ;;
  darwin|macos|linux)
    # R59：无官方便携二进制。源码编译跨平台脆弱（依赖 autoconf/工具链，下载易 404）。
    # → 用 CI runner 预装的系统 git（runner 必有 git）；干净机器上 git 由 PATH 注入兜底。
    #   ⚠️ 安装包不捆绑 git 二进制，干净机器演化时 git 走 resolve_git_gh() 的 which 兜底。
    echo "    using system git ($(git --version 2>/dev/null || echo 'none'))"
    if [ "${CI:-}" = "true" ] && command -v git >/dev/null 2>&1; then
      echo "    system git available — skip bundling (PATH injection covers clean machines)"
    fi
    # 不再源码编译——源码编译需 autoconf + 3-5min，且下载 v2.46.0.tar.gz 实测 404
    ;;
esac

echo "==> bundle-git-gh done"
