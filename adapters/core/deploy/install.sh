#!/usr/bin/env bash
# =============================================================================
# Jarvis 适配器一键安装（Linux）
#
# 用法：
#   sudo ./install.sh                              交互式（全部默认值）
#   sudo ./install.sh --prefix /opt/jarvis-adapter --user Jarvis
#   sudo ./install.sh --platform telegram          只装某个平台的依赖
#   sudo ./install.sh --platform qq,telegram       装多个
#   sudo ./install.sh --platform all               全部内置插件
#
# 参数：
#   --prefix DIR     安装根目录            默认 /opt/jarvis-adapter
#   --user NAME      运行用户              默认 Jarvis
#   --etc-dir DIR    配置目录              默认 /etc/jarvis-adapter
#   --state-dir DIR  状态/日志目录          默认 /var/lib/jarvis-adapter
#   --unit-dir DIR   systemd unit 目录      默认 /etc/systemd/system
#   --platform P     额外依赖的平台，逗号分隔（qq / telegram / discord / wecom / ilink / all）
#   --python BIN     用什么 Python 建 venv   默认 python3
#   --skip-deps      跳过 pip install（离线演练 / CI 用）
#   -h, --help       显示这段帮助
#
# 设计原则：
#
#   * 幂等。重复跑不报错、不覆盖已有配置。
#     运维重装代码时最怕两件事：配置被冲掉、服务被意外重启。
#     这个脚本对两者都做了防护（配置存在就跳过；不 enable 不 start）。
#
#   * 不自动 enable/start。装完只打印下一步指令。
#     「装」和「上生产」是两件事：装完还没填 bot_token，
#     起来只会刷一屏 401 连接失败，排查成本比多敲两行命令高得多。
#
#   * 失败就停（set -e），但不做破坏性清理。
#     半装状态比装失败更麻烦。每一步都「先检查再写」。
#
#   * --etc-dir / --state-dir / --unit-dir 是为了能在临时目录里演练安装
#     （CI、容器镜像构建、上线前彩排）。缺省值就是生产路径。
# =============================================================================
set -euo pipefail

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------
readonly SCRIPT_NAME="$(basename -- "${BASH_SOURCE[0]}")"
readonly SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
# deploy/ 的父目录就是适配器源码根（adapters/core）
readonly SRC_ROOT="$(cd -- "$SCRIPT_DIR/.." && pwd)"

readonly SVC_NAME="jarvis-adapter"
readonly PY_MIN_MAJOR=3
readonly PY_MIN_MINOR=11

PREFIX="/opt/jarvis-adapter"
RUN_USER="Jarvis"
ETC_DIR="/etc/jarvis-adapter"
STATE_DIR="/var/lib/jarvis-adapter"
UNIT_DIR="/etc/systemd/system"
PLATFORMS=""
PYTHON="python3"
SKIP_DEPS=0
PREFIX_EXPLICIT=0
UNIT_DIR_EXPLICIT=0

# ---------------------------------------------------------------------------
# 输出
# ---------------------------------------------------------------------------
# 颜色只在终端上开：重定向到日志文件时留着 ESC 序列会污染 grep。
if [ -t 1 ]; then
    C_RED=$'\033[1;31m'; C_GRN=$'\033[1;32m'; C_YEL=$'\033[1;33m'
    C_CYN=$'\033[1;36m'; C_RST=$'\033[0m'
else
    C_RED=""; C_GRN=""; C_YEL=""; C_CYN=""; C_RST=""
fi

log()  { printf '\n%s==> %s%s\n' "$C_CYN" "$*" "$C_RST"; }
ok()   { printf '  %s✔%s %s\n' "$C_GRN" "$C_RST" "$*"; }
warn() { printf '  %s!%s %s\n' "$C_YEL" "$C_RST" "$*" >&2; }
die()  { printf '  %s✘%s %s\n' "$C_RED" "$C_RST" "$*" >&2; exit 1; }
info() { printf '  · %s\n' "$*"; }

usage() {
    # 取文件头的注释块（到第一个结束横线为止），不写死行号。
    awk 'NR>1 && /^# =+$/ && seen { exit } NR>1 { print; seen=1 }' "${BASH_SOURCE[0]}" \
        | sed 's/^# \{0,1\}//'
    exit 0
}

