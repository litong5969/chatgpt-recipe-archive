# API 规则(v1)

本服务有两个 HTTP 端口,对应两套接口:

| 接口 | 默认端口 | 谁用 | 暴露范围 | 鉴权 |
|---|---|---|---|---|
| **推送 API** `/api/v1/*` | 8943 | 推送方(ChatGPT Actions、脚本、自动化) | 可经反代/隧道公开到公网 | `Authorization: Bearer <令牌>` |
| **管理 API** `/api/*`、`/files/*` | 8942 | 自带的菜谱网页(嵌入 Home Assistant) | **只放内网**,不要公开 | 无;写操作要求 `X-Caipu: 1` 头 |

机器可读规范:[`caipu/openapi.json`](../caipu/openapi.json)(OpenAPI 3.1),运行中的服务在 `GET /api/v1/openapi.json`(免令牌)提供,`servers` 会自动填成你访问它的地址,可直接在 GPT Actions 里「从 URL 导入」。

---

## 1. 通用规则

### 1.1 版本与兼容

- 路径前缀 `/api/v1` 即主版本。**v1 内只做向后兼容的变更**:新增可选请求字段、新增响应字段、新增错误码、新增接口。
- 破坏性变更(删字段、改字段含义、改必填项、改状态码语义)只会出现在 `/api/v2`,届时 v1 至少再保留 6 个月。
- 客户端必须**忽略不认识的响应字段**,并把不认识的 `code` 当作「不可重试的错误」处理(除非 `retry: true`)。
- 每个响应都带 `X-Caipu-Api-Version` 头(服务的语义化版本,如 `1.0.0`);`GET /api/v1/ping` 也返回 `api_version`。

### 1.2 鉴权(推送 API)

- 请求头 `Authorization: Bearer <令牌>`,令牌由部署者生成(建议 `python3 -c "import secrets;print(secrets.token_urlsafe(32))"`),通过 `CAIPU_INGEST_TOKEN` 或 `data/secrets.json` 配置。
- 令牌错误、缺失一律 `401 unauthorized`,不区分原因。服务端用恒定时间比较。
- 10 分钟内鉴权失败 ≥20 次会触发告警通知。
- 令牌只授予**写入**(新增菜谱、查询是否已收到),不能读取菜谱内容、不能修改或删除。泄露时的影响 = 可以往库里塞图;轮换方法见 §7。
- 唯一免令牌的推送端点:`GET /api/v1/openapi.json`。

### 1.3 请求格式

- 字符编码一律 UTF-8。
- `POST /api/v1/recipes` 接受 `application/json` 或 `multipart/form-data`;其他 `Content-Type` → `415 unsupported_content_type`。
- 请求体上限 60 MB(容纳 Base64 膨胀后的 40 MB 图片);超出 → `413 payload_too_large`。支持 `Content-Length` 与 `Transfer-Encoding: chunked`。
- **请设置有意义的 `User-Agent`**(如 `my-recipe-bot/1.0`)。服务前面若有 CDN/WAF(如 Cloudflare 的浏览器完整性检查),常见脚本库的默认标识(Python 的 `Python-urllib/x.y` 等)可能在到达本服务前就被拦成 `403`——这种 403 的响应体不是本服务的 JSON(没有 `code` 字段),据此可区分。

### 1.4 响应格式

所有响应都是 JSON 对象。

- 成功:`{"ok": true, ...}`
- 失败:`{"ok": false, "code": "<机器可读>", "error": "<给人看的中文说明>", "retry": true?}`
  - 判断错误类型**只看 `code`**,`error` 文案可能调整。
  - `retry: true` 表示暂时性失败,应稍后重试;不带 `retry` 的 4xx 是请求本身有问题,**原样重试没有意义**。

### 1.5 错误码

