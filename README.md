# 机场自动签到

自动签到脚本集合。原仓库面向 Xboard 类面板；本仓库新增了针对 **SKY VPN（GoEdge WAF + SSPANEL）** 的实现。

## SKY VPN 自动签到（skyx-checkin.py）

2026-11 重写。原仓库面向 Xboard 类面板；本仓库新增了针对 **SSPANEL + GoEdge WAF** 的通用实现。

### 站点结构有多种，脚本不写死任何一家

不同机场的入口结构不一样，脚本的做法是**先探测、再决定走哪条路**：

| 类型 | 特征 | 例子 |
| --- | --- | --- |
| **直连型** | 域名本身就是面板，过完人机验证直接登录 | `https://www.skyvpnx.com/` |
| **跳转型** | 入口站只是中转，要提交表单跳到另一个域名 | `https://cn.skyxcloud.cc/` → `https://<随机域名>.skyvpn.bond/` |

所以脚本对每个站点都按同样的顺序尝试，区别只在于「当前域名能不能直接登录」：

1. `PANEL_URL` 环境变量（可选，多个候选用逗号分隔）
2. 上次缓存的面板地址（**按站点分文件**存，不同站点互不串）
3. **当前 `BASE_URL` 本身** —— 探测它是否直接就是面板（直连型站点在这里命中）
4. 其它候选地址
5. 过人机验证 + 跟随跳转 / 提交表单，拿到真正的面板地址

### 人机验证：策略式，识别到哪种就用哪种

站点会换防护方案，所以脚本不写死判断顺序，而是**先识别当前是哪种防护，再交给对应策略去处理**。
每种防护是一个独立策略类，注册在 `STRATEGIES` 里（按特征具体程度排序）：

| 策略 | 识别特征 | 说明 |
| --- | --- | --- |
| `edge-node-uam` | 页面含 `ui-uam-box` | Edge Node UA 校验，见下 |
| `goedge-slider` | `Location` 含 captcha/verify，或页面含 `GOEDGE_WAF_CAPTCHA_ID` | GoEdge 滑动验证码，弱校验，纯 HTTP 可过 |
| `cloudflare` | `cf-mitigated: challenge` / `server: cloudflare` / `Just a moment...` | Turnstile，纯 HTTP 过不了，只做明确报错 |
| `direct` | 200、无跳转、有 `<title>`、不含挑战字样 | 没有防护 |

**`edge-node-uam` 细节**（2026-12 起 `cn.skyxcloud.cc` 在用）：
页面 JS 里 `cpk` / `step` / `nonce` 明文可读，算法是对 cookie 字符做加权求和
`d += charCode(c) * (nonce + i)`（只算 `[a-zA-Z0-9]`），再 `POST sum=d&nonce=nonce`
并带上 `X-GE-UA-Step` 头。三个坑：
① `ge_ua_p` 的 `Max-Age` 只有 **5 秒**，算慢了就是 `{"ok": false}`；
② 这一阶段**不能用 requests 的 session**（连接池与 cookie 处理会打乱时序），必须裸 socket 每次新建连接；
③ 门禁通过后每次 GET 仍可能重新下发门禁页，并会返回 `Content-Length: 0` 的中间态，
需要渐进退避（连续空 10 轮睡 20 秒让限流窗口过去）。

**新增防护怎么做**：在 `STRATEGIES` 前写一个继承 `WafStrategy` 的类，实现
`detect()`（怎么认出来）、`solve()`（怎么过）、`explain()`（诊断时怎么说明），
然后加进 `STRATEGIES` 列表即可，主流程不用动。

### 连续失败会自动诊断

`pass_waf` 过不去、或连续 3 轮拿不到落地页时，会打印一份诊断报告：
响应状态/长度/Location/Server、**每种策略为什么匹配或不匹配**、页面标题、
表单与隐藏字段、当前 cookie，最后给出一句结论（是空响应、页面换了结构、
还是新形态的落地页）。把这段输出贴出来就能判断该加哪种策略。

### 其它要点

