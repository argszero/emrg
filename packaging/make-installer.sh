#!/usr/bin/env bash
# EMRG Phase 4 — platform installer wrapper (rant #12 §10/§13).
#
#   macOS:  用户级 pkg（R54/R126）。pkgbuild --install-location '/.emrg/global/install'
#           + distribution currentUserHome 域 → pkg 引擎直接装 ~/.emrg/global/install/
#           （R104: GUI EMRG.app → ~/Applications/，postinstall 复制）
#           R67: postinstall $HOME 陷阱（提权时取控制台用户真实 HOME）
#           R105: root 复制后 chown 回用户
#   Windows: Inno Setup（R55 免 UAC；R97 {%USERPROFILE} 替代 {userhome}——旧版 iscc 不识）
#            GUI win-unpacked → install/emrg-gui/（R97）
#   Linux:  AppImage（自解压归 GUI main.js §5）+ tar.gz 兜底（R83d 冒烟用）。
#           R116: 脚本负责收集 electron-builder 的 AppImage（emrg/gui/dist/*.AppImage）
#           到 dist/artifacts/（PR #391 —— 之前只产 tar.gz，Release 缺 AppImage）。
#
# Artifact naming (R103): EMRG-<ver>-macos-arm64.pkg / EMRG-<ver>-windows-x64.exe /
# EMRG-<ver>-x86_64.AppImage (no `linux`: AppImage 只面向 Linux，官方目录的检查点名这一条，
# rant 2026-09-30T11:42:41) + EMRG-<ver>-linux-x86_64.tar.gz
#
# Usage: bash packaging/make-installer.sh [darwin|linux|windows]
#   darwin: needs pkgbuild (macOS). GUI from emrg/gui/dist/mac*/EMRG.app
#   windows: needs iscc (Inno Setup 6) + GUI win-unpacked from emrg/gui/dist/win-unpacked
#   linux: tarball of runtime (AppImage built separately by electron-builder)

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DIST="$ROOT/dist"
RUNTIME="$DIST/runtime"
VERSION="$(cat "$RUNTIME/version.txt" 2>/dev/null || echo 0.4.45)"
PLATFORM="${1:-$(uname -s | tr '[:upper:]' '[:lower:]')}"

mkdir -p "$DIST/artifacts"