# ---------------------------------------------------------------------------
# 参数
# ---------------------------------------------------------------------------
while [ $# -gt 0 ]; do
    case "$1" in
        --prefix)    PREFIX="${2:-}";     [ -n "$PREFIX" ]    || die "--prefix 需要一个路径"; PREFIX_EXPLICIT=1; shift 2 ;;
        --user)      RUN_USER="${2:-}";   [ -n "$RUN_USER" ]  || die "--user 需要一个用户名"; shift 2 ;;
        --etc-dir)   ETC_DIR="${2:-}";    [ -n "$ETC_DIR" ]   || die "--etc-dir 需要一个路径"; shift 2 ;;
        --state-dir) STATE_DIR="${2:-}";  [ -n "$STATE_DIR" ] || die "--state-dir 需要一个路径"; shift 2 ;;
        --unit-dir)  UNIT_DIR="${2:-}";   [ -n "$UNIT_DIR" ]  || die "--unit-dir 需要一个路径"; UNIT_DIR_EXPLICIT=1; shift 2 ;;
        --platform)  PLATFORMS="${2:-}";  [ -n "$PLATFORMS" ] || die "--platform 需要平台名，如 qq 或 qq,telegram"; shift 2 ;;
        --python)    PYTHON="${2:-}";     [ -n "$PYTHON" ]    || die "--python 需要一个可执行文件名"; shift 2 ;;
        --skip-deps) SKIP_DEPS=1; shift ;;
        -h|--help)   usage ;;
        *) die "未知参数：$1（试 --help）" ;;
    esac
done

# 指定了 --prefix 但没指定 --unit-dir 时，unit 跟着 prefix 走。
# 这样 `--prefix /tmp/x` 的演练不会把 unit 写进宿主 /etc/systemd/system。
if [ "$PREFIX_EXPLICIT" -eq 1 ] && [ "$UNIT_DIR_EXPLICIT" -eq 0 ]; then
    UNIT_DIR="$PREFIX/etc/systemd/system"
fi

APP_DIR="$PREFIX/app"
VENV_DIR="$PREFIX/venv"
VENV_PY="$VENV_DIR/bin/python"
PIP="$VENV_DIR/bin/pip"
CONF_DIR="$ETC_DIR"
CONF="$CONF_DIR/config.toml"
ENV_FILE="$CONF_DIR/adapter.env"

# ---------------------------------------------------------------------------
# 前置检查
# ---------------------------------------------------------------------------
log "前置检查"

if [ "$(id -u)" -ne 0 ]; then
    if [ "$#" -gt 0 ]; then
        die "需要 root 权限。用：sudo ./$SCRIPT_NAME $*"
    else
        die "需要 root 权限。用：sudo ./$SCRIPT_NAME"
    fi
fi
ok "以 root 运行"

# 源码完整性：缺 jarvis_adapter/ 说明这份 install.sh 没跟代码放在一起。
[ -d "$SRC_ROOT/jarvis_adapter" ] || die "找不到 $SRC_ROOT/jarvis_adapter（install.sh 必须放在 adapters/core/deploy/ 下）"
[ -f "$SRC_ROOT/requirements.txt" ] || die "找不到 $SRC_ROOT/requirements.txt"
ok "源码目录 $SRC_ROOT"

# Python 3.11+：tomllib 是标准库（3.11 起），3.10 及以下要额外装 tomli。
command -v "$PYTHON" >/dev/null 2>&1 || die "找不到 $PYTHON。用 --python /usr/bin/python3.12 指定"
PY_VER="$("$PYTHON" -c 'import sys;print("%d.%d.%d" % sys.version_info[:3])' 2>/dev/null || true)"
[ -n "$PY_VER" ] || die "$PYTHON 无法运行"
PY_MAJOR="${PY_VER%%.*}"
PY_REST="${PY_VER#*.}"
PY_MINOR="${PY_REST%%.*}"
if [ "$PY_MAJOR" -lt "$PY_MIN_MAJOR" ] || { [ "$PY_MAJOR" -eq "$PY_MIN_MAJOR" ] && [ "$PY_MINOR" -lt "$PY_MIN_MINOR" ]; }; then
    die "Python $PY_VER 太旧，需要 ${PY_MIN_MAJOR}.${PY_MIN_MINOR}+（tomllib 自 3.11 起进标准库）。用 --python 指定一个更新的解释器"
