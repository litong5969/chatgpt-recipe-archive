# 接入 Home Assistant

## 1. 「电子菜谱」仪表盘

设置 → 仪表盘 → **添加仪表盘** → 选 **网页** → 标题「电子菜谱」、图标 `mdi:chef-hat`、URL 填菜谱页地址(如 `https://recipes.example.lan/`)。

它会在侧栏出现,整屏显示菜谱页;HA App、浏览器、墙面平板都能用。

- 菜谱页按图片原始宽高比显示,点图全屏(双指缩放、左右切版本)。
- 页面在厨房平板长时间挂着时,切回前台会自动刷新。
- HA 走 HTTPS 时,菜谱页必须也是 HTTPS(内网反代 + 证书),否则 iframe 会被浏览器拦截。

## 2. 手机通知(可选)

服务会把「新菜谱入库」和异常告警 `POST` 到 HA 的 webhook,内容是 `{"title", "message", "url"}`。HA 侧建一个自动化把它转给手机即可(下面以 HA App 的通知服务为例,把 `notify.mobile_app_your_phone` 换成你自己的):

```yaml
alias: 电子菜谱推送
triggers:
  - trigger: webhook
    webhook_id: caipu-push-请换成随机字符串
    allowed_methods: [POST]
    local_only: true
actions:
  - action: notify.mobile_app_your_phone
    data:
      title: "{{ trigger.json.title }}"
      message: "{{ trigger.json.message }}"
      data:
        url: "{{ trigger.json.url | default('') }}"
mode: queued
```

然后把 webhook id 配给服务:`CAIPU_HA_WEBHOOK_ID`,并设置 `CAIPU_HA_BASE`。webhook id 等同于密码,用足够长的随机串;`local_only: true` 保证只有内网能触发。

新菜谱通知可在菜谱页「⋯ → 新菜谱入库时推送到手机」里关掉;告警类通知同类 6 小时内只发一次。

## 3. 监控(可选)

`GET http://<主机>:8942/healthz` 返回 `{"ok": true, ...}`。Uptime Kuma 用「HTTP(s) - 关键字」监控,关键字写 `"ok":true`(Kuma 匹配前会压缩 JSON,不要加空格)。
