---
doc_id: fusion-agent-studio/guide/15-systemd-deploy
product: fusion-agent-studio
class: platform
entry: service
doc_type: guide
title: {zh: Linux 生产部署 (systemd), en: Linux Production Deploy (systemd)}
audience: operator
status: stable
version: 0.19.11
updated: 2026-12-06
owner: "@dahai"
source_of_truth:
  - docs/guides/15-systemd-deploy.md
  - packaging/systemd/fusion-agent-studio.service
  - packaging/systemd/env.example
---

# 15 Linux 生产部署 (systemd)

> 场景：把 fusion-agent-studio daemon 部署到 Linux 生产机（如 fusion-site factory 流水线宿主机），供 `studio_run` executor 等下游通过 HTTP `:11442` 调用。macOS 桌面环境请用 `start.sh` + launchd（见 [01-start-daemon](01-start-daemon.md)）。

## 部署步骤

```bash
# 1. 布局目录与专用用户
sudo useradd -r -s /usr/sbin/nologin studio
sudo mkdir -p /opt/fusion-agent-studio /etc/fusion-agent-studio
sudo chown studio:studio /opt/fusion-agent-studio

# 2. 安装（Python 3.12 venv；离线机用私有 PyPI 镜像或 wheel bundle）
cd /opt/fusion-agent-studio
sudo -u studio python3.12 -m venv .venv
sudo -u studio .venv/bin/pip install fusion-agent-studio

# 3. 环境契约
sudo cp packaging/systemd/env.example /etc/fusion-agent-studio/env
sudoedit /etc/fusion-agent-studio/env   # 至少填 FUSION_GATEWAY_URL + FUSION_CLIENT_KEY
sudo chown studio:studio /etc/fusion-agent-studio/env && sudo chmod 600 $_

# 4. unit 安装并启动
sudo cp packaging/systemd/fusion-agent-studio.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now fusion-agent-studio

# 5. 验证
curl -s http://127.0.0.1:11442/health
sudo systemctl status fusion-agent-studio
```

## 环境契约（/etc/fusion-agent-studio/env）

| 变量 | 必填 | 说明 |
|---|---|---|
| `FUSION_GATEWAY_URL` | 是 | LLM 入口，走 fusion-gateway `http://127.0.0.1:11432/v1`（勿直连 fusion-mlx :11434） |
| `FUSION_CLIENT_KEY` | 多用户机必填 | RPC/HTTP 鉴权 key；调用方以 `x-api-key`/UDS key 携带 |
| `FUSION_LLM_TIMEOUT` | 否 | 单次 LLM 调用超时秒数（默认 900） |
| `FUSION_AGENT_STUDIO_HOME` | 否 | store.db/sessions/apikeys 根目录（unit 固定到 `/var/lib/fusion-agent-studio`） |
| `FUSION_WORKSPACE_DIR` | 建议填 | 终端/文件工具根 scope（配合 `FUSION_WORKSPACE_BACKEND=auto` 可落 docker 沙箱） |
| `FUSION_SAFETY_LEVEL` | 否 | 安全策略级别 |
| `FUSION_ENABLE_WS` / `FUSION_WS_PORT` / `FUSION_WS_TOKEN` | 否 | WS 事件面（默认关） |

HTTP 端口默认 `11442`，改端口用 systemd drop-in 覆盖 `ExecStart` 追加 `--http-port=11443`（`daemon_server` 的 `--socket-path`/`--store-path`/`--ws-port` 同理）。

unit 已内置：`no_proxy=127.0.0.1,localhost,::1`（绕过系统代理）、`Restart=on-failure`、`ProtectSystem=strict`、UDS socket 落 `RuntimeDirectory`。升级版本：`pip install -U fusion-agent-studio && systemctl restart fusion-agent-studio`。

## 下游接入（studio_run / fusion-site）

调用方环境：

- `FUSION_AGENT_STUDIO_URL=http://127.0.0.1:11442`（同机）或 `http://<host>:11442`（跨机，注意仅回环监听 — 跨机需反向代理 + `FUSION_CLIENT_KEY`）
- 请求带 `x-api-key: <FUSION_CLIENT_KEY>`

同机跑 fusion-gateway (`:11432`) 时，LLM 链路为：daemon → gateway → fusion-mlx (`:11434`)，全部回环。
