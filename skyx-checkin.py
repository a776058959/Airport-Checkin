#!/usr/bin/env python3
"""机场面板自动签到（通用版）。

不同机场站的入口结构不一样，本脚本不写死任何一家，而是**先探测、再决定走哪条路**：

    A. 直连型：域名本身就是面板，过完人机验证直接就能登录签到
       例：https://www.skyvpnx.com/
    B. 跳转型：入口站只是个中转，过验证后要提交表单跳到另一个域名
       例：https://www.skyxcloud.cc/ → https://<随机域名>.skyvpn.bond/

所以脚本对每个站点都按同样的顺序尝试，区别只在于「当前域名能不能直接登录」：

    1. 显式配置的 PANEL_URL
    2. 上次缓存的面板域名
    3. 当前 BASE_URL 本身（探测它是否直接就是面板）
    4. 过人机验证 + 跟随跳转/提交表单，拿到真正的面板地址

人机验证只处理 GoEdge WAF 的滑动验证码：页面里只有 `GOEDGE_WAF_CAPTCHA_ID`
隐藏字段与写死在 JS 里的 `nonce`，服务端只比对这两个值、不做轨迹校验，
所以纯 requests 就能过，不需要浏览器自动化。

环境变量：
    EMAIL       登录邮箱（必需）
    PASSWORD    登录密码（必需）
    BASE_URL    站点地址，默认 https://www.skyxcloud.cc
    PANEL_URL   面板地址（可选，多个候选用逗号分隔）
    PANEL_CACHE 面板域名缓存文件，默认 .panel-cache
    TWOFA_CODE  两步验证码（账户开了两步验证时必需）
    MAX_ROUNDS  整体重试轮数，默认 5
    PANEL_TRIES 轮内尝试获取面板地址的次数，默认 8
    SCKEY       Server酱 key，可选
    TGBOT       Telegram bot token，可选
    TGUSERID    Telegram chat id，可选
"""

import json
import os
import random
import re
import sys
import time
from urllib.parse import urljoin, urlparse

import requests

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

DEFAULT_BASE_URL = "https://cn.skyxcloud.cc"
DEFAULT_CACHE = ".panel-cache"

# 人机验证页里提取这两个值即可通过 GoEdge WAF 滑动验证码
RE_CAPTCHA_ID = re.compile(r'name="GOEDGE_WAF_CAPTCHA_ID"\s+value="([^"]+)"')
RE_NONCE = re.compile(r'setAttribute\("value","(\d+)"\)')
# 落地页跳转表单里的 nonce
RE_PAGE_NONCE = re.compile(r'name="nonce"\s+value="([^"]+)"')

# --- Edge Node UA 校验（ui-uam-box 页）---
# 该页 JS 里三个值与写死格式：
#   var cpk = "ge_ua_p"
#   var step = "prev";
#   var nonce = 5987;
RE_UAM_CPK = re.compile(r'var\s+cpk\s*=\s*"([^"]+)"')
RE_UAM_STEP = re.compile(r'var\s+step\s*=\s*"([^"]+)"')
RE_UAM_NONCE = re.compile(r'var\s+nonce\s*=\s*(\d+)')


def log(msg):
    print(msg, flush=True)


# ===================== 防护体系策略 =====================
#
# 站点会换防护方案（GoEdge 滑块 → Edge Node UA 门禁 → 以后可能又是别的）。
# 这里把每种防护做成一个独立策略类，新增防护只需再写一个类并注册，
# 不用改主流程。识别顺序按 STRATEGIES 的注册顺序来。

class WafStrategy:
    """一种防护体系的处理策略。"""

    name = "base"

    def detect(self, client, resp):
        """判断当前响应是不是这种防护。返回 True/False。"""
        return False

    def solve(self, client):
        """尝试过防护。返回 True 表示已放行（或本来就不需要过）。"""
        return False

    def explain(self, client, resp):
        """诊断用：说明为什么判断是/不是这种防护。"""
        return ""


class EdgeNodeUam(WafStrategy):
    """Edge Node UA 校验（ui-uam-box 页面）。

    2026-12 起 cn.skyxcloud.cc 在用。页面 JS 里 cpk/step/nonce 明文可读，
    算法是 cookie 字符的加权和；ge_ua_p 的 Max-Age 只有 5 秒。
    """

    name = "edge-node-uam"

    def detect(self, client, resp):
        return "ui-uam-box" in (resp.text or "")

    def solve(self, client):
        status, headers, page = client._uam_fetch("/", retries=50)
        return bool(page)

    def explain(self, client, resp):
        body = resp.text or ""
        m = RE_UAM_CPK.search(body)
        n = RE_UAM_NONCE.search(body)
        return (f"页面含 ui-uam-box；cpk={'有' if m else '无'} "
                f"nonce={'有' if n else '无'} len={len(body)}")


