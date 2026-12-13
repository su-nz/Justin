#!/bin/bash
# 安裝 Demo 版服務（#63）：smartbin-node、smartbin-gate-demo，以 repo checkout 與個人帳號執行。
#
#   deploy/pi-demo/install-demo.sh --check        只顯示和已安裝版本的差異，不改任何東西
#   deploy/pi-demo/install-demo.sh                安裝並 enable smartbin-node（閘門只安裝不開機啟動）
#   deploy/pi-demo/install-demo.sh --with-gate    閘門也設成開機啟動
#
# 執行帳號預設是目前使用者（用 sudo 執行時是 SUDO_USER），可用 SMARTBIN_USER 指定。
# /etc/smartbin/node.env 已存在就不動；不存在才從 node.env.example 建立（之後要手動填 token 與校正值）。
# 腳本不會印出 node.env 的任何值。
set -euo pipefail

CHECK=0 WITH_GATE=0
for a in "$@"; do
  case "$a" in
    --check) CHECK=1 ;;
    --with-gate) WITH_GATE=1 ;;
    -h|--help) sed -n '2,11p' "$0"; exit 0 ;;
    *) echo "不認得的參數：$a（用 --help 看用法）" >&2; exit 2 ;;
  esac
done

DIR="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$DIR/../.." && pwd)"
if [ "$(id -u)" -eq 0 ]; then SUDO=""; DEFAULT_USER="${SUDO_USER:-root}"; else SUDO="sudo"; DEFAULT_USER="$(id -un)"; fi
RUN_USER="${SMARTBIN_USER:-$DEFAULT_USER}"
RUN_HOME="$(getent passwd "$RUN_USER" | cut -d: -f6)"
[ -n "$RUN_HOME" ] || { echo "找不到帳號 $RUN_USER" >&2; exit 1; }
UNIT_DIR="${SMARTBIN_UNIT_DIR:-/etc/systemd/system}"
ENV_FILE="${SMARTBIN_ENV_FILE:-/etc/smartbin/node.env}"
UNITS=(smartbin-node.service smartbin-gate-demo.service)

render() {  # 範本 → 實際服務檔
  sed -e "s|@USER@|$RUN_USER|g" -e "s|@HOME@|$RUN_HOME|g" -e "s|@REPO@|$REPO|g" "$1"
}

TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
for u in "${UNITS[@]}"; do render "$DIR/$u.in" > "$TMP/$u"; done

echo "帳號=$RUN_USER  repo=$REPO"
missing=""
for g in gpio i2c video; do id -nG "$RUN_USER" | tr ' ' '\n' | grep -qx "$g" || missing="$missing $g"; done
[ -z "$missing" ] || echo "注意：$RUN_USER 不在群組：$missing（GPIO／LCD／vcgencmd 需要；sudo usermod -aG <群組> $RUN_USER）"

if [ "$CHECK" -eq 1 ]; then
  for u in "${UNITS[@]}"; do
    if [ -f "$UNIT_DIR/$u" ]; then
      echo "=== $u（- 已安裝 / + repo 版）"
      diff -u "$UNIT_DIR/$u" "$TMP/$u" && echo "（相同）" || true
    else
      echo "=== $u：尚未安裝"
    fi
  done
  if $SUDO test -f "$ENV_FILE"; then
    # 只比對變數名稱，不印值
    have="$($SUDO sed -n 's/^\([A-Z_][A-Z0-9_]*\)=.*/\1/p' "$ENV_FILE" | sort -u)"
    for k in $(sed -n 's/^\([A-Z_][A-Z0-9_]*\)=.*/\1/p' "$DIR/node.env.example"); do
      echo "$have" | grep -qx "$k" || echo "node.env 缺少必填變數：$k"
    done
    echo "node.env 權限：$($SUDO stat -c '%a %U' "$ENV_FILE")（應為 600 root）"
  else
    echo "node.env 不存在：$ENV_FILE（安裝時會從範本建立）"
  fi
  exit 0
fi

for u in "${UNITS[@]}"; do
  if [ -f "$UNIT_DIR/$u" ] && ! cmp -s "$UNIT_DIR/$u" "$TMP/$u"; then
    bak="$UNIT_DIR/$u.bak-$(date +%Y%m%d%H%M%S)"
    $SUDO cp -p "$UNIT_DIR/$u" "$bak"; echo "舊的 $u 備份到 $bak"
  fi
  $SUDO install -m 644 "$TMP/$u" "$UNIT_DIR/$u"
done
if ! $SUDO test -f "$ENV_FILE"; then
  $SUDO install -d -m 755 "$(dirname "$ENV_FILE")"
  $SUDO install -m 600 -o root -g root "$DIR/node.env.example" "$ENV_FILE"
  echo "已建立 $ENV_FILE：請用 sudo nano 填 DEVICE_TOKEN、HX711_OFFSET、HX711_SCALE"
fi
$SUDO systemctl daemon-reload
$SUDO systemctl enable smartbin-node
if [ "$WITH_GATE" -eq 1 ]; then $SUDO systemctl enable smartbin-gate-demo; fi
echo "完成。套用：sudo systemctl restart smartbin-node（閘門：sudo systemctl restart smartbin-gate-demo）"