fi
ok "Python $PY_VER（$PYTHON）"

"$PYTHON" -c 'import venv, ensurepip' >/dev/null 2>&1 \
    || die "$PYTHON 缺少 venv/ensurepip。Debian/Ubuntu：apt install python3-venv"

# 平台名白名单：拼错时立刻报错，而不是装完发现没装上依赖。
KNOWN_PLATFORMS="qq telegram discord wecom ilink"
resolve_platforms() {
    # 逗号 / 空格分隔都认，去空白、去空项
    printf '%s' "$PLATFORMS" | tr ', ' '\n\n' | sed '/^$/d'
}
if [ -n "$PLATFORMS" ]; then
    for p in $(resolve_platforms); do
        if [ "$p" = "all" ]; then
            continue
        fi
        found=0
        for k in $KNOWN_PLATFORMS; do
            [ "$p" = "$k" ] && found=1
        done
        [ "$found" -eq 1 ] || die "未知平台：$p（可选：$KNOWN_PLATFORMS，或 all）"
    done
    ok "目标平台：$(resolve_platforms | tr '\n' ' ')"
else
    info "未指定 --platform，只装框架依赖（内置插件按需再补：--platform qq 等）"
fi

# ---------------------------------------------------------------------------
# 1. 复制代码
# ---------------------------------------------------------------------------
log "复制代码到 $APP_DIR"

if [ ! -d "$APP_DIR" ]; then
    mkdir -p "$APP_DIR"
    ok "创建 $APP_DIR"
else
    info "已存在 $APP_DIR（覆盖代码，保留 .venv 之外的一切配置）"
fi

# 用 tar 管道而不是 cp -a：能一次性排除 __pycache__ / .pytest_cache，
# 而且不会因为目标已存在而报错（cp -a 的语义在不同发行版上不一致）。
tar -C "$SRC_ROOT" -cf - \
    --exclude='__pycache__' \
    --exclude='.pytest_cache' \
    --exclude='*.pyc' \
    jarvis_adapter requirements.txt pyproject.toml 2>/dev/null \
    | tar -C "$APP_DIR" -xf -
ok "已复制 jarvis_adapter / requirements.txt / pyproject.toml"

# 文档也跟着装过去：unit 的 Documentation= 指向它，出问题时 `systemctl status`
# 会打印可点开的路径，不必回仓库找。
if [ -f "$SCRIPT_DIR/README.md" ]; then
    install -m 0644 "$SCRIPT_DIR/README.md" "$APP_DIR/DEPLOY.md"
    ok "已复制部署说明到 $APP_DIR/DEPLOY.md"
fi

# 旧版残留的 pyc 不清会让 Python 加载到过期字节码（升级后行为不一致）。
find "$APP_DIR/jarvis_adapter" -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true

# ---------------------------------------------------------------------------
# 2. 虚拟环境
# ---------------------------------------------------------------------------
log "虚拟环境 $VENV_DIR"

if [ -x "$VENV_PY" ]; then
    ok "已存在，复用（不删不重建，避免把已装的依赖冲掉）"
else
    "$PYTHON" -m venv "$VENV_DIR"
    ok "已创建（Python $PY_VER）"
fi

# ---------------------------------------------------------------------------
# 3. 依赖
# ---------------------------------------------------------------------------
log "依赖"

if [ "$SKIP_DEPS" -eq 1 ]; then
    warn "跳过 pip install（--skip-deps）"