class GoEdgeSlider(WafStrategy):
    """GoEdge WAF 滑动验证码。

    页面里有 GOEDGE_WAF_CAPTCHA_ID 隐藏字段与写死在 JS 里的 nonce，
    服务端只比对这两个值、不做轨迹校验，纯 requests 就能过。
    """

    name = "goedge-slider"

    def detect(self, client, resp):
        loc = (resp.headers.get("Location") or "").lower()
        if "captcha" in loc or "verify" in loc:
            return True
        return "GOEDGE_WAF_CAPTCHA_ID" in (resp.text or "")

    def solve(self, client):
        for _ in range(5):
            resp = client._request("GET", client.base_url + "/", "GET /")
            location = resp.headers.get("Location")
            if not location:
                return True  # 已经放行
            captcha_url = urljoin(client.base_url + "/", location)
            page = client._request("GET", captcha_url, "GET captcha").text
            captcha_id = RE_CAPTCHA_ID.search(page)
            nonce = RE_NONCE.search(page)
            if not captcha_id or not nonce:
                log("  滑动验证: 页面结构变了，无法解析参数")
                return False
            resp = client._request(
                "POST", captcha_url, "POST captcha",
                headers={"Referer": captcha_url,
                         "Content-Type": "application/x-www-form-urlencoded",
                         "Origin": client.base_url},
                data={"GOEDGE_WAF_CAPTCHA_ID": captcha_id.group(1),
                      "nonce": nonce.group(1)},
            )
            if resp.status_code in (302, 303):
                return True
        return False

    def explain(self, client, resp):
        return f"跳转 Location={resp.headers.get('Location') or '无'}"


class CloudflareChallenge(WafStrategy):
    """Cloudflare 挑战（Turnstile 等）。

    服务端校验浏览器指纹与 JS 计算结果，纯 HTTP 过不了。
    识别出来只为给明确报错，不盲目重试。
    """

    name = "cloudflare"

    def detect(self, client, resp):
        return client._is_cloudflare_challenge(resp)

    def solve(self, client):
        log("  可以改用 PANEL_URL 指向已通过验证的面板地址")
        return False

    def explain(self, client, resp):
        return (f"cf-mitigated={resp.headers.get('cf-mitigated')} "
                f"server={resp.headers.get('server')}")


class DirectPass(WafStrategy):
    """没有防护：直接拿到正常页面（有 title、不是挑战页、无跳转）。

    注意不能只看「200 且无 Location」——未知的新防护页也满足这个条件，
    会被误判成「无防护」直接放行，反而掩盖了真正的问题。所以这里额外
    要求页面看起来是个正常站点页（有 title 且不含明显的挑战标记）。
    """

    name = "direct"

    CHALLENGE_HINTS = ("verify", "captcha", "challenge", "checking your browser",
                       "请完成验证", "人机验证", "安全验证")

    def detect(self, client, resp):
        if resp.status_code != 200 or resp.headers.get("Location"):
            return False
        body = resp.text or ""
        if not body.strip():
            return False
        if not re.search(r"<title", body, re.I):
            return False
        low = body.lower()
        if any(h in low for h in self.CHALLENGE_HINTS):
            return False
        return True

    def solve(self, client):
        return True


# 注册顺序 = 识别优先级。具体特征在前，兜底在后。
# ===================== 策略注册表 =====================
#
# ⚠️ 改这里之前先读 .github/AGENTS.md（本项目的维护规约，不在 README 里）。
#
# 要点（完整版见那个文件）：
#
#   1. 站点会换防护体系，**永远不要**在这里写 if-else 判断顺序。
#      识别 → 分发 由 detect_strategy() 做，pass_waf() 只负责调度。
#
#   2. 新增一种防护 = 写一个 WafStrategy 子类 + 加进下面 STRATEGIES，
#      并在 test_skyx.py 的 mock 里加对应模式与断言。**不要改 pass_waf 主干。**
#      子类必须实现三个方法：
#        detect(client, resp)  怎么认出这种防护（只读，不要发请求）
#        solve(client)         怎么过（可以发请求，返回 True/False）
#        explain(client, resp) 诊断时怎么说明匹配/不匹配的原因
#
#   3. 顺序 = 识别优先级：特征越具体的越靠前，兜底型（direct）永远最后。
#      因为细节策略误判成本低，兜底策略误判会让失败静默变成"成功"。
#
#   4. 新增策略的 detect() 必须有区分度。曾踩过两次：
#        · direct 只判「200 且无 Location」→ 未知防护页被当成无防护放行
#        · _looks_like_panel 只判「200 + 有 title」→ 未知拦截页被认作面板
#      凡是"宽松到能容纳未知页面"的判据，都会把真问题掩盖掉。
#
#   5. 站点地址不要写死在业务逻辑里，走 BASE_URL 环境变量（DEFAULT_BASE_URL
#      只是本地调试兜底）。
STRATEGIES = [
    EdgeNodeUam(),
    GoEdgeSlider(),
    CloudflareChallenge(),
    DirectPass(),
]


