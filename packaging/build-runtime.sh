#!/usr/bin/env bash
# EMRG Phase 4 — build runtime directory (rant #12 §3/§13).
#
# Builds dist/runtime/ containing:
#   bin/python-dist/   standalone CPython 3.13.9 整目录（含 lib/libpython3.13.dylib）
#   bin/python         wrapper → python-dist/bin/python3.13（R82 软链改 wrapper，
#                       rant 2026-08-24T21:46:53：软链使 venv 的 pyvenv.cfg home 错误）
#   bin/python3        wrapper（同规则）
#   bin/emrg bin/emrgd bin/emrg.cmd bin/emrgd.cmd bin/emrg-uninstall  启动/卸载脚本
#   bin/stop_all.py            Windows 安装器预停止单文件（纯标准库，emrg/_stop_all.py 副本）
#   source/            emrg 源码（只读，排除 gui node_modules）
#   lib/               pip --target 依赖（全量含传递依赖，R3 禁 --no-deps）
#   assets/ LICENSE version.txt
#
# 100% offline at install time (R47): the installer is pure file copy.

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DIST="$ROOT/dist/runtime"
PY_VER="3.13.9"

echo "==> building runtime at $DIST"
rm -rf "$DIST"
mkdir -p "$DIST/bin/python-dist" "$DIST/bin" "$DIST/source" "$DIST/lib" "$DIST/assets"

# ── 1. standalone CPython（uv python install 3.13.9，锁 patch 版 R69）──
echo "==> installing standalone python $PY_VER"
uv python install "$PY_VER" >/dev/null
# R69/R89：standalone 位于 `uv python dir`（R45 实测目录名 cpython-3.13.9-<platform>-<arch>-none/）；
# `uv python find` 在 venv 存在时返回 venv 路径，不可用于定位。
# R89 修复：uname -s 在 Git Bash 返回 MINGW64_NT-*（≠ windows）前缀拼接不可靠；
# uv python dir 在 Windows 返回原生路径（C:\...），Git Bash 中反斜杠 glob 无法匹配
# → 一律 glob 定位 + cygpath 转 POSIX（Windows 仅）+ `|| true` 防 pipefail（set -euo）。
PY_DIR="$(uv python dir)"
if command -v cygpath >/dev/null 2>&1; then
  PY_DIR="$(cygpath -u "$PY_DIR")"
fi
PY_ROOT="$(ls -d "$PY_DIR"/cpython-3.13.9-* 2>/dev/null | head -1 || true)"
if [ -z "$PY_ROOT" ] || [ ! -d "$PY_ROOT" ]; then
  echo "error: cannot locate standalone python under $PY_DIR" >&2
  exit 1
fi
# R45：整目录复制（只复制 bin/python3.13 会缺 lib/libpython3.13.dylib）
# 2026-12-24（宿主本机）：uv 管理的 standalone python 是共享缓存 —— 别处一次
# `pip install` 就能把它的 bin/python3.13 换成指向另一个 venv 的 console 脚本
# （实测：那一行 shebang 指着一个已被删掉的 venv，构建停在
# `bad interpreter: No such file or directory` 的 exit 1，看不出是谁的锅）。
# 复制前先让它自己跑一句；跑不起来就 --reinstall 取一份干净的，再定位一次目录。
PY_PROBE="$(ls "$PY_ROOT"/bin/python3.13 "$PY_ROOT"/bin/python3.13.exe \
                 "$PY_ROOT"/python3.13.exe "$PY_ROOT"/python.exe 2>/dev/null | head -1 || true)"
if [ -z "$PY_PROBE" ] || ! "$PY_PROBE" -c 'import sys' >/dev/null 2>&1; then
  echo "==> standalone python under $PY_ROOT does not run — reinstalling"
  uv python install --reinstall "$PY_VER" >/dev/null
  PY_ROOT="$(ls -d "$PY_DIR"/cpython-3.13.9-* 2>/dev/null | head -1 || true)"
  if [ -z "$PY_ROOT" ] || [ ! -d "$PY_ROOT" ]; then
    echo "error: standalone python still not under $PY_DIR after --reinstall" >&2
    exit 1
  fi