| HTTP | code | 含义 | 推送方怎么做 |
|---|---|---|---|
| 400 | `missing_dish_name` | 缺菜名 | 补上 `dish_name` |
| 400 | `invalid_generated_at` | 时间无法解析 | 改成 ISO 8601 或 epoch |
| 400 | `invalid_conversation_url` | 不是 http(s) 链接 | 修正或去掉该字段 |
| 400 | `invalid_json` / `invalid_meta` / `invalid_multipart` | 请求体或 `meta` 字段解析失败 | 修正格式 |
| 400 | `image_missing` | 没有图片 | 提供 `image` / `image_base64` / `image_url` 之一 |
| 400 | `invalid_base64` | Base64 非法 | 修正编码 |
| 400 | `image_url_forbidden` | 图片链接不是 https,或指向内网/保留地址 | 换成公网 https 链接 |
| 400 | `invalid_request` | 其他参数错误(如 `source_ids` 不是数组) | 按本文修正 |
| 401 | `unauthorized` | 令牌缺失或错误 | 检查令牌 |
| 403 | `forbidden` | (管理 API)写操作缺 `X-Caipu` 头 | 加头 |
| 403 | (非 JSON) | 被前置 CDN/WAF 拦截:路径不在 `/api/v1/` 下、方法不是 GET/POST,或请求标识被判为机器人 | 检查路径;设置自定义 `User-Agent` |
| 404 | `not_found` | 路径或对象不存在 | — |
| 413 | `payload_too_large` / `image_too_large` | 请求体 >60 MB / 图片 >40 MB | 不要缩放原图;确实过大请联系部署者 |
| 415 | `unsupported_content_type` / `image_unsupported` | 请求类型不支持 / 图片不是 PNG、JPEG、WebP | 换格式 |
| 500 | `store_failed` `retry` | 服务端存储失败 | 按 §4 重试 |
| 500 | `internal_error` | (管理 API)其他内部错误 | — |
| 502 | `image_fetch_failed` `retry` | 按 `image_url` 下载图片失败(已重试 3 次) | 按 §4 重试;链接若已过期,换新链接 |

### 1.6 频率

不设硬性限流。请推送方自觉:**并发 ≤4、平均 ≤1 次/秒**;批量补历史时逐张串行即可。

---

## 2. 推送 API

### 2.1 `POST /api/v1/recipes` — 保存一张菜谱图

一次请求 = 一张图 = 一个版本。

**图片(三选一,按此优先级取用):**

1. multipart 文件字段 `image`
2. JSON 字段 `image_base64`(可带 `data:image/png;base64,` 前缀,忽略空白)
3. JSON 字段 `image_url`;或 GPT Actions 的 `openaiFileIdRefs` 数组(取第一个 `mime_type` 为 `image/*` 的元素的 `download_link`)

图片要求:PNG / JPEG / WebP,≤40 MB。**发送原图,不要压缩、转码、缩放**——服务端按原字节保存,宽高从文件头读取,比例按实际显示(3:4 等竖图不会被裁切)。

`image_url` 的下载规则:只允许 `https`;解析出的所有地址都必须是公网地址(重定向逐跳复查);超时 30 秒;最多 3 次(间隔 1 秒、3 秒);对方返回 4xx(408、429 除外)时不再重试。链接需在推送后至少几分钟内有效。

**菜谱字段**(JSON 时与图片字段同级;multipart 时放在 `meta` 字段的 JSON 里,或逐项作为普通表单字段):

| 字段 | 必填 | 规则 |
|---|---|---|
| `dish_name` | ✅ | 1–60 字。**只写菜名本身**(「红烧鸡腿」),不要带「少油版 / 900g 版」等后缀。归并规则见 §3 |
| `category` | | ≤20 字。建议从:家常炒菜 / 炖煮红烧 / 汤羹 / 主食面点 / 凉菜 / 早餐 / 烘焙甜品 / 饮品 / 其他 中选;缺省「未分类」 |
| `ingredients` | | 主要食材及用量,≤60 项。推荐 `[{"name":"鸡腿","amount":"600g"}]`;也接受 `["鸡腿 600g"]` 或字符串(解析规则见 §3.4) |
| `generated_at` | | 图片生成时间。ISO 8601(**建议带时区**,无时区按 UTC)或 epoch 秒/毫秒。缺省 = 接收时间。决定版本排序与归档目录 |
| `conversation_url` | | ≤500 字,http(s) 链接,菜谱页上「原始会话」按钮打开它 |
| `version_note` | | ≤200 字,本版与其他版本的差别,如「鸡腿 900g / 少糖」 |
| `source_id` | 强烈建议 | ≤200 字,这张图在推送方的**稳定唯一标识**(如生成图片的文件 id;或「会话 id + 消息 id」)。不要用时间戳或随机数 |
| `notes` | | ≤4000 字,备注 |
| `text` | | ≤20000 字,教程全文,只用于搜索 |