case "$PLATFORM" in
  darwin|macos)
    echo "==> macOS pkg (user-level, R54/R104/R105/R67)"
    # GUI 产物（electron-builder dir 输出，arch 目录 mac-arm64 或 mac-x64）
    GUI_APP="$(ls -d "$ROOT"/emrg/gui/dist/mac*/EMRG.app 2>/dev/null | head -1 || true)"
    if [ -z "$GUI_APP" ]; then
      echo "!! EMRG.app not found (run: cd emrg/gui && npm run dist first)" >&2
      exit 1
    fi
    PKG_ROOT="$(mktemp -d)"
    # R126: payload 不再套 runtime/ 层 —— 直接放 runtime 内容。
    # pkgbuild --install-location '/.emrg/global/install' + distribution currentUserHome 域
    # → pkg 引擎直接装到 ~/.emrg/global/install/（rant 2026-08-05T18:45:35）
    mkdir -p "$PKG_ROOT/payload/emrg-gui"
    cp -R "$RUNTIME/." "$PKG_ROOT/payload/"
    cp -R "$GUI_APP" "$PKG_ROOT/payload/emrg-gui/EMRG.app"
    # macOS 公证要求 pkg 内所有 Mach-O 二进制都有 Developer ID 签名 + 时间戳 +
    # hardened runtime（第 10 次构建教训：Python runtime 的 .so/dylib 未签名 →
    # notarytool Invalid statusCode 4000，12 个文件报三类错：
    #   "not signed with a valid Developer ID certificate"
    #   "does not include a secure timestamp"
    #   "does not have the hardened runtime enabled"）。
    # 对 payload 内除 EMRG.app（electron-builder 已签）外的所有 Mach-O 签名。
    # --options runtime = hardened runtime（缺它会触发第三类错误）；实测 OK。
    if [ "$(uname -s)" = "Darwin" ] && command -v codesign >/dev/null; then
      # 2026-12-24（宿主本机）：set -euo pipefail 下 grep 一个都没找到就是 1，
      # 管道整体非零 —— 脚本无声中止在「==> macOS pkg」，与下面 `if [ -n "$SIGN_ID" ]`
      # 的空值分支根本到不了。`|| true` 让「没有 Developer ID Application 身份」
      # 走到那条分支（打一行 !! 并继续 pkgbuild/productbuild —— 那两步不签名也能出 pkg）。
      SIGN_ID="$(security find-identity -v -p codesigning 2>/dev/null | grep 'Developer ID Application' | head -1 | sed -E 's/.*"([^"]+)".*/\1/' || true)"
      if [ -n "$SIGN_ID" ]; then
        echo "==> codesign runtime binaries（公证要求：Developer ID + timestamp + hardened runtime）"
        # 收集 payload 内所有 Mach-O（.so / 无扩展名可执行 / Python 解释器）
        # 排除 EMRG.app（electron-builder 已签）与"卸载 EMRG.app"（纯 bash 脚本无 Mach-O）
        find "$PKG_ROOT/payload" -path '*EMRG.app' -prune -o -path '*卸载 EMRG.app' -prune -o \
          -type f \( -name '*.so' -o -name '*.dylib' -o -name 'python*' -o -name 'emrgd' -o -name 'emrg' -o -name 'emrg-uninstall' \) \
          -exec file {} + 2>/dev/null | grep 'Mach-O' | grep -v 'for architecture' | cut -d: -f1 | sort -u | while read -r BIN; do
          # Python 解释器额外加 disable-library-validation 权限（rant 2026-08-25，
          # journal R2 scipy ILP 实测阻断）：hardened runtime + TeamID 无此权限时
          # library validation 强制生效 → pip 安装的 C 扩展（numpy/scipy/mypyc .so）
          # 全部 "mapping process and mapped file have different Team IDs" 加载失败，
          # 即使 venv 已可用。此权限是标准插件加载权限，公证接受；只加到解释器
          # 本身（.so/.dylib 不需要权限，权限在进程主二进制上生效）。
          ENT=""
          case "$(basename "$BIN")" in
            python*) ENT="--entitlements $ROOT/packaging/assets/python-entitlements.plist" ;;
          esac
          codesign --force --timestamp --options runtime $ENT --sign "$SIGN_ID" "$BIN" 2>/dev/null && echo "    ✓ $(basename "$BIN")" || echo "    ✗ 跳过 $(basename "$BIN")"
        done
        # fail-loud：签名后断言 python 解释器确实带 disable-library-validation，
        # 防止权限丢失/路径变化导致回归（防 journal 式 C 扩展加载失败）。
        PY_BIN="$(find "$PKG_ROOT/payload" -path '*EMRG.app' -prune -o -type f -name 'python3.1[0-9]' -print 2>/dev/null | head -1)"
        if [ -n "$PY_BIN" ] && ! codesign -d --entitlements - "$PY_BIN" 2>/dev/null | grep -q disable-library-validation; then
          echo "::error::bundled python missing disable-library-validation entitlement: $PY_BIN" >&2
          exit 1
        fi
      else
        echo "!! 未找到 Developer ID Application 身份，跳过 runtime codesign（公证可能失败）" >&2
      fi
    fi
    # 生成"卸载 EMRG.app"（R30/R31/R102：bash 包装调 emrg-uninstall + 删主 GUI + 提示拖废纸篓）
    UNINSTALL_APP="$PKG_ROOT/payload/emrg-gui/卸载 EMRG.app"
    mkdir -p "$UNINSTALL_APP/Contents/MacOS"
    cat > "$UNINSTALL_APP/Contents/Info.plist" <<'EOF'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleExecutable</key><string>uninstall</string>
  <key>CFBundleIdentifier</key><string>com.argszero.emrg.uninstall</string>
  <key>CFBundleName</key><string>卸载 EMRG</string>
  <key>CFBundlePackageType</key><string>APPL</string>
  <key>LSMinimumSystemVersion</key><string>11.0</string>
</dict>
</plist>
EOF
    cat > "$UNINSTALL_APP/Contents/MacOS/uninstall" <<'EOF'
#!/bin/bash
# 卸载 EMRG（R30/R31/R102）——bash 包装，双击运行
# 调统一卸载脚本 emrg-uninstall（R58）→ 删主 GUI → 提示拖本 app 进废纸篓
set +e
USER="$(stat -f "%Su" /dev/console 2>/dev/null || echo "$USER")"
HOME_DIR="$(dscl . -read "/Users/$USER" NFSHomeDirectory 2>/dev/null | awk '{print $2}')"
[ -z "$HOME_DIR" ] && HOME_DIR="$HOME"
UNINST="$HOME_DIR/.emrg/global/install/bin/emrg-uninstall"
if [ -x "$UNINST" ]; then
  # R15：卸载脚本需自设 PYTHONPATH
  export PYTHONPATH="$HOME_DIR/.emrg/global/install/source:$HOME_DIR/.emrg/global/install/lib"
  "$UNINST" 2>&1
fi
# R102：删主 GUI（未运行时可直接删）
rm -rf "$HOME_DIR/Applications/EMRG.app" 2>/dev/null
osascript -e 'display dialog "EMRG 已卸载。请将「卸载 EMRG」图标拖入废纸篓以完成删除。" buttons {"好"} default button 1' 2>/dev/null || \
  echo "EMRG 已卸载。请将「卸载 EMRG」图标拖入废纸篓。"
exit 0
EOF
    chmod +x "$UNINSTALL_APP/Contents/MacOS/uninstall"
    mkdir -p "$PKG_ROOT/scripts"
    cat > "$PKG_ROOT/scripts/postinstall" <<'EOF'
#!/bin/bash
# R126: pkg 引擎已把 payload 直接装到用户 home（currentUserHome 域），
# postinstall 不再从 /tmp 复制（旧实现依赖构建机路径 /tmp/emrg-payload，
# 用户机不存在 → 空安装；pkgbuild 未指定 --install-location → 默认装系统宗卷）。
# R67: GUI 安装器可能提权（$HOME=/var/root）→ 取控制台用户真实 HOME
USER="$(stat -f "%Su" /dev/console 2>/dev/null || echo "$USER")"
[ -z "$USER" ] && USER="$(whoami)"
HOME_DIR="$(dscl . -read "/Users/$USER" NFSHomeDirectory 2>/dev/null | awk '{print $2}')"
[ -z "$HOME_DIR" ] && HOME_DIR="$HOME"
# $2 = 安装器传入的真实安装位置（currentUserHome 域下 = <home>/.emrg/global/install）
INSTALL_DEST="${2:-$HOME_DIR/.emrg/global/install}"
# R105: root 复制 → chown 回用户（否则用户无法更新 install/）
chown -R "$USER":staff "$HOME_DIR/.emrg/global" 2>/dev/null || true
# ② GUI EMRG.app → ~/Applications/（R104）
# 落点不由 postinstall 决定：pkg 的 install-location 说了算；而组件里的 <relocate>
# 能让 PackageKit 按 LaunchServices 把 bundle 装到别处（跑过 electron-builder 的机器上
# 就是源码树的 emrg/gui/dist/mac-*/EMRG.app），此时 $INSTALL_DEST 里没有 EMRG.app。
# 旧版这里只是跳过 —— 安装器照样退出 0 并写回执，宿主事后只看见"应用不见了"
# （issue #2806）。make-installer.sh 已把 BundleIsRelocatable 关掉；这里再兜一道。
GUI_MISSING=""
if [ -d "$INSTALL_DEST/emrg-gui/EMRG.app" ]; then
  mkdir -p "$HOME_DIR/Applications"
  cp -R "$INSTALL_DEST/emrg-gui/EMRG.app" "$HOME_DIR/Applications/"
  chown -R "$USER":staff "$HOME_DIR/Applications/EMRG.app" 2>/dev/null || true
else
  GUI_MISSING="$INSTALL_DEST/emrg-gui/EMRG.app"
fi
# ③ 卸载 EMRG.app（R30：pkg 无原生卸载器，放置卸载 app）
if [ -d "$INSTALL_DEST/emrg-gui/卸载 EMRG.app" ]; then
  cp -R "$INSTALL_DEST/emrg-gui/卸载 EMRG.app" "$HOME_DIR/Applications/"
  chown -R "$USER":staff "$HOME_DIR/Applications/卸载 EMRG.app" 2>/dev/null || true
fi
# ④ PATH anchor（R127/R19：安装后 emrg 命令可用 —— rant 2026-08-05T18:45:35 验收项）。
# anchor 标记与 bin/emrg-uninstall clean_environment() 的 PATH_ANCHOR_START/END 完全一致，
# 卸载时按同标记清理（Windows 用 HKCU PATH，Linux AppImage 用 ~/.local/bin 软链，macOS 用 rc）。
# 幂等：任一 rc 已含 anchor 则跳过；写所有存在的 rc（zsh 默认 + bash 兼容），无 rc 兜底建 ~/.zshrc。
ANCHOR_START="# >>> EMRG PATH >>>"
ANCHOR_END="# <<< EMRG PATH <<<"
if ! grep -qsF "$ANCHOR_START" "$HOME_DIR/.zshrc" "$HOME_DIR/.bash_profile" "$HOME_DIR/.bashrc" "$HOME_DIR/.profile" 2>/dev/null; then
  for RC in "$HOME_DIR/.zshrc" "$HOME_DIR/.bash_profile" "$HOME_DIR/.bashrc" "$HOME_DIR/.profile"; do
    [ -f "$RC" ] || continue
    printf '\n%s\nexport PATH="$HOME/.emrg/global/install/bin:$PATH"\n%s\n' "$ANCHOR_START" "$ANCHOR_END" >> "$RC"
    chown "$USER":staff "$RC" 2>/dev/null || true
  done
  if [ ! -f "$HOME_DIR/.zshrc" ]; then
    printf '\n%s\nexport PATH="$HOME/.emrg/global/install/bin:$PATH"\n%s\n' "$ANCHOR_START" "$ANCHOR_END" >> "$HOME_DIR/.zshrc"
    chown "$USER":staff "$HOME_DIR/.zshrc" 2>/dev/null || true
  fi
fi
# 缺件即失败：安装器报"成功"是宿主唯一的读数，静默跳过就是让它说错话。
if [ -n "$GUI_MISSING" ]; then
  echo "EMRG: the GUI bundle never arrived: $GUI_MISSING does not exist after the payload was installed." >&2
  echo "EMRG: a component marked relocatable lets PackageKit install its bundle wherever LaunchServices" >&2
  echo "EMRG: points - look for 'relocated to' lines in /var/log/install.log. This install is incomplete." >&2
  exit 1
fi
exit 0
EOF
    chmod +x "$PKG_ROOT/scripts/postinstall"
    # 组件包：--install-location '/.emrg/global/install'（currentUserHome 域下相对 home 锚点，
    # 解析为 ~/.emrg/global/install/，不再落到系统宗卷 /）
    # ⛔ 每个 bundle 必须在 component plist 里标成不可重定位。pkgbuild 从 payload 推断
    # 组件时为每个 .app 写 BundleIsRelocatable=true，组件 PackageInfo 里就出现
    # `<relocate><bundle id="…"/></relocate>` —— 那正是 PackageKit 覆盖 install-location
    # 的依据：跑过 electron-builder 的机器上 GUI 被装进源码树的
    # emrg/gui/dist/mac-*/EMRG.app，install 树两个月没收到件（issue #2806）。
    # pkgbuild 没有关掉它的开关（连 --help 都不认），所以关在它自己的 component plist 上。
    pkgbuild --analyze --root "$PKG_ROOT/payload" "$PKG_ROOT/components.plist"
    python3 "$ROOT/scripts/check-pkg-relocation.py" \
      --disarm-component-plist "$PKG_ROOT/components.plist"
    pkgbuild --root "$PKG_ROOT/payload" --scripts "$PKG_ROOT/scripts" \
      --component-plist "$PKG_ROOT/components.plist" \
      --identifier "com.argszero.emrg" --version "$VERSION" \
      --install-location '/.emrg/global/install' \
      "$PKG_ROOT/EMRG-component.pkg"
    # 验收读的是组件包自己说的话，不是"我传了参数"：脚本以 2 退出（没读到）同样中止，
    # set -e 把两者都变成构建失败。
    python3 "$ROOT/scripts/check-pkg-relocation.py" "$PKG_ROOT/EMRG-component.pkg"
    # distribution：仅当前用户 home 域（enable_currentUserHome=true, localSystem=false）
    # → 安装器显示"仅当前用户"，装到 ~/.emrg/global/install/，不要求系统卷权限
    cat > "$PKG_ROOT/distribution.xml" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<installer-gui-script minSpecVersion="1">
  <domains enable_currentUserHome="true" enable_localSystem="false"/>
  <options customize="never" require-scripts="true"/>
  <choices-outline><line choice="default"/></choices-outline>
  <choice id="default" visible="false"><pkg-ref id="com.argszero.emrg"/></choice>
  <pkg-ref id="com.argszero.emrg" version="$VERSION" onConclusion="none">EMRG-component.pkg</pkg-ref>
</installer-gui-script>
EOF
    productbuild --distribution "$PKG_ROOT/distribution.xml" --package-path "$PKG_ROOT" \
      "$DIST/artifacts/EMRG-$VERSION-macos-$(uname -m).pkg"
    rm -rf "$PKG_ROOT"
    ;;

  linux)
    echo "==> Linux tar.gz + AppImage + .run (AppImage built by electron-builder, collected R116)"
    tar -czf "$DIST/artifacts/EMRG-$VERSION-linux-$(uname -m).tar.gz" -C "$(dirname "$RUNTIME")" runtime
    # R116: 收集 electron-builder 产出的 AppImage（emrg/gui/dist/*.AppImage）到
    # dist/artifacts/ —— 之前只生成 tar.gz，release 缺 linux AppImage（rant #13 Step 5）。
    # electron-builder 命名：<productName>-<version>-<arch>.AppImage（x86_64 / arm64）。
    # 我们复制过去的名字**不含 `linux`**（rant 2026-09-30T11:42:41）：AppImage 本就只面向
    # Linux，官方目录的自动检查按名字判这条 —— `EMRG-0.3.5-linux-x86_64.AppImage` 被点名
    # 应为 `EMRG-0.3.5-x86_64.AppImage`。.tar.gz / .run 保留该中缀（那条规则只针对
    # AppImage），名字由 tests/test_appimage_naming.py 按本行**执行**的结果钉住。
    APPIMAGE="$(ls "$ROOT"/emrg/gui/dist/*.AppImage 2>/dev/null | head -1 || true)"
    if [ -n "$APPIMAGE" ]; then
      cp "$APPIMAGE" "$DIST/artifacts/EMRG-$VERSION-$(uname -m).AppImage"
      echo "==> AppImage collected: $(basename "$APPIMAGE")"
      # 更新信息 + `.zsync`（rant 2026-09-30T11:42:41 要求 2）：electron-builder 产出的
      # AppImage 里没有更新信息，官方目录的自动检查因此点名第二条告警。修法是上游对
      # electron-builder 给出的唯一那条路 —— 用 AppImage 自己的 `--appimage-extract`
      # 解成 AppDir，再用 `appimagetool -u` 重新封装（内嵌与 `.zsync` 是同一次封装的
      # 两个产物，`.zsync` 必然对应最终字节）。细节与「工具缺席即失败」的理由写在
      # packaging/make-appimage-updatable.sh 里。
      #
      # 刻意**没有**开在收集成功就一定有 AppImage 的那条老路上：`.zsync` 是发布资产，
      # 而资产清单由 actions/upload-artifact 的 path 列表决定，那里也必须出现 `*.zsync`
      # （见 .github/workflows/build-release.yml），两处由 tests/test_appimage_update_info.py
      # 按**执行结果**钉在一起。
      COLLECTED="$DIST/artifacts/EMRG-$VERSION-$(uname -m).AppImage"
      bash "$ROOT/packaging/make-appimage-updatable.sh" \
        "$COLLECTED" "$DIST/artifacts" "$(basename "$COLLECTED")"
    else
      echo "!! AppImage not found in emrg/gui/dist — Linux release 缺 AppImage（有 tar.gz 兜底）" >&2
    fi
    # .run 自解压离线安装器（rant 2026-08-17T10:16:54）：Linux 无头服务器
    # SSH/无桌面/普通用户场景一键安装。payload = 同一 runtime/ 目录，零网络。
    bash "$ROOT/packaging/make-run-installer.sh"
    ;;

  windows|win32|mingw*|msys*)
    echo "==> Windows Inno Setup (R55/R87/R97)"
    ISCC="${ISCC:-iscc}"
    if ! command -v "$ISCC" >/dev/null 2>&1; then
      echo "!! iscc (Inno Setup 6) not found — set ISCC path or install" >&2
      exit 1
    fi
    WIN_UNPACKED="$ROOT/emrg/gui/dist/win-unpacked"
    if [ ! -d "$WIN_UNPACKED" ]; then
      echo "!! win-unpacked not found (run: cd emrg/gui && npm run dist first)" >&2
      exit 1
    fi
    # 组装 Inno payload：runtime + GUI → staging（Inno 安装到 %USERPROFILE%\.emrg\global\install）
    STAGE="$(mktemp -d)"
    # R98：iscc 是 Windows 原生程序，读不懂 Git Bash POSIX 路径（/d/a/emrg/...）
    # → cygpath -m 转 Windows 路径（正斜杠，iscc 可读；cygpath 仅 Git Bash 有，兜底保持原样）
    if command -v cygpath >/dev/null 2>&1; then
      ROOT_WIN="$(cygpath -m "$ROOT")"
      DIST_WIN="$(cygpath -m "$DIST")"
      STAGE_WIN="$(cygpath -m "$STAGE")"
    else
      ROOT_WIN="$ROOT"; DIST_WIN="$DIST"; STAGE_WIN="$STAGE"
    fi
    mkdir -p "$STAGE/payload"
    cp -R "$RUNTIME/." "$STAGE/payload/"
    mkdir -p "$STAGE/payload/emrg-gui"
    cp -R "$WIN_UNPACKED" "$STAGE/payload/emrg-gui/EMRG"
    cat > "$STAGE/emrg.iss" <<EOF