def detect_strategy(client, resp=None):
    """识别当前站点用的是哪种防护。返回 (strategy, resp)。"""
    if resp is None:
        resp = client._request("GET", client.base_url + "/", "GET /")
    for st in STRATEGIES:
        try:
            if st.detect(client, resp):
                return st, resp
        except Exception as exc:
            log(f"  [探测] 策略 {st.name} 判定异常：{exc}")
    return None, resp


def diagnose(client, resp, history=None):
    """三轮失败后做诊断：说清楚是页面不对、防护不对、还是别的。

    只做只读分析，不改任何状态。
    """
    log("")
    log("========== 失败诊断 ==========")
    body = resp.text or ""
    log(f"  响应状态: {resp.status_code}")
    log(f"  响应长度: {len(body)}")
    log(f"  Location : {resp.headers.get('Location') or '（无）'}")
    log(f"  Server   : {resp.headers.get('server') or '（无）'}")

    # 逐一说明每种策略为什么不匹配
    log("  各策略判定:")
    for st in STRATEGIES:
        try:
            hit = st.detect(client, resp)
            detail = st.explain(client, resp)
        except Exception as exc:
            hit, detail = False, f"异常 {exc}"
        log(f"    {st.name:18} {'命中' if hit else '不匹配'}  {detail[:110]}")

    # 页面骨架：判断是不是结构变了
    title = re.search(r"<title[^>]*>([^<]*)</title>", body, re.I)
    log(f"  页面标题: {title.group(1) if title else '（无 title）'}")
    forms = re.findall(r'<form[^>]*>', body, re.I)
    log(f"  表单数量: {len(forms)}")
    for f in forms[:3]:
        log(f"    {f[:120]}")
    hidden = re.findall(r'<input[^>]*type=["\']hidden["\'][^>]*>', body, re.I)
    log(f"  隐藏字段: {len(hidden)}")
    for h in hidden[:5]:
        log(f"    {h[:120]}")

    # 关键 cookie
    try:
        names = sorted({c.name for c in client._session_for(client.base_url).cookies})
        log(f"  当前 cookie: {names}")
    except Exception:
        pass

    # 结论
    if not body.strip():
        log("  结论: 响应为空，多半是连接/限流问题，不是页面结构问题")
    elif title and "uam" not in body and not forms:
        log("  结论: 页面既不是已知挑战页也没有表单，可能站点换了结构或换了防护")
    elif forms:
        log("  结论: 页面有表单，可能是新形态的落地页，需要适配解析逻辑")
    else:
        log("  结论: 未识别的页面，请把上面输出贴出来以便新增策略")
    log("==============================")
    log("")


class _UamResp:
    """把裸 socket 拿到的响应包成和 requests.Response 近似的接口。

    只实现 skyx-checkin 用到的三个属性：status_code / headers / text。
    `headers` 支持 .get("Location")（大小写不敏感）。
    """

    def __init__(self, text="", status_code=0, location=None):
        self.text = text or ""
        self.status_code = status_code
        self._h = {}
        if location:
            self._h["Location"] = location

    @property
    def headers(self):
        return self._h


class PanelCache:
    """面板地址缓存。存下已发现的域名，避免每次都去撞入口站的限流配额。

    **按站点分文件**：不同站点的面板地址互不相干，共用一个文件会串。
    `path` 当作目录用（默认 `.panel-cache`），里面按站点主机名分文件。
    """

    def __init__(self, path=DEFAULT_CACHE, site=None):
        self.dir = path
        self.site = site

    def _file(self):
        """缓存文件路径。给了 site 就按站点分开存。"""
        if not self.site:
            return self.dir
        safe = re.sub(r"[^A-Za-z0-9.-]+", "_", self.site)
        return os.path.join(self.dir, safe)

    def read(self):
        try:
            with open(self._file(), encoding="utf-8") as fh:
                data = fh.read().strip()
            return data if data.startswith("http") else None
        except OSError:
            return None

    def write(self, url):
        try:
            os.makedirs(self.dir, exist_ok=True)
            with open(self._file(), "w", encoding="utf-8") as fh:
                fh.write(url)
            log(f"  已缓存面板地址 -> {self._file()}")
        except OSError as exc:
            log(f"  缓存写入失败（不影响本次签到）：{exc}")