else
    # 先升级 pip：老 pip 在部分镜像上会挑到不兼容的 wheel。
    "$PIP" install --quiet --disable-pip-version-check --upgrade pip >/dev/null 2>&1 || \
        warn "pip 自升级失败（继续，用现有版本）"

    if ! "$PIP" install --quiet --disable-pip-version-check -r "$APP_DIR/requirements.txt"; then
        die "框架依赖安装失败。检查网络/镜像：$PIP install -r $APP_DIR/requirements.txt"
    fi
    ok "框架依赖（aiohttp / cryptography，测试依赖也一并装上）"

    # 按平台装额外依赖：只在插件的 requirements.txt 存在时执行。
    # qq 需要 aiocqhttp；telegram/discord/wecom/ilink 的 requirements 里
    # 写的是「已经有的包」，重复安装无害，但能证明依赖面没漏。
    install_platform_deps() {
        local plat="$1"
        local req="$APP_DIR/jarvis_adapter/builtin/$plat/requirements.txt"
        if [ ! -f "$req" ]; then
            info "$plat：没有 requirements.txt（零额外依赖）"
            return 0
        fi
        # 去掉注释和空行后还有内容才装
        if ! grep -qvE '^\s*(#|$)' "$req"; then
            info "$plat：requirements.txt 无有效依赖（零额外依赖）"
            return 0
        fi
        if ! "$PIP" install --quiet --disable-pip-version-check -r "$req"; then
            die "$plat 依赖安装失败：$PIP install -r $req"
        fi
        ok "$plat：额外依赖已装"
    }

    for p in $(resolve_platforms); do
        if [ "$p" = "all" ]; then
            for k in $KNOWN_PLATFORMS; do
                install_platform_deps "$k"
            done
        else
            install_platform_deps "$p"
        fi
    done
fi

# ---------------------------------------------------------------------------
# 4. 系统用户
# ---------------------------------------------------------------------------
log "系统用户"

if id -u "$RUN_USER" >/dev/null 2>&1; then
    ok "用户 $RUN_USER 已存在，跳过"
else
    if command -v useradd >/dev/null 2>&1; then
        # --system：不给登录 shell、UID 落在系统区间；home 指向状态目录。
        useradd --system --home-dir "$STATE_DIR" --shell /usr/sbin/nologin "$RUN_USER" 2>/dev/null \
            || useradd --system --home-dir "$STATE_DIR" --shell /sbin/nologin "$RUN_USER"
        ok "已创建系统用户 $RUN_USER"
    else
        warn "没有 useradd（非 systemd 发行版？），跳过建用户"
        RUN_USER="root"
        info "改为以 root 运行——请自行评估；unit 里的 User= 会同步改成 root"
    fi
fi

# ---------------------------------------------------------------------------
# 5. 目录
# ---------------------------------------------------------------------------
log "目录"

for d in "$CONF_DIR" "$STATE_DIR"; do
    if [ ! -d "$d" ]; then
        mkdir -p "$d"
        ok "创建 $d"
    else
        info "已存在 $d"
    fi
done

# 配置目录 750：里面有 bot_token / corp_secret，不能让同机其他用户读。
# 但**属主必须是运行用户** —— 目录 0750 且属主 root:root 时，
# Jarvis 用户连 cd 都做不到，配置读不到，进程会「配置文件不存在，用默认配置」
# 静默跑起来（日志里只有一条 WARNING）。这类故障现象是「配了 token 但没生效」。
chmod 0750 "$CONF_DIR" "$STATE_DIR" 2>/dev/null || true
chown -R "$RUN_USER:$RUN_USER" "$CONF_DIR" 2>/dev/null || true
chown -R "$RUN_USER:$RUN_USER" "$STATE_DIR" 2>/dev/null || true
# 代码目录归 root、其他用户只读：运行用户不该能改自己的代码。
chown -R root:root "$APP_DIR" "$VENV_DIR" 2>/dev/null || true
chmod -R go-w "$APP_DIR" 2>/dev/null || true

# ---------------------------------------------------------------------------
# 6. 配置文件
# ---------------------------------------------------------------------------
log "配置文件"

if [ -f "$CONF" ]; then
    # 幂等的关键：已存在就一个字都不动。
    # 运维手工调过的 bot_token / 端口不能因为重跑安装脚本而丢失。
    ok "$CONF 已存在，保留原样（不覆盖）"