; EMRG Inno Setup script — user-level install (R55: PrivilegesRequired=lowest)
; R97: {userhome} 需 Inno 6.1+（runner 5.x 编译失败）→ 用 {%USERPROFILE}（全版本支持，与 Registry 段一致）
#define MyAppName "EMRG"
#define MyAppVersion "$VERSION"
#define MyAppId "com.argszero.emrg"
[Setup]
AppId={#MyAppId}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
DefaultDirName={%USERPROFILE}\\.emrg\\global\\install
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
; R118: ChangesEnvironment=yes — 写 HKCU\Environment\Path 后广播 WM_SETTINGCHANGE，
; 否则 explorer 不刷新环境变量缓存，新开 cmd 也看不到更新后的 PATH（rant 2026-08-05T14:28:02）
ChangesEnvironment=yes
DisableProgramGroupPage=yes
; R125: CloseApplications=no — Inno Restart Manager (CloseApplications=yes default) 会误报
; 任何占用 install 目录文件的非 EMRG 进程（sh/vim/explorer/Defender）弹 "unable to automatically
; close all applications" 选择框，且 Try again 反复失败；EMRG 进程关闭由 R130 stop_all.py 精确负责
CloseApplications=no
OutputDir=$DIST_WIN/artifacts
OutputBaseFilename=EMRG-$VERSION-windows-x64
SetupIconFile=$ROOT_WIN/packaging/assets/icon.ico
UninstallDisplayIcon={app}\\bin\\emrg.cmd
; R131: exe 版本资源不得为空（rant 2026-09-30T11:43:44）。缺这四项时「属性 → 详细信息」
; 里公司/产品/说明全空，产物看起来是个匿名自解压包 —— 那是 Defender 判
; Trojan:Win32/Sabsik.FL.A!ml 的诱因之一（WDSI 申诉 f9954caf…，2026-09-30 已撤销），
; 也是 SignPath Foundation 对签名产物的硬性要求。唯一能证明「元数据真进了产物」的
; 检查在 .github/workflows/test.yml 的 iscc 之后：它读编译出的 exe，不是读本文件。
; VersionInfoVersion 是这四项里唯一**只收纯数字**的（Inno 要求 x.y.z.w，每段 0–65535）。
; 裸写 {#MyAppVersion} 只在版本恰好是数字加点的形式时合法：CI 冒烟步骤用
; VERSION=0.0.0-smoke 渲染，iscc 直接报 VersionInfoVersion is invalid 中止
; （实测 GitHub run 36672826484 的 test-windows 因此红 —— 冒烟步骤用的就是
; 非数字版本，这正是它该拦住的情形）。
; 所以这里**推导**出一个数字四元组：取前四段数字，缺的补 0，非数字后缀丢弃；
; 任何版本字串都能渲染出合法值，而值仍全部来自构建期变量，不手写死值。
VersionInfoCompany=argszero
VersionInfoProductName={#MyAppName}
VersionInfoDescription=EMRG - self-evolving AI agent (Windows installer)
VersionInfoVersion=$(printf '%s.0.0.0.0' "${VERSION}" | awk -F'[.]' '{printf "%d.%d.%d.%d", ($1+0)%65536, ($2+0)%65536, ($3+0)%65536, ($4+0)%65536}')
Compression=lzma2
SolidCompression=yes
[Files]
Source: "$STAGE_WIN/payload\\*"; DestDir: "{app}"; Flags: recursesubdirs createallsubdirs ignoreversion
; R130: dontcopy — 供 [Code] PrepareToInstall 在覆盖文件前 ExtractTemporaryFile 取出
; bin\stop_all.py 并用 runtime python 执行（升级安装前优雅关闭 GUI/TUI/daemon/bundled
; git，rant 2026-08-17T10:32:27：停止逻辑全部收敛到 Python，stop-emrg.cmd 已删除）。
; stop_all.py 是纯标准库单文件（emrg/_stop_all.py 的副本），不依赖 emrg 包可导入。
; 正常安装时该文件仍由上方通配符装入 {app}\bin\stop_all.py。
Source: "$STAGE_WIN/payload\\bin\\stop_all.py"; DestDir: "{tmp}"; Flags: dontcopy
[Icons]
Name: "{userprograms}\\EMRG"; Filename: "{app}\\emrg-gui\\EMRG\\EMRG.exe"; IconFilename: "{app}\\emrg-gui\\EMRG\\EMRG.exe"
[Run]
; 宿主 2026-12-15：装完打开 GUI。界面里的「立即升级」是 /VERYSILENT 静默安装，旧进程
; 已由 PrepareToInstall 的 stop_all.py 关掉，装完不拉起新版本的话宿主面前什么都不剩。
; 不带 skipifsilent —— 静默安装正是要它执行的那一次；nowait 让安装器自己退出，
; 新 GUI 由这一步起的新进程接管（它再去拉起新 daemon）。
Filename: "{app}\\emrg-gui\\EMRG\\EMRG.exe"; Description: "Launch EMRG"; Flags: nowait
[UninstallRun]
Filename: "{app}\\bin\\python.exe"; Parameters: "{app}\\bin\\emrg-uninstall"; Flags: runhidden
[UninstallDelete]
; R121: emrg-uninstall 脚本退出后（python.exe 已退出，无文件锁），强制删除
; {app}（global/install/）— 兜底卸载彻底（rant 2026-08-05T15:35:17）
Type: filesandordirs; Name: "{app}"
[Code]
{ R120: HWND_BROADCAST 为 iscc 预定义常量（Compiler.ScriptFunc.pas RegisterConst），
  显式定义会报 Duplicate identifier 'HWND_BROADCAST'（v0.2.2 CI 二次失败）。
  WM_SETTINGCHANGE / SMTO_ABORTIFHUNG 未预置，需保留 const 定义。 }
const
  WM_SETTINGCHANGE = 26;        { \$001A }
  SMTO_ABORTIFHUNG = 2;         { \$0002 }

{ R122: WPARAM/LPARAM 类型在 Inno Setup 6.7.2+ 才加入 iscc 预置
  （issrc commit 27bce18660, 2025-12-27）；runner windows-2025 为 6.7.1 →
  Unknown type 'WPARAM'（v0.2.2 CI 三次失败）。改用 DWORD（6.7.1 已注册
  = LongWord）。iscc 生成 32 位安装器，WPARAM/LPARAM 在 32 位下即 4 字节，
  与 DWORD 完全兼容。 }
function SendMessageTimeout(hWnd: HWND; Msg: UINT; wParam: DWORD; lParam: DWORD;
  fuFlags: UINT; uTimeout: UINT; var lpdwResult: DWORD): BOOL;
  external 'SendMessageTimeoutW@user32.dll stdcall';

{ R119: PATH 段精确匹配（大小写不敏感，段边界防 C:\Users 与 c:\users 误判） }
function PathHasSegment(const PathEnv, Segment: string): Boolean;
begin
  Result := Pos(';' + UpperCase(Segment) + ';', ';' + UpperCase(PathEnv) + ';') > 0;
end;

{ R119: 从 PATH 中移除指定段，保留其余段与相对顺序 }
function PathRemoveSegment(const PathEnv, Segment: string): string;
var
  i, StartPos: Integer;
  Part: string;
begin
  Result := '';
  StartPos := 1;
  for i := 1 to Length(PathEnv) + 1 do
  begin
    if (i > Length(PathEnv)) or (PathEnv[i] = ';') then
    begin
      Part := Copy(PathEnv, StartPos, i - StartPos);
      if (Part <> '') and (CompareText(Part, Segment) <> 0) then
      begin
        if Result <> '' then
          Result := Result + ';';
        Result := Result + Part;
      end;
      StartPos := i + 1;
    end;
  end;
end;

procedure BroadcastEnvironmentChange;
var
  Dummy: DWORD;
begin
  SendMessageTimeout(HWND_BROADCAST, WM_SETTINGCHANGE, 0, 0,
    SMTO_ABORTIFHUNG, 5000, Dummy);
end;

// R123: 以下注释用 // 行注释（Inno Pascal 块注释 { } 不支持嵌套，
// 内含 {app}/{olddata} 的 } 会提前终止注释块 → Syntax error，v0.2.2 CI 四次失败）。
// R119: 安装后把 {app}\bin 加入 HKCU 用户 PATH。
//   旧实现（R27 [Registry]{olddata} + NeedsPath）缺陷：
//   1. NeedsPath 用未展开的字面 %USERPROFILE%\... 与已展开的 GetEnv('Path')
//      比较 → 永不匹配 → 重复安装 PATH 段累积；
//   2. ValueData 写死 %USERPROFILE%\...\bin → 用户自定义安装目录时 PATH 指向错误；
//   3. {olddata} 依赖值已存在，HKCU Path 缺失（Server/精简镜像）时行为不确定。
//   R119 改 [Code] 显式读写：展开 {app}\bin 真实路径 + 段边界去重 + 值缺失时创建。
procedure AddBinDirToPath;
var
  BinPath, OldPath, NewPath: string;
begin
  BinPath := ExpandConstant('{app}\bin');
  if RegQueryStringValue(HKCU, 'Environment', 'Path', OldPath) then
  begin
    if PathHasSegment(OldPath, BinPath) then
      Exit;
    NewPath := BinPath + ';' + OldPath;
  end
  else
    NewPath := BinPath;
  RegWriteExpandStringValue(HKCU, 'Environment', 'Path', NewPath);
  BroadcastEnvironmentChange;
end;

// R119: 卸载后从 HKCU 用户 PATH 移除 {app}\bin
procedure RemoveBinDirFromPath;
var
  BinPath, PathEnv: string;
begin
  BinPath := ExpandConstant('{app}\bin');
  if not RegQueryStringValue(HKCU, 'Environment', 'Path', PathEnv) then
    Exit;
  if not PathHasSegment(PathEnv, BinPath) then
    Exit;
  PathEnv := PathRemoveSegment(PathEnv, BinPath);
  RegWriteExpandStringValue(HKCU, 'Environment', 'Path', PathEnv);
  BroadcastEnvironmentChange;
end;

// R131: 安装后写 {app}\bin\pyvenv.cfg（rant 2026-08-24T21:46:53，#966 的
// Windows 后续）。bin\python.exe / python3.exe 是 python-dist 解释器的复制品，
// 需要同目录 pyvenv.cfg 才能定位标准库（CPython 在 exe 所在目录查找
// pyvenv.cfg，home 指向 python-dist）。home 必须为绝对路径——相对路径实测
// Fatal Python error: Failed to import encodings（venv 内 python 无法定位
// 标准库，任务无法安装科研依赖）。pyvenv.cfg 不在 payload 里（build-runtime
// 不生成），由安装器 ssPostInstall 写入；升级安装覆盖同内容，幂等；
// 卸载由 [UninstallDelete] 连同 {app} 一起删除。
procedure WritePyvenvCfg;
var
  CfgPath: string;
  CfgContent: AnsiString;
begin
  CfgPath := ExpandConstant('{app}\bin\pyvenv.cfg');
  CfgContent := 'home = ' + ExpandConstant('{app}\bin\python-dist') + #13#10;
  SaveStringToFile(CfgPath, CfgContent, False);
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep = ssPostInstall then
  begin
    WritePyvenvCfg;
    AddBinDirToPath;
  end;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
begin
  if CurUninstallStep = usPostUninstall then
    RemoveBinDirFromPath;
end;

// R130: 升级安装前优雅关闭运行中的 EMRG 进程（rant 2026-08-10T08:50:44 起，
// 2026-08-17T10:32:27 收敛：stop-emrg.cmd 删除，全部停止逻辑进 emrg/_stop_all.py）——
// Inno CloseApplications 看不到无窗口的 pythonw daemon（emrgd.cmd → pythonw.exe
// -m emrg.server 常驻锁文件），覆盖 ~/.emrg\global\install 时卡在"停止已有进程"。
// PrepareToInstall 在安装开始前用 runtime 的 python 运行 bin\stop_all.py：
// ws 协议关闭 daemon（固定端口 56031 + emrgd.token）→ 命令行扫描 -m emrg.server
// 兜底 → taskkill /F、taskkill EMRG.exe 优雅→/F、CIM 命令行过滤 TUI、
// install\git\ 前缀连坐强杀 bundled git、verify 残留检查（emrgd.pid 已废弃，
// rant 2026-08-21T16:45:06：固定端口为存活 ground truth）；
// 有残留 exit 1（脚本打印残留清单）→ 中止安装。干净安装（无旧 install）直接跳过。
// {app} 是旧版安装目录——不能依赖旧版 emrg 命令（可能无 stop 子命令），所以用
// 单文件脚本 + runtime python（{app}\bin\python-dist\python.exe，R90 布局，
// 与 DLL 同目录；回退 python3.13.exe，与 emrg.cmd 探测链一致）。
// 返回非空字符串 = 中止安装并显示该消息（宁可中止也不卡死）。
// 重定向必须经 {cmd}（cmd.exe）——CreateProcess 不解释 > 重定向，直接 Exec
// python.exe 会把 ">" "log" 2>&1 当脚本参数静默吞掉（R125 日志展示失效）。
function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  ResultCode: Integer;
  PythonExe: string;
  StopScript: string;
  LogFile: string;
  LogText: AnsiString;
begin
  Result := '';
  // 干净安装：{app} 尚不存在或旧版无 python-dist 布局 → 无进程需停止
  PythonExe := ExpandConstant('{app}\bin\python-dist\python.exe');
  if not FileExists(PythonExe) then
    PythonExe := ExpandConstant('{app}\bin\python-dist\python3.13.exe');
  if not FileExists(PythonExe) then
    Exit;
  ExtractTemporaryFile('stop_all.py');
  StopScript := ExpandConstant('{tmp}\stop_all.py');
  // R125: rant 2026-08-13T09:24:37 — 输出重定向到日志，失败时直接展示日志内容
  // （列出杀不掉的进程），宿主不再需要手动跑诊断。
  // cmd 引号嵌套：外层 /c "..."，内层脚本路径用双引号包裹，重定向在外、
  // 仍在内层引号外（SW_HIDE 隐藏窗口后 stdout/stderr 经 > log 2>&1 落盘）。
  // -I（isolated mode，v0.2.50 引入）已移除（rants 2026-08-18T21:13:03 / 21:14:16）：
  // python-build-standalone 定位 stdlib 依赖目录结构 / ._pth 机制，-I 忽略之 →
  // v0.2.50 Windows 安装 "Failed to import encodings" 启动即崩（连 stop_all.log 都没有）。
  // -I 防的"自锁"假设已被证伪：stop_all 的 excluded-chain 已排除自身 + 祖先进程链
  // （从不杀自己），#847 self-held 归属已处理自身锁，且 stop_all 纯标准库从不加载
  // websockets。恢复 v0.2.49 的 "{PythonExe}" "{StopScript}"，无需任何替代 flag。
  LogFile := ExpandConstant('{tmp}\stop_all.log');
  // rant 2026-08-19T00:44:52 — 安装器韧性：旧版 runtime python 可能已被早期失败安装
  // （v0.2.49/v0.2.50 的 -I 事故）损坏，启动即崩 "Failed to import encodings"（连
  // stop_all.log 都没有）→ 用坏 python 跑 stop_all 必然失败 → 升级安装被硬中止。
  // 宿主实测：删除旧 install\bin 后走"干净安装"分支即成功 —— v0.2.51 包本身完好，
  // 脆弱点在升级路径。修复：跑 stop_all 前先健康检查旧 python 能否启动
  // （-c "import encodings, sys"，python-build-standalone 启动即加载 encodings），
  // 启动失败 → 跳过 stop_all 继续安装（宁可旧进程锁文件让安装器报 DeleteFile、
  // 可重试可重启恢复，也不能因坏 python 卡死升级）。健康检查与 stop_all 同款：
  // 经 {cmd} 重定向到日志，失败信息进日志 + Setup log。
  if Exec(ExpandConstant('{cmd}'), '/c ""' + PythonExe + '" -c "import encodings, sys" > "' + LogFile + '" 2>&1"', '', SW_HIDE, ewWaitUntilTerminated, ResultCode) then
  begin
    if ResultCode <> 0 then
    begin
      LogText := '';
      if FileExists(LogFile) then
        LoadStringFromFile(LogFile, LogText);
      Log('PrepareToInstall: old runtime python failed health check (exit ' + IntToStr(ResultCode) + '), skipping stop_all and continuing install. ' + LogText);
      Exit;
    end;
  end
  else
  begin
    Log('PrepareToInstall: could not run old runtime python health check, skipping stop_all and continuing install.');
    Exit;
  end;
  // 健康检查通过：旧 python 可启动 → 正常跑 stop_all（保留现有逻辑）
  if Exec(ExpandConstant('{cmd}'), '/c ""' + PythonExe + '" "' + StopScript + '" > "' + LogFile + '" 2>&1"', '', SW_HIDE, ewWaitUntilTerminated, ResultCode) then
  begin
    if ResultCode <> 0 then
    begin
      LogText := '';
      // LoadStringFromFile 的 Inno Pascal Script 签名是
      // function LoadStringFromFile(const FileName: String; var S: AnsiString): Boolean;
      // （6.7.1 → 7.x 全版本一致，见 issrc Shared.ScriptFunc.pas）——不存在单参数
      // 字符串返回形式！v0.2.30 Build Release 31661378619 因此编译失败
      // （iscc "Invalid number of parameters"，Test CI 不编译 .iss 未拦住）。
      // 正确用法：out-param 写入 LogText，返回 Boolean 表示成功。
      // 注意：本注释位于未加引号 heredoc 内，禁用反引号与命令替换语法
      // （iscc compile gate 实证捕获），以免破坏 .iss 渲染。
      if FileExists(LogFile) then
        LoadStringFromFile(LogFile, LogText);
      if Length(LogText) > 2000 then
        LogText := Copy(LogText, 1, 2000);
      if LogText <> '' then
        Result := 'EMRG could not stop all running processes (emrg stop exit code ' + IntToStr(ResultCode) + '). Details from the stop script:' + #13#10 + #13#10 + LogText + #13#10 + #13#10 + 'Please close EMRG (GUI/TUI) and retry the install, or restart the computer and retry (a helper process such as the bundled Git may still hold a file lock).'
      else
        Result := 'EMRG could not stop all running processes (emrg stop exit code ' + IntToStr(ResultCode) + '). Please close EMRG (GUI/TUI) and retry the install, or restart the computer and retry (a helper process such as the bundled Git may still hold a file lock).';
    end;
  end
  else
    Result := 'EMRG could not run the process-stop script (stop_all.py). Please close EMRG (GUI/TUI) and retry the install, or restart the computer and retry.';
end;
EOF
    # Windows 路径转义（iscc 需要 Windows 路径，但在 bash/msys 下用当前路径）
    echo "    iscc version: $("$ISCC" /? 2>&1 | head -1)"
    "$ISCC" "$STAGE/emrg.iss" >/dev/null
    # 宿主 2026-12-23：GUI 的「下载 → 升级到 vX」按序停掉进程树、把这份 payload 解压回
    # {app}、再重启 GUI —— 不再起升级会话。zip 的内容就是上面 [Files] 那棵目录树
    # （runtime + emrg-gui/EMRG），解压到 install 目录即一个新版本。
    FILES_ZIP="$DIST/artifacts/EMRG-$VERSION-windows-x64-files.zip"
    if command -v cygpath >/dev/null 2>&1; then
      FILES_ZIP_WIN="$(cygpath -m "$FILES_ZIP")"
    else
      FILES_ZIP_WIN="$FILES_ZIP"
    fi
    powershell -NoProfile -Command "Compress-Archive -Force -Path '$STAGE_WIN/payload/*' -DestinationPath '$FILES_ZIP_WIN'"
    test -s "$FILES_ZIP"
    rm -rf "$STAGE"
    ;;

  *)
    echo "!! unknown platform $PLATFORM" >&2; exit 1 ;;
esac

echo "==> artifacts:"
ls -lh "$DIST/artifacts/"
