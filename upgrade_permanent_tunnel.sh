#!/usr/bin/env bash
# Helper to upgrade from temporary trycloudflare.com quick tunnel to a permanent
# Cloudflare Named Tunnel (or Tailscale Funnel) with LaunchAgent auto-start.
set -euo pipefail

echo "=== 方案 A：Cloudflare 固定域名隧道（推荐，需已有 Cloudflare 托管域名）==="
echo "1. cloudflared tunnel login"
echo "2. cloudflared tunnel create fast-host-mcp"
echo "3. cloudflared tunnel route dns fast-host-mcp mcp.你的域名.com"
echo "4. 创建 ~/.cloudflared/config.yml 指向 http://127.0.0.1:8789，再用 cloudflared service install 开机自启"
echo ""
echo "=== 方案 B：Tailscale Funnel（免费永久 *.ts.net 域名，零额外域名）==="
echo "1. 打开 /Applications/Tailscale.app 并登录账号，在 Tailscale Admin 开启 Funnel"
echo "2. /Applications/Tailscale.app/Contents/MacOS/Tailscale funnel --bg 8789"
echo "3. 获取永久 https://<机器名>.<tailnet>.ts.net/mcp 填回 Gemini 自定义应用即可"