else
    SRC_CONF="$SCRIPT_DIR/config.toml.example"
    [ -f "$SRC_CONF" ] || SRC_CONF="$SCRIPT_DIR/config.minimal.toml"
    if [ -f "$SRC_CONF" ]; then
        install -m 0640 -o "$RUN_USER" -g "$RUN_USER" "$SRC_CONF" "$CONF"
        ok "已写入 $CONF（来自 $(basename -- "$SRC_CONF")）"
    else
        warn "包里没有 config.toml.example，跳过"
    fi
fi

# 环境变量文件：token 可以只放这里，不进 TOML（便于容器/CI 注入）。
if [ -f "$ENV_FILE" ]; then
    ok "$ENV_FILE 已存在，保留原样"
else
    cat > "$ENV_FILE" <<'ENVEOF'
# Jarvis 适配器运行期环境变量（systemd EnvironmentFile 读取）
# 权限 600、属主是运行用户，因为它可能含 bot_token。
#
# 覆盖规则：环境变量 > config.toml > 内置默认值。
# 分隔用双下划线走层级，单下划线留在字段名里：
#   jarvis_adapter__CORE__JARVIS__BASE_URL=http://127.0.0.1:8787
#   jarvis_adapter__CORE__BEHAVIOR__MAX_CONCURRENCY=16
#   jarvis_adapter__ADAPTERS__QQ__ACCESS_TOKEN=xxxx
#   jarvis_adapter__ADAPTERS__TELEGRAM__BOT_TOKEN=123:abc
#
# 改完记得：sudo systemctl restart jarvis-adapter
ENVEOF
    chmod 0600 "$ENV_FILE"
    chown "$RUN_USER:$RUN_USER" "$ENV_FILE" 2>/dev/null || true
    ok "已写入 $ENV_FILE（权限 600）"
fi

# ---------------------------------------------------------------------------
# 7. systemd 单元
# ---------------------------------------------------------------------------
log "systemd"

UNIT_SRC="$SCRIPT_DIR/jarvis-adapter.service"
UNIT_DST="$UNIT_DIR/$SVC_NAME.service"

# 两件事分开判断，否则在容器/CI 里没法演练：
#   * 把 unit 放到正确位置 —— 只要目录存在就能做
#   * 让 systemd 重新加载   —— 只有 systemd 真的在跑才有意义
HAS_SYSTEMD=0
command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ] && HAS_SYSTEMD=1

if [ ! -f "$UNIT_SRC" ]; then
    warn "包里没有 jarvis-adapter.service，跳过"
else
    [ -d "$UNIT_DIR" ] || { mkdir -p "$UNIT_DIR"; ok "创建 $UNIT_DIR"; }

    # unit 里的路径依赖 --prefix / --user / --etc-dir / --state-dir，装之前按实际值改写。
    # 直接拷原文会让 ExecStart 永远指向 /opt/jarvis-adapter —— 换成别的前缀时
    # 服务根本起不来，且报错（203/EXEC）不指向根因。
    tmp_unit="$(mktemp)"
    sed -e "s|^User=.*|User=$RUN_USER|" \
        -e "s|^Group=.*|Group=$RUN_USER|" \
        -e "s|^WorkingDirectory=.*|WorkingDirectory=$STATE_DIR|" \
        -e "s|^ExecStart=.*|ExecStart=$VENV_PY -m jarvis_adapter.main --config $CONF|" \
        -e "s|^EnvironmentFile=.*|EnvironmentFile=-$ENV_FILE|" \
        -e "s|^Environment=PYTHONPATH=.*|Environment=PYTHONPATH=$APP_DIR|" \
        -e "s|^ReadWritePaths=.*|ReadWritePaths=$STATE_DIR|" \
        "$UNIT_SRC" > "$tmp_unit"

    # 原文若没有这几行（或已被替换掉），补齐。
    grep -q '^EnvironmentFile=' "$tmp_unit" || \
        sed -i "/^\[Service\]/a EnvironmentFile=-$ENV_FILE" "$tmp_unit"
    # -m 要求包在 sys.path 上，而 cwd 是状态目录而不是代码目录。
    grep -q '^Environment=PYTHONPATH=' "$tmp_unit" || \
        sed -i "/^ExecStart=/i Environment=PYTHONPATH=$APP_DIR" "$tmp_unit"
    grep -q '^ReadWritePaths=' "$tmp_unit" || \
        sed -i "/^ProtectSystem=/a ReadWritePaths=$STATE_DIR" "$tmp_unit"

    install -m 0644 "$tmp_unit" "$UNIT_DST"
    rm -f "$tmp_unit"
    ok "已安装 $UNIT_DST"

    if [ "$HAS_SYSTEMD" -eq 1 ]; then
        systemctl daemon-reload
        ok "systemctl daemon-reload 完成"
        if systemctl is-enabled --quiet "$SVC_NAME" 2>/dev/null; then
            info "$SVC_NAME 已 enable（保持原状态，不自动 start）"
        else
            info "$SVC_NAME 未 enable（按设计不自动 enable）"
        fi
    else
        warn "当前环境没有运行中的 systemd，已放好 unit 文件但跳过 daemon-reload"
        info "在目标机上执行：sudo systemctl daemon-reload"
    fi