字符串字段会去掉首尾空白;**超长部分截断,不报错**。未知字段忽略(原样记入推送记录,便于排查)。

**成功响应:**

```json
{"ok": true, "status": "created", "dish_id": 12, "version_id": 31, "version_no": 2,
 "sha256": "9f2c…", "width": 1024, "height": 1365}
```

| HTTP | `status` | 含义 | 推送方 |
|---|---|---|---|
| 201 | `created` | 新入库 | 完成 |
| 200 | `duplicate` | 已存在(同 `source_id` 或同图片字节),返回已有的 `dish_id`/`version_id` | 视为成功,不要重试 |
| 200 | `deleted` | 用户删除过这张图,不再收回 | 视为成功,不要重试 |
| 200 | `superseded` | 这是原始生成图,而同一份教程的加工成品已经入库(见 §3.3) | 视为成功,不要重试 |

`version_no` 是该菜内按 `generated_at` 排序后的位置,之后补推更早的图会让它变化;要长期引用请用 `version_id`。

### 2.2 `POST /api/v1/recipes/missing` — 补漏查询

```json
// 请求
{"source_ids": ["file_a", "file_b", "file_c"]}
// 响应:只列出接收方既没有、也没被用户删除过的
{"ok": true, "missing": ["file_c"]}
```

一次 ≤5000 个。

### 2.3 `GET /api/v1/ping` — 连通与令牌测试

```json
{"ok": true, "service": "caipu", "api_version": "1.0.0", "dishes": 42, "versions": 57, ...}
```

### 2.4 `GET /api/v1/openapi.json` — 机器可读规范(免令牌)

---

## 3. 数据规则

### 3.1 去重(幂等)

一张图按两把钥匙判重,任一命中即 `duplicate`:

1. `source_id` 相同;
2. 图片字节的 SHA-256 相同。

所以**同一张图重推任意次都是安全的**。重推时若带了 `conversation_url` 而原记录没有,会补上链接(响应带 `"linked": true`),已有链接不会被覆盖。注意:同一 `source_id` 换了图片内容,也按重复处理(不会覆盖)——要发新版本请用新的 `source_id`。

### 3.2 菜与版本

- 菜名先做规范化:Unicode NFKC、转小写、去掉所有空白/标点/符号。「番茄 炒蛋!」「番茄炒蛋」归为同一道菜。
- 规范化后相同 → 同一道菜的新版本;否则新建一道菜。菜的显示名取第一次出现的写法。
- 分类:新建菜时取推送值;已有菜只在其分类为空或「未分类」时被推送值补上,不会覆盖用户改过的分类。
- 版本按 `generated_at`(缺省按接收时间)升序编号 v1、v2…
- 用户可在菜谱页改名(改成已有菜名 = 合并两道菜)、把版本移到别的菜或拆成新菜、删除版本。**删除会留下墓碑**(SHA-256 + `source_id`),之后重推返回 `deleted`。

### 3.3 只存最终成品(原始生成图 ↔ 加工成品)

ChatGPT 有时先生成一张图,再用代码裁切/补边成 3:4 成品。为只保留最终交付的那张:

- 每张图入库时检测是否带 **C2PA 内容凭证**(OpenAI 生成图自带签名清单,PNG 中为 `caBX` 块;代码二次保存后通常丢失),记为 `provenance`:`generated`(原始生成图)或 `processed`(加工图)。
- **同一道菜、10 分钟内**先后收到一张 `generated` 与一张 `processed`,且两者**宽或高相同**(由同一张图加工而来),视为同一份教程:**只保留 `processed` 成品**。先到原图后到成品 → 删除原图(留墓碑);先到成品后到原图 → 原图返回 `superseded`,不入库。
- 两张都是原始生成图,或尺寸无关联时,照常作为不同版本保存。