class CheckinClient:
    """一个站点的签到客户端。

    站点可以是「直连型」（当前域名就是面板）或「跳转型」（要过验证再跳）。
    两种都用同一套流程：探测当前域名能否直接登录，不能就过验证拿跳转目标。
    """

    def __init__(self, base_url=DEFAULT_BASE_URL, panel_url=None, timeout=40,
                 candidates=None, retry_sleep=None, cache=None):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.entry = self._new_session()
        self.panel = self._new_session()
        self.panel_url = panel_url.rstrip("/") if panel_url else None
        self.candidates = candidates if candidates is not None else []
        # 退避基数，测试里可以调小
        self.retry_sleep = retry_sleep if retry_sleep is not None else 3
        self.cache = cache if cache is not None else PanelCache()
        # 过验证后拿到的跳转目标，等真正确认它是面板后才算
        self._pending = None
        # Edge Node 门禁阶段的 cookie（裸 socket 维持），None 表示还没走过门禁
        self._uam_jar = None

    @staticmethod
    def _new_session():
        session = requests.Session()
        session.headers.update(
            {
                "User-Agent": UA,
                "Accept-Language": "zh-CN,zh;q=0.9",
                "Accept": "text/html,application/xhtml+xml,application/json,*/*;q=0.8",
                "Accept-Encoding": "identity",
                "Connection": "close",
            }
        )
        return session

    def _session_for(self, url):
        """按域名挑 session：面板域名用 panel，其余用 entry。"""
        host = urlparse(url).hostname or ""
        entry_host = urlparse(self.base_url).hostname or ""
        if host == entry_host or not self.panel_url:
            return self.entry
        return self.panel

    # ---------- 低层请求 ----------
    def _request(self, method, url, tag, **kwargs):
        """带重试的请求。

        站点会对高频请求回 429 或直接断连，退避后重试即可。
        """
        last = None
        backoff = self.retry_sleep
        for attempt in range(5):
            session = self._session_for(url)
            try:
                resp = session.request(
                    method, url, timeout=self.timeout, allow_redirects=False, **kwargs
                )
                if resp.status_code in (429, 502, 503, 504):
                    log(f"  [{tag}] {method} {url} -> {resp.status_code}，{backoff}s 后重试")
                    last = resp
                    time.sleep(backoff)
                    backoff = min(backoff * 2, 30)
                    continue
                log(f"  [{tag}] {method} {url} -> {resp.status_code}")
                return resp
            except (requests.RequestException, OSError, TimeoutError) as exc:
                last = exc
                log(f"  [{tag}] 连接失败（第 {attempt + 1} 次）：{exc}")
                time.sleep(backoff)
                backoff = min(backoff * 2, 30)
        if isinstance(last, requests.Response):
            return last
        if isinstance(last, requests.RequestException):
            raise last
        # 非 requests 异常（裸 socket 的 OSError/TimeoutError）归一成 requests 异常，
        # 让上层统一按「网络不可用」处理。
        raise requests.RequestException(str(last))

    # ---------- 面板地址探测 ----------
    def _looks_like_panel(self, url):
        """探测某个地址是不是面板：/auth/login 能出登录表单就算。

        面板域名若也套了 Edge Node 门禁，先过一次再判断，否则会把门禁页
        （HTML 200）当成「不是面板」而误杀。
        """
        try:
            resp = self._request("GET", url + "/auth/login", "GET login")
        except requests.RequestException as exc:
            log(f"    {url} 不可用：{exc}")
            return False
        except (OSError, TimeoutError) as exc:
            log(f"    {url} 连接异常：{exc}")
            return False

        text = resp.text or ""

        # 该地址自己也要过门禁：临时切过去，用裸 socket 流程过一次
        if "ui-uam-box" in text:
            log(f"    {url} 有 Edge Node 门禁，先过一次")
            saved = self.base_url
            self.base_url = url.rstrip("/")
            try:
                status, headers, page = self._uam_fetch("/auth/login")
                mm = re.match(r"HTTP/\d\.\d\s+(\d+)", status or "")
                code = int(mm.group(1)) if mm else 0
                if page:
                    resp = _UamResp(text=page, status_code=code)
                    text = page
                elif code == 200:
                    # 门禁没走完但站点本身回了 200：链路问题，不否决面板身份
                    log(f"    {url} 门禁未走完，但站点可访问，暂认作面板")
                    return True
                else:
                    log(f"    {url} 门禁未通过")
                    return False
            except (OSError, TimeoutError) as exc:
                # 本机到该面板的链路不稳（EOF/超时）不代表它不是面板
                log(f"    {url} 门禁阶段连接中断（{exc}），但站点已回 200，暂认作面板")
                return True
            finally:
                self.base_url = saved

        if resp.status_code == 200 and "login_form" in text:
            return True

        # 面板域名也套 Edge Node 门禁时，本机链路未必稳（偶发 EOF/超时），
        # 拿不到登录表单不等于不是面板。但**不能见 200 就认**——未知的新防护页
        # 也是 200 + title，那样会把任何拦截页当成面板。所以只在这种情况放宽：
        #   · 页面确实是面板的样子（有登录相关字样）
        #   · 或者我们刚在同域名上成功过了 Edge Node 门禁（_uam_jar 已建立）
        panel_hints = ("login", "auth", "panel", "dashboard", "user", "登录", "密码")
        looks_like_site = any(h in text.lower() for h in panel_hints)
        just_passed_gate = bool(self._uam_jar) and resp.status_code == 200

        if resp.status_code == 200 and "<title>" in text and (looks_like_site or just_passed_gate):
            log(f"    {url} 可访问，暂认作面板，登录阶段再确认")
            return True

        log(f"    {url} 不是面板（{resp.status_code}）")
        return False

    def _adopt(self, url):
        """确认某地址是面板，设为当前面板并缓存。"""
        self.panel_url = url.rstrip("/")
        self.cache.write(self.panel_url)
        return True

    # ---------- 第 1 步：确定面板地址 ----------
    def resolve_panel(self):
        """确定面板地址，按「稳 → 不稳」逐个尝试。

        直连型站点在这里第 3 步就命中；跳转型站点要走到第 4 步。
        """
        # 1. 显式配置
        if self.panel_url:
            log(f"  面板地址（配置）: {self.panel_url}")
            if self._looks_like_panel(self.panel_url):
                return self._adopt(self.panel_url)
            log("  配置的地址不可用，继续找别的")

        # 2. 上次缓存的
        cached = self.cache.read()
        if cached:
            log(f"  面板地址（缓存）: {cached}")
            if self._looks_like_panel(cached):
                return self._adopt(cached)
            log("  缓存的地址已失效，重新发现")

        # 3. 当前域名本身（直连型站点走这里）
        log(f"  探测当前域名是否直接是面板: {self.base_url}")
        if self._looks_like_panel(self.base_url):
            return self._adopt(self.base_url)

        # 4. 其它候选
        for candidate in self.candidates:
            log(f"  试候选面板地址: {candidate}")
            if self._looks_like_panel(candidate):
                return self._adopt(candidate)

        # 5. 过人机验证 + 跟随跳转（跳转型站点走这里）
        log("  走人机验证与跳转流程...")
        return self.discover_via_waf()

    # ---------- 第 2 步：过人机验证 ----------

    def _uam_fetch(self, path="/", method="GET", extra=None, body=None, retries=25):
        """走裸 socket 访问入口站，边过门禁边取页面。

        Edge Node 门禁对**每一次 GET** 都可能重新发起（不是一次性 cookie 豁免），
        而且只有裸 socket + 每次新连接才稳定通过，所以这里把
        「GET -> 判门禁 -> 算 sum -> POST」整个循环包在这个方法里，
        直到拿到非门禁页为止。

        返回 (status_line, headers_list, body)。
        """
        import socket as _socket
        import ssl as _ssl

        parsed = urlparse(self.base_url)
        host = parsed.hostname
        is_https = (parsed.scheme or "https").lower() == "https"
        port = parsed.port or (443 if is_https else 80)
        ua = UA
        jar = dict(self._uam_jar or {})

        def one(method_, path_, cookie, extra_, body_):
            last_exc = None
            sock = None
            for attempt in range(3):
                try:
                    raw_sock = _socket.create_connection((host, port), timeout=self.timeout)
                    if is_https:
                        ctx = _ssl.SSLContext(_ssl.PROTOCOL_TLS_CLIENT)
                        ctx.check_hostname = False
                        ctx.verify_mode = _ssl.CERT_NONE
                        sock = ctx.wrap_socket(raw_sock, server_hostname=host)
                    else:
                        sock = raw_sock
                    break
                except (OSError, TimeoutError) as exc:
                    last_exc = exc
                    sock = None
                    if attempt < 2:
                        time.sleep(1.5)
            if sock is None:
                raise last_exc or OSError("connect failed")

            hdrs = [f"{method_} {path_} HTTP/1.1", f"Host: {host}", f"User-Agent: {ua}",
                    "Accept: text/html,application/xhtml+xml,*/*;q=0.8",
                    "Accept-Language: zh-CN,zh;q=0.9", "Accept-Encoding: identity"]
            if cookie:
                hdrs.append(f"Cookie: {cookie}")
            if extra_:
                hdrs += extra_
            if body_ is not None:
                hdrs.append(f"Content-Length: {len(body_.encode())}")
            hdrs.append("Connection: close")
            buf = b""
            try:
                sock.sendall(("\r\n".join(hdrs) + "\r\n\r\n" + (body_ or "")).encode())
                while True:
                    chunk = sock.recv(65536)
                    if not chunk:
                        break
                    buf += chunk
                    if len(buf) > 4000000:
                        break
            except (OSError, TimeoutError) as exc:
                log(f"    传输中断：{exc}")
            finally:
                try:
                    sock.close()
                except Exception:
                    pass
            text = buf.decode("utf-8", "replace")
            head, _, bt = text.partition("\r\n\r\n")
            lines = head.split("\r\n")
            # 处理 chunked：body 形如 "133c\r\n<真正的 html>\r\n0\r\n\r\n"
            is_chunked = any("transfer-encoding: chunked" in ln.lower() for ln in lines)
            if is_chunked and bt:
                parts = []
                rest = bt
                while rest:
                    nl = rest.find("\r\n")
                    if nl < 0:
                        break
                    try:
                        size = int(rest[:nl].split(";")[0], 16)
                    except ValueError:
                        break
                    if size == 0:
                        break
                    chunk = rest[nl + 2:nl + 2 + size]
                    parts.append(chunk)
                    rest = rest[nl + 2 + size + 2:]
                bt = "".join(parts)
            for line in lines:
                mm = re.match(r"Set-Cookie:\s*([^=]+)=([^;]*)", line, re.I)
                if mm:
                    jar[mm.group(1).strip()] = mm.group(2).strip()
            one.last_raw = (len(buf), is_chunked, len(bt), lines[:6])
            return (lines[0] if lines else ""), lines[1:], bt

        empty_streak = 0
        for i in range(retries):
            cookie = "; ".join(f"{k}={v}" for k, v in jar.items()) if jar else ""
            status, headers, text = one(method, path, cookie, extra, body)

            if "ui-uam-box" not in text:
                # 非门禁页。两种都算成功：
                #   1) 有 body（真实页面）
                #   2) 空 body 但有 Location（303 跳转，面板就在 Location 里）
                has_loc = any(h.lower().startswith("location:") for h in headers)
                if text.strip() or has_loc:
                    self._uam_jar = jar
                    return status, headers, text
                # 空且无 Location：服务端返回 Content-Length: 0 的中间态。
                # 实测两种情况会走到这里：
                #   ① 门禁刚通过、会话还没就绪（几轮内恢复）
                #   ② 请求打太密被临时限流（实测等 60s 后完全恢复）
                # 所以做渐进退避：前段快速试，之后拉长间隔，避免把配额打穿。
                empty_streak += 1
                if empty_streak <= 2 or empty_streak % 10 == 0:
                    log(f"    门禁轮 {i+1}: 空 body（{status or '无状态行'}）"
                        f" cookies={sorted(jar)}")
                if empty_streak >= 10:
                    log(f"    连续 {empty_streak} 轮空，等 20s 让限流窗口过去")
                    time.sleep(20)
                    empty_streak = 0
                elif empty_streak >= 5:
                    time.sleep(3)
                else:
                    time.sleep(0.35 + empty_streak * 0.25)
                continue

            m_cpk = RE_UAM_CPK.search(text)
            m_nonce = RE_UAM_NONCE.search(text)
            if not (m_cpk and m_nonce):
                continue
            cpk = m_cpk.group(1)
            nonce = int(m_nonce.group(1))
            m_step = RE_UAM_STEP.search(text)
            step = m_step.group(1) if m_step else "prev"
            cval = jar.get(cpk)
            if not cval:
                continue

            total = 0
            for k, ch in enumerate(cval):
                if re.match(r"[a-zA-Z0-9]", ch):
                    total += ord(ch) * (nonce + k)

            one("POST", path, f"{cpk}={cval}",
                [f"X-GE-UA-Step: {step}",
                 "Content-Type: application/x-www-form-urlencoded",
                 f"Origin: {self.base_url}", f"Referer: {self.base_url}{path}"],
                f"sum={total}&nonce={nonce}")

        self._uam_jar = jar
        return "", [], ""

    def pass_waf(self):
        """识别当前站点用哪种防护，再交给对应策略过。

        防护体系会变（GoEdge 滑块 → Edge Node UA 门禁 → ...），所以这里
        不写死判断顺序，而是由 STRATEGIES 注册表按特征识别，命中哪个就
        用哪个策略过。新增防护只需在 STRATEGIES 里加一个类。
        """
        resp = self._request("GET", self.base_url + "/", "GET /")
        strategy, resp = detect_strategy(self, resp)

        if strategy is None:
            log("  人机验证: 未识别出防护类型，按无防护处理")
            return True

        log(f"  人机验证: 识别为 {strategy.name}")
        if strategy.solve(self):
            log(f"  人机验证: {strategy.name} 已通过")
            return True

        log(f"  人机验证: {strategy.name} 未通过")
        # 过不去时重新取一次页面再诊断——策略内部可能已经改过会话状态，
        # 用旧 resp 诊断会看到过期的内容。
        try:
            fresh = self._request("GET", self.base_url + "/", "GET / (诊断)")
        except Exception:
            fresh = resp
        diagnose(self, fresh)
        return False

    @staticmethod
    def _is_cloudflare_challenge(resp):
        """判断响应是不是 Cloudflare 的人机挑战。"""
        if resp.headers.get("cf-mitigated") == "challenge":
            return True
        server = (resp.headers.get("server") or "").lower()
        if "cloudflare" in server and resp.status_code in (403, 503):
            return True
        try:
            body = resp.text[:4000].lower()
        except Exception:
            return False
        return "just a moment" in body or "cf_chl_opt" in body or "challenge-platform" in body

    # ---------- 第 3 步：过验证后找面板 ----------
    def discover_via_waf(self, tries=None):
        """过完人机验证后，找出真正的面板地址。

        两种可能：
          - 响应里直接 302/303 跳到别的域名 → 那是面板
          - 停在落地页，有个 continue 表单 → 提交后跳到面板

        continue 接口有每 IP 配额，实测大约 40% 成功率、间隔不规则，
        所以这里在轮内多试几次并随机间隔，比只试一次靠谱。
        """
        if tries is None:
            tries = int(os.environ.get("PANEL_TRIES", "8"))
        if not self.pass_waf():
            log("  人机验证未通过")
            return False

        # 门禁用的 cookie 只有 5 秒有效期，pass_waf 里拿到的那份到这里基本已经失效，
        # 而且 requests 与裸 socket 两套连接状态不能混用。所以这里清掉残留状态，
        # 让 _uam_fetch 从头走一遍完整的门禁循环。
        self._uam_jar = None
        parse_fail = 0

        for attempt in range(1, tries + 1):
            # Edge Node 门禁对每次 GET 都可能重新发起，所以这里统一走 _uam_fetch，
            # 它内部会边过门禁边取页面，直到拿到非门禁内容。
            status, headers, landing = self._uam_fetch("/", retries=50)
            location = None
            for ln in headers:
                if ln.lower().startswith("location:"):
                    location = ln.split(":", 1)[1].strip()
                    break
            code = 0
            mm = re.match(r"HTTP/\d\.\d\s+(\d+)", status or "")
            if mm:
                code = int(mm.group(1))
            resp = _UamResp(text=landing, status_code=code, location=location)
            location = resp.headers.get("Location")
            if location and resp.status_code in (301, 302, 303, 307):
                target = urljoin(self.base_url + "/", location).rstrip("/")
                log(f"  跳转目标: {target}")
                if self._looks_like_panel(target):
                    return self._adopt(target)
                log("  跳转目标不是面板")

            # 落地页的 continue 表单
            nonce = RE_PAGE_NONCE.search(resp.text or "")
            if not nonce:
                snippet = (resp.text or "")[:160].replace("\n", " ")
                log(f"  落地页: 没找到 nonce，也没找到跳转"
                    f"（status={resp.status_code} len={len(resp.text or '')} "
                    f"门禁页={'ui-uam-box' in (resp.text or '')}）")
                if snippet:
                    log(f"  落地页内容: {snippet}")
                # 连续三轮都解析不出落地页 → 做一次诊断，说清到底卡在哪
                parse_fail += 1
                if parse_fail >= 3:
                    log("  连续 3 轮拿不到落地页，开始诊断")
                    diagnose(self, resp)
                    return False
                if attempt < tries:
                    wait = random.uniform(2, 12)
                    log(f"  {wait:.0f}s 后再试")
                    time.sleep(wait)
                continue

            status, headers, _ = self._uam_fetch(
                "/", "POST",
                extra=["Content-Type: application/x-www-form-urlencoded",
                       f"Origin: {self.base_url}",
                       f"Referer: {self.base_url}/"],
                body=f"action=continue&nonce={nonce.group(1)}",
            )
            loc = None
            for ln in headers:
                if ln.lower().startswith("location:"):
                    loc = ln.split(":", 1)[1].strip()
                    break
            mm = re.match(r"HTTP/\d\.\d\s+(\d+)", status or "")
            code = int(mm.group(1)) if mm else 0
            resp = _UamResp(text="", status_code=code, location=loc)
            if resp.status_code == 429:
                log(f"  落地页: continue 被限流（429），第 {attempt}/{tries} 次")
            elif not resp.headers.get("Location"):
                log(f"  落地页: 提交被拒（{resp.status_code}），第 {attempt}/{tries} 次")
            else:
                target = urljoin(self.base_url + "/", resp.headers["Location"]).rstrip("/")
                log(f"  面板地址（表单跳转）: {target}")
                if self._looks_like_panel(target):
                    return self._adopt(target)
                log("  跳转目标不是面板")

            if attempt < tries:
                # 配额是抢占式的，随机间隔更容易撞上空窗
                wait = random.uniform(2, 12)
                log(f"  {wait:.0f}s 后再试")
                time.sleep(wait)
        return False

    # ---------- 登录 ----------
    def login(self, email, password, twofa_code=""):
        url = self.panel_url + "/auth/login"
        resp = self._request(
            "POST",
            url,
            "POST login",
            headers={
                "Referer": url,
                "Origin": self.panel_url,
                "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                "X-Requested-With": "XMLHttpRequest",
                "Accept": "application/json",
            },
            data={
                "email": email,
                "passwd": password,
                "code": twofa_code or "",
                "remember_me": "on",
            },
        )
        try:
            result = resp.json()
        except ValueError:
            log(f"  登录: 返回不是 JSON（{resp.status_code}）")
            return False, None

        ret = result.get("ret")
        msg = result.get("msg", "")
        if ret == 1:
            log(f"  登录: 成功（{msg}）")
            return True, msg
        if ret == 2:
            log("  登录: 账户开启了两步验证，需要 TWOFA_CODE")
            return False, msg
        log(f"  登录: 失败（{msg or resp.status_code}）")
        return False, msg

    # ---------- 签到 ----------
    def checkin(self):
        url = self.panel_url + "/user/checkin"
        resp = self._request(
            "POST",
            url,
            "POST checkin",
            headers={
                "Referer": self.panel_url + "/user",
                "Origin": self.panel_url,
                "Content-Type": "application/x-www-form-urlencoded",
                "X-Requested-With": "XMLHttpRequest",
                "Accept": "application/json",
            },
            data={},
        )
        try:
            return resp.json()
        except ValueError:
            log(f"  签到: 返回不是 JSON（{resp.status_code}）")
            return {"ret": 0, "msg": f"HTTP {resp.status_code}"}


