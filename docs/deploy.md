# 部署

## 网络拓扑(建议)

```
推送方(ChatGPT Actions / 脚本)
   │ HTTPS + Bearer 令牌
   ▼
反向代理或隧道(只转发 /api/v1/,如 Cloudflare Tunnel + WAF 规则)
   ▼
caipu :8943  推送 API ─┐
                        ├─ /data(SQLite + 原图 + 缩略图)
caipu :8942  菜谱页  ───┘
   ▲ 仅内网 / VPN(建议再套一层内网 HTTPS 反代)
Home Assistant 网页仪表盘(iframe)
```

- **8942 不要公开到公网**:菜谱页与管理 API 没有登录,靠网络边界保护。
- **8943 可以公开**:只有 `/api/v1/*`,且必须带令牌;令牌只能写入、不能读取或删除。
- 如果 HA 用 HTTPS 访问,菜谱页也必须是 HTTPS,否则浏览器会拦截 iframe 里的混合内容。

## Docker Compose

```bash
git clone https://github.com/litong5969/chatgpt-recipe-archive.git
cd chatgpt-recipe-archive
# 编辑 docker-compose.yml 里的 CAIPU_INGEST_TOKEN 等
docker compose up -d
curl -s http://127.0.0.1:8942/healthz
curl -s -H "Authorization: Bearer <令牌>" http://127.0.0.1:8943/api/v1/ping
```

镜像:`ghcr.io/litong5969/chatgpt-recipe-archive`(amd64 / arm64;`latest` 跟随 main,`1.0.0` 等跟随标签)。

## 配置

环境变量优先于 `/data` 下的 JSON 文件。

| 环境变量 | 文件 | 说明 |
|---|---|---|
| `CAIPU_INGEST_TOKEN` | `secrets.json` → `ingest_token` | **必填**。推送令牌;没配时接收口拒绝一切推送 |
| `CAIPU_HA_WEBHOOK_ID` | `secrets.json` → `ha_webhook_id` | HA webhook id,用于手机通知(可选) |
| `CAIPU_HA_BASE` | `config.json` → `ha_base` | HA 地址,如 `http://homeassistant.local:8123`(可选) |
| `CAIPU_PUBLIC_BASE` | `config.json` → `public_base` | 菜谱页地址,通知里的链接用(可选) |
| `CAIPU_INGEST_BASE` | `config.json` → `ingest_base` | 推送 API 对外地址,写进 OpenAPI 的 `servers`;不配则按请求的 Host 推断 |
| `CAIPU_DATA` | — | 数据目录,镜像内默认 `/data` |
| `CAIPU_INTERNAL_PORT` / `CAIPU_PUBLIC_PORT` | — | 默认 8942 / 8943 |

`secrets.json` 建议 `chmod 600`。

## Unraid

`unraid/my-caipu.xml` 是一个模板示例(以 `python:3.12-slim` 运行 appdata 里的代码,便于直接改代码);也可以在 Unraid 里用上面的镜像建容器。放到 `/boot/config/plugins/dockerMan/templates-user/` 后在 Docker 页 **Add Container** 选它即可。

## 备份

只需备份数据目录(`/data`):`caipu.db*` 与 `originals/`。`thumbs/` 可以丢,服务启动时会自动补做缺失的缩略图。

## 不用 Docker

```bash
pip install "pillow>=11"
CAIPU_DATA=./data CAIPU_INGEST_TOKEN=change-me python -m caipu.main
```

## 开发

```bash
pip install "pillow>=11" "pytest>=8"
pytest -q
```