### 3.4 食材字符串的解析

字符串形式按 换行 `,` `,` `、` `;` `;` 切分成项,每项再拆「名称 + 用量」:

1. 名称后第一个以数字、「约/大约」、「半」「适量」「少许」「若干」开头的片段起算用量:`鸡腿600克` → 鸡腿 / 600克,`盐适量` → 盐 / 适量;
2. 否则若含空白,按最后一个空白切:`鸡蛋 两个` → 鸡蛋 / 两个;
3. 否则整项都是名称,用量为空。

想避免歧义就直接传对象数组。

### 3.5 原图存储

- 按 `originals/YYYY/MM/<sha256>.<扩展名>` 原样保存(年月取 `generated_at`),从不改写。
- 另生成宽 720 的 WebP 缩略图供网格浏览;全屏查看与下载永远用原图。

---

## 4. 重试规则(推送方)

| 情况 | 做法 |
|---|---|
| 2xx(含 `duplicate`/`deleted`) | 完成,不重试 |
| 4xx | 不重试,修正请求或记录失败 |
| 5xx / 带 `retry: true` / 网络错误 / 超时 | 指数退避重试:约 1 分钟、5 分钟、30 分钟、2 小时;超过 24 小时仍失败再报警 |

因为接口幂等,「超时但其实已入库」的情况重推只会得到 `duplicate`。

**首次同步历史 / 停机后补漏**:先把本地全部 `source_id` 交给 `/api/v1/recipes/missing`,只推返回的那些,逐张串行。

---

## 5. MCP 端点(ChatGPT 插件)

推送端口上另有一个 MCP 端点(Streamable HTTP,无状态,只回 `application/json`),供 ChatGPT 以「自定义 MCP 服务器」插件方式接入:

| 地址 | 鉴权 |
|---|---|
| `POST /api/v1/mcp/<CAIPU_MCP_TOKEN>` | 路径即凭据,ChatGPT 里认证选「无」 |
| `POST /api/v1/mcp` | `Authorization: Bearer <CAIPU_INGEST_TOKEN>` |

| 工具 | 说明 |
|---|---|
| `save_recipe_image` | `image` 声明为 `_meta["openai/fileParams"]`,ChatGPT 传 `{download_url, file_id, mime_type, file_name}`;服务下载原图后按 §2.1–§3 的同一套规则入库,`file_id` 作默认 `source_id`;其余参数同 §2.1 的菜谱字段。写操作,ChatGPT 会按插件权限弹确认 |
| `probe_image_reference` | 诊断:只记录模型传来的图片引用,不入库 |

**2026-12-03 实测(ChatGPT Plus,自定义 MCP 插件,在项目会话内)**:ChatGPT 生成的图片能经 `fileParams` 以下载链接交给工具,服务端无需凭据即可下载;收到的是带 C2PA 签名的原始 PNG(如 1086×1448)。按项目指令,模型会在生成教程图后**自动**调用工具;只有首次使用弹确认。旧会话里说「补录」可补历史。工具调用的 `_meta` 键名记入 `data/mcp-calls.jsonl`(实测不含会话 id,故 `conversation_url` 暂无;若将来出现会自动补上)。

接入与项目指令示例见 [integrations/chatgpt-plugin](../integrations/chatgpt-plugin/README.md)。

## 6. 管理 API(内网,菜谱网页使用)

