# ChatGPT 插件(自定义 MCP)接入

让 ChatGPT 在项目里生成菜谱教程图后,**自动**把原图交给本服务归档。不需要 Custom GPT(2026-12-11 退役),不需要图片生成 API 费用。

## 已验证(2026-12-03,ChatGPT Plus,网页端)

| 项 | 结果 |
|---|---|
| Plus 能否添加自定义 MCP 服务器并创建为插件 | ✅ 能 |
| 插件能否在项目会话里使用 | ✅ 能 |
| ChatGPT **生成的图片**能否交给工具 | ✅ 能:按 `openai/fileParams` 传来 `{download_url, file_id, mime_type, file_name}`,`download_url` 无需凭据可直接下载 |
| 是否原图 | ✅ 带 OpenAI C2PA 签名的原始 PNG(如 1086×1448);若模型又用代码加工出成品,则加工图不带签名(服务端据此只留最终成品,见 [API §3.3](../../docs/API.md)) |
| 生成后能否自动保存 | ✅ 按项目指令,模型生成教程图后会自己调用 `save_recipe_image` |
| 是否免确认 | ✅ 只有第一次使用弹确认,之后不再弹 |
| 历史补录 | ✅ 在旧会话里说「补录」,模型逐张调用保存 |
| 原始会话链接 | ⚠️ 需用户在会话里贴一次链接(私有 `/c/…` 或公开分享 `/share/…`),再说「补录」即补上;原因:工具调用的 `_meta` 只有 locale/organization/session/subject/userAgent/userLocation/timezone 等键,不含会话 id,模型也不知道当前会话网址 → `conversation_url` 暂无 |

## 接入步骤

1. 服务端配置 `CAIPU_MCP_TOKEN`(随机长串),MCP 地址为 `https://<推送 API 地址>/api/v1/mcp/<CAIPU_MCP_TOKEN>`。
2. ChatGPT 网页 → 插件 → `+` → **添加自定义 MCP 服务器** → URL 填上面的地址 → 认证选 **无**(路径本身就是凭据)→ 创建为插件 → 安装。
   - 若界面只接受 Bearer/API Key:URL 填 `https://<推送 API 地址>/api/v1/mcp`,令牌填 `CAIPU_INGEST_TOKEN`。
   - 若账户没有「添加自定义 MCP 服务器」入口:用 ChatGPT Sites 建一个只做转发的 Site(见文末)。
3. 把下面的指令粘进项目设置的「说明」。

## 项目指令(推荐)

```
【电子菜谱自动归档】本项目已连接「电子菜谱」插件（save_recipe_image）。

1. 何时保存：每完成一张菜谱图文教程，在把最终成品交给我之后，立即调用一次 save_recipe_image。
   - 只保存最终成品：如果先生成了图、又用代码裁切/补边/改尺寸，只保存最后那张。
   - 不要保存：中间稿、草图、我上传的食材照片和参考图。
   - 同一张图只保存一次。
2. 图片：教程图直接按 3:4 竖版生成，尽量不要再用代码加工；image 参数传入那张图片本身。
3. 字段：
   - dish_name：只写菜名本身（如「红烧鸡腿」），不带重量、份数、「少油版」等后缀；同一道菜始终用同一个名字。
   - category：从 家常炒菜/炖煮红烧/汤羹/主食面点/凉菜/早餐/烘焙甜品/饮品/其他 中选一个。
   - ingredients：主要食材及用量，逐项填 name 和 amount，用量写图里的实际数值（如 600g、2 个）。
   - version_note：本版的关键差别，如「鸡腿 900g / 少糖 / 空气炸锅」。
   - notes：图里没写全的补充说明，可空。
4. 结果：成功只在回复末尾说一句「已存入电子菜谱」；返回「已存在」视为成功，不要重试；失败时告诉我原因，最多重试一次。
5. 补录：当我说「补录」时，把本会话中每一张最终教程图按上述规则逐张保存。
6. 会话链接：如果我在本会话里贴过本会话的链接（chatgpt.com/c/… 或 /share/…），保存时把它填进 conversation_url；已保存过的图再保存一次会自动补上链接。
```

**历史补录**:打开项目里的旧会话,先贴上本会话链接(地址栏网址即可,只有你能打开;分享链接会公开整段对话),再发「补录」。已存过的图会补上链接,没存过的会入库。

## 工具

| 工具 | 作用 |
|---|---|
| `save_recipe_image` | 下载 `image.download_url` 的原图,按推送 API 同样的规则入库(`file_id` 作 `source_id`,重复调用安全) |
| `probe_image_reference` | 诊断:只记录模型传来的图片引用,不入库 |

每次调用的图片参数形态(签名抹掉)与请求 `_meta` 键名记入 `data/mcp-calls.jsonl` 和菜谱页「同步日志」。

## 附:没有自定义 MCP 入口时,用 ChatGPT Sites 转发

Plus/Pro 可用 Sites 托管 MCP 服务器并发布为私有插件。新建 Site,对 ChatGPT 说:

> 建一个托管 MCP 服务器的 Site(capabilities 含 mcp)。`POST /mcp` 把请求体原样转发到 secret `UPSTREAM_MCP_URL`,请求头带 `Content-Type: application/json`、`Accept: application/json, text/event-stream`、`User-Agent: caipu-sites-proxy/1.0`,把上游的状态码、Content-Type 与响应体原样返回;其他路径 404。

参考实现(Cloudflare Workers 兼容):

```js
export default {
  async fetch(req, env) {
    const url = new URL(req.url);
    if (url.pathname !== "/mcp") return new Response("not found", { status: 404 });
    if (req.method !== "POST") return new Response(null, { status: 405, headers: { Allow: "POST" } });
    const up = await fetch(env.UPSTREAM_MCP_URL, {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "application/json, text/event-stream",
                 "User-Agent": "caipu-sites-proxy/1.0" },
      body: await req.text(),
    });
    return new Response(up.body, { status: up.status,
      headers: { "Content-Type": up.headers.get("Content-Type") || "application/json" } });
  },
};
```