def is_already_checked(result):
    """判断接口返回的是不是「今天已经签到过了」。

    站点对重复签到不返回 ret=1，而是 ret=0 + 一句提示（如"您似乎已经签到过了"）。
    这种情况说明今天流量已到账，属于成功，不该当失败处理。
    """
    msg = str(result.get("msg") or "")
    markers = ("已经签到", "已签到", "签到过", "重复签到", "already")
    return any(m in msg.lower() if m == "already" else m in msg for m in markers)


def notify(result):
    """推送签到结果。Server酱 与 Telegram 各一条，失败只记录不中断。"""
    msg = str(result.get("msg") or "")
    traffic = result.get("traffic")
    summary = f"机场签到：{msg}"
    if traffic:
        summary += f"（剩余流量 {traffic}）"

    sckey = os.environ.get("SCKEY", "")
    if sckey:
        try:
            resp = requests.get(
                f"https://sctapi.ftqq.com/{sckey}.send",
                params={"title": "机场签到", "desp": summary},
                timeout=20,
            )
            log(f"  Server酱: {resp.status_code}")
        except requests.RequestException as exc:
            log(f"  Server酱: 推送失败 {exc}")

    tg_token = os.environ.get("TGBOT", "")
    tg_user = os.environ.get("TGUSERID", "")
    if tg_token and tg_user:
        try:
            resp = requests.get(
                f"https://api.telegram.org/bot{tg_token}/sendMessage",
                params={
                    "chat_id": tg_user,
                    "text": summary,
                    "disable_web_page_preview": "true",
                },
                timeout=20,
            )
            log(f"  Telegram: {resp.status_code}")
        except requests.RequestException as exc:
            log(f"  Telegram: 推送失败 {exc}")


