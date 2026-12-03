# 维护规约（给改这个仓库的 agent 看）

> 这份文件不在 README 里链出。改这个项目的自动化逻辑之前请先读完。
> 面向人的使用说明在 README.md，这里只讲**怎么改、别踩什么坑**。

## 这个项目在做什么

定期登录 SKY VPN 面板并签到。难点**不在登录，而在入口站的防护体系**：
机场会换 WAF（已经换过两次：GoEdge 滑块 → Edge Node UA 门禁），
每次换都可能让脚本静默失效。

## 铁律

### 1. 站点地址不能写死

`BASE_URL` 环境变量是唯一权威来源，`DEFAULT_BASE_URL` 只是本地调试兜底。
面板域名是**随机分配**的，由入口站表单跳转拿到，并且跨 run 缓存
（`.panel-cache/<主机名>`）。不要往代码里塞具体域名。

### 2. 防护处理走策略注册表，不要写 if-else

```
WafStrategy（基类）
  ├─ detect(client, resp)   怎么认出这种防护。只读，不要在这里发请求
  ├─ solve(client)          怎么过。可以发请求，返回 True/False
  └─ explain(client, resp)  诊断时怎么说明匹配/不匹配的原因

STRATEGIES = [...]          列表顺序 = 识别优先级
detect_strategy()           识别
pass_waf()                  只做「识别 → 分发」
```

**新增一种防护的完整步骤**：

1. 抓一次真实页面，把 HTML/JS 存下来读算法（见下面「怎么逆向新防护」）
2. 在 `skyx-checkin.py` 里写一个 `WafStrategy` 子类，实现三个方法
3. 加进 `STRATEGIES`——**按特征具体程度排序，兜底型永远最后**
4. 在 `test_skyx.py` 的 mock 服务器里加对应模式（参考 `uam_gate` / `unknown_waf`）
5. 加一条断言，跑 `python test_skyx.py` 确认全部通过
6. 更新 README 的「人机验证」表格

**不要**改 `pass_waf` 的主干去塞分支，也不要改 `detect_strategy` 的顺序逻辑。

### 3. 判据必须有区分度

这是本项目最容易出事的地方——**宽松的判据会让失败静默变成"成功"**，
比直接报错危险得多。已经踩过两次：

| 曾经的写法 | 后果 |
| --- | --- |
| `direct` 只判「200 且无 Location」 | 未知的新防护页也满足 → 被当成无防护直接放行，真问题被掩盖 |
| `_looks_like_panel` 只判「200 + 有 title」 | 未知拦截页被认作面板 → 登录失败，但错误指向错误的地方 |

修法都是加**否定条件**：排除已知的挑战字样（`verify` / `captcha` /
`challenge` / `checking your browser` / `请完成验证` / `人机验证` / `安全验证`），
或要求页面具备正向特征（`login` / `auth` / `panel` / `登录` / `密码`）。

写新判据时先问自己：**一个我没见过的拦截页，会不会也满足这个条件？**
会的话就补否定条件。

### 4. 三轮失败必须给诊断，不能静默退

`diagnose()` 在两种时机自动触发：
- `pass_waf()` 判断为过不去时
- `discover_via_waf()` 连续 3 轮解析不出落地页时

诊断会打印：响应状态/长度/Location/Server、**每种策略匹配与否及原因**、
页面标题、表单与隐藏字段、当前 cookie、结论句。**只读，不改任何状态。**

新增策略时记得把 `explain()` 写好——诊断报告的可读性全靠它。

### 5. 有些站点不能用 requests

`edge-node-uam` 这一阶段必须用**裸 socket**（`_uam_fetch`）：requests 的
连接池复用与 cookie 处理会打乱时序，实测连跑 30 轮都拿不到真实页面。
如果新防护也有「短时效 cookie」之类的时序要求，照 `_uam_fetch` 的样子写。

另外必须处理 **chunked 编码**——服务端回 `Transfer-Encoding: chunked` 时
原始 body 是 `133c\r\n<html>...` 形式，直接当 HTML 用会在某些网络路径上
拿到空体（本地蒙对、CI 失败，排查成本极高）。

## 怎么逆向一种新防护

1. 直接 `GET` 入口站首页，把响应存下来
2. 如果是挑战页，**读页面里的 `<script>`**——多数国产 WAF 把算法明文写在
   前端（GoEdge 的 `nonce`、Edge Node 的加权求和都是这么找到的）
3. 找出：要提交哪些字段、要不要特殊请求头、有没有时效性要求
4. 用 `curl` 或几行 Python 手工验证一次能否过
5. 过了再写策略类

**不要一上来就猜算法**。先看 JS，再验证，最后写代码。

## 现有策略清单

| 策略 | 识别特征 | 关键点 |
| --- | --- | --- |
| `edge-node-uam` | 页面含 `ui-uam-box` | cookie `ge_ua_p` 只有 5 秒有效期；必须裸 socket；算法是 cookie 字符加权和 `d += charCode(c) * (nonce + i)`，只算 `[a-zA-Z0-9]` |
| `goedge-slider` | `Location` 含 captcha/verify，或页面含 `GOEDGE_WAF_CAPTCHA_ID` | 服务端只校验 captcha_id + nonce，不做轨迹校验，纯 requests 可过 |
| `cloudflare` | `cf-mitigated: challenge` / `server: cloudflare` / `Just a moment` | 纯 HTTP 过不了，只做明确报错，不盲目重试 |
| `direct` | 200 + 无跳转 + 有 title + 无挑战字样 | 兜底，必须最后 |

## 改动后的验收

```bash
# 1. 语法
python -m py_compile skyx-checkin.py test_skyx.py

# 2. mock 全链路（不碰真实站点，安全）
python test_skyx.py        # 应输出「全部断言通过」

# 3. 真实站点端到端（会消耗配额，别反复跑）
BASE_URL=https://<站点> EMAIL=x PASSWORD=y python skyx-checkin.py
```

**只跑 mock 不跑真实站点等于没验证**——本项目有多次「本地过、CI 不过」的
先例（chunked、限流退避都是这么暴露的）。条件允许就触发一次 CI 看真实结果。

## 定时与配额

- 三个 cron 时段做概率抽取 + 保底（北京 00:10 / 02:10 / 04:10），
  今天已成功就跳过，所以每天只签一次
- 入口站 `continue` 接口有**每 IP 配额**，Actions 共享 IP 常被限流
- 面板地址跨 run 缓存，命中缓存就完全不碰入口站

改定时逻辑时注意：判定用的是**当前 UTC 小时**，不是 `github.event.schedule`
字符串匹配（后者格式不可靠）。