无鉴权,只能放在内网/VPN 内。所有**写操作**必须带请求头 `X-Caipu: 1`(浏览器跨站表单无法加自定义头,用来挡 CSRF),否则 `403 forbidden`。错误格式同 §1.4。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/healthz` | 健康检查:`{"ok": true, "dishes", "versions", "bytes", "last_synced"}`(监控可匹配关键字 `"ok":true`) |
| GET | `/api/dishes` | 全部菜(含各版本,版本带 `no`)与分类列表 |
| GET | `/api/dishes/{id}` | 单道菜 |
| PATCH | `/api/dishes/{id}` | `{name?, category?, favorite?}`;改名撞上已有菜名会合并,响应里的 `dish_id` 是合并后的 |
| PATCH | `/api/versions/{id}` | `{version_note?, ingredients?, notes?, conversation_url?}` |
| DELETE | `/api/versions/{id}` | 删除版本(删文件、留墓碑);菜的最后一个版本删掉时菜一并删除 |
| POST | `/api/versions/{id}/move` | `{dish_id}` 并入已有菜,或 `{new_name}` 拆成新菜(撞名则并入) |
| POST | `/api/upload` | 手动上传,multipart,字段同 §2.1,`origin` 记为 `manual` |
| GET | `/api/events?limit=200` | 接收/拒收/编辑/错误日志(最多 1000 条,保留最近 3000 条) |
| GET | `/api/info` | 统计、是否推送新菜谱通知 |
| PATCH | `/api/settings` | `{notify_new: bool}` |
| GET | `/files/originals/...`、`/files/thumbs/...` | 原图与缩略图(内容寻址,长缓存);加 `?dl=<文件名>` 作为附件下载 |
| GET | `/api/v1/openapi.json` | 同 §2.4 |

---

## 7. 出站通知(可选)

配置了 Home Assistant 地址与 webhook id 时,服务会 `POST {ha_base}/api/webhook/{id}`:

```json
{"title": "电子菜谱:新菜谱入库", "message": "红烧鸡腿(第 2 版)", "url": "https://<菜谱页>/#dish-12"}
```

触发时机:新菜谱入库(可在菜谱页关闭)、取图失败、入库失败、鉴权频繁失败。同类告警 6 小时内只发一次。HA 侧配置示例见 [home-assistant.md](home-assistant.md)。

**令牌轮换**:换 `CAIPU_INGEST_TOKEN`(或 `secrets.json` 的 `ingest_token`)→ 重启服务 → 把新令牌交给推送方。旧令牌立即失效。

---

## 8. 示例

```bash
# multipart(推荐,原图最省事)
curl -X POST "$BASE/api/v1/recipes" -H "Authorization: Bearer $TOKEN" \
  -F 'meta={"dish_name":"红烧鸡腿","category":"炖煮红烧","ingredients":[{"name":"鸡腿","amount":"600g"}],"generated_at":"2026-12-03T18:30:00-05:00","version_note":"鸡腿 600g","source_id":"file_abc"};type=application/json' \
  -F 'image=@tutorial.png;type=image/png'

# JSON + 图片链接
curl -X POST "$BASE/api/v1/recipes" -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"dish_name":"番茄炒蛋","ingredients":["番茄 2 个","鸡蛋 3 个"],"image_url":"https://cdn.example.com/x.png","source_id":"file_def"}'

# 补漏
curl -X POST "$BASE/api/v1/recipes/missing" -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"source_ids":["file_abc","file_def","file_ghi"]}'
```

```python
import requests
with open("tutorial.png", "rb") as f:
    r = requests.post(f"{BASE}/api/v1/recipes", headers={"Authorization": f"Bearer {TOKEN}"},
                      files={"image": ("tutorial.png", f, "image/png")},
                      data={"meta": '{"dish_name": "红烧鸡腿", "source_id": "file_abc"}'}, timeout=120)
body = r.json()
if r.ok:
    print(body["status"])                     # created / duplicate / deleted
elif body.get("retry") or r.status_code >= 500:
    ...                                       # 稍后重试
else:
    raise RuntimeError(body["code"])          # 修正请求,不要原样重试
```

---

## 9. 变更记录

| 版本 | 日期 | 变更 |
|---|---|---|
| 1.0.0 | 2026-12-03 | 首版:推送、补漏、ping、OpenAPI;错误码;管理 API |
| 1.0.0(文档) | 2026-12-03 | 补充 User-Agent 要求与前置 WAF 的 403 说明(接口未变) |
| 1.1.1 | 2026-12-03 | `duplicate` 时补缺失的 `conversation_url`(`linked: true`);管理 API 可改 `conversation_url` |
| 1.1.0 | 2026-12-03 | MCP 端点(ChatGPT 插件);`provenance` 字段与「只存最终成品」规则;新增 `status: superseded`(兼容变更) |
