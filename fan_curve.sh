#!/bin/bash
# fan_curve.sh — 温度曲线风扇控制（纯命令行版，无网页界面）
# 用法: sudo ./fan_curve.sh [performance|aggressive|balanced|quiet]
# 曲线点格式 "温度:转速rpm"，转速 0 = 该温度以下交还系统自动。
# Ctrl+C / 退出时自动恢复系统自动控制。
set -u

DIR="$(cd "$(dirname "$0")" && pwd)"
SMC="$DIR/smc_fan"
PRESET="${1:-balanced}"
INTERVAL=8        # 轮询间隔（秒）
TEMP_HYST=3       # 回落温度滞后（°C）
RPM_DEADBAND=120  # 目标转速变化小于此值时不重写

case "$PRESET" in
  performance) CURVE="45:1800 55:2800 65:3800 75:4900" ;;
  aggressive)  CURVE="52:0 62:2800 75:4300 85:4900" ;;
  balanced)    CURVE="58:0 70:2400 82:3700 92:4900" ;;
  quiet)       CURVE="65:0 75:2200 88:3700 95:4900" ;;
  *) echo "用法: $0 [performance|aggressive|balanced|quiet]"; exit 1 ;;
esac

[ -x "$SMC" ] || { echo "找不到 $SMC，先编译: make 或 clang -O2 -framework IOKit -o smc_fan smc_fan.c"; exit 1; }

read -r FAN_MIN FAN_MAX < <("$SMC" fans | head -1 | awk '{
  for (i=1;i<=NF;i++) { split($i,kv,"=");
    if (kv[1]=="min") mn=kv[2]; if (kv[1]=="max") mx=kv[2] }
  print mn, mx }')
[ -n "$FAN_MIN" ] && [ "$FAN_MIN" -gt 0 ] || { echo "读取风扇信息失败"; exit 1; }

restore() { "$SMC" auto >/dev/null 2>&1; echo "[$(date '+%H:%M:%S')] 已恢复系统自动控制，退出。"; exit 0; }
trap restore INT TERM EXIT

echo "[$(date '+%H:%M:%S')] 启动 preset=$PRESET 曲线=[$CURVE] 转速范围=${FAN_MIN}-${FAN_MAX}rpm"

FLOOR=${CURVE%%:*}
LAST_RPM=0
FORCED=0

while true; do
  TEMP="$("$SMC" temp)" || { sleep "$INTERVAL"; continue; }

  # 分段线性插值: 温度 -> 目标rpm（钳制在硬件范围内）
  RPM=$(awk -v t="$TEMP" -v curve="$CURVE" -v mn="$FAN_MIN" -v mx="$FAN_MAX" 'BEGIN{
    n = split(curve, pts, " ")
    for (i = 1; i <= n; i++) { split(pts[i], p, ":"); T[i] = p[1]; R[i] = p[2] }
    if (t <= T[1]) { print 0; exit }
    if (t >= T[n]) r = R[n]
    else for (i = 1; i < n; i++)
      if (t >= T[i] && t < T[i+1]) {
        r = R[i] + (R[i+1]-R[i]) * (t-T[i]) / (T[i+1]-T[i]); break
      }
    if (r <= 0) { print 0; exit }
    if (r < mn) r = mn; if (r > mx) r = mx
    printf "%d", r
  }')

  if [ "$RPM" -eq 0 ]; then
    if [ "$FORCED" -eq 1 ] && awk -v t="$TEMP" -v f="$FLOOR" -v h="$TEMP_HYST" 'BEGIN{exit !(t < f-h)}'; then
      "$SMC" auto >/dev/null && FORCED=0 LAST_RPM=0
      echo "[$(date '+%H:%M:%S')] ${TEMP}°C -> 自动模式"
    fi
  else
    DIFF=$(( RPM > LAST_RPM ? RPM - LAST_RPM : LAST_RPM - RPM ))
    if [ "$FORCED" -eq 0 ] || [ "$DIFF" -ge "$RPM_DEADBAND" ]; then
      "$SMC" set "$RPM" >/dev/null && FORCED=1 LAST_RPM=$RPM
      echo "[$(date '+%H:%M:%S')] ${TEMP}°C -> ${RPM}rpm"
    fi
  fi

  sleep "$INTERVAL"
done