fi

# ---------------------------------------------------------------------------
# 完成 + 检查清单
# ---------------------------------------------------------------------------
log "安装完成"

# 用目标 venv 跑一次 --list-plugins 做冒烟：装完的这份代码必须能被导入。
# PYTHONPATH 与 unit 里同一个口径 —— 代码在 $APP_DIR，不在 site-packages。
if [ "$SKIP_DEPS" -eq 0 ]; then
    if SMOKE="$(PYTHONPATH="$APP_DIR" "$VENV_PY" -m jarvis_adapter.main --list-plugins 2>&1)"; then
        N_PLUGINS="$(printf '%s\n' "$SMOKE" | grep -cE '^(qq|telegram|discord|wecom|ilink)[[:space:]]' || true)"
        ok "冒烟通过：$N_PLUGINS 个内置插件可发现（PYTHONPATH=$APP_DIR）"
    else
        warn "冒烟失败（--list-plugins 报错），先修再启动："
        printf '%s\n' "$SMOKE" | sed 's/^/      /' >&2
    fi
fi

cat <<EOF

${C_GRN}已安装${C_RST}
  代码        $APP_DIR
  虚拟环境    $VENV_DIR
  配置        $CONF
  环境变量    $ENV_FILE   (600)
  状态目录    $STATE_DIR
  systemd     $UNIT_DST

${C_CYN}下一步（按顺序）${C_RST}

  1) 填平台凭据（改 $CONF 里对应的 [adapters.X] 段）
       QQ       [adapters.qq]       access_token + bot_self_id
       Telegram [adapters.telegram] bot_token
       Discord  [adapters.discord]  bot_token（还要在 Portal 开 MESSAGE_CONTENT）
       企业微信 [adapters.wecom]    corp_id / corp_secret / agent_id / callback_token / encoding_aes_key
       iLink    [adapters.ilink]    login_mode = "qrcode" 后看日志扫码

  2) 指向 Jarvis（默认已是 http://127.0.0.1:8787）
       [core.Jarvis] base_url = "http://127.0.0.1:8787"

  3) 只校验配置、不启动
       sudo -u $RUN_USER env PYTHONPATH=$APP_DIR $VENV_PY -m jarvis_adapter.main \\
            --config $CONF --check-config

  4) 列一下插件（确认 enabled 状态）
       sudo -u $RUN_USER env PYTHONPATH=$APP_DIR $VENV_PY -m jarvis_adapter.main \\
            --config $CONF --list-plugins

  5) 启动
       sudo systemctl enable --now $SVC_NAME
       sudo systemctl status $SVC_NAME --no-pager
       sudo journalctl -u $SVC_NAME -f

${C_CYN}常用命令${C_RST}
       sudo systemctl start|stop|restart|status $SVC_NAME
       sudo journalctl -u $SVC_NAME --since "10 min ago"

${C_YEL}提示${C_RST}
  · 本脚本不自动 enable / start —— 先确认配置（尤其是 token）再上线。
  · 重复运行本脚本是安全的：配置不会被覆盖，venv 不会被重建。
  · 升级代码：重跑本脚本（会覆盖 $APP_DIR），然后 restart。
  · 配置项写错名字会在启动时报 "含未知键"，不会静默忽略。

EOF