fi
cp -R "$PY_ROOT/." "$DIST/bin/python-dist/"

# ── 2. bin/python 软链/复制（R82：相对软链；python-dist 与软链同在 bin/ 下）──
(
  cd "$DIST/bin"
  # Windows 检测：uname -s 在 Git Bash 返回 MINGW64_NT-*（≠ windows），不可靠；
  # 改为文件系统探测——Windows standalone python 布局为 python.exe/python3.13.exe
  # 在根目录（无 bin/），POSIX 布局为 bin/python3.13。探测到 .exe 即走复制分支。
  # `|| true`：POSIX 平台 4 个 .exe 全不存在时 ls 非零，pipefail 下需吞掉。
  PYEXE="$(ls python-dist/python3.13.exe python-dist/python.exe \
               python-dist/bin/python3.13.exe python-dist/bin/python.exe 2>/dev/null | head -1 || true)"
  if [ -n "$PYEXE" ]; then
    # Windows：Git Bash 的 ln -s 需管理员权限（软链创建失败）→ 用复制替代
    cp "$PYEXE" python.exe
    cp "$PYEXE" python3.exe
    # R100：python-build-standalone 的 DLL（python313.dll/vcruntime140*.dll 等）
    # 在 python-dist/ 根目录——bin/python.exe 复制品缺 DLL 不可用（Windows loader
    # 找不到 → 启动失败）。把根目录 *.dll 一并复制到 bin/，使 PATH 里的
    # python 命令（session-scoped 脚本）可用。
    cp python-dist/*.dll . 2>/dev/null || true
  else
    # R82 → rant 2026-08-24T21:46:53：POSIX bin/python 由相对软链改为 wrapper
    # （python-wrapper.sh）。软链使 sys.executable 停在 bin/（软链目录），而
    # `python -m venv` 从 dirname(sys._base_executable) 写 pyvenv.cfg home=bin/，
    # venv 基解释器重算不跟随软链 → 找不到标准库（encodings 导入失败，科研依赖
    # 无法 pip 安装）。wrapper exec 真实解释器 → sys.executable =
    # python-dist/bin/python3.13，venv home 正确，开箱可用。
    cp "$ROOT/packaging/assets/python-wrapper.sh" python
    cp "$ROOT/packaging/assets/python-wrapper.sh" python3
    chmod +x python python3
  fi
  cp "$ROOT/bin/emrg" emrg
  cp "$ROOT/bin/emrgd" emrgd
  cp "$ROOT/bin/emrg.cmd" emrg.cmd 2>/dev/null || true
  cp "$ROOT/bin/emrgd.cmd" emrgd.cmd 2>/dev/null || true
  # R130: rant 2026-08-17T10:32:27 — stop-emrg.cmd 删除，Windows 安装器预停止收敛到
  # Python。emrg/_stop_all.py 是纯标准库单文件（不 import emrg），复制到 bin/ 顶层
  # 供 Inno [Code] ExtractTemporaryFile 提取后用 runtime python 直接执行。
  cp "$ROOT/emrg/_stop_all.py" stop_all.py
  cp "$ROOT/bin/emrg-uninstall" emrg-uninstall
  chmod +x emrg emrgd emrg-uninstall
  # R126: rant 2026-08-13T09:44:32 — 打包强制 CRLF，不依赖 .gitattributes 在 CI
  # 检出是否生效（git blob 是 LF；工作区 CRLF 靠 checkout 转换，CI 打包若拿到
  # LF → cmd.exe 整文件串行拼接 → 安装器 "stop-emrg.cmd exit code 1"）。
  # 拷贝后统一为纯 CRLF（幂等：先归 LF 再转 CRLF），并断言纯 CRLF 才继续。
  # stop_all.py 是 .py 文件（python 解析，无 cmd.exe 换行问题），不需 CRLF。
  for f in emrg.cmd emrgd.cmd; do
    [ -f "$f" ] || continue
    python3 - "$f" <<'PY'
import sys
p = sys.argv[1]
b = open(p, 'rb').read()
b = b.replace(b'\r\n', b'\n').replace(b'\n', b'\r\n')
assert b.count(b'\r\n') == b.count(b'\n') and b.count(b'\n') > 0, f'{p} CRLF normalization failed'
open(p, 'wb').write(b)
PY
  done
)

# ── 3. source/（只读，排除 gui node_modules R14；⚠️ 只含 emrg/ 源码，不含 bin/ ——
#       启动脚本已在 bin/ 顶层，source 里再放一份是冗余（pkg 双份））──
echo "==> copying source"
(cd "$ROOT" && tar --exclude='emrg/gui/node_modules' --exclude='emrg/gui/dist' \
  --exclude='.git' --exclude='dist' --exclude='.venv' \
  --exclude='emrg/__pycache__' --exclude='emrg/**/__pycache__' --exclude='emrg/**/*.pyc' \
  -cf - emrg | (cd "$DIST/source" && tar -xf -))
touch "$DIST/source/py.typed"
# LICENSE（若存在，否则占位）
if [ -f "$ROOT/LICENSE" ]; then cp "$ROOT/LICENSE" "$DIST/source/LICENSE"; fi

# ── 4. lib/（pip --target 全量含传递依赖，R3/R43）──
echo "==> installing deps to lib/"
# Windows：bin/python.exe 是从 python-dist 复制的复制品，python313.dll 等 DLL
# 仍在 python-dist/ 根目录（Windows loader 找不到 → 启动失败 exit 127）。
# → Windows 直接用 python-dist 根目录的 exe（与 DLL 同目录）；POSIX 用 bin/python 软链。
PY_BIN="$DIST/bin/python"
if [ -e "$DIST/bin/python-dist/python.exe" ]; then
  PY_BIN="$DIST/bin/python-dist/python.exe"
elif [ -e "$DIST/bin/python-dist/python3.13.exe" ]; then
  PY_BIN="$DIST/bin/python-dist/python3.13.exe"
fi
# 宿主 2026-12-26：什么都不装 wheel 时 pip 会一路退版解释，把 jinja2 退回 2.7.3–2.6 的
# sdist，那些 setup.py 还写着 `from setuptools import Feature`（现代 setuptools 早已删掉），
# 于是 `Failed to build 'jinja2'` 让整次源码升级死在 step 4/8。实测 --only-binary :all: 在
# macOS arm64 cp313 与交叉解析 win_amd64 cp313 下五个包的 wheel 都能取到。
"$PY_BIN" -m pip install --quiet --only-binary :all: --target "$DIST/lib" \
  rich httpx pyyaml jinja2 websockets

# ── 5. assets/LICENSE/version ──
cp "$ROOT/LICENSE" "$DIST/assets/LICENSE" 2>/dev/null || echo "Apache-2.0" > "$DIST/assets/LICENSE"
# No skill-catalog.md is copied into $DIST/assets/ (issue #2809). It used to be, "so
# installed machines have it even before daemon first run" — but nothing read the copy:
# `ensure_catalog_file()` seeds the host's catalog from BASELINE_CATALOG_MD in the
# daemon's own __init__, which runs before any session. A copy no reader consults can
# only disagree with the pair the suite holds byte-equal, so there is one producer.
# If a runtime copy is ever genuinely needed, read the embedded baseline — not a
# fourth file.
"$PY_BIN" -c "import emrg,sys; sys.path.insert(0,'$DIST/source'); import emrg as e; print(e.__version__)" > "$DIST/version.txt" 2>/dev/null \
  || echo "0.4.51" > "$DIST/version.txt"

echo "==> runtime size: $(du -sh "$DIST" | cut -f1)"
echo "==> runtime built OK"