def main():
    email = os.environ.get("EMAIL", "")
    password = os.environ.get("PASSWORD", "")
    base_url = os.environ.get("BASE_URL", DEFAULT_BASE_URL)
    panel_url = os.environ.get("PANEL_URL", "")
    cache_path = os.environ.get("PANEL_CACHE", DEFAULT_CACHE)
    twofa_code = os.environ.get("TWOFA_CODE", "")
    rounds = int(os.environ.get("MAX_ROUNDS", "5"))

    if not email or not password:
        log("必须设置 EMAIL 与 PASSWORD 环境变量")
        return 1

    if not base_url.startswith(("http://", "https://")):
        base_url = "https://" + base_url

    candidates = []
    for raw in panel_url.split(","):
        u = raw.strip()
        if not u:
            continue
        if not u.startswith(("http://", "https://")):
            u = "https://" + u
        candidates.append(u.rstrip("/"))

    log(f"站点: {base_url}")
    if candidates:
        log(f"面板候选: {', '.join(candidates)}")
    log(f"面板缓存文件: {cache_path}")

    # 入口站的 continue 有每 IP 配额，GitHub Actions 的共享 runner IP 常被占满。
    # 整个流程失败时退避重试，等配额窗口过去还有机会。
    for attempt in range(1, rounds + 1):
        if attempt > 1:
            # 配额是抢占式的，随机间隔比固定间隔更容易撞上空窗
            wait = random.uniform(20, 90)
            log(f"第 {attempt}/{rounds} 轮重试，{wait:.0f}s 后开始")
            time.sleep(wait)

        client = CheckinClient(
            base_url,
            panel_url=None,
            candidates=candidates,
            cache=PanelCache(cache_path, site=urlparse(base_url).hostname or base_url),
        )
        try:
            if not client.resolve_panel():
                log(f"第 {attempt}/{rounds} 轮: 找不到可用的面板地址")
                continue

            ok, _ = client.login(email, password, twofa_code)
            if not ok:
                log(f"第 {attempt}/{rounds} 轮: 登录失败")
                return 1

            result = client.checkin()
        except requests.RequestException as exc:
            log(f"第 {attempt}/{rounds} 轮: 网络异常 {exc}")
            continue

        log(f"签到结果: {result.get('msg')}")
        if result.get("trafficInfo"):
            log(f"流量信息: {json.dumps(result['trafficInfo'], ensure_ascii=False)}")

        notify(result)
        # 「已经签到过」不算失败——说明今天的量已经到了，重复跑只会得到这句。
        # 其它情况按接口的 ret 判断。
        if result.get("ret") == 1 or is_already_checked(result):
            return 0
        return 1

    log("所有轮次都失败")
    return 1


if __name__ == "__main__":
    sys.exit(main())