- 面板站与入口站是不同域名时，入口站的 `PHPSESSID` 不能带过去，脚本用两个独立 Session 按域名隔离。
- **入口站 continue 有每 IP 配额**：实测连调 3 次第 3 次起返回 429，之后升级为空响应、再之后直接断连。GitHub Actions 的共享 runner IP 常被限流，所以脚本**把发现过的面板地址缓存下来跨 run 复用**（`actions/cache` 持久化 `.panel-cache/` 目录），只有缓存失效才回入口站。
- 面板可能开启两步验证，此时登录接口返回 `ret=2`，需要提供 `TWOFA_CODE`。
- 遇到 429 / 502 等临时错误会指数退避重试；整个流程默认重试 3 轮（`MAX_ROUNDS`）。

### 本地运行

```bash
pip install requests
EMAIL=你的邮箱 PASSWORD=你的密码 BASE_URL=https://cn.skyxcloud.cc python3 skyx-checkin.py
```

`BASE_URL` 决定用哪个站；`PANEL_URL` 一般不用填（交给脚本自己发现并缓存）。

### GitHub Actions

仓库里有 `.github/workflows/skyx-checkin.yml`，每天 UTC 22:00（北京时间 06:00）跑一次，也可手动触发。工作流用 `actions/cache/restore` + `actions/cache/save` 把 `.panel-cache/` 跨 run 保存。

在 `Settings` → `Secrets` → `Actions` 添加：

| 参数 | 是否必须 | 内容 | 示例 |
| --- | --- | --- | --- |
| EMAIL | 是 | 注册机场所用邮箱 | a@example.com |
| PASSWORD | 是 | 注册机场所用密码 | password1 |
| BASE_URL | 否 | 站点地址 | https://cn.skyxcloud.cc |
| PANEL_URL | 否 | 面板地址，多个用逗号分隔 | https://xxx.skyvpn.bond |
| TWOFA_CODE | 否 | 两步验证码（开了两步验证才需要） | 123456 |
| SCKEY | 否 | Server酱秘钥 | SCTxxxxxxxxxxxxxx |
| TGBOT | 否 | Telegram 推送 bot token | 5xxxxxxx:xxxxxxxxx |
| TGUSERID | 否 | Telegram 推送人 id | 8xxxxxxxxx |

### 测试与诊断

```bash
python3 test_skyx.py      # 本地 mock 服务器复刻整条链路，7 组断言，不碰真实站点
python3 probe429.py       # 诊断入口站限流：配额消耗规律与恢复窗口
```

`probe429.py` 会真的消耗入口站的限流配额，跑多了本机 IP 会被临时拉黑，别连续猛跑。

## 旧方案

- `main.py`：Xboard 类面板的 requests 版签到
- `DS-beta.py`：Playwright 版，处理 Cloudflare Turnstile 点击

这两个对 SKY VPN 都不适用了。

**使用 Github Actions 自动签到是违反了 Github Actions 条款的，如果仍需使用请 fork 后自行使用。**

做这个项目主要是看到最近冒出来许多机场注册就能白嫖，签到就送流量。然后又顺便拿这个项目学习一下 Github Actions。
请注意，本项目不讨论跟 fq 有关的话题，仅仅是技术讨论，不要询问白嫖 jc 等内容！！！

## 参考

1. https://github.com/zhjc1124/ssr_autocheckin 用了他的机场签到代码。
2. https://github.com/sirodeneko/genshin-sign 参考其 Actions 的 yml。

（两个仓库均无许可证，让我有点蒙）
最近仓库 https://github.com/sirodeneko/genshin-sign 增加了 GPL 许可证，在征求作者同意后，本仓库依旧保持使用 MIT 许可证进行开源，以下为与作者通信邮件

## 赞助我

[![](https://raw.githubusercontent.com/xiaocao666tzh/imghosting/main/img/%E4%B8%87%E8%83%BD%E6%94%B6%E6%AC%BE%E7%A0%81-%E8%8D%89%E3%81%AE%E5%8D%9A%E5%AE%A2.png)](https://raw.githubusercontent.com/xiaocao666tzh/imghosting/main/img/%E4%B8%87%E8%83%BD%E6%94%B6%E6%AC%BE%E7%A0%81-%E8%8D%89%E3%81%AE%E5%8D%9A%E5%AE%A2.png)
